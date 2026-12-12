#!/usr/bin/env python3
"""check.py — the external probe of data.metroline.app (.github/workflows/probe.yml, every 30 minutes).

The data host is one home server: when it goes down, nothing on it can say so. This script runs far from it, on a
GitHub-hosted runner, reads two PUBLIC addresses and exits 1 when something is wrong, so that GitHub's own
"run failed" e-mail reaches the owner of the repository. No secret, no third-party service, no personal data.

It fails when, for every one of 5 looks a minute apart (a single hiccup never alerts):

  * https://data.metroline.app/demand/_ops/status.json does not answer 200 with JSON, or
  * its heartbeat is older than 30 minutes (the agent refreshes it every 5: the server or the agent is down), or
  * a job that runs at every tick (app_config, health) is `ko` or not listed, or
  * https://data.metroline.app/demand/app_config.json (the file the apps read at launch, docs/APP_CONFIG.md) is
    missing, is not valid under fleet/app_config.py, or is not the file the server says it published; or the
    address the apps themselves ask for (the same file with their 5-minute bucket) does not give a usable file, or
    still gives an older one more than 10 minutes after the new one was published.

Two findings do not touch the players and would otherwise repeat for hours, so they fail a run only now and then
(alert_due): a job that is `ko` and runs once or twice a day stays `ko` until its next good run, and a job the guard
has kept `paused` for more than 48 hours. They fail the runs of their first hour, then those of one hour a day while
they last; every other run stays green and says so in its summary. (`paused` for less than that is by design: the
guard stopped the job to protect the other service on that machine.)

The status page and the app config file are asked with a fresh query string, so the answer comes from the server and
not from the CDN's cache; the apps' address and one fixed address (`?t=0`, which nobody else asks) are asked as they
are, to see what the CDN's cache gives: a copy older than the 5 minutes the server allows, or a file handed out with
a longer max-age than the server's, means the CDN does not follow that header, and a change could then reach some
players late (a warning in the summary until CDN_MUST_HONOUR_MAX_AGE is switched on, a failure after). All with a
browser User-Agent (the CDN refuses the default one of HTTP libraries).

Planned maintenance: probe/maintenance.json lists windows (UTC, at most 7 days each) during which a failure is
printed as a warning and the run stays green. A run that starts inside a window looks once, without the waits: it
cannot alert anyway, and in a private repository every minute of a run is billed. A window ends on its own, so the
silence cannot be forgotten.

The probe also watches itself: GitHub switches the scheduled workflows of a public repository off after 60 days
without activity (its documentation states this rule for public repositories only, so a private repository is taken
to keep them). From the 50th day without a commit the runs that start between 08:00 and 09:00 UTC fail with that
message (scheduled runs start late or are skipped: a narrower window could be missed every day), until a commit is
pushed. Not when the workflow says the repository is private: there the reminder would be a false alarm. When the
workflow cannot tell, the reminder stays: a needless reminder after 50 quiet days costs an e-mail or two a day, a
schedule switched off without a word costs the whole watch.

    python3 probe/check.py                    what the workflow runs
    python3 probe/check.py --once             one attempt, no waiting (to try it by hand)
    python3 probe/check.py --test-alert       fail on purpose: does the alert e-mail arrive?

Environment (set by the workflow, all optional): PROBE_LAST_COMMIT_EPOCH (unix time of the newest commit),
PROBE_REPO_PRIVATE=true (GitHub says the repository is private: no quiet-repository reminder; anything else, or
nothing, keeps it), PROBE_TEST_ALERT=true (same as --test-alert); GITHUB_STEP_SUMMARY (GitHub's own: where the run
page's summary goes).

Standard library only (Python >= 3.9).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "fleet"))
import app_config  # noqa: E402

STATUS_URL = "https://data.metroline.app/demand/_ops/status.json"
CONFIG_URL = app_config.PUBLIC_URL
CANARY_URL = f"{CONFIG_URL}?t=0"              # the app config file at a bucket no app asks for: only the CDN's own
#                                               time-to-live renews its cached copy, so its age shows that time-to-live
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
HEARTBEAT_MAX_S = 30 * 60
ATTEMPTS = 5
WAIT_S = 60
TIMEOUT_S = 15
REQUESTS_PER_LOOK = 4                         # status, app config (fresh), app config (as the apps ask), canary
MAX_BODY = 1 << 20
ALWAYS_LISTED = ("app_config", "health")      # light jobs due at every tick: missing = the agent is not running jobs
QUIET_STATES = ("ok", "paused")
PAUSED_MAX_S = 48 * 3600                      # a job the guard keeps paused longer than this is worth a look
ALERT_FIRST_S = 3600                          # a finding that does not touch the players fails the runs of its first hour…
ALERT_EVERY_S = 86400                         # …and then those of one hour a day for as long as it lasts
FALLBACK_EVERY_H = 6                          # when the status does not say since when: the first hour of every 6 (UTC)
# The apps may still be served the previous app config file this long after a new one is published: the 5 minutes the
# CDN may keep a copy (app_config.SERVE_MAX_AGE_S) and as much again for the clocks and the tick that publishes.
STALE_GRACE_S = 2 * app_config.SERVE_MAX_AGE_S
CDN_MAX_AGE_S = 2 * app_config.SERVE_MAX_AGE_S     # a cached copy older than this: the CDN ignores the server's header
# False: a CDN that keeps the app config file longer than the server allows is a warning in the run summary.
# True: it fails the run. Switch it on once the CDN's cache rule for /demand/ follows the server's headers (README,
# "The app config file", Freshness) and the copies made under the old rule are gone (a day later, or after a purge
# of CANARY_URL), so that a later change of that rule is noticed.
CDN_MUST_HONOUR_MAX_AGE = False
MAINTENANCE_FILE = os.path.join(HERE, "maintenance.json")
MAINTENANCE_MAX_S = 7 * 86400
REPO_QUIET_MAX_S = 50 * 86400                 # GitHub stops the schedule of a public repository after 60 quiet days
REMINDER_HOUR_UTC = 8                         # the quiet-repository reminder: every run that starts in this hour
ISO = "%Y-%m-%dT%H:%M:%SZ"
TITLE_OK = "data.metroline.app: ok"
TITLE_HELD = "data.metroline.app: ok, with something to look at (no alert at this run)"
TITLE_CDN = "The CDN does not follow the server's five minutes for the app config file"
TITLE_DOWN = "data.metroline.app is down or unhealthy"
TITLE_SILENCED = "data.metroline.app is down or unhealthy (alert silenced)"
TITLE_QUIET = "The probe is about to be switched off"
TITLE_TEST = "Test alert"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):   # a redirect (a challenge page, a login) is an answer, not a file
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _age(headers):
    """Seconds the CDN has held the copy it answered with (its `Age` header), else None."""
    try:
        age = int(str(headers.get("Age", "")).strip())
        return age if age >= 0 else None
    except (AttributeError, ValueError):
        return None


def _max_age(headers):
    """The `max-age` of the answer's Cache-Control (how long a client is told it may keep it), else None."""
    try:
        m = re.search(r"(?:^|,)\s*max-age=(\d{1,9})\s*(?:,|$)", str(headers.get("Cache-Control", "")).lower())
    except AttributeError:
        return None
    return int(m.group(1)) if m else None


def fetch(url: str, now) -> dict:
    """GET `url`: past the CDN's cache when `now` is a time (a query string nobody asked before), exactly as it is
    when `now` is None (what the CDN's cache gives). {"status": int or None, "body": bytes, "error": text or None,
    "age": seconds the CDN held the copy, or None, "max_age": seconds a client is told it may keep it, or None}."""
    address = url if now is None else f"{url}?t={int(now)}"
    req = urllib.request.Request(address, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as r:
            return {"status": r.status, "body": r.read(MAX_BODY + 1), "error": None, "age": _age(r.headers),
                    "max_age": _max_age(r.headers)}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "body": b"", "error": None, "age": _age(e.headers), "max_age": _max_age(e.headers)}
    except Exception as e:  # noqa: BLE001
        return {"status": None, "body": b"", "error": f"{type(e).__name__}: {e}"[:200], "age": None, "max_age": None}


def parse_time(text):
    """Unix seconds of a YYYY-MM-DDTHH:MM:SSZ stamp, else None."""
    try:
        return datetime.strptime(text, ISO).replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _answer_problem(what: str, resp: dict):
    if resp.get("status") is None:
        return f"{what} is unreachable ({resp.get('error') or 'no answer'})"
    if resp["status"] != 200:
        hint = " (the CDN cannot reach the server)" if resp["status"] in (502, 504, 521, 522, 523, 530) else ""
        return f"{what} answered {resp['status']}{hint}"
    if len(resp.get("body") or b"") > MAX_BODY:
        return f"{what} is larger than {MAX_BODY} bytes"
    return None


def _hours(seconds: float) -> str:
    return f"{int(seconds // 3600)} hours" if seconds >= 7200 else f"{max(1, int(seconds // 60))} minutes"


def check_status(resp: dict, now: float):
    """(status document or None, problems, notes, soft) of the public status page. `problems` fail a run at once;
    `soft` are the findings that do not touch the players and fail a run only now and then (alert_due): a list of
    {"text": what, "since": unix time the alerts are counted from, or None when the status does not say}."""
    problem = _answer_problem("the status page", resp)
    if problem:
        return None, [problem], [], []
    try:
        doc = json.loads(resp["body"].decode("utf-8"))
    except Exception:  # noqa: BLE001
        doc = None
    if not isinstance(doc, dict):
        return None, ["the status page is not a JSON object"], [], []
    problems, notes, soft = [], [], []
    beat = parse_time(doc.get("heartbeat"))
    if beat is None:
        problems.append("the status page has no heartbeat")
    elif now - beat > HEARTBEAT_MAX_S:
        problems.append(f"the heartbeat is {math.ceil((now - beat) / 60)} minutes old (limit {HEARTBEAT_MAX_S // 60}): "
                        f"the server or its data agent is down")
    elif beat - now > HEARTBEAT_MAX_S:
        problems.append(f"the heartbeat is {math.ceil((beat - now) / 60)} minutes in the future")
    else:
        notes.append(f"heartbeat {max(0, round((now - beat) / 60))} min ago")
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        problems.append("the status page lists no jobs")
    else:
        stamps = doc.get("jobs_since") if isinstance(doc.get("jobs_since"), dict) else {}
        for name in sorted(jobs):
            since = parse_time(stamps.get(name))
            lasting = f" since {stamps[name]}" if since is not None else ""
            if jobs[name] == "paused":
                if since is not None and now - since > PAUSED_MAX_S:
                    soft.append({"text": f"job {name} has been paused by the guard for {_hours(now - since)}{lasting}: "
                                         f"it has not finished a run in all that time", "since": since + PAUSED_MAX_S})
                else:
                    notes.append(f"job {name} is paused by the guard (by design)")
            elif jobs[name] == "ko" and name not in ALWAYS_LISTED:
                soft.append({"text": f"job {name} is 'ko'{lasting} (it stays so until its next good run)", "since": since})
            elif jobs[name] not in QUIET_STATES:
                problems.append(f"job {name} is {jobs[name]!r}{lasting}")
        problems += [f"job {name} is not in the status (it runs at every tick)" for name in ALWAYS_LISTED if name not in jobs]
        notes.append(f"{sum(v == 'ok' for v in jobs.values())}/{len(jobs)} jobs ok")
    return doc, problems, notes, soft


def alert_due(since, now: float) -> bool:
    """Does a soft finding fail the run that starts at `now`? In its first hour, and then for one hour every day it
    lasts (`since`: when it began). Without `since` (a status that does not say): in the first hour of every six,
    by the clock. Whole hours on purpose: scheduled runs start late or are skipped, and a narrower window could be
    missed altogether. That is about two e-mails each time instead of one every 30 minutes."""
    if since is None:
        return time.gmtime(now).tm_hour % FALLBACK_EVERY_H == 0
    elapsed = now - since
    return elapsed < 0 or elapsed % ALERT_EVERY_S < ALERT_FIRST_S


def check_config(resp: dict, status_doc):
    """(problems, notes) of the served app config file; `status_doc` says which file the server published."""
    problem = _answer_problem("the app config file", resp)
    if problem:
        return [problem], []
    body = resp["body"]
    if len(body) > app_config.MAX_BYTES:
        return [f"the app config file is {len(body)} bytes: the apps refuse more than {app_config.MAX_BYTES}"], []
    doc, problems = app_config.parse(body)
    problems = problems or app_config.validate(doc)
    if problems:
        return [f"the app config file is invalid: {p}" for p in problems[:5]], []
    sha = hashlib.sha256(body).hexdigest()[:12]
    published = status_doc.get("app_config") if isinstance(status_doc, dict) else None
    if not isinstance(published, dict) or not isinstance(published.get("sha12"), str):
        return ["the status page does not say which app config file is published (its job has not run or failed)"], []
    if published["sha12"] != sha:
        return [f"the app config file served ({sha}) is not the one the server published ({published['sha12']})"], []
    facts = app_config.summary_of(doc)
    builds = ", ".join(f"{k} {v}" for k, v in facts["min_build"].items())
    return [], [f"app config {sha} updated {facts['updated']}: min_build {builds}; switches off: "
                f"{', '.join(facts['flags_off']) or 'none'}"]


def check_apps_address(resp: dict, published: dict, now: float):
    """(problems, notes) of the address the apps ask for (the app config file with their 5-minute bucket), read as the
    CDN's cache gives it. `published`: the status page's entry of the file being served. An app that gets nothing
    usable there behaves as if there were no minimum and no switch (fail-open): the emergency switch would be lost
    without anyone noticing. An app may still get the previous file for a few minutes after a new one is published."""
    what = "the app config file at the address the apps ask for"
    problem = _answer_problem(what, resp)
    if problem:
        return [problem + ": the apps get no file and apply no minimum build and no switch"], []
    body = resp["body"]
    if not app_config.usable(body):
        return [f"{what} is not a file an app can use: the apps apply no minimum build and no switch"], []
    sha = hashlib.sha256(body).hexdigest()[:12]
    if sha == published["sha12"]:
        return [], ["the apps are served that same file"]
    since = parse_time(published.get("since"))
    if since is not None and now - since <= STALE_GRACE_S:
        return [], [f"the apps are still served the previous app config file ({sha}): the new one was published "
                    f"{max(0, round((now - since) / 60))} min ago (allowed: {STALE_GRACE_S // 60})"]
    lasting = f" published at {published['since']}" if since is not None else ""
    return [f"the apps are served an older app config file ({sha}) than the one{lasting} ({published['sha12']}): "
            f"the CDN is holding a copy longer than it may"], []


def _seconds(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def check_cdn(resp: dict, fresh: dict = None):
    """(problems, notes) of what the CDN does to the five minutes the server allows for the app config file. Two
    signs, each enough: the header the clients get (`fresh`: the file asked past the cache, so the header is the
    server's unless the CDN rewrote it) and the age of the copy the CDN gives at CANARY_URL (no cached copy there,
    the first request at that CDN location, says nothing)."""
    minutes = app_config.SERVE_MAX_AGE_S // 60
    found = []
    told = _seconds((fresh or {}).get("max_age"))
    if (fresh or {}).get("status") == 200 and told is not None and told > app_config.SERVE_MAX_AGE_S:
        found.append(f"the CDN hands the app config file to the clients with max-age={told} ({_hours(told)}): the "
                     f"server says {minutes} minutes, so the CDN's rule for this file rewrites the server's header")
    age = _seconds(resp.get("age"))
    if resp.get("status") == 200 and age is not None and age > CDN_MAX_AGE_S:
        found.append(f"the CDN gave a copy of the app config file that it has held for {_hours(age)}: the server "
                     f"allows {minutes} minutes, so the CDN's cache rule ignores the server's header and a change "
                     f"could reach some players that late")
    return (found, []) if CDN_MUST_HONOUR_MAX_AGE else ([], [f"warning: {text}" for text in found])


def check_once(fetcher, now: float):
    """(problems, notes, soft) of one look."""
    status_doc, problems, notes, soft = check_status(fetcher(STATUS_URL, now), now)
    if status_doc is None:
        return problems, notes, soft    # the server is not answering: the other requests would only repeat it
    fresh = fetcher(CONFIG_URL, now)
    more, config_notes = check_config(fresh, status_doc)
    problems, notes = problems + more, notes + config_notes
    if not more:                        # the file is there and is the published one: what do the apps get?
        for found, said in (check_apps_address(fetcher(app_config.url(now), None), status_doc["app_config"], now),
                            check_cdn(fetcher(CANARY_URL, None), fresh)):
            problems, notes = problems + found, notes + said
    return problems, notes, soft


# ----------------------------------------------------------------------------------------------- maintenance
def window_problems(w) -> list:
    """Problems of one maintenance window (empty = valid)."""
    if not isinstance(w, dict):
        return ["a window must be an object"]
    out = [f"unknown key {k!r}" for k in w if k not in ("from", "until", "note")]
    start, end = parse_time(w.get("from")), parse_time(w.get("until"))
    if start is None or end is None:
        out.append("from and until must be UTC stamps like 2027-01-20T07:00:00Z")
    elif not 0 < end - start <= MAINTENANCE_MAX_S:
        out.append(f"until must be after from, at most {MAINTENANCE_MAX_S // 86400} days later")
    note = w.get("note", "")
    if not isinstance(note, str) or len(note) > 120 or "@" in note or "\n" in note:
        out.append("note: a short text (no addresses: this repository may be public)")
    return out


def maintenance_problems(doc) -> list:
    if not isinstance(doc, dict) or not isinstance(doc.get("windows"), list):
        return ["must be an object with a \"windows\" list"]
    out = [f"unknown key {k!r}" for k in doc if k not in ("_doc", "windows")]
    for i, w in enumerate(doc["windows"]):
        out += [f"windows[{i}]: {p}" for p in window_problems(w)]
    return out


def maintenance_note(doc, now: float):
    """The window that covers `now`, as text, else None. A window that is not valid silences nothing."""
    windows = doc.get("windows") if isinstance(doc, dict) else None
    for w in windows if isinstance(windows, list) else []:
        if not window_problems(w) and parse_time(w["from"]) <= now < parse_time(w["until"]):
            return f"maintenance window until {w['until']}" + (f" ({w['note']})" if w.get("note") else "")
    return None


def load_maintenance(path=MAINTENANCE_FILE):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


# ----------------------------------------------------------------------------------------------- the probe itself
def repo_quiet_problem(last_commit_epoch, now: float, private: bool = False):
    """The reminder that this probe is about to be switched off by GitHub, else None. Every run that starts in
    REMINDER_HOUR_UTC (two a day): scheduled runs often start 10-20 minutes late or are skipped, and a reminder tied
    to one run of the hour could be missed on every one of the ten days that are left. Never when `private` is True:
    GitHub documents the 60-day rule for public repositories only, so there the reminder would be a false alarm."""
    if private is True:
        return None
    if not isinstance(last_commit_epoch, (int, float)) or isinstance(last_commit_epoch, bool):
        return None
    quiet = now - last_commit_epoch
    moment = time.gmtime(now)
    if quiet <= REPO_QUIET_MAX_S or moment.tm_hour != REMINDER_HOUR_UTC:
        return None
    return (f"this repository has had no commit for {int(quiet // 86400)} days: GitHub switches scheduled workflows "
            f"off after 60 quiet days, and this probe with them. Push any commit (an empty one will do)")


# ----------------------------------------------------------------------------------------------- run
def run(fetcher=fetch, clock=time.time, sleep=time.sleep, attempts=ATTEMPTS, wait_s=WAIT_S, out=print,
        maintenance=None, last_commit_epoch=None, repo_private=False) -> dict:
    """Look up to `attempts` times, `wait_s` apart; the first clean look wins. A run that starts inside a maintenance
    window looks once: it cannot alert, so the waits would only cost runner minutes (billed in a private repository),
    and it stays silenced even if the window ends while it looks. `repo_private`: True only when GitHub said the
    repository is private (no quiet-repository reminder then).
    {"rc": 0 or 1, "ok": bool, "title": text, "silenced": text or None, "problems": [...], "notes": [...],
    "held": [soft findings that did not fail this run], "attempts": n}."""
    problems, notes, held, n = [], [], [], 0
    started = clock()
    window = maintenance_note(maintenance, started)
    looks = 1 if window else attempts
    for n in range(1, looks + 1):
        problems, notes, soft = check_once(fetcher, clock())
        due = [f["text"] for f in soft if alert_due(f["since"], started)]
        held = [f["text"] for f in soft if not alert_due(f["since"], started)]
        if not problems and not due:
            out(f"ok at attempt {n}/{looks}: " + "; ".join(notes))
            for note in notes:
                if note.startswith("warning: "):
                    out(f"::warning title={TITLE_CDN}::{note[len('warning: '):]}")
            quiet = repo_quiet_problem(last_commit_epoch, clock(), repo_private)
            if quiet:                      # the data host is fine; the probe is about to stop: say so while it can
                out(f"::error title={TITLE_QUIET}::{quiet}")
                return {"rc": 1, "ok": False, "title": TITLE_QUIET, "silenced": None, "problems": [quiet],
                        "notes": notes, "held": held, "attempts": n}
            if held:
                out(f"::warning title={TITLE_HELD}::" + "; ".join(held))
            return {"rc": 0, "ok": True, "title": TITLE_HELD if held else TITLE_OK, "silenced": None, "problems": [],
                    "notes": notes, "held": held, "attempts": n}
        problems = problems + due + held   # an alert goes out anyway: it carries everything that was found
        held = []
        out(f"attempt {n}/{looks} failed:")
        for p in problems:
            out(f"  - {p}")
        if n < looks:
            sleep(wait_s)
    silenced = maintenance_note(maintenance, clock()) or window
    text = "; ".join(problems)
    title = TITLE_SILENCED if silenced else TITLE_DOWN
    out(f"::{'warning' if silenced else 'error'} title={title}::{text}" + (f" [{silenced}]" if silenced else ""))
    return {"rc": 0 if silenced else 1, "ok": False, "title": title, "silenced": silenced, "problems": problems,
            "notes": notes, "held": held, "attempts": n}


def summary_markdown(result: dict) -> str:
    """What the run page shows first (GITHUB_STEP_SUMMARY)."""
    head = f"### {result['title']}\n\n"
    if result["ok"]:
        text = head + "".join(f"- {n}\n" for n in result["notes"])
        if result.get("held"):
            text += ("\nNot failing this run for these (they alert in their first hour and then one hour a day; README, "
                     "\"The external probe\"):\n\n" + "".join(f"- {h}\n" for h in result["held"]))
        return text
    if result["silenced"]:
        head += f"No alert: {result['silenced']}.\n\n"
    return (head + f"After {result['attempts']} look(s):\n\n" + "".join(f"- {p}\n" for p in result["problems"])
            + "\nWhat to do: README, \"The external probe\".\n")


def main(argv=None, **run_kw) -> int:
    """`run_kw` (fetcher, clock, sleep, out): stand-ins for the tests."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--once", action="store_true", help="one attempt, no waiting")
    ap.add_argument("--test-alert", action="store_true", help="look once, then fail on purpose")
    args = ap.parse_args(argv)
    test_alert = args.test_alert or os.environ.get("PROBE_TEST_ALERT", "").strip().lower() == "true"
    try:
        last_commit = int(os.environ.get("PROBE_LAST_COMMIT_EPOCH", ""))
    except ValueError:
        last_commit = None
    # only a clear "true" counts: an empty or odd value (GitHub did not answer) keeps the reminder
    private = os.environ.get("PROBE_REPO_PRIVATE", "").strip().lower() == "true"
    result = run(attempts=1 if args.once or test_alert else ATTEMPTS, maintenance=load_maintenance(),
                 last_commit_epoch=last_commit, repo_private=private, **run_kw)
    if test_alert:
        text = "test alert asked by hand: this run fails on purpose, whatever the data host is doing"
        run_kw.get("out", print)(f"::error title={TITLE_TEST}::{text}")
        result = {"rc": 1, "ok": False, "title": TITLE_TEST, "silenced": None, "problems": [text] + result["problems"],
                  "notes": result["notes"], "held": result.get("held") or [], "attempts": result["attempts"]}
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        try:
            with open(target, "a", encoding="utf-8") as f:
                f.write(summary_markdown(result))
        except OSError:
            pass
    return result["rc"]


if __name__ == "__main__":
    sys.exit(main())
