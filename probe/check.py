#!/usr/bin/env python3
"""check.py — the external probe of data.metroline.app (.github/workflows/probe.yml, every 15 minutes).

The data host is one home server: when it goes down, nothing on it can say so. This script runs far from it, on a
GitHub-hosted runner, reads two PUBLIC addresses and exits 1 when something is wrong, so that GitHub's own
"run failed" e-mail reaches the owner of the repository. No secret, no third-party service, no personal data.

It fails when, for every one of 5 attempts a minute apart (a single hiccup never alerts):

  * https://data.metroline.app/demand/_ops/status.json does not answer 200 with JSON, or
  * its heartbeat is older than 30 minutes (the agent refreshes it every 5: the server or the agent is down), or
  * a job of the status is `ko`, or the jobs that run at every tick (app_config, health) are not listed
    (`paused` = stopped by the guard to protect the other service on that machine: by design, never an alert), or
  * https://data.metroline.app/demand/app_config.json (the file the apps read at launch, docs/APP_CONFIG.md) is
    missing, is not valid under fleet/app_config.py, or is not the file the server says it published.

Both addresses are asked with a fresh query string, so the answer comes from the server, not from the CDN's cache,
and with a browser User-Agent (the CDN refuses the default one of HTTP libraries).

Planned maintenance: probe/maintenance.json lists windows (UTC, at most 7 days each) during which a failure is
printed as a warning and the run stays green. A window ends on its own, so the silence cannot be forgotten.

The probe also watches itself: GitHub switches the scheduled workflows of a public repository off after 60 days
without a commit. From the 50th quiet day one run a day (the first after 08:00 UTC) fails with that message, until a
commit is pushed.

    python3 probe/check.py                    what the workflow runs
    python3 probe/check.py --once             one attempt, no waiting (to try it by hand)
    python3 probe/check.py --test-alert       fail on purpose: does the alert e-mail arrive?

Environment (set by the workflow, both optional): PROBE_LAST_COMMIT_EPOCH (unix time of the newest commit),
PROBE_TEST_ALERT=true (same as --test-alert); GITHUB_STEP_SUMMARY (GitHub's own: where the run page's summary goes).

Standard library only (Python >= 3.9).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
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
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
HEARTBEAT_MAX_S = 30 * 60
ATTEMPTS = 5
WAIT_S = 60
TIMEOUT_S = 20
MAX_BODY = 1 << 20
ALWAYS_LISTED = ("app_config", "health")      # light jobs due at every tick: missing = the agent is not running jobs
QUIET_STATES = ("ok", "paused")
MAINTENANCE_FILE = os.path.join(HERE, "maintenance.json")
MAINTENANCE_MAX_S = 7 * 86400
REPO_QUIET_MAX_S = 50 * 86400                 # GitHub stops the schedule of a public repository after 60 quiet days
REMINDER_HOUR_UTC = 8                         # the quiet-repository reminder: the first run of this hour, once a day
ISO = "%Y-%m-%dT%H:%M:%SZ"
TITLE_OK = "data.metroline.app: ok"
TITLE_DOWN = "data.metroline.app is down or unhealthy"
TITLE_SILENCED = "data.metroline.app is down or unhealthy (alert silenced)"
TITLE_QUIET = "The probe is about to be switched off"
TITLE_TEST = "Test alert"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):   # a redirect (a challenge page, a login) is an answer, not a file
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def fetch(url: str, now: float) -> dict:
    """GET `url` past the CDN's cache. {"status": int or None, "body": bytes, "error": text or None}."""
    req = urllib.request.Request(f"{url}?t={int(now)}", headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                                               "Cache-Control": "no-cache"})
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as r:
            return {"status": r.status, "body": r.read(MAX_BODY + 1), "error": None}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "body": b"", "error": None}
    except Exception as e:  # noqa: BLE001
        return {"status": None, "body": b"", "error": f"{type(e).__name__}: {e}"[:200]}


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


def check_status(resp: dict, now: float):
    """(status document or None, problems, notes) of the public status page."""
    problem = _answer_problem("the status page", resp)
    if problem:
        return None, [problem], []
    try:
        doc = json.loads(resp["body"].decode("utf-8"))
    except Exception:  # noqa: BLE001
        doc = None
    if not isinstance(doc, dict):
        return None, ["the status page is not a JSON object"], []
    problems, notes = [], []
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
        for name in sorted(jobs):
            if jobs[name] not in QUIET_STATES:
                problems.append(f"job {name} is {jobs[name]!r}")
            elif jobs[name] == "paused":
                notes.append(f"job {name} is paused by the guard (by design)")
        problems += [f"job {name} is not in the status (it runs at every tick)" for name in ALWAYS_LISTED if name not in jobs]
        notes.append(f"{sum(v == 'ok' for v in jobs.values())}/{len(jobs)} jobs ok")
    return doc, problems, notes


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


def check_once(fetcher, now: float):
    """(problems, notes) of one look at the two addresses."""
    status_doc, problems, notes = check_status(fetcher(STATUS_URL, now), now)
    if status_doc is None:
        return problems, notes          # the server is not answering: the second request would only repeat it
    more, config_notes = check_config(fetcher(CONFIG_URL, now), status_doc)
    return problems + more, notes + config_notes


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
        out.append("note: a short text (no addresses: this repository is public)")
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
def repo_quiet_problem(last_commit_epoch, now: float):
    """The reminder that this probe is about to be switched off by GitHub, else None. Once a day at most: only in
    the first quarter of REMINDER_HOUR_UTC."""
    if not isinstance(last_commit_epoch, (int, float)) or isinstance(last_commit_epoch, bool):
        return None
    quiet = now - last_commit_epoch
    moment = time.gmtime(now)
    if quiet <= REPO_QUIET_MAX_S or moment.tm_hour != REMINDER_HOUR_UTC or moment.tm_min >= 15:
        return None
    return (f"this repository has had no commit for {int(quiet // 86400)} days: GitHub switches scheduled workflows "
            f"off after 60 quiet days, and this probe with them. Push any commit (an empty one will do)")


# ----------------------------------------------------------------------------------------------- run
def run(fetcher=fetch, clock=time.time, sleep=time.sleep, attempts=ATTEMPTS, wait_s=WAIT_S, out=print,
        maintenance=None, last_commit_epoch=None) -> dict:
    """Look up to `attempts` times, `wait_s` apart; the first clean look wins.
    {"rc": 0 or 1, "ok": bool, "title": text, "silenced": text or None, "problems": [...], "notes": [...],
    "attempts": n}."""
    problems, notes, n = [], [], 0
    for n in range(1, attempts + 1):
        problems, notes = check_once(fetcher, clock())
        if not problems:
            out(f"ok at attempt {n}/{attempts}: " + "; ".join(notes))
            quiet = repo_quiet_problem(last_commit_epoch, clock())
            if quiet:                      # the data host is fine; the probe is about to stop: say so while it can
                out(f"::error title={TITLE_QUIET}::{quiet}")
                return {"rc": 1, "ok": False, "title": TITLE_QUIET, "silenced": None, "problems": [quiet],
                        "notes": notes, "attempts": n}
            return {"rc": 0, "ok": True, "title": TITLE_OK, "silenced": None, "problems": [], "notes": notes,
                    "attempts": n}
        out(f"attempt {n}/{attempts} failed:")
        for p in problems:
            out(f"  - {p}")
        if n < attempts:
            sleep(wait_s)
    silenced = maintenance_note(maintenance, clock())
    text = "; ".join(problems)
    title = TITLE_SILENCED if silenced else TITLE_DOWN
    out(f"::{'warning' if silenced else 'error'} title={title}::{text}" + (f" [{silenced}]" if silenced else ""))
    return {"rc": 0 if silenced else 1, "ok": False, "title": title, "silenced": silenced, "problems": problems,
            "notes": notes, "attempts": n}


def summary_markdown(result: dict) -> str:
    """What the run page shows first (GITHUB_STEP_SUMMARY)."""
    head = f"### {result['title']}\n\n"
    if result["ok"]:
        return head + "".join(f"- {n}\n" for n in result["notes"])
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
    result = run(attempts=1 if args.once or test_alert else ATTEMPTS, maintenance=load_maintenance(),
                 last_commit_epoch=last_commit, **run_kw)
    if test_alert:
        text = "test alert asked by hand: this run fails on purpose, whatever the data host is doing"
        run_kw.get("out", print)(f"::error title={TITLE_TEST}::{text}")
        result = {"rc": 1, "ok": False, "title": TITLE_TEST, "silenced": None, "problems": [text] + result["problems"],
                  "notes": result["notes"], "attempts": result["attempts"]}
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
