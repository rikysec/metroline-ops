#!/usr/bin/env python3
"""
metroline-ops agent — the scheduler of the Metroline data jobs on the data host.

The dev side deploys an immutable copy of this repository (git archive of one commit, a Python 3.11 environment with
the pinned wheels of fleet/requirements-fleet.txt, a DEPLOYED file naming the commit) and launchd starts this agent
every 10 minutes as an unprivileged user that holds no secrets. Nothing is pulled from GitHub: a push to this
repository runs nothing until it is deployed. Each tick:

  1. Runs each new one-shot COMMAND found in <state>/commands/inbox/*.json (dropped there by the deploy tool), exactly
     once (at-most-once: recorded and moved to <state>/commands/done/ before it starts).
  2. Runs the JOBS of jobs.json that are due (interval-based, one at a time, with a timeout and a lock). Heavy jobs
     ("heavy": true, and commands that run a fleet) start only when agent/guard.py lets them, and its sentinel stops
     them under memory or disk pressure. Every job runs under `taskpolicy -b` at nice 15. (At the start of a tick
     with the free disk below the guard's start threshold, the layer sources' transient files are deleted first:
     no heavy job could run to delete them. See free_layer_transients.)
  3. Publishes two status files:
        <data>/_ops/status.json        PUBLIC, served as /demand/_ops/status.json (no-store): tick and heartbeat
                                        times, counts of baked/served cities and of the cities whose layer sources
                                        are covered, ok/ko/paused per job and since when a job is not ok, the app
                                        config file being served (schema, date, hash, since when). Nothing about
                                        the machine.
        <state>/private_status.json    PRIVATE (read over ssh): deployed commit, launch, machine, guard decisions,
                                        jobs, commands, errors, fleet summaries, health.
     Logs (agent.log, job_<id>.log) stay in <state>; none is served.

Paths: fleet/mtl_paths.py. Standard library only; no sudo; never touches Caddy, the tunnel or LaunchDaemons; writes
only under <state> and <data>/_ops; never reads nor writes a secret. Any failure is reported in the private status
and the next tick retries.

    python3 agent/ops_agent.py              one tick
    python3 agent/ops_agent.py --controllo  check this copy (paths, DEPLOYED, jobs.json, app_config.json, sources,
                                            guard probe) and print JSON; changes nothing; exit 1 on an error
"""
from __future__ import annotations

import fcntl
import json
import os
import platform
import re
import select
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "fleet"))
sys.path.insert(0, HERE)
import guard  # noqa: E402
import mtl_paths  # noqa: E402

PATHS = mtl_paths.resolve()
REPO, STATE, DATA = PATHS["repo"], PATHS["state"], PATHS["data"]
OPS_PUB = os.path.join(DATA, "_ops")
PUBLIC_STATUS = os.path.join(OPS_PUB, "status.json")
PRIVATE_STATUS = os.path.join(STATE, "private_status.json")
COMMANDS_INBOX = os.path.join(STATE, "commands", "inbox")
COMMANDS_DONE = os.path.join(STATE, "commands", "done")
GUARD_HISTORY = os.path.join(STATE, "guard_samples.json")
LAYER_SRC = os.path.join(STATE, "layer_src")          # fleet/layer_sources.py: its transient files live in _dl, _tiles
LAYER_TRANSIENT_DIRS = ("_dl", "_tiles")
LOG = os.path.join(STATE, "agent.log")
AGENT_VERSION = "2.0"
PUBLIC_SCHEMA = 2
LOG_ROTATE_BYTES = 5 * 1024 * 1024
HEARTBEAT_S = 300
TICK_BUDGET_S = 50 * 60          # a tick never outlives its launchd interval by much
JOB_NICE = 15
NICE = "/usr/bin/nice"
TASKPOLICY = "/usr/sbin/taskpolicy"
JOB_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
HEAVY_SCRIPTS = ("fleet/ghsl_fleet.py", "fleet/poi_fleet.py", "fleet/layer_sources.py")
COMMANDS_DONE_KEEP = 500
EXIT_EOF_WAIT_S = 10             # after the job exits, wait this long for its output pipe to close


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    line = f"{now_iso()} {msg}"
    print(line, flush=True)
    os.makedirs(STATE, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def write_text_atomic(path: str, text: str) -> None:
    """tmp in the state dir + os.replace: a served file is never half-written (same volume: both under ~/mtld)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.makedirs(STATE, exist_ok=True)
    tmp = os.path.join(STATE, ".pub." + os.path.basename(path) + ".tmp")
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def write_json_atomic(path, obj) -> None:
    write_text_atomic(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def tail(path, lines=400) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            data = f.read().decode("utf-8", "replace")
        return "\n".join(data.splitlines()[-lines:]) + "\n"
    except Exception:
        return ""


def rotate_logs() -> None:
    """One generation at 5 MB: agent.log and job_*.log stay bounded (≈ 10 MB each at most)."""
    try:
        for name in os.listdir(STATE):
            if not name.endswith(".log"):
                continue
            p = os.path.join(STATE, name)
            if os.path.getsize(p) > LOG_ROTATE_BYTES:
                os.replace(p, p + ".1")
    except Exception:
        pass


def cleanup_legacy_public() -> None:
    """The old agent also served its log tails; they are private now: remove the copies left in the served folder."""
    for p in (os.path.join(OPS_PUB, "log.txt"),):
        try:
            os.remove(p)
        except OSError:
            pass
    jobs_dir = os.path.join(OPS_PUB, "jobs")
    try:
        for name in os.listdir(jobs_dir):
            if name.endswith(".log"):
                os.remove(os.path.join(jobs_dir, name))
        os.rmdir(jobs_dir)
    except OSError:
        pass


def free_layer_transients(sample: dict, th: dict):
    """Below the guard's start threshold no heavy job starts, so the layer sources job could never delete its own
    transient files (a raw extract waiting for its clip, a .part, GHSL tiles: up to about 1.7 GB) and they would keep
    the disk under the threshold for good. Then, and only then, the agent deletes them, unless a layer_sources run
    holds its lock; they are fetched again when needed (a .part costs its bytes again). Nothing else is touched: the
    clipped sources stay. Returns what it did, or None when nothing was due."""
    free = sample.get("disk_free_gb") if isinstance(sample, dict) else None
    if not isinstance(free, (int, float)) or free >= th["disk_start_gb"] or not os.path.isdir(LAYER_SRC):
        return None
    try:
        lock = open(os.path.join(LAYER_SRC, ".lock"), "a")
    except OSError:
        return None
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"at": now_iso(), "freeGb": free, "skipped": "a layer_sources run holds its lock"}
        freed, files = 0, 0
        for sub in LAYER_TRANSIENT_DIRS:
            d = os.path.join(LAYER_SRC, sub)
            for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
                p = os.path.join(d, name)
                try:
                    if os.path.isfile(p) and not os.path.islink(p):
                        size = os.path.getsize(p)
                        os.remove(p)
                        freed, files = freed + size, files + 1
                except OSError:
                    pass
        fcntl.flock(lock, fcntl.LOCK_UN)
    return {"at": now_iso(), "freeGb": free, "files": files, "freedBytes": freed} if files else None


# ------------------------------------------------------------------------------------------------- jobs
def job_env() -> dict:
    env = dict(os.environ)
    env["PATH"] = JOB_PATH
    mtl_paths.export(PATHS, env)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"   # the release is read-only
    return env


def background_prefix(nice_path=NICE, taskpolicy_path=TASKPOLICY, current_nice=None) -> list:
    """`taskpolicy -b` (background CPU, I/O and network) and `nice` up to 15 in front of every job. The agent may
    already run at the launchd Nice: nice only adds what is missing to reach 15."""
    prefix = []
    if os.path.exists(taskpolicy_path):
        prefix += [taskpolicy_path, "-b"]
    cur = os.nice(0) if current_nice is None else current_nice
    if os.path.exists(nice_path) and cur < JOB_NICE:
        prefix += [nice_path, "-n", str(JOB_NICE - cur)]
    return prefix


def resolve_cmd(cmd) -> list:
    """Commands reference scripts relative to the repo; `python3` resolves to the interpreter running this agent."""
    if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
        raise ValueError("cmd must be a non-empty list of strings")
    out = []
    for i, part in enumerate(cmd):
        if i == 0 and part == "python3":
            out.append(sys.executable)
        elif part.startswith("~/"):
            out.append(os.path.expanduser(part))
        else:
            out.append(part)
    return out


_CHILD = {"p": None}             # the job running now (its own process group)


def _on_term(signum, frame) -> None:
    """launchd stops the agent with SIGTERM (kickstart -k, shutdown): the job runs in its own process group, so pass
    the signal on, or it would outlive the agent and overlap with the next tick."""
    p = _CHILD["p"]
    if p is not None and p.poll() is None:
        _signal_group(p, signal.SIGTERM)
    raise SystemExit(128 + signum)


def _signal_group(p, sig) -> None:
    try:
        os.killpg(p.pid, sig)
    except Exception:  # noqa: BLE001
        try:
            p.send_signal(sig)
        except Exception:  # noqa: BLE001
            pass


def run(cmd, timeout=600, log_path=None, heartbeat=None, sentinel=None):
    """Run a command with the repo as cwd, in its own process group, behind background_prefix(); stream its output to
    `log_path`; call `heartbeat()` every 5 minutes while it runs; let `sentinel` (guard.Sentinel) stop it (SIGTERM to
    the group, SIGKILL after the grace period). Returns (rc, output_tail). Never raises (124 = timeout, 127 = could
    not start; a negative rc = killed by that signal)."""
    buf = bytearray()
    lf = None

    def note(text):
        b = f"\n[{text}]\n".encode()
        buf.extend(b)
        if lf:
            lf.write(b)
            lf.flush()

    try:
        argv = background_prefix() + resolve_cmd(cmd)
        lf = open(log_path, "ab") if log_path else None
        p = subprocess.Popen(argv, cwd=REPO, env=job_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             start_new_session=True)
        _CHILD["p"] = p
        fd = p.stdout.fileno()
        started = last_beat = time.time()
        timed_out, eof = False, False
        term_at, killed_after_term, exited_at = None, False, None
        while True:
            if not eof:
                ready, _, _ = select.select([fd], [], [], 0.5)
                if ready:
                    chunk = os.read(fd, 65536)
                    if chunk:
                        buf.extend(chunk)
                        if len(buf) > 128 * 1024:
                            del buf[:-64 * 1024]
                        if lf:
                            lf.write(chunk)
                            lf.flush()
                    else:
                        eof = True
            else:
                time.sleep(0.2)
            now = time.time()
            if p.poll() is not None:
                exited_at = exited_at or now
                if eof or now - exited_at > EXIT_EOF_WAIT_S:
                    break
                continue
            if not timed_out and now - started > timeout:
                timed_out = True
                _signal_group(p, signal.SIGKILL)
                note(f"timeout after {timeout}s")
            if sentinel is not None and term_at is None and not timed_out and sentinel.due(now):
                reason = sentinel.check()
                if reason:
                    term_at = now
                    note(f"stopped by the guard: {reason}")
                    _signal_group(p, signal.SIGTERM)
            if term_at is not None and not killed_after_term and now - term_at > sentinel.th["kill_grace_s"]:
                killed_after_term = True
                note("still running after SIGTERM: SIGKILL")
                _signal_group(p, signal.SIGKILL)
            if heartbeat and now - last_beat > HEARTBEAT_S:
                last_beat = now
                try:
                    heartbeat()
                except Exception:  # noqa: BLE001
                    pass
        try:
            p.wait(10)
        except Exception:  # noqa: BLE001
            pass
        rc = 124 if timed_out else p.returncode
        return rc, bytes(buf[-8000:]).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return 127, (bytes(buf[-4000:]).decode("utf-8", "replace") + f"\n[failed to start: {e}]\n")
    finally:
        _CHILD["p"] = None
        if lf:
            lf.close()


# ------------------------------------------------------------------------------------------------- facts
def deployed_info() -> dict:
    """DEPLOYED of this copy (written by the deploy: commit=, ramo=, ora=, release=, …); {} when absent."""
    out = {}
    try:
        with open(os.path.join(REPO, "DEPLOYED"), encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^([a-z_]{1,30})=(.{0,200})$", line.rstrip("\n"))
                if m:
                    out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out


def repo_sha(deployed: dict) -> str:
    commit = deployed.get("commit", "")
    return commit[:12] if re.fullmatch(r"[0-9a-f]{7,40}", commit) else "unknown"


def launch_info() -> dict:
    return {"launch": os.environ.get("METROLINE_LAUNCH", "manual"), "release": REPO, "python": sys.executable,
            "python_version": sys.version.split()[0], "venv": sys.prefix, "pid": os.getpid()}


def host_info(sample: dict) -> dict:
    """Machine facts: PRIVATE only (the public status never carries any of this)."""
    info = {"hostname": platform.node(), "macos": platform.mac_ver()[0], "arch": platform.machine(),
            "agent": AGENT_VERSION}
    for k in ("disk_free_gb", "mem_free_pct", "swap_used_mb", "load1", "pageouts"):
        info[k] = sample.get(k)
    try:
        total = 0
        for root, _, files in os.walk(STATE):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        info["state_dir_mb"] = round(total / 1e6, 1)
    except Exception:  # noqa: BLE001
        pass
    try:
        p = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, text=True, timeout=5)
        if p.returncode == 0 and "sec = " in p.stdout:
            boot = int(p.stdout.split("sec = ")[1].split(",")[0])
            info["uptime_hours"] = round((time.time() - boot) / 3600, 1)
    except Exception:  # noqa: BLE001
        pass
    return info


def _count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def public_job_state(js):
    """`ok`, `ko` or `paused` for the public status, None for a job that has not finished a run yet. `ok`: the last
    run ended with 0; `paused`: the guard's sentinel stopped it (by design: the other service comes first; the job
    resumes at its next run); `ko` otherwise."""
    if not isinstance(js, dict) or not isinstance(js.get("last_rc"), int) or isinstance(js.get("last_rc"), bool):
        return None
    return "ok" if js["last_rc"] == 0 else "paused" if js.get("last_stop") == "guard" else "ko"


def note_public_state(js: dict, now: str) -> None:
    """Remember since when the job is in its public state. The probe needs it: a job stays `ko` until its next good
    run, which for a daily job is a day later, and `paused` can last as long as the guard keeps stopping it."""
    state = public_job_state(js)
    if state is not None and js.get("public_state") != state:
        js["public_state"], js["public_since"] = state, now


def public_doc(tick, heartbeat, jobs_state, poi_summary, grid_summary, health, layer_summary=None,
               heritage_summary=None, app_summary=None) -> dict:
    """The PUBLIC status: times, counts and ok/ko — built from a whitelist, so nothing else can leak into it.
    A job is `ok`, `paused` or `ko` (public_job_state); `jobs_since` says, for the jobs that are not ok, since when
    (the run that put them in that state). `app_config` appears when the last run of the app config job left the file
    in place: its schema, date, the first 12 hex digits of its SHA-256 and the time those bytes were published, so
    that anyone outside can tell whether the CDN serves that very file."""
    jobs, since = {}, {}
    for jid, js in (jobs_state or {}).items():
        state = public_job_state(js)
        if state is not None and re.fullmatch(r"[a-z0-9_]{1,40}", str(jid)):
            jobs[str(jid)] = state
            stamp = js.get("public_since")
            if state != "ok" and js.get("public_state") == state and isinstance(stamp, str) and _STAMP.fullmatch(stamp):
                since[str(jid)] = stamp
    cities = {}
    for key, s in (("grid_fleet", grid_summary), ("poi_fleet", poi_summary), ("heritage_fleet", heritage_summary)):
        if isinstance(s, dict) and isinstance(s.get("baked"), int) and isinstance(s.get("total"), int):
            cities[key] = {"baked": s["baked"], "total": s["total"]}
            if key == "poi_fleet" and _count(s.get("outdated_query")):
                # the baked POI cities still on an older Overpass query: the catch-up, watched from outside
                cities[key]["outdated_query"] = s["outdated_query"]
    fleet = layer_summary.get("fleet") if isinstance(layer_summary, dict) else None
    counts = fleet.get("counts") if isinstance(fleet, dict) else None
    if isinstance(counts, dict) and _count(fleet.get("total")) and \
            all(_count(counts.get(k)) for k in ("covered", "pending", "deferred")):
        cities["layer_sources"] = {"covered": counts["covered"], "pending": counts["pending"],
                                   "deferred": counts["deferred"], "total": fleet["total"]}
    files = health.get("files") if isinstance(health, dict) else None
    if isinstance(files, dict):
        served = {k: files[k] for k in ("grid", "terrain", "poi", "heritage") if isinstance(files.get(k), int) and not isinstance(files.get(k), bool)}
        if served:
            cities["served"] = served
    doc = {"schema": PUBLIC_SCHEMA, "tick": tick, "heartbeat": heartbeat, "cities": cities, "jobs": jobs}
    if since:
        doc["jobs_since"] = since
    if isinstance(app_summary, dict) and app_summary.get("action") in ("unchanged", "published", "replaced"):
        schema, updated, sha = app_summary.get("schema"), app_summary.get("updated"), app_summary.get("sha12")
        if _count(schema) and isinstance(updated, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?", updated) \
                and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{12}", sha):
            doc["app_config"] = {"schema": schema, "updated": updated, "sha12": sha}
            if isinstance(app_summary.get("since"), str) and _STAMP.fullmatch(app_summary["since"]):
                doc["app_config"]["since"] = app_summary["since"]
    return doc


class Status:
    """Both status files; `publish()` can be called at any time (heartbeat)."""

    def __init__(self, sample: dict, th: dict, guard_problems: list):
        deployed = deployed_info()
        self.tick = now_iso()
        self.priv = {"agent": AGENT_VERSION, "tick": self.tick, "repo_sha": repo_sha(deployed), "deployed": deployed,
                     "launch": launch_info(), "host": host_info(sample),
                     "guard": {"thresholds": th, "problems": list(guard_problems), "jobs": {}},
                     "jobs": {}, "commands": [], "errors": list(guard_problems)}
        self._refresh()

    def _refresh(self):
        self.priv["fleet"] = read_json(os.path.join(STATE, "poi_fleet_summary.json"), None)
        self.priv["grid_fleet"] = read_json(os.path.join(STATE, "ghsl_fleet_summary.json"), None)
        self.priv["layer_sources"] = read_json(os.path.join(STATE, "layer_sources_summary.json"), None)
        self.priv["heritage_fleet"] = read_json(os.path.join(STATE, "heritage_fleet_summary.json"), None)
        self.priv["app_config"] = read_json(os.path.join(STATE, "app_config_summary.json"), None)
        self.priv["health"] = read_json(os.path.join(STATE, "health.json"), None)

    def publish(self):
        heartbeat = now_iso()
        self.priv["heartbeat"] = heartbeat
        self._refresh()
        write_json_atomic(PRIVATE_STATUS, self.priv)
        os.makedirs(OPS_PUB, exist_ok=True)
        write_json_atomic(PUBLIC_STATUS, public_doc(self.tick, heartbeat, self.priv["jobs"], self.priv["fleet"],
                                                    self.priv["grid_fleet"], self.priv["health"],
                                                    self.priv["layer_sources"], self.priv["heritage_fleet"],
                                                    self.priv["app_config"]))


# ------------------------------------------------------------------------------------------------- guard glue
class Guard:
    """The probe, the pageout history and the thresholds of this tick."""

    def __init__(self, th: dict):
        self.th = th
        self.probe = guard.Probe(STATE)
        self.history = guard.History(GUARD_HISTORY)

    def sample(self) -> dict:
        s = self.probe.sample()
        self.history.add(s)
        self.save()
        return s

    def gate(self, timeout_s: int):
        """(gate result, sentinel or None)."""
        s = self.probe.sample()
        result = guard.check_start(s, self.history, self.th, timeout_s)
        self.history.add(s)
        self.save()
        sentinel = guard.Sentinel(self.probe, self.th, s, self.history) if result["ok"] else None
        return result, sentinel

    def save(self):
        try:
            self.history.save()
        except OSError:
            pass


def is_heavy_command(spec: dict) -> bool:
    if "heavy" in spec:
        return bool(spec["heavy"])
    cmd = spec.get("cmd")
    return isinstance(cmd, list) and len(cmd) > 1 and cmd[1] in HEAVY_SCRIPTS


def run_jobs(state: dict, jobs_cfg, status: Status, deadline: float, grd: Guard) -> None:
    """Run every due, enabled job once (sequentially). `state["jobs"][id]` keeps last_run/last_rc/duration."""
    jobs_state = state.setdefault("jobs", {})
    status.priv["jobs"] = jobs_state
    if not isinstance(jobs_cfg, dict) or not isinstance(jobs_cfg.get("jobs"), list):
        status.priv["errors"].append("jobs.json unreadable or malformed — keeping the previous job states, nothing run")
        return
    for job in jobs_cfg["jobs"]:
        try:
            jid = str(job["id"])
            js = jobs_state.setdefault(jid, {})
            js["note"] = job.get("note")
            if not job.get("enabled", True):
                js["status"] = "disabled"
                continue
            every = max(1.0, float(job.get("every_minutes", 60))) * 60
            last = float(js.get("last_run_epoch", 0))
            retry_after = js.get("retry_after_epoch")
            now = time.time()
            due = now - last >= every or (isinstance(retry_after, (int, float)) and now >= retry_after)
            if not due:
                js["status"] = js.get("status") if str(js.get("status", "")).startswith("stopped by the guard") else "idle"
                js["next_run_in_min"] = round((every - (now - last)) / 60, 1)
                continue
            if now > deadline:
                js["status"] = "deferred (tick budget)"
                continue
            timeout = int(float(job.get("timeout_minutes", 55)) * 60)
            argv = resolve_cmd(job["cmd"])   # validates
            sentinel = None
            if job.get("heavy"):
                gate, sentinel = grd.gate(timeout)
                status.priv["guard"]["jobs"][jid] = gate
                if not gate["ok"]:
                    waiting = "waiting (guard): " + "; ".join(gate["reasons"])
                    if js.get("status") != waiting:
                        log(f"job {jid}: {waiting}")
                    js["status"] = waiting
                    continue
            log(f"job {jid}: start {' '.join(argv[1:]) if argv[0] == sys.executable else ' '.join(argv)}")
            js["status"] = "running"
            js["last_run"] = now_iso()
            js["last_run_epoch"] = time.time()
            js.pop("next_run_in_min", None)
            js.pop("retry_after_epoch", None)
            status.publish()
            t0 = time.time()
            job_log = os.path.join(STATE, f"job_{jid}.log")
            with open(job_log, "a") as f:
                f.write(f"\n===== {js['last_run']} start =====\n")
            rc, out = run(job["cmd"], timeout=timeout, log_path=job_log, heartbeat=status.publish, sentinel=sentinel)
            js["duration_s"] = round(time.time() - t0)
            js["last_rc"] = rc
            js["tail"] = out[-1500:]
            if sentinel is not None and sentinel.stop_reason:
                js["status"] = f"stopped by the guard: {sentinel.stop_reason}"
                js["guard_stops"] = int(js.get("guard_stops", 0)) + 1
                js["last_guard_stop"] = {"at": now_iso(), "reason": sentinel.stop_reason, "measured": sentinel.stop_sample}
                js["last_stop"] = "guard"     # public status: `paused`, not `ko`, until the job runs again
                retry = job.get("guard_retry_minutes")
                if isinstance(retry, (int, float)) and not isinstance(retry, bool) and retry > 0:
                    js["retry_after_epoch"] = time.time() + float(retry) * 60
            else:
                js["status"] = "ok" if rc == 0 else f"failed (rc {rc})"
                js.pop("last_stop", None)
            note_public_state(js, now_iso())
            if sentinel is not None:
                js["sentinel_checks"] = sentinel.checks
                grd.save()   # the sentinel's samples serve the next gate's pageout rate
            log(f"job {jid}: rc={rc} in {js['duration_s']}s" + (f" (guard: {sentinel.stop_reason})" if sentinel and sentinel.stop_reason else ""))
        except Exception as e:  # noqa: BLE001  — one malformed job never blocks the others
            msg = f"job {job.get('id', '?') if isinstance(job, dict) else '?'}: configuration error {e!r}"
            log(msg)
            status.priv["errors"].append(msg)
            if isinstance(job, dict) and "id" in job:
                jobs_state.setdefault(str(job["id"]), {})["status"] = f"config error: {e}"[:200]
        finally:
            status.publish()


# ------------------------------------------------------------------------------------------------- commands
def _move(src, dst_dir, name) -> None:
    os.makedirs(dst_dir, exist_ok=True)
    os.replace(src, os.path.join(dst_dir, name))


def run_commands(state: dict, status: Status, state_path: str, grd: Guard) -> None:
    """One-shot commands: every <state>/commands/inbox/<name>.json runs once, keyed by file name + id + nonce. It is
    recorded as done and moved to commands/done/ BEFORE it starts (at-most-once even if the tick dies). A heavy
    command that the guard does not let start stays in the inbox for the next tick."""
    done = state.setdefault("commands_done", {})
    history = state.setdefault("commands_history", [])
    status.priv["commands"] = history[-20:]
    if not os.path.isdir(COMMANDS_INBOX):
        return
    for name in sorted(os.listdir(COMMANDS_INBOX)):
        if not name.endswith(".json") or name.startswith("."):
            continue
        path = os.path.join(COMMANDS_INBOX, name)
        try:
            with open(path) as f:
                spec = json.load(f)
            if not isinstance(spec, dict) or "cmd" not in spec:
                raise ValueError("not an object with a cmd")
            resolve_cmd(spec["cmd"])
        except Exception as e:  # noqa: BLE001
            history.append({"name": name, "ran": now_iso(), "rc": -1, "output_tail": f"invalid command: {e}"})
            status.priv["errors"].append(f"command {name}: invalid ({e})")
            _move(path, COMMANDS_DONE, name + ".invalid")
            continue
        key = f"{name}#{spec.get('id', '')}#{spec.get('nonce', '')}"
        if key in done:
            _move(path, COMMANDS_DONE, name + ".repeated")
            continue
        timeout = int(float(spec.get("timeout_minutes", 30)) * 60)
        sentinel = None
        if is_heavy_command(spec):
            gate, sentinel = grd.gate(timeout)
            status.priv["guard"]["jobs"]["command:" + name] = gate
            if not gate["ok"]:
                log(f"command {name}: waiting (guard): {'; '.join(gate['reasons'])}")
                continue
        done[key] = now_iso()
        while len(done) > COMMANDS_DONE_KEEP:
            done.pop(next(iter(done)))
        _move(path, COMMANDS_DONE, name)
        write_json_atomic(state_path, state)   # recorded first: a killed tick does not re-run the command
        try:
            log(f"command {name}: start ({spec.get('note', '')})")
            t0 = time.time()
            rc, out = run(spec["cmd"], timeout=timeout, log_path=os.path.join(STATE, "job_commands.log"),
                          heartbeat=status.publish, sentinel=sentinel)
            entry = {"name": name, "id": spec.get("id"), "note": spec.get("note"), "ran": now_iso(), "rc": rc,
                     "duration_s": round(time.time() - t0), "output_tail": out[-4000:]}
            if sentinel is not None and sentinel.stop_reason:
                entry["guard_stop"] = sentinel.stop_reason
            log(f"command {name}: rc={rc} in {entry['duration_s']}s")
        except Exception as e:  # noqa: BLE001
            entry = {"name": name, "id": spec.get("id"), "ran": now_iso(), "rc": -1, "output_tail": f"error: {e!r}"}
            status.priv["errors"].append(f"command {name}: {e!r}")
        history.append(entry)
        del history[:-50]
        status.priv["commands"] = history[-20:]
        write_json_atomic(state_path, state)
        status.publish()


# ------------------------------------------------------------------------------------------------- check mode
def validate_jobs(cfg, repo=None) -> list:
    """Problems of a jobs.json document (empty list = fine)."""
    repo = repo or REPO
    if not isinstance(cfg, dict) or not isinstance(cfg.get("jobs"), list):
        return ["jobs.json: not an object with a 'jobs' list"]
    errors, seen = [], set()
    for i, job in enumerate(cfg["jobs"]):
        where = f"jobs[{i}]"
        if not isinstance(job, dict):
            errors.append(f"{where}: not an object")
            continue
        jid = job.get("id")
        if not isinstance(jid, str) or not re.fullmatch(r"[a-z0-9_]{1,40}", jid):
            errors.append(f"{where}: id must match [a-z0-9_]{{1,40}}")
        elif jid in seen:
            errors.append(f"{where}: duplicate id {jid}")
        else:
            seen.add(jid)
            where = f"job {jid}"
        try:
            resolve_cmd(job.get("cmd"))
            cmd = job["cmd"]
            if cmd[0] == "python3":
                script = cmd[1] if len(cmd) > 1 else ""
                if not script or os.path.isabs(script) or ".." in script.split("/") or not os.path.isfile(os.path.join(repo, script)):
                    errors.append(f"{where}: script {script!r} not found in the repository")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{where}: {e}")
        for key in ("every_minutes", "timeout_minutes"):
            v = job.get(key)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                errors.append(f"{where}: {key} must be a positive number")
        if "heavy" in job and not isinstance(job["heavy"], bool):
            errors.append(f"{where}: heavy must be true or false")
        if "guard_retry_minutes" in job:
            v = job["guard_retry_minutes"]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                errors.append(f"{where}: guard_retry_minutes must be a positive number")
    return errors


def app_config_problems(repo=None) -> list:
    """Problems of this copy's app_config.json (fleet/app_config.py): an invalid one must not go live, because the
    job would then publish nothing and the apps would keep reading the previous file. Invalid includes a minimum
    build above the newest released one (build_source). Imported here, not at the top: whatever happens to that
    module, a tick still runs."""
    try:
        import app_config
        doc, problems = app_config.load(os.path.join(repo or REPO, "app_config.json"))
        if not problems:
            _, problems = app_config.build_source(doc)
        return [f"app_config.json: {p}" for p in problems]
    except Exception as e:  # noqa: BLE001
        return [f"app_config.json: not checked ({e!r})"]


def controllo() -> int:
    errors, warnings = [], []
    deployed = deployed_info()
    if not deployed.get("commit"):
        warnings.append("DEPLOYED missing or without commit= (repo_sha will be 'unknown')")
    cfg = read_json(os.path.join(REPO, "jobs.json"), None)
    errors += validate_jobs(cfg)
    th, problems = guard.thresholds(cfg.get("guard") if isinstance(cfg, dict) else None)
    errors += problems
    for sub in ("agent", "fleet"):
        d = os.path.join(REPO, sub)
        for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if name.endswith(".py"):
                p = os.path.join(d, name)
                try:
                    with open(p, encoding="utf-8") as f:
                        compile(f.read(), p, "exec")
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{sub}/{name}: {e}")
    if sys.version_info < (3, 9):
        errors.append(f"python {sys.version.split()[0]} < 3.9")
    errors += app_config_problems()
    sample = guard.Probe(STATE).sample()
    for k in ("disk_free_gb", "mem_free_pct", "pageouts", "swap_used_mb", "load1"):
        if sample.get(k) is None:
            warnings.append(f"guard: {k} not measurable on this machine")
    out = {"ok": not errors, "repo": REPO, "state": STATE, "data": DATA, "repo_sha": repo_sha(deployed),
           "python": sys.version.split()[0], "jobs": [j.get("id") for j in cfg["jobs"]] if isinstance(cfg, dict) and isinstance(cfg.get("jobs"), list) else [],
           "guard": th, "measured": {k: sample.get(k) for k in ("disk_free_gb", "mem_free_pct", "swap_used_mb", "load1")},
           "errors": errors, "warnings": warnings}
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if not errors else 1


# ------------------------------------------------------------------------------------------------- tick
def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--controllo"]:
        return controllo()
    if args:
        print("usage: ops_agent.py [--controllo]", file=sys.stderr)
        return 2
    os.makedirs(STATE, exist_ok=True)
    rotate_logs()
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _on_term)
    lock = open(os.path.join(STATE, "agent.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another tick is running — exit", flush=True)
        return 0
    tick_started = time.time()
    deadline = tick_started + TICK_BUDGET_S
    state_path = os.path.join(STATE, "state.json")
    state = read_json(state_path, {})
    if not isinstance(state, dict):
        log("state.json was not an object — starting a fresh state (previous one kept as state.json.bad)")
        try:
            os.replace(state_path, state_path + ".bad")
        except OSError:
            pass
        state = {}
    state["tick_started"] = now_iso()
    jobs_cfg = read_json(os.path.join(REPO, "jobs.json"), None)
    th, problems = guard.thresholds(jobs_cfg.get("guard") if isinstance(jobs_cfg, dict) else None)
    grd = Guard(th)
    sample = grd.sample()
    status = Status(sample, th, problems)
    status.priv["jobs"] = state.setdefault("jobs", {})
    status.publish()   # early heartbeat even if a job then runs for 50 minutes
    cleanup_legacy_public()
    try:
        freed = free_layer_transients(sample, th)
    except Exception as e:  # noqa: BLE001
        freed = {"at": now_iso(), "error": repr(e)[:200]}
    if freed:
        state["layer_transients"] = freed
        log(f"layer sources transient files below the start threshold: {freed}")
    status.priv["layer_transients"] = state.get("layer_transients")
    try:
        run_commands(state, status, state_path, grd)
        write_json_atomic(state_path, state)
        run_jobs(state, jobs_cfg, status, deadline, grd)
    except Exception as e:  # noqa: BLE001
        log(f"tick error: {e!r}")
        status.priv["errors"].append(f"tick error: {e!r}")
    state["tick_finished"] = now_iso()
    write_json_atomic(state_path, state)
    status.priv["tick_finished"] = state["tick_finished"]
    status.priv["tick_duration_s"] = round(time.time() - tick_started)
    status.publish()
    return 0


if __name__ == "__main__":
    sys.exit(main())
