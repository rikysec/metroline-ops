"""agent/ops_agent.py on a throw-away copy of the repository: the public/private status split (job states ok, ko and
paused; the app config entry), DEPLOYED as the source of repo_sha, the guard around heavy jobs (gate, sentinel, retry),
the one-shot command inbox, the background wrapper, the check of a copy before it goes live (jobs.json, app_config.json),
the paths of every script and the shipped jobs.json."""
import calendar
import importlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMIT = "abcdef0123456789abcdef0123456789abcdef01"

SCRIPTS = {
    "fleet/ok_job.py": "print('ok job ran')\n",
    "fleet/fail_job.py": "import sys\nprint('failing on purpose')\nsys.exit(3)\n",
    "fleet/marker_job.py": ("import os, sys\n"
                            "p = os.path.join(os.environ['METROLINE_OPS_STATE'], 'markers.txt')\n"
                            "open(p, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"),
    "fleet/sleep_job.py": "import time\nprint('sleeping', flush=True)\ntime.sleep(60)\n",
    "fleet/pid_sleep_job.py": ("import os, time\n"
                               "open(os.path.join(os.environ['METROLINE_OPS_STATE'], 'job.pid'), 'w').write(str(os.getpid()))\n"
                               "time.sleep(120)\n"),
    "fleet/stubborn_job.py": ("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                              "print('ignoring SIGTERM', flush=True)\ntime.sleep(60)\n"),
    "fleet/env_job.py": ("import json, os\n"
                         "keys = ['PATH', 'METROLINE_OPS_STATE', 'METROLINE_DATA', 'METROLINE_DATA_ROOT', 'METROLINE_OPS_REPO']\n"
                         "out = {k: os.environ.get(k) for k in keys}\nout['nice'] = os.nice(0)\n"
                         "open(os.path.join(os.environ['METROLINE_OPS_STATE'], 'env.json'), 'w').write(json.dumps(out))\n"),
}


def job(jid, script, **kw):
    d = {"id": jid, "enabled": True, "every_minutes": 10, "timeout_minutes": 1, "cmd": ["python3", script]}
    d.update(kw)
    return d


def far_window():
    """A night window 6-7 hours away from now, so a test never depends on the time it runs."""
    a = datetime.now() + timedelta(hours=6)
    b = a + timedelta(hours=1)
    return {"quiet_start": a.strftime("%H:%M"), "quiet_end": b.strftime("%H:%M")}


class FakeProbe:
    """Stands in for guard.Probe: a healthy machine, with a scripted swap curve when asked."""
    swap_after_start = None   # MB added from the second sample on
    disk_free_gb = 80.0

    def __init__(self, disk_path, *a, **k):
        self.n = 0

    def clock(self):
        return time.time()

    def sample(self):
        self.n += 1
        swap = 1000.0
        if FakeProbe.swap_after_start is not None and self.n > 2:
            swap += FakeProbe.swap_after_start
        return {"t": time.time(), "disk_free_gb": FakeProbe.disk_free_gb, "mem_free_pct": 60.0, "pageouts": 777, "page_size": 4096,
                "swap_used_mb": swap, "load1": 0.5}


@pytest.fixture
def agent(tmp_path, monkeypatch):
    repo = tmp_path / "release"
    (repo / "agent").mkdir(parents=True)
    (repo / "fleet").mkdir()
    for name in ("ops_agent.py", "guard.py", "health.py"):
        shutil.copy(os.path.join(ROOT, "agent", name), repo / "agent" / name)
    shutil.copy(os.path.join(ROOT, "fleet", "mtl_paths.py"), repo / "fleet" / "mtl_paths.py")
    for name in ("app_config.py", "publish_app_config.py"):
        shutil.copy(os.path.join(ROOT, "fleet", name), repo / "fleet" / name)
    shutil.copy(os.path.join(ROOT, "app_config.json"), repo / "app_config.json")
    for rel, text in SCRIPTS.items():
        (repo / rel).write_text(text)
    (repo / "DEPLOYED").write_text(f"commit={COMMIT}\nramo=main\nora=2026-11-24 10:00:00\nrelease=r1\n")
    home = tmp_path / "mtld"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("METROLINE_HOME", str(home))
    monkeypatch.setenv("METROLINE_OPS_REPO", str(repo))
    monkeypatch.setenv("METROLINE_LAUNCH", "test")
    for k in ("METROLINE_OPS_STATE", "METROLINE_DATA_ROOT", "METROLINE_DATA"):
        monkeypatch.delenv(k, raising=False)
    for mod in ("ops_agent", "guard", "mtl_paths", "app_config"):
        sys.modules.pop(mod, None)
    monkeypatch.syspath_prepend(str(repo / "agent"))
    ops = importlib.import_module("ops_agent")
    assert ops.REPO == str(repo)
    monkeypatch.setattr(ops.guard, "Probe", FakeProbe)
    FakeProbe.swap_after_start = None
    FakeProbe.disk_free_gb = 80.0

    def configure(jobs, guard_overrides=None):
        doc = {"jobs": jobs}
        if guard_overrides is not None:
            doc["guard"] = guard_overrides
        (repo / "jobs.json").write_text(json.dumps(doc))

    ops.configure = configure
    ops.home = home
    ops.repo = repo
    yield ops
    for mod in ("ops_agent", "guard", "mtl_paths", "app_config"):
        sys.modules.pop(mod, None)


def read(path):
    with open(path) as f:
        return json.load(f)


def test_public_status_has_no_machine_data_and_private_has_it_all(agent):
    agent.configure([job("ok_job", "fleet/ok_job.py"), job("fail_job", "fleet/fail_job.py")])
    ops_pub = agent.home / "data" / "demand" / "_ops"
    (ops_pub / "jobs").mkdir(parents=True)
    (ops_pub / "log.txt").write_text("old public log")
    (ops_pub / "jobs" / "poi_fleet.log").write_text("old public job log")
    state = agent.home / "state"
    state.mkdir(parents=True)
    (state / "ghsl_fleet_summary.json").write_text(json.dumps(
        {"baked": 120, "total": 1000, "last_note": "x", "recent_failures": {"a": "http://x"}}))
    (state / "poi_fleet_summary.json").write_text(json.dumps({"baked": 58, "total": 1000, "last_cities": ["a"]}))
    (state / "heritage_fleet_summary.json").write_text(json.dumps(
        {"baked": 1000, "total": 1000, "last_note": "x", "recent_failures": {"a": "http://x"}, "queries": 3}))
    (state / "health.json").write_text(json.dumps({"files": {"grid": 128, "terrain": 128, "poi": 66, "heritage": 1000, "catalogue": True},
                                                   "disk_free_gb": 51.2, "served_mb": 300.1}))
    (state / "layer_sources_summary.json").write_text(json.dumps(
        {"keptBytes": 7_900_000_000, "transientBytesNow": 600_000_000, "network24hBytes": 8_000_000_000,
         "fleet": {"counts": {"covered": 40, "pending": 957, "deferred": 3}, "total": 1000,
                   "capNote": "kept-cap reached", "keptBytes": 7_900_000_000, "active": ["lagos"]}}))
    assert agent.main([]) == 0

    pub_text = (ops_pub / "status.json").read_text()
    pub = json.loads(pub_text)
    assert set(pub) == {"schema", "tick", "heartbeat", "cities", "jobs", "jobs_since"}
    assert pub["schema"] == 2
    assert pub["jobs"] == {"ok_job": "ok", "fail_job": "ko"}
    assert list(pub["jobs_since"]) == ["fail_job"] and pub["tick"] <= pub["jobs_since"]["fail_job"] <= pub["heartbeat"]
    assert pub["cities"] == {"grid_fleet": {"baked": 120, "total": 1000}, "poi_fleet": {"baked": 58, "total": 1000},
                             "heritage_fleet": {"baked": 1000, "total": 1000},
                             "layer_sources": {"covered": 40, "pending": 957, "deferred": 3, "total": 1000},
                             "served": {"grid": 128, "terrain": 128, "poi": 66, "heritage": 1000}}
    for leak in (platform.node(), "hostname", "macos", "arch", "disk", "swap", "repo_sha", COMMIT[:7], "release",
                 str(agent.home), "load1", "mem_free", "Bytes", "kept", "lagos", "network"):
        assert leak not in pub_text, leak
    # the old public log tails are gone
    assert not (ops_pub / "log.txt").exists() and not (ops_pub / "jobs").exists()

    priv = read(state / "private_status.json")
    assert priv["repo_sha"] == COMMIT[:12] and priv["deployed"]["commit"] == COMMIT
    assert priv["launch"]["launch"] == "test" and priv["launch"]["release"] == str(agent.repo)
    assert priv["host"]["hostname"] == platform.node() and priv["host"]["disk_free_gb"] == 80.0
    assert priv["host"]["swap_used_mb"] == 1000.0
    assert priv["guard"]["thresholds"]["disk_start_gb"] == 38.0
    assert priv["jobs"]["fail_job"]["status"] == "failed (rc 3)" and "failing on purpose" in priv["jobs"]["fail_job"]["tail"]
    assert priv["grid_fleet"]["recent_failures"] == {"a": "http://x"}      # the full summaries stay private
    assert priv["layer_sources"]["fleet"]["capNote"] == "kept-cap reached"
    assert priv["heartbeat"] >= priv["tick"]
    # logs stay in the private state
    assert "ok job ran" in (state / "job_ok_job.log").read_text()


def test_repo_sha_without_deployed_is_unknown(agent):
    os.remove(agent.repo / "DEPLOYED")
    agent.configure([])
    agent.main([])
    priv = read(agent.home / "state" / "private_status.json")
    assert priv["repo_sha"] == "unknown" and priv["deployed"] == {}


def test_every_job_gets_the_paths_and_runs_in_background(agent):
    agent.configure([job("env_job", "fleet/env_job.py")])
    agent.main([])
    env = read(agent.home / "state" / "env.json")
    assert env["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert env["METROLINE_OPS_STATE"] == str(agent.home / "state")
    assert env["METROLINE_DATA"] == str(agent.home / "data" / "demand")
    assert env["METROLINE_DATA_ROOT"] == str(agent.home / "data")
    assert env["METROLINE_OPS_REPO"] == str(agent.repo)
    if os.path.exists(agent.NICE):
        assert env["nice"] >= 15


def test_background_prefix():
    sys.path.insert(0, os.path.join(ROOT, "agent"))
    ops = importlib.import_module("ops_agent")
    assert ops.background_prefix("/bin/sh", "/bin/sh", current_nice=0) == ["/bin/sh", "-b", "/bin/sh", "-n", "15"]
    assert ops.background_prefix("/bin/sh", "/bin/sh", current_nice=15) == ["/bin/sh", "-b"]
    assert ops.background_prefix("/bin/sh", "/bin/sh", current_nice=20) == ["/bin/sh", "-b"]
    assert ops.background_prefix("/nope/nice", "/nope/taskpolicy", current_nice=0) == []
    if sys.platform == "darwin":
        assert ops.background_prefix(current_nice=10) == ["/usr/sbin/taskpolicy", "-b", "/usr/bin/nice", "-n", "5"]
    sys.modules.pop("ops_agent", None)


def test_heavy_job_waits_for_a_pageout_reference_then_runs(agent):
    agent.configure([job("heavy", "fleet/ok_job.py", heavy=True)], far_window())
    agent.main([])
    priv = read(agent.home / "state" / "private_status.json")
    js = priv["jobs"]["heavy"]
    assert js["status"].startswith("waiting (guard): no pageout sample") and "last_rc" not in js
    assert priv["guard"]["jobs"]["heavy"]["ok"] is False
    assert "heavy" not in read(agent.home / "data" / "demand" / "_ops" / "status.json")["jobs"]
    # a sample from 6 minutes ago with the same pageout counter: the gate opens
    samples = agent.home / "state" / "guard_samples.json"
    samples.write_text(json.dumps({"samples": [{"t": time.time() - 360, "pageouts": 777}]}))
    agent.main([])
    priv = read(agent.home / "state" / "private_status.json")
    assert priv["jobs"]["heavy"]["status"] == "ok" and priv["guard"]["jobs"]["heavy"]["ok"] is True
    assert read(agent.home / "data" / "demand" / "_ops" / "status.json")["jobs"] == {"heavy": "ok"}


def test_heavy_job_inside_the_night_window_waits(agent):
    now = datetime.now()
    win = {"quiet_start": (now - timedelta(minutes=30)).strftime("%H:%M"),
           "quiet_end": (now + timedelta(minutes=30)).strftime("%H:%M")}
    if win["quiet_end"] <= win["quiet_start"]:
        pytest.skip("too close to midnight for this scenario")
    agent.configure([job("heavy", "fleet/ok_job.py", heavy=True)], win)
    (agent.home / "state").mkdir(parents=True)
    (agent.home / "state" / "guard_samples.json").write_text(
        json.dumps({"samples": [{"t": time.time() - 360, "pageouts": 777}]}))
    agent.main([])
    js = read(agent.home / "state" / "private_status.json")["jobs"]["heavy"]
    assert js["status"].startswith("waiting (guard): window") and "last_rc" not in js


def seeded(agent):
    (agent.home / "state").mkdir(parents=True, exist_ok=True)
    (agent.home / "state" / "guard_samples.json").write_text(
        json.dumps({"samples": [{"t": time.time() - 360, "pageouts": 777}]}))


def test_sentinel_stops_a_heavy_job_on_swap_growth_and_schedules_a_retry(agent):
    overrides = dict(far_window(), sentinel_interval_s=1, kill_grace_s=1)
    agent.configure([job("heavy", "fleet/sleep_job.py", heavy=True, guard_retry_minutes=60)], overrides)
    seeded(agent)
    FakeProbe.swap_after_start = 300.0
    t0 = time.time()
    agent.main([])
    assert time.time() - t0 < 30
    js = read(agent.home / "state" / "private_status.json")["jobs"]["heavy"]
    assert js["status"] == "stopped by the guard: swap grew 300 MB since the start (> 256 MB)"
    assert js["last_rc"] == -15 and js["guard_stops"] == 1
    assert js["last_guard_stop"]["measured"]["swap_used_mb"] == 1300.0
    assert 3500 < js["retry_after_epoch"] - time.time() <= 3600
    log = (agent.home / "state" / "job_heavy.log").read_text()
    assert "[stopped by the guard: swap grew 300 MB" in log
    # stopped by design, to protect the other service: `paused` in the public status, not `ko` (no alert)
    assert js["last_stop"] == "guard"
    public = read(agent.home / "data" / "demand" / "_ops" / "status.json")
    assert public["jobs"] == {"heavy": "paused"}
    # …with the time it was stopped, so that the probe can tell a pause of minutes from one of days
    paused_since = public["jobs_since"]["heavy"]
    assert js["public_state"] == "paused" and js["public_since"] == paused_since
    assert abs(calendar.timegm(time.strptime(paused_since, "%Y-%m-%dT%H:%M:%SZ")) - time.time()) < 60
    # it stays paused while it waits for its retry, and while the gate keeps it waiting
    agent.main([])
    public = read(agent.home / "data" / "demand" / "_ops" / "status.json")
    assert public["jobs"] == {"heavy": "paused"} and public["jobs_since"] == {"heavy": paused_since}
    # the next run decides again: a clean one is ok, a failing one is ko
    FakeProbe.swap_after_start = None
    state_path = agent.home / "state" / "state.json"
    state = read(state_path)
    state["jobs"]["heavy"]["retry_after_epoch"] = time.time() - 1
    state_path.write_text(json.dumps(state))
    agent.configure([job("heavy", "fleet/fail_job.py", heavy=True, guard_retry_minutes=60)], overrides)
    agent.main([])
    js = read(agent.home / "state" / "private_status.json")["jobs"]["heavy"]
    assert js["status"] == "failed (rc 3)" and "last_stop" not in js
    public = read(agent.home / "data" / "demand" / "_ops" / "status.json")
    assert public["jobs"] == {"heavy": "ko"} and js["public_state"] == "ko"
    assert public["jobs_since"] == {"heavy": js["public_since"]} and js["public_since"] >= paused_since
    # a job that fails again keeps the time of its first failure; a good run clears it
    first_failure = js["public_since"]
    state = read(state_path)
    state["jobs"]["heavy"]["public_since"] = first_failure = "2026-12-01T08:00:00Z"
    state["jobs"]["heavy"]["last_run_epoch"] = 0
    state_path.write_text(json.dumps(state))
    agent.main([])
    assert read(agent.home / "data" / "demand" / "_ops" / "status.json")["jobs_since"] == {"heavy": first_failure}
    state = read(state_path)
    state["jobs"]["heavy"]["last_run_epoch"] = 0
    state_path.write_text(json.dumps(state))
    agent.configure([job("heavy", "fleet/ok_job.py", heavy=True, guard_retry_minutes=60)], overrides)
    agent.main([])
    public = read(agent.home / "data" / "demand" / "_ops" / "status.json")
    assert public["jobs"] == {"heavy": "ok"} and "jobs_since" not in public


def test_sentinel_kills_a_job_that_ignores_sigterm(agent):
    overrides = dict(far_window(), sentinel_interval_s=1, kill_grace_s=1)
    agent.configure([job("heavy", "fleet/stubborn_job.py", heavy=True)], overrides)
    seeded(agent)
    FakeProbe.swap_after_start = 1000.0
    agent.main([])
    js = read(agent.home / "state" / "private_status.json")["jobs"]["heavy"]
    assert js["last_rc"] == -9 and js["status"].startswith("stopped by the guard")
    assert "retry_after_epoch" not in js
    assert "still running after SIGTERM: SIGKILL" in (agent.home / "state" / "job_heavy.log").read_text()


def test_light_jobs_never_consult_the_guard(agent):
    agent.configure([job("light", "fleet/ok_job.py")], {"disk_start_gb": 100000})
    agent.main([])
    priv = read(agent.home / "state" / "private_status.json")
    assert priv["jobs"]["light"]["status"] == "ok" and priv["guard"]["jobs"] == {}


def test_commands_inbox_runs_each_command_once(agent):
    agent.configure([])
    inbox = agent.home / "state" / "commands" / "inbox"
    inbox.mkdir(parents=True)
    spec = {"id": "rebake", "nonce": "n1", "cmd": ["python3", "fleet/marker_job.py", "first"], "timeout_minutes": 1}
    (inbox / "rebake-n1.json").write_text(json.dumps(spec))
    (inbox / "broken.json").write_text("{not json")
    agent.main([])
    done = agent.home / "state" / "commands" / "done"
    assert sorted(os.listdir(done)) == ["broken.json.invalid", "rebake-n1.json"] and os.listdir(inbox) == []
    assert (agent.home / "state" / "markers.txt").read_text() == "first\n"
    priv = read(agent.home / "state" / "private_status.json")
    assert [c["rc"] for c in priv["commands"]] == [-1, 0]
    # the same command dropped again is not run again
    (inbox / "rebake-n1.json").write_text(json.dumps(spec))
    agent.main([])
    assert (agent.home / "state" / "markers.txt").read_text() == "first\n"
    assert "rebake-n1.json.repeated" in os.listdir(done)
    # a new nonce runs
    (inbox / "rebake-n2.json").write_text(json.dumps(dict(spec, nonce="n2", cmd=["python3", "fleet/marker_job.py", "second"])))
    agent.main([])
    assert (agent.home / "state" / "markers.txt").read_text() == "first\nsecond\n"


def test_a_heavy_command_waits_in_the_inbox_until_the_guard_lets_it(agent):
    agent.configure([], far_window())
    inbox = agent.home / "state" / "commands" / "inbox"
    inbox.mkdir(parents=True)
    spec = {"id": "big", "nonce": "1", "heavy": True, "cmd": ["python3", "fleet/marker_job.py", "big"]}
    (inbox / "big-1.json").write_text(json.dumps(spec))
    agent.main([])                                   # no pageout reference yet
    assert os.listdir(inbox) == ["big-1.json"] and not (agent.home / "state" / "markers.txt").exists()
    seeded(agent)
    agent.main([])
    assert os.listdir(inbox) == [] and (agent.home / "state" / "markers.txt").read_text() == "big\n"


def test_public_doc_is_a_whitelist():
    sys.path.insert(0, os.path.join(ROOT, "agent"))
    ops = importlib.import_module("ops_agent")
    doc = ops.public_doc("t", "h", {"a": {"last_rc": 0, "tail": "secret"}, "b": {"status": "idle"},
                                    "Bad Id": {"last_rc": 0}, "c": {"last_rc": 2},
                                    "d": {"last_rc": -15, "last_stop": "guard"}, "e": {"last_rc": 0, "last_stop": "guard"},
                                    "f": {"last_rc": -9, "last_stop": "other"}},
                         {"baked": 1, "total": 2, "x": "y"}, {"baked": "1", "total": 2},
                         {"files": {"grid": 3, "terrain": True, "poi": 4, "extra": 5, "app_config": True}, "disk_free_gb": 9})
    assert doc == {"schema": 2, "tick": "t", "heartbeat": "h",
                   "jobs": {"a": "ok", "c": "ko", "d": "paused", "e": "ok", "f": "ko"},
                   "cities": {"poi_fleet": {"baked": 1, "total": 2}, "served": {"grid": 3, "poi": 4}}}
    # since when a job is not ok: only a real time, only of the state the job is in now, never for a job that is ok
    t = "2026-12-07T08:00:12Z"
    doc = ops.public_doc("t", "h", {"a": {"last_rc": 0, "public_state": "ok", "public_since": t},
                                    "c": {"last_rc": 2, "public_state": "ko", "public_since": t, "tail": "secret"},
                                    "d": {"last_rc": -15, "last_stop": "guard", "public_state": "paused", "public_since": t},
                                    "f": {"last_rc": 3, "public_state": "paused", "public_since": t},
                                    "g": {"last_rc": 3, "public_state": "ko", "public_since": "this morning"},
                                    "h": {"last_rc": 3, "public_state": "ko", "public_since": 1796630412},
                                    "i": {"last_rc": True}},
                         None, None, None)
    assert doc["jobs"] == {"a": "ok", "c": "ko", "d": "paused", "f": "ko", "g": "ko", "h": "ko"}
    assert doc["jobs_since"] == {"c": t, "d": t} and set(doc) == {"schema", "tick", "heartbeat", "cities", "jobs", "jobs_since"}
    assert "jobs_since" not in ops.public_doc("t", "h", {"a": {"last_rc": 0}}, None, None, None)
    # the POI fleet's catch-up of the current Overpass query: its count only, and only a real count, only for poi_fleet
    poi = {"baked": 1000, "total": 1000, "outdated_query": 965, "outdated_query_waiting": 2, "query_version": 2,
           "last_note": "35 baked", "recent_failures": {"x": "secret"}}
    doc = ops.public_doc("t", "h", {}, poi, dict(poi), None, None, dict(poi))
    assert doc["cities"] == {"poi_fleet": {"baked": 1000, "total": 1000, "outdated_query": 965},
                             "grid_fleet": {"baked": 1000, "total": 1000}, "heritage_fleet": {"baked": 1000, "total": 1000}}
    assert ops.public_doc("t", "h", {}, dict(poi, outdated_query=0), None, None)["cities"]["poi_fleet"]["outdated_query"] == 0
    for odd in ("965", True, -1, 9.5, None):
        assert ops.public_doc("t", "h", {}, dict(poi, outdated_query=odd), None, None)["cities"]["poi_fleet"] == \
            {"baked": 1000, "total": 1000}
    # the app config entry: schema, date and hash of a file that is in place, nothing else of the job's summary
    summary = {"checked": "2026-12-07T00:00:00Z", "action": "unchanged", "bytes": 594, "schema": 1, "updated": "2026-12-07",
               "sha12": "0123456789ab", "min_build": {"ios": 0}, "flags_off": ["store"], "message": ["en"]}
    for action in ("unchanged", "published", "replaced"):
        doc = ops.public_doc("t", "h", {}, None, None, None, None, None, dict(summary, action=action))
        assert doc["app_config"] == {"schema": 1, "updated": "2026-12-07", "sha12": "0123456789ab"}
    stamped = ops.public_doc("t", "h", {}, None, None, None, None, None, dict(summary, updated="2026-12-07T10:00:00Z"))
    assert stamped["app_config"]["updated"] == "2026-12-07T10:00:00Z"
    # …and since when those bytes are published, when the summary says so with a real time
    doc = ops.public_doc("t", "h", {}, None, None, None, None, None, dict(summary, since="2026-12-07T00:53:50Z"))
    assert doc["app_config"] == {"schema": 1, "updated": "2026-12-07", "sha12": "0123456789ab", "since": "2026-12-07T00:53:50Z"}
    for odd in ("2026-12-07", 1796630412, None, "2026-12-07T00:53:50+01:00"):
        assert "since" not in ops.public_doc("t", "h", {}, None, None, None, None, None, dict(summary, since=odd))["app_config"]
    for bad in (dict(summary, action="error"), dict(summary, sha12="0123456789AB"), dict(summary, sha12="0123"),
                dict(summary, sha12=None), dict(summary, schema="1"), dict(summary, schema=True),
                dict(summary, updated="today"), dict(summary, updated=20261207), {"action": "published"}, "junk", None):
        assert "app_config" not in ops.public_doc("t", "h", {}, None, None, None, None, None, bad)
    # the layer sources fleet: counts only, whatever else its summary carries
    layers = {"keptBytes": 5, "transientBytesNow": 7, "cities": {"x": {}}, "waiting": {"r": ["x/osm"]},
              "fleet": {"counts": {"covered": 12, "pending": 980, "deferred": 3}, "total": 995, "keptBytes": 9,
                        "capNote": "kept-cap reached: 7.9 GB", "active": ["x"], "notes": ["n"]}}
    doc = ops.public_doc("t", "h", {}, None, None, None, layers)
    assert doc["cities"] == {"layer_sources": {"covered": 12, "pending": 980, "deferred": 3, "total": 995}}
    for bad in ({"fleet": {"counts": {"covered": "12", "pending": 1, "deferred": 0}, "total": 13}},
                {"fleet": {"counts": {"covered": True, "pending": 1, "deferred": 0}, "total": 2}},
                {"fleet": {"counts": {"covered": 1, "pending": 1}, "total": 2}}, {"fleet": None}, "junk", None):
        assert ops.public_doc("t", "h", {}, None, None, None, bad)["cities"] == {}
    sys.modules.pop("ops_agent", None)


def test_layer_transients_are_freed_only_below_the_start_threshold(agent):
    """No heavy job starts below the guard's disk threshold, so the layer sources job could never delete its own
    transient files: the agent does, and touches nothing else."""
    import fcntl
    agent.configure([job("ok_job", "fleet/ok_job.py")])
    src = agent.home / "state" / "layer_src"
    for rel, size in (("_dl/region--region-261201.osm.pbf", 3000), ("_dl/other--other-261201.osm.pbf.part", 2000),
                      ("_tiles/T1.zip", 1000), ("milano/osm.osm.pbf", 500), ("coverage.json", 10)):
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_bytes(b"x" * size)
    assert agent.main([]) == 0                                  # 80 GB free: nothing touched
    assert len(list((src / "_dl").iterdir())) == 2 and "layer_transients" not in read(agent.home / "state" / "state.json")
    FakeProbe.disk_free_gb = 37.5                               # below the 38 GB start threshold
    lock = open(src / ".lock", "w")                             # a layer_sources run holds its lock: not now
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert agent.main([]) == 0
    assert len(list((src / "_dl").iterdir())) == 2
    assert read(agent.home / "state" / "private_status.json")["layer_transients"]["skipped"].startswith("a layer_sources")
    lock.close()
    assert agent.main([]) == 0
    assert list((src / "_dl").iterdir()) == [] and list((src / "_tiles").iterdir()) == []
    assert (src / "milano" / "osm.osm.pbf").exists() and (src / "coverage.json").exists()     # the clips stay
    freed = read(agent.home / "state" / "private_status.json")["layer_transients"]
    assert freed["files"] == 3 and freed["freedBytes"] == 6000 and freed["freeGb"] == 37.5
    pub = json.loads((agent.home / "data" / "demand" / "_ops" / "status.json").read_text())
    assert "layer_transients" not in json.dumps(pub)                                          # private only


def test_controllo_checks_this_copy(agent, capsys):
    agent.configure([job("ok_job", "fleet/ok_job.py"), job("ghost", "fleet/missing.py")])
    assert agent.main(["--controllo"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["repo_sha"] == COMMIT[:12] and any("missing.py" in e for e in out["errors"])
    assert not (agent.home / "state" / "private_status.json").exists()      # nothing written
    agent.configure([job("ok_job", "fleet/ok_job.py")])
    assert agent.main(["--controllo"]) == 0
    assert agent.main(["--boh"]) == 2


def test_controllo_refuses_a_copy_with_an_invalid_app_config(agent, capsys, monkeypatch):
    """The deploy runs --controllo on the new release before it goes live: an app config that the job could not
    publish (a misspelt key, a forced update with no store link or to a build that is not released, a file that is
    not there) stops the deploy."""
    agent.configure([job("ok_job", "fleet/ok_job.py")])
    source = agent.repo / "app_config.json"
    good = json.loads(source.read_text())
    for change, needle in ((lambda d: d["platforms"]["ios"].update(min_buid=3), "unknown key 'min_buid'"),
                           (lambda d: (d["_released"].update(ios=3), d["platforms"]["ios"].update(min_build=3)),
                            "store_url: needed when min_build is above 0"),
                           # a build nobody can install: the one mistake that would lock every player out
                           (lambda d: d["platforms"]["ios"].update(min_build=1200, store_url="https://apps.apple.com/app/id1"),
                            "1200 is above the newest released build (_released.ios = 0)"),
                           (lambda d: d.pop("_released"), "_released is missing"),
                           (lambda d: d["flags"].update(pro_engine=False), "unknown switch 'pro_engine'"),
                           (lambda d: d.update(schema=2), "schema: must be 1")):
        doc = json.loads(json.dumps(good))
        change(doc)
        source.write_text(json.dumps(doc))
        assert agent.main(["--controllo"]) == 1
        errors = json.loads(capsys.readouterr().out)["errors"]
        assert len(errors) == 1 and errors[0].startswith("app_config.json: ") and needle in errors[0], errors
    source.write_text("{not json")
    assert agent.main(["--controllo"]) == 1 and "not valid UTF-8 JSON" in capsys.readouterr().out
    os.remove(source)
    assert agent.main(["--controllo"]) == 1 and "app_config.json: not readable" in capsys.readouterr().out
    monkeypatch.setitem(sys.modules, "app_config", None)                     # the module cannot be imported
    assert agent.main(["--controllo"]) == 1 and "app_config.json: not checked" in capsys.readouterr().out
    # a tick does not depend on any of this: the agent still runs its jobs and publishes its status
    assert agent.main([]) == 0
    assert read(agent.home / "data" / "demand" / "_ops" / "status.json")["jobs"] == {"ok_job": "ok"}


def test_the_app_config_job_publishes_the_file_and_the_status_says_which(agent):
    """The shipped job on a throw-away host: the file appears in the served folder at the first tick and the public
    status carries its schema, date and hash; an invalid source leaves the served file alone and the entry goes."""
    import hashlib
    agent.configure([job("app_config", "fleet/publish_app_config.py", every_minutes=1)])
    assert agent.main([]) == 0
    served = agent.home / "data" / "demand" / "app_config.json"
    body = served.read_bytes()
    pub = read(agent.home / "data" / "demand" / "_ops" / "status.json")
    assert set(pub) == {"schema", "tick", "heartbeat", "cities", "jobs", "app_config"}
    assert pub["jobs"] == {"app_config": "ok"}
    assert pub["app_config"] == {"schema": 1, "updated": json.loads(body)["updated"],
                                 "sha12": hashlib.sha256(body).hexdigest()[:12], "since": pub["app_config"]["since"]}
    assert pub["tick"] <= pub["app_config"]["since"] <= pub["heartbeat"]         # published in this very tick
    priv = read(agent.home / "state" / "private_status.json")
    assert priv["app_config"]["action"] == "published" and priv["app_config"]["flags_off"] == []
    # a source that got past the deploy checks all the same: ko, the served file stays, the status no longer vouches
    state_path = agent.home / "state" / "state.json"
    state = read(state_path)
    state["jobs"]["app_config"]["last_run_epoch"] = 0
    state_path.write_text(json.dumps(state))
    (agent.repo / "app_config.json").write_text('{"schema": 1}')
    assert agent.main([]) == 0
    pub = read(agent.home / "data" / "demand" / "_ops" / "status.json")
    assert pub["jobs"] == {"app_config": "ko"} and "app_config" not in pub and served.read_bytes() == body


def test_shipped_jobs_json():
    sys.path.insert(0, os.path.join(ROOT, "agent"))
    ops = importlib.import_module("ops_agent")
    cfg = read(os.path.join(ROOT, "jobs.json"))
    assert ops.validate_jobs(cfg, repo=ROOT) == []
    jobs = {j["id"]: j for j in cfg["jobs"]}
    assert [j["id"] for j in cfg["jobs"]] == ["app_config", "health", "pinned_terrain", "heritage_fleet", "poi_fleet", "grid_fleet", "layer_sources"]
    assert jobs["health"]["every_minutes"] == 10 and not jobs["health"].get("heavy")
    assert jobs["pinned_terrain"]["every_minutes"] == 1440 and not jobs["pinned_terrain"].get("heavy")
    poi, grid = jobs["poi_fleet"], jobs["grid_fleet"]
    assert poi["every_minutes"] == 720 and poi["heavy"] is True and "guard_retry_minutes" not in poi
    assert poi["cmd"][1:] == ["fleet/poi_fleet.py", "--budget-minutes", "50", "--max-cities", "35", "--refresh-days", "90"]
    assert grid["every_minutes"] == 180 and grid["heavy"] is True
    assert grid["cmd"][1:] == ["fleet/ghsl_fleet.py", "--budget-minutes", "45", "--max-cities", "60"]
    assert grid["timeout_minutes"] > 45 and poi["timeout_minutes"] > 50
    # Overpass: two runs a day of at most 35 cities stay under 100 queries a day
    assert 24 * 60 / poi["every_minutes"] * 35 <= 100
    layers = jobs["layer_sources"]
    assert layers["heavy"] is True and layers["every_minutes"] == 180 and layers["guard_retry_minutes"] == 60
    assert layers["cmd"][1:] == ["fleet/layer_sources.py", "--fleet", "--budget-minutes", "45", "--budget-mb", "2000",
                                 "--net-cap-24h-mb", "8000", "--max-download-mb", "1200", "--max-active", "12",
                                 "--kept-cap-mb", "8000"]
    opts = dict(zip(layers["cmd"][3::2], (float(x) for x in layers["cmd"][4::2])))
    assert layers["timeout_minutes"] >= opts["--budget-minutes"] + 10            # room for the reports after the budget
    assert opts["--max-download-mb"] <= opts["--budget-mb"] <= opts["--net-cap-24h-mb"]
    # the largest extract allowed is clipped within one run at the default clip speed, after the run's other work
    # (layer_sources.osm_cap_for_run lowers the cap on its own when the speed measured on the server is slower)
    sys.path.insert(0, os.path.join(ROOT, "fleet"))
    ls = importlib.import_module("layer_sources")
    assert ls.CLIP_S_PER_MB * opts["--max-download-mb"] <= opts["--budget-minutes"] * 60 - ls.CLIP_OVERHEAD_S
    # a run stays under an hour: the guard checks its whole window (now + timeout) against 03:15-06:30
    assert layers["timeout_minutes"] <= 60
    assert "fleet/layer_sources.py" in ops.HEAVY_SCRIPTS
    assert "guard" not in cfg                                                     # the defaults, no override
    sys.modules.pop("ops_agent", None)


def test_no_script_points_at_the_old_host():
    for sub in ("agent", "fleet"):
        for name in os.listdir(os.path.join(ROOT, sub)):
            if name.endswith(".py"):
                text = open(os.path.join(ROOT, sub, name), encoding="utf-8").read()
                assert "/opt/homebrew" not in text and "metroline-data" not in text and "metroline-ops-state" not in text, name
    assert not os.path.exists(os.path.join(ROOT, "agent", "launcher.py"))
    assert not os.path.exists(os.path.join(ROOT, "agent", "app.metroline.ops.plist"))


def test_fleet_scripts_resolve_the_same_paths(tmp_path):
    code = ("import sys; sys.path.insert(0, 'fleet'); import json, poi_fleet, ghsl_fleet, publish_pinned_terrain, mtl_paths;"
            "print(json.dumps([poi_fleet.STATE, poi_fleet.DATA, ghsl_fleet.STATE, ghsl_fleet.DATA, ghsl_fleet.WB_FILE,"
            " ghsl_fleet.TILE_CACHE, publish_pinned_terrain.DATA]))")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    state, data = str(tmp_path / "mtld" / "state"), str(tmp_path / "mtld" / "data" / "demand")
    assert json.loads(out.stdout) == [state, data, state, data, os.path.join(state, "worldbank.json"),
                                      os.path.join(state, "ghsl_tiles"), data]
    env["METROLINE_DATA_ROOT"] = str(tmp_path / "srv")
    env["METROLINE_OPS_STATE"] = str(tmp_path / "st")
    out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    got = json.loads(out.stdout)
    assert got[0] == str(tmp_path / "st") and got[1] == str(tmp_path / "srv" / "demand")


def test_fleet_lock_pins_the_raster_wheels_with_hashes():
    text = open(os.path.join(ROOT, "fleet", "requirements-fleet.txt"), encoding="utf-8").read()
    reqs = [ln.split()[0] for ln in text.splitlines() if ln and not ln.startswith((" ", "#"))]
    assert "numpy==2.0.2" in reqs and "rasterio==1.4.3" in reqs
    assert all("==" in r for r in reqs)
    blocks = text.split("\n")
    for i, ln in enumerate(blocks):
        if ln and not ln.startswith((" ", "#")):
            assert ln.endswith("\\") and "--hash=sha256:" in blocks[i + 1], ln
    # the x86_64 cp311 wheels checked on PyPI
    assert "8cafab480740e22f8d833acefed5cc87ce276f4ece12fdaa2e8903db2f82897a" in text      # numpy macosx_14_0_x86_64
    assert "9c30114d95ebba4ff49f078b3c193d29ff56d832588649400a3fa78f1dda1c96" in text      # rasterio macosx_10_15_x86_64


def test_sigterm_to_the_agent_stops_the_running_job(agent):
    """launchd stops the agent with SIGTERM: the job (its own process group) must not outlive it."""
    agent.configure([job("long", "fleet/pid_sleep_job.py", timeout_minutes=5)])
    env = dict(os.environ)
    p = subprocess.Popen([sys.executable, "-B", str(agent.repo / "agent" / "ops_agent.py")], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid_file = agent.home / "state" / "job.pid"
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        time.sleep(0.1)
    job_pid = int(pid_file.read_text())
    os.kill(p.pid, signal.SIGTERM)
    assert p.wait(20) == 143
    for _ in range(50):
        try:
            os.kill(job_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(job_pid, signal.SIGKILL)
        pytest.fail("the job outlived the agent")
