"""probe/check.py, the external probe of data.metroline.app: what makes a run fail (unreachable, not 200, a stale
heartbeat, a job of every tick that is ko, a missing or invalid app config file, the apps' own address giving nothing
usable or an old file), what does not (one hiccup, a job paused by the guard), what fails a run only now and then (a
daily job that is ko, a job paused for days), the CDN's time-to-live seen from the age of a cached copy, the
maintenance windows, the reminder that keeps the probe itself alive (not in a private repository), and the HTTP client
against a local server.
Offline, standard library only."""
import calendar
import hashlib
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "probe"))
sys.path.insert(0, os.path.join(ROOT, "fleet"))
import app_config as A  # noqa: E402
import check as P  # noqa: E402

NOW = calendar.timegm((2027, 1, 20, 9, 0, 0))            # 2027-01-20T09:00:00Z
CONFIG, _ = A.build_source(A.load(os.path.join(ROOT, "app_config.json"))[0])
SHA = hashlib.sha256(CONFIG).hexdigest()[:12]
OLDER = CONFIG.replace(b'"rewarded_ads": true', b'"rewarded_ads": false')      # a valid file, not the published one
OLDER_SHA = hashlib.sha256(OLDER).hexdigest()[:12]


def stamp(t):
    return __import__("time").strftime(P.ISO, __import__("time").gmtime(t))


def status(age_s=120, jobs=None, app=True, **extra):
    doc = {"schema": 2, "tick": stamp(NOW - age_s), "heartbeat": stamp(NOW - age_s), "cities": {},
           "jobs": {"app_config": "ok", "health": "ok", "pinned_terrain": "ok", "poi_fleet": "ok", "grid_fleet": "ok",
                    "layer_sources": "ok", "heritage_fleet": "ok"} if jobs is None else jobs}
    if app:
        doc["app_config"] = {"schema": 1, "updated": "2026-12-07", "sha12": SHA, "since": stamp(NOW - 3 * 86400)}
    doc.update(extra)
    return doc


def ok(body, age=None, max_age=None):
    return {"status": 200, "body": body if isinstance(body, bytes) else json.dumps(body).encode(), "error": None,
            "age": age, "max_age": max_age}


def answer(code):
    return {"status": code, "body": b"", "error": None, "age": None, "max_age": None}


DOWN = {"status": None, "body": b"", "error": "URLError: timed out", "age": None, "max_age": None}


class Host:
    """A scripted data host: one look per attempt, the last one repeats. A look is (status answer, app config answer
    past the cache[, the answer at the address the apps ask for[, the answer at the canary address]]); the two that
    read the CDN's cache default to the app config answer, as on a CDN that holds the current file."""

    def __init__(self, *looks):
        self.looks, self.asked, self.slept, self.lines, self.t = list(looks), [], [], [], NOW

    def fetch(self, url, now):
        look = self.looks[min(self.attempt(), len(self.looks) - 1)]
        self.asked.append(url)
        if now is not None:                       # past the cache: the status page and the app config file
            assert url in (P.STATUS_URL, P.CONFIG_URL) and int(now) == int(self.t)
            return look[0] if url == P.STATUS_URL else look[1]
        if url == P.CANARY_URL:
            return look[3] if len(look) > 3 else look[1]
        assert url == A.url(self.t)               # exactly what an app launched now asks for
        return look[2] if len(look) > 2 else look[1]

    def attempt(self):
        return len(self.slept)

    def sleep(self, s):
        self.slept.append(s)
        self.t += s

    def run(self, **kw):
        return P.run(fetcher=self.fetch, clock=lambda: self.t, sleep=self.sleep, out=self.lines.append, **kw)


HEALTHY = (ok(status()), ok(CONFIG))


# ------------------------------------------------------------------------------------------------ the run
def test_a_healthy_host_passes_at_the_first_look():
    host = Host(HEALTHY)
    result = host.run()
    assert result["rc"] == 0 and result["ok"] and result["attempts"] == 1 and host.slept == []
    # the status page and the file past the cache, then the file as the apps ask for it and at the canary address
    assert host.asked == [P.STATUS_URL, P.CONFIG_URL, A.url(NOW), P.CANARY_URL]
    assert host.asked[2] == "https://data.metroline.app/demand/app_config.json?t=6001452" and P.CANARY_URL.endswith("?t=0")
    assert "heartbeat 2 min ago" in result["notes"] and "7/7 jobs ok" in result["notes"]
    assert "the apps are served that same file" in result["notes"] and result["held"] == []
    assert any(n.startswith(f"app config {SHA} updated") and "switches off: none" in n for n in result["notes"])
    assert host.lines[0].startswith("ok at attempt 1/5") and not any("::error" in ln for ln in host.lines)


def test_a_single_hiccup_does_not_alert():
    for bad in ((answer(530), ok(CONFIG)), (DOWN, ok(CONFIG)), (ok(status()), answer(502)), (ok(b"<html>"), ok(CONFIG))):
        host = Host(bad, HEALTHY)
        result = host.run()
        assert result["rc"] == 0 and result["attempts"] == 2 and host.slept == [60]
        assert host.lines[0] == "attempt 1/5 failed:" and not any("::error" in ln for ln in host.lines)
    host = Host((DOWN, DOWN), (DOWN, DOWN), (DOWN, DOWN), (DOWN, DOWN), HEALTHY)        # back at the last attempt
    assert host.run()["rc"] == 0 and host.slept == [60, 60, 60, 60]


def test_a_host_that_stays_down_fails_after_a_few_minutes():
    host = Host((answer(530), ok(CONFIG)))
    result = host.run()
    assert result["rc"] == 1 and not result["ok"] and result["attempts"] == 5 and host.slept == [60, 60, 60, 60]
    assert result["problems"] == ["the status page answered 530 (the CDN cannot reach the server)"]
    assert host.lines[-1] == ("::error title=data.metroline.app is down or unhealthy::"
                              "the status page answered 530 (the CDN cannot reach the server)")
    # while the status page is down the second address is not asked: it would only repeat the news
    assert host.asked == [P.STATUS_URL] * 5
    # "a few minutes": long enough to ride out a restart, short enough for a run every 30 minutes (and each of those
    # minutes is billed in a private repository)
    assert 180 <= (P.ATTEMPTS - 1) * P.WAIT_S <= 360
    assert P.REQUESTS_PER_LOOK == 4
    assert P.ATTEMPTS * P.REQUESTS_PER_LOOK * P.TIMEOUT_S + (P.ATTEMPTS - 1) * P.WAIT_S < 12 * 60   # the workflow's timeout


@pytest.mark.parametrize("look, needle", [
    ((DOWN, ok(CONFIG)), "the status page is unreachable (URLError: timed out)"),
    ((answer(404), ok(CONFIG)), "the status page answered 404"),
    ((answer(403), ok(CONFIG)), "the status page answered 403"),
    ((answer(302), ok(CONFIG)), "the status page answered 302"),
    ((ok(b"<html>Just a moment...</html>"), ok(CONFIG)), "the status page is not a JSON object"),
    ((ok([1, 2]), ok(CONFIG)), "the status page is not a JSON object"),
    ((ok(b"x" * (P.MAX_BODY + 1)), ok(CONFIG)), "the status page is larger than"),
    ((ok(status(age_s=31 * 60)), ok(CONFIG)), "the heartbeat is 35 minutes old (limit 30)"),      # 4 minutes of looks later
    ((ok(status(age_s=3 * 86400)), ok(CONFIG)), "the heartbeat is 4324 minutes old"),
    ((ok(status(age_s=-40 * 60)), ok(CONFIG)), "the heartbeat is 36 minutes in the future"),
    ((ok(status(heartbeat="yesterday")), ok(CONFIG)), "the status page has no heartbeat"),
    ((ok(status(heartbeat=None)), ok(CONFIG)), "the status page has no heartbeat"),
    ((ok(status(jobs={"app_config": "ko", "health": "ok"})), ok(CONFIG)), "job app_config is 'ko'"),
    ((ok(status(jobs={"app_config": "ok", "health": "ko"}, jobs_since={"health": stamp(NOW - 7200)})), ok(CONFIG)),
     "job health is 'ko' since 2027-01-20T07:00:00Z"),
    ((ok(status(jobs={"app_config": "ok", "health": "ok", "x": "running"})), ok(CONFIG)), "job x is 'running'"),
    ((ok(status(jobs={"app_config": "ok", "health": "ok", "x": None})), ok(CONFIG)), "job x is None"),
    ((ok(status(jobs={"health": "ok"})), ok(CONFIG)), "job app_config is not in the status"),
    ((ok(status(jobs={"app_config": "ok"})), ok(CONFIG)), "job health is not in the status"),
    ((ok(status(jobs={})), ok(CONFIG)), "job app_config is not in the status"),
    ((ok(status(jobs=["health"])), ok(CONFIG)), "the status page lists no jobs"),
    ((ok(status()), answer(404)), "the app config file answered 404"),
    ((ok(status()), answer(530)), "the app config file answered 530 (the CDN cannot reach the server)"),
    ((ok(status()), DOWN), "the app config file is unreachable"),
    ((ok(status()), ok(b"404 Not Found")), "the app config file is invalid: not valid UTF-8 JSON"),
    ((ok(status()), ok(b"")), "the app config file is invalid"),
    ((ok(status()), ok(CONFIG.replace(b'"schema": 1', b'"schema": 2'))), "the app config file is invalid: schema"),
    ((ok(status()), ok(CONFIG.replace(b'"message"', b'"mesage"'))), "the app config file is invalid: unknown key 'mesage'"),
    ((ok(status()), ok(CONFIG.replace(b'"store": true', b'"store": true, "store": false'))), "duplicate key 'store'"),
    ((ok(status()), ok(CONFIG.replace(b'"web"', b'"tvos"'))), "unknown platform 'tvos'"),
    ((ok(status()), ok(CONFIG + b" " * A.MAX_BYTES)), "the apps refuse more than 16384"),
    ((ok(status()), ok(CONFIG.replace(b'"rewarded_ads": true', b'"rewarded_ads": false'))),
     f"is not the one the server published ({SHA})"),
    ((ok(status(app=False)), ok(CONFIG)), "the status page does not say which app config file is published"),
    ((ok(status(app_config={"sha12": 5})), ok(CONFIG)), "the status page does not say which app config file is published"),
    # the address the apps ask for: nothing usable there means no minimum build and no switch for anybody
    ((ok(status()), ok(CONFIG), answer(404)),
     "the app config file at the address the apps ask for answered 404: the apps get no file"),
    ((ok(status()), ok(CONFIG), answer(530)), "at the address the apps ask for answered 530 (the CDN cannot reach the server)"),
    ((ok(status()), ok(CONFIG), DOWN), "at the address the apps ask for is unreachable"),
    ((ok(status()), ok(CONFIG), ok(b"<html>Just a moment...</html>")), "is not a file an app can use"),
    ((ok(status()), ok(CONFIG), ok(CONFIG.replace(b'"schema": 1', b'"schema": 2'))), "is not a file an app can use"),
    ((ok(status()), ok(CONFIG), ok(CONFIG + b" " * A.MAX_BYTES)), "is not a file an app can use"),
    # …and an older file there, long after the new one was published, is the CDN holding a copy
    ((ok(status()), ok(CONFIG), ok(OLDER)),
     f"the apps are served an older app config file ({OLDER_SHA}) than the one published at 2027-01-17T09:00:00Z ({SHA})"),
    ((ok(status(app_config={"schema": 1, "updated": "2026-12-07", "sha12": SHA})), ok(CONFIG), ok(OLDER)),
     f"the apps are served an older app config file ({OLDER_SHA}) than the one ({SHA})"),
])
def test_what_makes_a_run_fail(look, needle):
    host = Host(look)
    result = host.run()
    assert result["rc"] == 1 and len(host.slept) == 4
    assert any(needle in p for p in result["problems"]), result["problems"]
    assert host.lines[-1].startswith("::error title=data.metroline.app is down or unhealthy::")


def test_the_heartbeat_limit_is_thirty_minutes():
    assert P.HEARTBEAT_MAX_S == 30 * 60
    doc, problems, notes, soft = P.check_status(ok(status(age_s=30 * 60)), NOW)
    assert doc["schema"] == 2 and problems == [] and "heartbeat 30 min ago" in notes and soft == []
    assert P.check_status(ok(status(age_s=30 * 60 + 1)), NOW)[1] == [
        "the heartbeat is 31 minutes old (limit 30): the server or its data agent is down"]
    assert P.check_status(ok(status(age_s=-600)), NOW)[1] == []                       # a clock a little ahead is fine
    assert P.check_status(ok(status(age_s=-30 * 60 - 1)), NOW)[1] == ["the heartbeat is 31 minutes in the future"]
    # the age is measured at each look: 29 minutes at the first one is exactly 30 a minute later, still fine
    late = Host((answer(502), ok(CONFIG)), (ok(status(age_s=29 * 60)), ok(CONFIG)))
    assert late.run()["rc"] == 0 and late.slept == [60]


def test_a_job_paused_by_the_guard_is_not_an_alert():
    jobs = {"app_config": "ok", "health": "ok", "grid_fleet": "paused", "poi_fleet": "ok"}
    host = Host((ok(status(jobs=jobs)), ok(CONFIG)))
    result = host.run()
    assert result["rc"] == 0 and "job grid_fleet is paused by the guard (by design)" in result["notes"]
    assert "3/4 jobs ok" in result["notes"]
    # heavy jobs that have not run yet (a fresh host waiting for the guard) are simply not listed: fine too
    assert Host((ok(status(jobs={"app_config": "ok", "health": "ok"})), ok(CONFIG))).run()["rc"] == 0


def test_every_problem_of_a_look_is_reported():
    doc = status(age_s=45 * 60, jobs={"app_config": "ok", "health": "ko", "grid_fleet": "ko"},
                 jobs_since={"grid_fleet": stamp(NOW - 5 * 3600)})
    host = Host((ok(doc), answer(404)))
    result = host.run()
    problems = result["problems"]
    assert len(problems) == 4 and "heartbeat" in problems[0] and "job health is 'ko'" in problems[1]
    assert "the app config file answered 404" in problems[2]
    # an alert that goes out anyway also carries the findings that would not have failed a run on their own
    assert problems[3] == "job grid_fleet is 'ko' since 2027-01-20T04:00:00Z (it stays so until its next good run)"
    assert result["held"] == []
    # with the file itself missing, the apps' address and the canary are not asked: they would only repeat it
    assert host.asked == [P.STATUS_URL, P.CONFIG_URL] * 5


# ------------------------------------------------------------------------------------------------ now and then
def jobs_with(name, state):
    return {"app_config": "ok", "health": "ok", "poi_fleet": "ok", name: state}


def test_a_daily_job_that_is_ko_alerts_in_its_first_hour_and_then_once_a_day():
    """`ko` lasts until the job's next good run: 12 hours for the POI fleet, a day for the daily jobs. One failed run
    of a job that does not touch the players must not fail 48 probe runs."""
    assert P.ALERT_FIRST_S == 3600 and P.ALERT_EVERY_S == 86400

    def look(ago_s):
        return Host((ok(status(jobs=jobs_with("pinned_terrain", "ko"), jobs_since={"pinned_terrain": stamp(NOW - ago_s)})),
                     ok(CONFIG)))

    text = "job pinned_terrain is 'ko' since {} (it stays so until its next good run)"
    for ago in (0, 6 * 60, 51 * 60, 3599):                                   # the first hour: every run fails
        host = look(ago)
        result = host.run()
        assert result["rc"] == 1 and result["problems"] == [text.format(stamp(NOW - ago))], ago
        assert len(host.slept) == 4 and host.lines[-1].startswith("::error title=data.metroline.app is down or unhealthy::")
    for ago in (3600, 2 * 3600, 6 * 3600, 23 * 3600 + 3599):                 # the rest of the day: green, and it says so
        host = look(ago)
        result = host.run()
        assert result["rc"] == 0 and result["ok"] and result["problems"] == [] and host.slept == [], ago
        assert result["held"] == [text.format(stamp(NOW - ago))]
        assert result["title"] == "data.metroline.app: ok, with something to look at (no alert at this run)"
        assert host.lines[-1].startswith("::warning title=data.metroline.app: ok, with something to look at")
        summary = P.summary_markdown(result)
        assert summary.startswith("### data.metroline.app: ok, with something to look at (no alert at this run)\n\n- heartbeat")
        assert "Not failing this run for these" in summary and "- job pinned_terrain is 'ko' since" in summary
    for ago in (86400, 86400 + 1800, 3 * 86400 + 3599):                      # still there a day later: one hour again
        assert look(ago).run()["rc"] == 1, ago
    assert look(86400 + 3600).run()["rc"] == 0 and look(-120).run()["rc"] == 1          # a clock a little ahead: alert
    # two scheduled runs (one every 30 minutes) start within an hour when GitHub starts them on time
    assert P.ALERT_FIRST_S // (30 * 60) == 2


def test_the_window_is_counted_from_the_start_of_the_run():
    """A run looks up to five times in four minutes: whether a finding alerts is decided once, when the run starts."""
    host = Host((ok(status(jobs=jobs_with("poi_fleet", "ko"), jobs_since={"poi_fleet": stamp(NOW - 3599)})), ok(CONFIG)))
    result = host.run()
    assert result["rc"] == 1 and result["attempts"] == 5                    # the last looks are past the hour: it still alerts
    assert P.alert_due(NOW - 3599, NOW) and not P.alert_due(NOW - 3599, NOW + 240)


def test_without_a_time_in_the_status_a_ko_job_alerts_in_the_first_hour_of_every_six():
    """A server whose agent does not publish `jobs_since` yet (or a job whose state is older than that field)."""
    for hour, due in ((0, True), (6, True), (12, True), (18, True), (1, False), (5, False), (9, False), (23, False)):
        for minute in (0, 7, 59):
            t = calendar.timegm((2027, 1, 20, hour, minute, 0))
            assert P.alert_due(None, t) is due
            host = Host((ok(status(jobs=jobs_with("poi_fleet", "ko"), heartbeat=stamp(t - 60))), ok(CONFIG)))
            host.t = t
            result = host.run()
            assert result["rc"] == (1 if due else 0), (hour, minute)
            assert ("job poi_fleet is 'ko' (it stays so until its next good run)" in (result["problems"] if due else result["held"]))
    # a time that is not one is the same as none
    doc, problems, notes, soft = P.check_status(ok(status(jobs=jobs_with("poi_fleet", "ko"), jobs_since={"poi_fleet": "x"})), NOW)
    assert problems == [] and soft == [{"text": "job poi_fleet is 'ko' (it stays so until its next good run)", "since": None}]
    assert P.check_status(ok(status(jobs=jobs_with("poi_fleet", "ko"), jobs_since=["poi_fleet"])), NOW)[3][0]["since"] is None


def test_the_jobs_of_every_tick_alert_at_every_run():
    """app_config and health run at every tick or every 10 minutes: `ko` there does not last by itself, it is a fault
    that is still there (the file server's headers, a file that cannot be published)."""
    for name in P.ALWAYS_LISTED:
        doc = status(jobs={**{n: "ok" for n in P.ALWAYS_LISTED}, name: "ko"}, jobs_since={name: stamp(NOW - 5 * 3600)})
        result = Host((ok(doc), ok(CONFIG))).run()
        assert result["rc"] == 1 and result["problems"] == [f"job {name} is 'ko' since 2027-01-20T04:00:00Z"]


def test_a_job_paused_for_more_than_two_days_alerts_like_a_ko_one():
    assert P.PAUSED_MAX_S == 48 * 3600

    def look(ago_s):
        return Host((ok(status(jobs=jobs_with("grid_fleet", "paused"), jobs_since={"grid_fleet": stamp(NOW - ago_s)})),
                     ok(CONFIG)))

    for ago in (60, 47 * 3600, 48 * 3600):                                   # by design: not even a held finding
        result = look(ago).run()
        assert result["rc"] == 0 and result["held"] == [] and result["title"] == "data.metroline.app: ok"
        assert "job grid_fleet is paused by the guard (by design)" in result["notes"]
    result = look(48 * 3600 + 60).run()                                      # the hour after the 48th: alert
    assert result["rc"] == 1 and result["problems"] == [
        "job grid_fleet has been paused by the guard for 48 hours since 2027-01-18T08:59:00Z: it has not finished a run "
        "in all that time"]
    assert look(49 * 3600 + 60).run()["rc"] == 0 and look(49 * 3600 + 60).run()["held"] != []     # then quiet…
    assert look(72 * 3600 + 60).run()["rc"] == 1                             # …and again a day later
    # without a time in the status nobody can tell how long: it stays "by design", as before
    assert Host((ok(status(jobs=jobs_with("grid_fleet", "paused"))), ok(CONFIG))).run()["held"] == []


# ------------------------------------------------------------------------------------------------ what the apps get
def test_the_apps_may_get_the_previous_file_for_ten_minutes_after_a_change():
    """The CDN may hold a copy for 5 minutes (the header the file is served with); the probe allows twice that."""
    assert P.STALE_GRACE_S == 2 * A.SERVE_MAX_AGE_S == 600

    def look(ago_s):
        entry = {"schema": 1, "updated": "2026-12-07", "sha12": SHA, "since": stamp(NOW - ago_s)}
        return Host((ok(status(app_config=entry)), ok(CONFIG), ok(OLDER)))

    for ago in (0, 240, 600):
        result = look(ago).run()
        assert result["rc"] == 0, ago
        assert (f"the apps are still served the previous app config file ({OLDER_SHA}): the new one was published "
                f"{ago // 60} min ago (allowed: 10)") in result["notes"]
    result = look(601).run()
    assert result["rc"] == 1 and "the CDN is holding a copy longer than it may" in result["problems"][0]
    # the CDN gives the new file at a later look of the same run: no alert
    late = Host((ok(status(app_config={"schema": 1, "updated": "2026-12-07", "sha12": SHA})), ok(CONFIG), ok(OLDER)), HEALTHY)
    assert late.run()["rc"] == 0 and late.slept == [60]


def test_the_age_of_a_cached_copy_shows_a_cdn_that_ignores_the_five_minutes(monkeypatch):
    """The canary address is asked by nobody else, so only the CDN's own time-to-live renews its copy."""
    assert P.CDN_MAX_AGE_S == 2 * A.SERVE_MAX_AGE_S and P.CDN_MUST_HONOUR_MAX_AGE is False
    for age in (None, 0, 299, 600):                                           # no cached copy, or a young one: fine
        result = Host((ok(status()), ok(CONFIG), ok(CONFIG), ok(CONFIG, age=age))).run()
        assert result["rc"] == 0 and not any("CDN" in n for n in result["notes"]), age
    host = Host((ok(status()), ok(CONFIG), ok(CONFIG), ok(CONFIG, age=5 * 3600)))
    result = host.run()
    text = ("the CDN gave a copy of the app config file that it has held for 5 hours: the server allows 5 minutes, so "
            "the CDN's cache rule ignores the server's header and a change could reach some players that late")
    assert result["rc"] == 0 and f"warning: {text}" in result["notes"]       # a warning until the switch is on
    assert f"::warning title=The CDN does not follow the server's five minutes for the app config file::{text}" \
        in host.lines
    assert P.check_cdn(ok(CONFIG, age=601)) == ([], ["warning: " + text.replace("5 hours", "10 minutes")])
    for nothing in (answer(404), DOWN, ok(CONFIG, age=True), ok(CONFIG, age="900")):
        assert P.check_cdn(nothing) == ([], [])
    monkeypatch.setattr(P, "CDN_MUST_HONOUR_MAX_AGE", True)                   # once the CDN rule is in place: an alert
    result = Host((ok(status()), ok(CONFIG), ok(CONFIG), ok(CONFIG, age=5 * 3600))).run()
    assert result["rc"] == 1 and result["problems"] == [text]


def test_a_cdn_that_rewrites_the_five_minute_header_is_seen_at_once(monkeypatch):
    """Asked past the cache, the file comes with the server's own header unless the CDN rewrote it: no cached copy
    is needed to see that the CDN's rule for this file does not follow the server."""
    for told in (None, 0, 60, A.SERVE_MAX_AGE_S):                             # the server's five minutes, or less
        result = Host((ok(status()), ok(CONFIG, max_age=told))).run()
        assert result["rc"] == 0 and not any("CDN" in n for n in result["notes"]), told
    host = Host((ok(status()), ok(CONFIG, max_age=14400)))
    result = host.run()
    text = ("the CDN hands the app config file to the clients with max-age=14400 (4 hours): the server says 5 "
            "minutes, so the CDN's rule for this file rewrites the server's header")
    assert result["rc"] == 0 and f"warning: {text}" in result["notes"]
    assert any(ln.startswith("::warning title=The CDN does not follow") and ln.endswith(text) for ln in host.lines)
    # both signs at once: two warnings; nothing from an answer that is not the file
    both = P.check_cdn(ok(CONFIG, age=7200), ok(CONFIG, max_age=14400))
    assert both[0] == [] and len(both[1]) == 2 and both[1][0] == f"warning: {text}"
    for nothing in (answer(404), DOWN, ok(CONFIG, max_age=True), ok(CONFIG, max_age="14400"), None):
        assert P.check_cdn(ok(CONFIG), nothing) == ([], [])
    monkeypatch.setattr(P, "CDN_MUST_HONOUR_MAX_AGE", True)
    result = Host((ok(status()), ok(CONFIG, max_age=14400))).run()
    assert result["rc"] == 1 and result["problems"] == [text]


def test_a_changed_app_config_passes_when_the_status_agrees():
    doc = A.load(os.path.join(ROOT, "app_config.json"))[0]
    doc["flags"]["pro_engines"] = False
    doc["_released"]["ios"] = 14
    doc["platforms"]["ios"].update(min_build=12, min_version="1.2", store_url="https://apps.apple.com/app/id0000000000")
    body, problems = A.build_source(doc)
    assert problems == []
    sha = hashlib.sha256(body).hexdigest()[:12]
    host = Host((ok(status(app_config={"schema": 1, "updated": doc["updated"], "sha12": sha})), ok(body)))
    result = host.run()
    assert result["rc"] == 0
    assert any("min_build ios 12, android 0, web 0; switches off: pro_engines" in n for n in result["notes"])


# ------------------------------------------------------------------------------------------------ maintenance
def window(start, end, note="system update"):
    return {"from": stamp(NOW + start), "until": stamp(NOW + end), "note": note}


def test_an_open_maintenance_window_turns_the_alert_into_a_warning():
    host = Host((answer(530), ok(CONFIG)))
    result = host.run(maintenance={"windows": [window(-3600, 3600)]})
    assert result["rc"] == 0 and not result["ok"]                                    # still looked, still reported
    assert result["silenced"] == f"maintenance window until {stamp(NOW + 3600)} (system update)"
    # …once: a run inside a window cannot alert, so it does not wait to ride out a hiccup. In a private repository
    # every minute is billed: a host down for a whole 7-day window costs about 1 minute a run instead of about 5
    # (README, "Limits")
    assert result["attempts"] == 1 and host.slept == [] and host.asked == [P.STATUS_URL]
    assert host.lines[0] == "attempt 1/1 failed:"
    assert host.lines[-1].startswith("::warning title=data.metroline.app is down or unhealthy (alert silenced)::"
                                     "the status page answered 530")
    text = P.summary_markdown(result)
    assert text.startswith("### data.metroline.app is down or unhealthy (alert silenced)\n\nNo alert: maintenance window")
    # a healthy host inside a window is simply healthy
    assert Host(HEALTHY).run(maintenance={"windows": [window(-3600, 3600)]})["silenced"] is None


def test_a_run_belongs_to_the_window_it_starts_in():
    """A run that starts inside a window stays silenced even if the window ends while it looks (the next run, 30
    minutes later, alerts); a run that starts before a window looks as usual and is silenced if the window has begun
    by its end, as before."""
    lines, slept, ticks = [], [], iter(range(NOW, NOW + 3600, 20))           # every reading of the clock: 20 s later
    result = P.run(fetcher=lambda url, now: DOWN, clock=lambda: next(ticks), sleep=slept.append, out=lines.append,
                   maintenance={"windows": [window(-3600, 10)]})
    assert result["rc"] == 0 and result["attempts"] == 1 and slept == []
    assert result["silenced"] == f"maintenance window until {stamp(NOW + 10)} (system update)"
    host = Host((answer(530), ok(CONFIG)))
    result = host.run(maintenance={"windows": [window(120, 3600)]})
    assert result["rc"] == 0 and result["attempts"] == 5 and host.slept == [60, 60, 60, 60]
    assert result["silenced"] == f"maintenance window until {stamp(NOW + 3600)} (system update)"
    host = Host((answer(530), ok(CONFIG)))
    assert host.run(maintenance={"windows": [window(600, 3600)]})["rc"] == 1          # not begun by the end of the run


@pytest.mark.parametrize("maintenance", [
    None, {}, {"windows": []}, {"windows": "always"}, "always",
    {"windows": [window(-7200, -3600)]},                                  # over
    {"windows": [window(3600, 7200)]},                                    # not yet
    {"windows": [window(-86400, 8 * 86400)]},                             # longer than 7 days: not a window
    {"windows": [window(3600, -3600)]},                                   # ends before it starts
    {"windows": [{"from": "2027-01-20", "until": "2027-01-21"}]},         # not UTC stamps
    {"windows": [dict(window(-3600, 3600), forever=True)]},               # unknown key
    {"windows": [window(-3600, 3600, note="call someone@example.com")]},  # an address: the repository may be public
    {"windows": [None, 5, "x"]},
])
def test_nothing_else_silences_the_alert(maintenance):
    host = Host((answer(530), ok(CONFIG)))
    result = host.run(maintenance=maintenance)
    assert result["rc"] == 1 and result["silenced"] is None


def test_a_window_ends_on_its_own_and_the_limits_are_exact():
    w = {"windows": [window(0, 7 * 86400)]}
    assert P.maintenance_problems(w) == [] and P.maintenance_note(w, NOW) and P.maintenance_note(w, NOW + 7 * 86400 - 1)
    assert P.maintenance_note(w, NOW - 1) is None and P.maintenance_note(w, NOW + 7 * 86400) is None
    assert P.maintenance_problems({"windows": [window(0, 7 * 86400 + 1)]}) != []
    assert P.maintenance_problems({"windows": [window(0, 60, note="")]}) == []
    assert P.maintenance_note({"windows": [{"from": stamp(NOW), "until": stamp(NOW + 60)}]}, NOW).endswith(stamp(NOW + 60))
    assert P.maintenance_problems({"windows": [], "paused": True}) == ["unknown key 'paused'"]
    assert P.maintenance_problems([]) != [] and P.maintenance_problems({"windows": [window(0, 60, note="x" * 121)]}) != []


def test_the_shipped_maintenance_file_is_valid():
    doc = P.load_maintenance()
    assert isinstance(doc, dict) and P.maintenance_problems(doc) == []
    assert P.load_maintenance(os.path.join(ROOT, "no_such.json")) is None


# ------------------------------------------------------------------------------------------------ the probe itself
def at(hour, minute=7):
    return calendar.timegm((2027, 3, 1, hour, minute, 0))


def test_a_quiet_repository_is_announced_every_morning_before_github_stops_the_schedule():
    """GitHub disables the scheduled workflows of a public repository after 60 days without activity."""
    assert P.REPO_QUIET_MAX_S == 50 * 86400
    now = at(8)
    assert P.repo_quiet_problem(now - 49 * 86400, now) is None
    msg = P.repo_quiet_problem(now - 51 * 86400, now)
    assert msg.startswith("this repository has had no commit for 51 days") and "Push any commit" in msg
    # scheduled runs start late or are skipped: every run of that hour reminds (two, or three with a late one), not
    # only the first
    for hour, minute in ((8, 0), (8, 16), (8, 22), (8, 59)):
        assert P.repo_quiet_problem(at(hour, minute) - 51 * 86400, at(hour, minute)) is not None
    for hour, minute in ((7, 59), (9, 0), (9, 7), (20, 7)):                         # every other run of the day: quiet
        assert P.repo_quiet_problem(at(hour, minute) - 51 * 86400, at(hour, minute)) is None
    assert P.repo_quiet_problem(None, now) is None and P.repo_quiet_problem("x", now) is None
    # in a run: the data host is fine, the run fails with that one message
    host = Host(HEALTHY)
    host.t = now
    host.looks = [(ok(status(heartbeat=stamp(now - 60))), ok(CONFIG))]
    result = host.run(last_commit_epoch=now - 55 * 86400)
    assert result["rc"] == 1 and len(result["problems"]) == 1 and "no commit for 55 days" in result["problems"][0]
    assert host.lines[-1].startswith("::error title=The probe is about to be switched off::")
    host = Host(HEALTHY)
    assert host.run(last_commit_epoch=NOW - 5 * 86400)["rc"] == 0


def test_a_private_repository_gets_no_quiet_repository_reminder():
    """GitHub documents the 60-day rule for public repositories only: in a private one the reminder would be a false
    alarm. Only a clear True says private; anything else keeps the reminder (a needless e-mail or two a day after 50
    quiet days is better than a schedule switched off without a word)."""
    now = at(8)
    for t in (now, at(8, 0), at(8, 59)):
        assert P.repo_quiet_problem(t - 51 * 86400, t, private=True) is None
        assert P.repo_quiet_problem(t - 400 * 86400, t, private=True) is None
    for unsure in (False, None, "true", 1):
        assert P.repo_quiet_problem(now - 51 * 86400, now, private=unsure) is not None, unsure
    assert P.repo_quiet_problem(now - 51 * 86400, now) is not None                       # the default: keep it

    def quiet_run(**kw):
        host = Host(HEALTHY)
        host.t = now
        host.looks = [(ok(status(heartbeat=stamp(now - 60))), ok(CONFIG))]
        return host.run(last_commit_epoch=now - 55 * 86400, **kw), host

    result, host = quiet_run(repo_private=True)
    assert result["rc"] == 0 and result["title"] == "data.metroline.app: ok" and result["problems"] == []
    assert not any("switched off" in ln for ln in host.lines)
    assert quiet_run(repo_private=False)[0]["rc"] == 1
    assert quiet_run()[0]["title"] == "The probe is about to be switched off"
    # the data host is still watched in a private repository: a host that is down fails the run as anywhere
    result = Host((answer(530), ok(CONFIG))).run(last_commit_epoch=NOW - 55 * 86400, repo_private=True)
    assert result["rc"] == 1 and result["title"] == "data.metroline.app is down or unhealthy"


def test_main_reads_its_environment_and_writes_the_run_summary(tmp_path, monkeypatch):
    host = Host(HEALTHY)
    stand_ins = {"fetcher": host.fetch, "clock": lambda: host.t, "sleep": host.sleep, "out": host.lines.append}
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.delenv("PROBE_TEST_ALERT", raising=False)
    monkeypatch.delenv("PROBE_REPO_PRIVATE", raising=False)
    monkeypatch.setenv("PROBE_LAST_COMMIT_EPOCH", str(NOW - 86400))
    assert P.main([], **stand_ins) == 0
    assert summary.read_text().startswith("### data.metroline.app: ok\n\n- heartbeat 2 min ago\n")
    # the newest commit is 51 days old and it is 08:07 UTC: the run fails to say so
    host.t = at(8)
    host.looks = [(ok(status(heartbeat=stamp(host.t - 60))), ok(CONFIG))]
    monkeypatch.setenv("PROBE_LAST_COMMIT_EPOCH", str(host.t - 51 * 86400))
    assert P.main([], **stand_ins) == 1
    assert "### The probe is about to be switched off\n\nAfter 1 look(s):\n\n- this repository has had no commit for 51 days" in summary.read_text()
    # …unless the workflow says that the repository is private; an empty or odd value keeps the reminder
    for value, rc in (("true", 0), (" TRUE\n", 0), ("false", 1), ("unknown", 1), ("", 1), ("yes", 1)):
        monkeypatch.setenv("PROBE_REPO_PRIVATE", value)
        assert P.main([], **stand_ins) == rc, value
    monkeypatch.delenv("PROBE_REPO_PRIVATE")
    assert P.main([], **stand_ins) == 1
    monkeypatch.setenv("PROBE_LAST_COMMIT_EPOCH", "not a number")
    assert P.main([], **stand_ins) == 0
    # the test alert: one look, then a failure on purpose
    host.t, host.looks = NOW, [HEALTHY]
    monkeypatch.setenv("PROBE_TEST_ALERT", "true")
    assert P.main([], **stand_ins) == 1
    assert host.lines[-1].startswith("::error title=Test alert::test alert asked by hand") and host.slept == []
    assert "### Test alert\n\nAfter 1 look(s):\n\n- test alert asked by hand" in summary.read_text()
    assert "### data.metroline.app is down or unhealthy" not in summary.read_text()
    monkeypatch.delenv("PROBE_TEST_ALERT")
    assert P.main(["--test-alert"], **stand_ins) == 1
    # a host that is down: five looks, the summary lists what was found
    host.looks = [(answer(530), ok(CONFIG))]
    assert P.main([], **stand_ins) == 1 and host.slept == [60, 60, 60, 60]
    assert "### data.metroline.app is down or unhealthy\n\nAfter 5 look(s):\n\n- the status page answered 530" in summary.read_text()
    assert P.main(["--once"], **stand_ins) == 1 and len(host.slept) == 4


# ------------------------------------------------------------------------------------------------ the HTTP client
class _Server(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        type(self).seen.append((self.path, self.headers.get("User-Agent"), self.headers.get("Cookie")))
        path = self.path.split("?")[0]
        if path in ("/ok", "/cached", "/odd-age"):
            body = b'{"fine": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            if path != "/ok":
                self.send_header("Age", "4321" if path == "/cached" else "-5")
                self.send_header("Cache-Control", "public, max-age=14400, stale-if-error=86400" if path == "/cached"
                                 else "no-store, s-maxage=900")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
        elif path == "/huge":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"x" * (P.MAX_BODY + 4096))
        else:
            self.send_response(530)
            self.end_headers()

    def log_message(self, *a):
        pass


def test_fetch_asks_past_the_cache_as_a_browser_and_follows_nothing(monkeypatch):
    for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    _Server.seen = []
    srv = HTTPServer(("127.0.0.1", 0), _Server)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        assert P.fetch(base + "/ok", 1800000000.9) == {"status": 200, "body": b'{"fine": true}', "error": None,
                                                       "age": None, "max_age": None}
        path, agent, cookie = _Server.seen[-1]
        assert path == "/ok?t=1800000000" and agent == P.USER_AGENT and cookie is None
        assert P.fetch(base + "/moved", NOW)["status"] == 302 and len(_Server.seen) == 2      # the redirect is not followed
        assert P.fetch(base + "/gone", NOW) == {"status": 530, "body": b"", "error": None, "age": None, "max_age": None}
        # without a time the address is asked exactly as it is; the age of the CDN's copy and the time a client is
        # told it may keep the answer are read
        assert P.fetch(base + "/cached?t=6000000", None) == {"status": 200, "body": b'{"fine": true}', "error": None,
                                                             "age": 4321, "max_age": 14400}
        assert _Server.seen[-1][0] == "/cached?t=6000000"
        odd = P.fetch(base + "/odd-age", None)
        assert odd["age"] is None and odd["max_age"] is None                 # "s-maxage" is not "max-age"
        assert len(P.fetch(base + "/huge", NOW)["body"]) == P.MAX_BODY + 1                       # read is bounded
    finally:
        srv.shutdown()
        srv.server_close()
    down = P.fetch(base + "/ok", NOW)
    assert down["status"] is None and down["error"]


def test_the_probe_reads_public_addresses_only_and_holds_no_secret():
    assert P.STATUS_URL == "https://data.metroline.app/demand/_ops/status.json"
    assert P.CONFIG_URL == "https://data.metroline.app/demand/app_config.json"
    assert P.USER_AGENT.startswith("Mozilla/5.0")            # the CDN refuses the default User-Agent of HTTP libraries
    for name in ("check.py", "maintenance.json"):
        with open(os.path.join(ROOT, "probe", name), encoding="utf-8") as f:
            text = f.read()
        assert set(re.findall(r"https?://([A-Za-z0-9.-]+)", text)) <= {"data.metroline.app"}, name
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text), name
        assert not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text), name
        for word in ("secret", "token", "password", "authorization", "api_key", "apikey"):
            assert word not in text.lower().replace("no secret", "").replace("no token", ""), (name, word)
    with open(os.path.join(ROOT, "probe", "check.py"), encoding="utf-8") as f:
        env = set(re.findall(r"environ(?:\.get)?\(\"([A-Z_]+)\"", f.read()))
    assert env == {"GITHUB_STEP_SUMMARY", "PROBE_LAST_COMMIT_EPOCH", "PROBE_REPO_PRIVATE", "PROBE_TEST_ALERT"}
