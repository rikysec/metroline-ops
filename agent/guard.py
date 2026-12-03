#!/usr/bin/env python3
"""
guard.py — start gate and sentinel for the heavy data jobs (grid_fleet, poi_fleet, layer_sources) on a shared Mac.

The data host also runs another production service, whose own guard wants >= 30 GB of free disk and whose nightly
backup and graph rebuild run between 03:15 and 06:30 local time. The data jobs must never be the reason that
service slows down or runs out of disk (design: PIANO §10.11 of the Metroline account project).

START GATE — checked right before a heavy job starts. A job that does not pass waits for the next tick (10 minutes);
it is not recorded as run.
  - free disk >= 38 GB on the volume of the data folders;
  - system-wide free memory >= 25 % (`memory_pressure -Q`);
  - pageouts slower than 1 MiB per minute (`vm_stat`, compared with a sample kept from an earlier tick: the newest
    sample at least 5 and at most 30 minutes old; without one the job waits for the next tick). A rate, not "none at
    all": on a shared 16 GB Mac in daily use the kernel pages out a few KB now and then with most of the memory free
    (3 Dec 2026: 14 pages, 56 KB, in 10 minutes at 72 % free), and an all-or-nothing rule kept every heavy job waiting;
  - 1-minute load average < 8;
  - the job's whole window (now .. now + its timeout) stays outside 03:15-06:30 local time.
  Swap USED is not a gate: on macOS it does not shrink after a peak of the other service, and an absolute threshold
  would park the jobs until the next reboot, which with FileVault needs someone at the keyboard.

SENTINEL — every 30 s while a heavy job runs. Any hit stops the job (SIGTERM to its process group, SIGKILL 30 s
later); the fleets resume per city, so a stop loses at most the city in progress.
  - swap used grew by more than 256 MB since the job started;
  - pageouts faster than 16 MiB per minute;
  - free memory below 15 %;
  - free disk below 36 GB.

The disk thresholds are ordered on purpose: the background jobs stop at 36 GB, the Metroline API refuses player
writes at 33 GB, the other service's guard sits at 30 GB.

A measurement that cannot be read blocks a START (fail closed, with the reason) but never stops a running job on its
own. Every threshold can be tuned in jobs.json ("guard": {...}) and is deployed with the code. Standard library only,
Python >= 3.9; macOS tools by absolute path; tests pass a fake runner.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta

DEFAULTS = {
    "disk_start_gb": 38.0,           # start only with at least this much free disk
    "disk_stop_gb": 36.0,            # sentinel: stop below this
    "mem_free_start_pct": 25.0,      # start only with at least this much free memory (memory_pressure)
    "mem_free_stop_pct": 15.0,       # sentinel: stop below this
    "load_max": 8.0,                 # start only with a 1-minute load average below this
    "pageout_quiet_s": 300,          # the start rate is measured against a sample at least this old ...
    "pageout_ref_max_age_s": 1800,   # ... and at most this old
    "pageout_start_mib_per_min": 1.0,  # start only with pageouts slower than this over that window
    "swap_growth_stop_mb": 256.0,    # sentinel: stop when swap used grew this much since the start
    "pageout_stop_mib_per_min": 16.0,  # sentinel: stop when pageouts run faster than this
    "quiet_start": "03:15",          # the other service's night window (local time): no heavy job inside it
    "quiet_end": "06:30",
    "sentinel_interval_s": 30,
    "kill_grace_s": 30,              # SIGTERM, then SIGKILL after this long
}
HISTORY_MAX = 120                    # pageout samples kept (at most one a minute: two hours)
HISTORY_MIN_GAP_S = 50

MEMORY_PRESSURE = "/usr/bin/memory_pressure"
VM_STAT = "/usr/bin/vm_stat"
SYSCTL = "/usr/sbin/sysctl"
TOOL_ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C", "LC_ALL": "C"}


# ------------------------------------------------------------------------------------------------- thresholds
def _hhmm(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value) is not None


def thresholds(overrides=None):
    """DEFAULTS with the valid overrides of jobs.json applied. Returns (thresholds, problems)."""
    th = dict(DEFAULTS)
    problems = []
    if overrides is None:
        return th, problems
    if not isinstance(overrides, dict):
        return th, ["guard: not an object, defaults kept"]
    for key, value in overrides.items():
        if key.startswith("_"):
            continue
        if key not in DEFAULTS:
            problems.append(f"guard: unknown key {key!r} ignored")
            continue
        if key in ("quiet_start", "quiet_end"):
            if _hhmm(value):
                th[key] = value
            else:
                problems.append(f"guard: {key} must be HH:MM, default kept")
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            problems.append(f"guard: {key} must be a positive number, default kept")
            continue
        th[key] = float(value) if isinstance(DEFAULTS[key], float) else int(value)
    if th["disk_stop_gb"] > th["disk_start_gb"]:
        problems.append("guard: disk_stop_gb above disk_start_gb, disk defaults kept")
        th["disk_start_gb"], th["disk_stop_gb"] = DEFAULTS["disk_start_gb"], DEFAULTS["disk_stop_gb"]
    if th["mem_free_stop_pct"] > th["mem_free_start_pct"]:
        problems.append("guard: mem_free_stop_pct above mem_free_start_pct, memory defaults kept")
        th["mem_free_start_pct"], th["mem_free_stop_pct"] = DEFAULTS["mem_free_start_pct"], DEFAULTS["mem_free_stop_pct"]
    if th["pageout_start_mib_per_min"] > th["pageout_stop_mib_per_min"]:
        problems.append("guard: pageout_start_mib_per_min above pageout_stop_mib_per_min, pageout defaults kept")
        th["pageout_start_mib_per_min"] = DEFAULTS["pageout_start_mib_per_min"]
        th["pageout_stop_mib_per_min"] = DEFAULTS["pageout_stop_mib_per_min"]
    if th["pageout_quiet_s"] > th["pageout_ref_max_age_s"]:
        problems.append("guard: pageout_quiet_s above pageout_ref_max_age_s, pageout window defaults kept")
        th["pageout_quiet_s"], th["pageout_ref_max_age_s"] = DEFAULTS["pageout_quiet_s"], DEFAULTS["pageout_ref_max_age_s"]
    return th, problems


# ------------------------------------------------------------------------------------------------- parsers
def parse_memory_pressure(text):
    """'System-wide memory free percentage: 63%' → 63.0 (None if absent)."""
    m = re.search(r"memory free percentage:\s*(\d+(?:\.\d+)?)\s*%", text or "")
    return float(m.group(1)) if m else None


def parse_vm_stat(text):
    """(pageouts, page size in bytes) from `vm_stat`; None for what is missing."""
    text = text or ""
    size = re.search(r"page size of (\d+) bytes", text)
    outs = re.search(r"^\s*Pageouts:\s+(\d+)\.?\s*$", text, re.M)
    return (int(outs.group(1)) if outs else None), (int(size.group(1)) if size else None)


def parse_swapusage(text):
    """'total = 2048.00M  used = 1117.25M  free = 930.75M  (encrypted)' → used in MB (1117.25); G suffix scaled."""
    m = re.search(r"used\s*=\s*(\d+(?:\.\d+)?)([KMG])", text or "")
    if not m:
        return None
    value, unit = float(m.group(1)), m.group(2)
    return value * {"K": 1 / 1024, "M": 1.0, "G": 1024.0}[unit]


# ------------------------------------------------------------------------------------------------- probe
def run_tool(argv, timeout=10):
    """stdout of a system tool, or None (missing tool, error, timeout). Never raises."""
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=timeout,
                           env=TOOL_ENV)
        return p.stdout if p.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


def existing_ancestor(path):
    """The path itself or its nearest existing parent (the volume is what counts for the free disk)."""
    path = os.path.abspath(path)
    while not os.path.exists(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    return path


class Probe:
    """Reads the machine. `runner(argv) -> stdout or None`, `disk(path) -> free bytes`, `loadavg() -> (1, 5, 15)` and
    `clock() -> epoch seconds` are injectable for tests."""

    def __init__(self, disk_path, runner=run_tool, disk=None, loadavg=os.getloadavg, clock=time.time):
        self.disk_path = disk_path
        self.runner = runner
        self.disk = disk or (lambda p: shutil.disk_usage(existing_ancestor(p)).free)
        self.loadavg = loadavg
        self.clock = clock

    def sample(self) -> dict:
        s = {"t": self.clock(), "disk_free_gb": None, "mem_free_pct": None, "pageouts": None, "page_size": None,
             "swap_used_mb": None, "load1": None}
        try:
            s["disk_free_gb"] = round(self.disk(self.disk_path) / 1e9, 2)
        except Exception:  # noqa: BLE001
            pass
        s["mem_free_pct"] = parse_memory_pressure(self.runner([MEMORY_PRESSURE, "-Q"]))
        s["pageouts"], s["page_size"] = parse_vm_stat(self.runner([VM_STAT]))
        s["swap_used_mb"] = parse_swapusage(self.runner([SYSCTL, "-n", "vm.swapusage"]))
        try:
            s["load1"] = round(float(self.loadavg()[0]), 2)
        except Exception:  # noqa: BLE001
            pass
        return s


# ------------------------------------------------------------------------------------------------- history
class History:
    """Pageout samples kept between ticks (private state), for the start gate's pageout rate."""

    def __init__(self, path):
        self.path = path
        self.samples = []
        try:
            with open(path) as f:
                doc = json.load(f)
            if isinstance(doc, dict) and isinstance(doc.get("samples"), list):
                self.samples = [x for x in doc["samples"] if isinstance(x, dict)
                                and isinstance(x.get("t"), (int, float)) and isinstance(x.get("pageouts"), int)]
        except Exception:  # noqa: BLE001
            self.samples = []

    def add(self, sample) -> None:
        if not isinstance(sample.get("pageouts"), int):
            return
        if self.samples and sample["t"] - self.samples[-1]["t"] < HISTORY_MIN_GAP_S:
            return
        if self.samples and sample["t"] < self.samples[-1]["t"]:
            self.samples = []   # the clock went back: start over
        self.samples.append({"t": round(sample["t"], 1), "pageouts": sample["pageouts"]})
        del self.samples[:-HISTORY_MAX]

    def reference(self, now, th):
        """The newest sample between pageout_quiet_s and pageout_ref_max_age_s old, or None."""
        for x in reversed(self.samples):
            age = now - x["t"]
            if th["pageout_quiet_s"] <= age <= th["pageout_ref_max_age_s"]:
                return x
        return None

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"samples": self.samples}, f)
        os.replace(tmp, self.path)


# ------------------------------------------------------------------------------------------------- start gate
def _at(day, hhmm):
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m)


def overlaps_quiet_window(start, duration_s, th) -> bool:
    """True when [start, start + duration] touches the night window of any day (local, naive datetimes)."""
    end = start + timedelta(seconds=max(0, duration_s))
    day = start.date() - timedelta(days=1)
    while day <= end.date():
        w0, w1 = _at(day, th["quiet_start"]), _at(day, th["quiet_end"])
        if w1 <= w0:
            w1 += timedelta(days=1)   # a window across midnight
        if start < w1 and end > w0:
            return True
        day += timedelta(days=1)
    return False


def check_start(sample, history, th, timeout_s, now_local=None) -> dict:
    """{'ok', 'reasons', 'measured', 'checked'} for one heavy job about to start."""
    reasons = []
    now_local = now_local or datetime.now()
    disk, mem, load, outs = sample.get("disk_free_gb"), sample.get("mem_free_pct"), sample.get("load1"), sample.get("pageouts")
    if disk is None:
        reasons.append("free disk not measurable")
    elif disk < th["disk_start_gb"]:
        reasons.append(f"free disk {disk:.1f} GB < {th['disk_start_gb']:g} GB")
    if mem is None:
        reasons.append("free memory not measurable (memory_pressure)")
    elif mem < th["mem_free_start_pct"]:
        reasons.append(f"free memory {mem:g}% < {th['mem_free_start_pct']:g}%")
    rate = None
    if outs is None:
        reasons.append("pageouts not measurable (vm_stat)")
    else:
        ref = history.reference(sample["t"], th)
        page = sample.get("page_size")
        if ref is None or ref["pageouts"] > outs:
            reasons.append(f"no pageout sample from {th['pageout_quiet_s'] // 60}-{th['pageout_ref_max_age_s'] // 60} "
                           "minutes ago yet: next tick")
        elif not page:
            reasons.append("page size not measurable (vm_stat)")
        else:
            minutes = (sample["t"] - ref["t"]) / 60
            rate = (outs - ref["pageouts"]) * page / 1048576 / minutes
            if rate >= th["pageout_start_mib_per_min"]:
                reasons.append(f"pageouts {rate:.2f} MiB/min over the last {round(minutes)} minutes "
                               f"(>= {th['pageout_start_mib_per_min']:g} MiB/min)")
    if load is None:
        reasons.append("load average not measurable")
    elif load >= th["load_max"]:
        reasons.append(f"load {load:g} >= {th['load_max']:g}")
    if overlaps_quiet_window(now_local, timeout_s, th):
        reasons.append(f"window {th['quiet_start']}-{th['quiet_end']} (the job could still run then)")
    measured = {k: sample.get(k) for k in ("disk_free_gb", "mem_free_pct", "swap_used_mb", "load1", "pageouts")}
    measured["pageout_mib_per_min"] = round(rate, 4) if rate is not None else None
    return {"ok": not reasons, "reasons": reasons, "measured": measured,
            "checked": datetime.fromtimestamp(sample["t"]).strftime("%Y-%m-%dT%H:%M:%S")}


# ------------------------------------------------------------------------------------------------- sentinel
class Sentinel:
    """Watches one running heavy job. `check()` returns a stop reason (and remembers it) or None."""

    def __init__(self, probe, th, start_sample, history=None):
        self.probe = probe
        self.th = th
        self.start = start_sample
        self.prev = start_sample
        self.history = history
        self.last_check = start_sample["t"]
        self.stop_reason = None
        self.stop_sample = None
        self.checks = 0

    def due(self, now=None) -> bool:
        now = self.probe.clock() if now is None else now
        return now - self.last_check >= self.th["sentinel_interval_s"]

    def check(self):
        s = self.probe.sample()
        self.checks += 1
        self.last_check = s["t"]
        th, reasons = self.th, []
        if s.get("swap_used_mb") is not None and self.start.get("swap_used_mb") is not None:
            growth = s["swap_used_mb"] - self.start["swap_used_mb"]
            if growth > th["swap_growth_stop_mb"]:
                reasons.append(f"swap grew {growth:.0f} MB since the start (> {th['swap_growth_stop_mb']:g} MB)")
        if (s.get("pageouts") is not None and self.prev.get("pageouts") is not None and s.get("page_size")
                and s["t"] > self.prev["t"] and s["pageouts"] >= self.prev["pageouts"]):
            mib = (s["pageouts"] - self.prev["pageouts"]) * s["page_size"] / 1048576
            per_min = mib * 60 / (s["t"] - self.prev["t"])
            if per_min > th["pageout_stop_mib_per_min"]:
                reasons.append(f"pageouts {per_min:.0f} MiB/min (> {th['pageout_stop_mib_per_min']:g})")
        if s.get("mem_free_pct") is not None and s["mem_free_pct"] < th["mem_free_stop_pct"]:
            reasons.append(f"free memory {s['mem_free_pct']:g}% < {th['mem_free_stop_pct']:g}%")
        if s.get("disk_free_gb") is not None and s["disk_free_gb"] < th["disk_stop_gb"]:
            reasons.append(f"free disk {s['disk_free_gb']:.1f} GB < {th['disk_stop_gb']:g} GB")
        self.prev = s
        if self.history is not None:
            self.history.add(s)
        if reasons and self.stop_reason is None:
            self.stop_reason = "; ".join(reasons)
            self.stop_sample = {k: s.get(k) for k in ("disk_free_gb", "mem_free_pct", "swap_used_mb", "load1", "pageouts")}
        return "; ".join(reasons) if reasons else None
