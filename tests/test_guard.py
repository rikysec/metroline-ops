"""agent/guard.py: parsers of the macOS tools, thresholds, start gate, pageout history, night window, sentinel."""
import os
import sys
from datetime import datetime

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))
import guard  # noqa: E402

MEMORY_PRESSURE = """The system has 17179869184 (4194304 pages with a page size of 4096).

Stats:
Pages free: 101248
System-wide memory free percentage: 63%
"""
VM_STAT = """Mach Virtual Memory Statistics: (page size of 4096 bytes)
Pages free:                               25088.
Pages active:                            917011.
Pageins:                                9318442.
Pageouts:                                 12345.
Swapins:                                      0.
Swapouts:                                     0.
"""
SWAP = "total = 2048.00M  used = 1117.25M  free = 930.75M  (encrypted)"


def test_parsers():
    assert guard.parse_memory_pressure(MEMORY_PRESSURE) == 63.0
    assert guard.parse_memory_pressure("nothing here") is None
    assert guard.parse_vm_stat(VM_STAT) == (12345, 4096)
    assert guard.parse_vm_stat("Pageins: 3.\n") == (None, None)
    assert guard.parse_swapusage(SWAP) == 1117.25
    assert guard.parse_swapusage("total = 4.00G  used = 1.50G  free = 2.50G") == 1536.0
    assert guard.parse_swapusage(None) is None


def test_defaults_are_the_design_values():
    th, problems = guard.thresholds()
    assert problems == []
    assert (th["disk_start_gb"], th["disk_stop_gb"]) == (38.0, 36.0)
    assert (th["mem_free_start_pct"], th["mem_free_stop_pct"]) == (25.0, 15.0)
    assert th["load_max"] == 8.0 and th["pageout_quiet_s"] == 300 and th["pageout_ref_max_age_s"] == 1800
    assert th["pageout_start_mib_per_min"] == 1.0 and th["pageout_stop_mib_per_min"] == 16.0
    assert th["swap_growth_stop_mb"] == 256.0 and th["sentinel_interval_s"] == 30
    assert (th["quiet_start"], th["quiet_end"]) == ("03:15", "06:30")


def test_threshold_overrides_are_validated():
    th, problems = guard.thresholds({"load_max": 4, "quiet_start": "3:15", "nope": 1, "disk_start_gb": -1,
                                     "sentinel_interval_s": True, "_note": "ignored"})
    assert th["load_max"] == 4.0
    assert th["quiet_start"] == "03:15" and th["disk_start_gb"] == 38.0 and th["sentinel_interval_s"] == 30
    assert len(problems) == 4
    th, problems = guard.thresholds({"disk_stop_gb": 50})
    assert (th["disk_start_gb"], th["disk_stop_gb"]) == (38.0, 36.0) and problems
    th, problems = guard.thresholds("junk")
    assert th == guard.DEFAULTS and problems
    # the start rate never above the sentinel's stop rate, the reference window never empty
    th, problems = guard.thresholds({"pageout_start_mib_per_min": 20})
    assert (th["pageout_start_mib_per_min"], th["pageout_stop_mib_per_min"]) == (1.0, 16.0) and problems
    th, problems = guard.thresholds({"pageout_quiet_s": 3600})
    assert (th["pageout_quiet_s"], th["pageout_ref_max_age_s"]) == (300, 1800) and problems
    th, problems = guard.thresholds({"pageout_start_mib_per_min": 4})
    assert th["pageout_start_mib_per_min"] == 4.0 and problems == []


class FakeRunner:
    def __init__(self, outputs):
        self.outputs = outputs
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        return self.outputs.get(argv[0])


def test_probe_reads_the_tools_by_absolute_path():
    runner = FakeRunner({guard.MEMORY_PRESSURE: MEMORY_PRESSURE, guard.VM_STAT: VM_STAT, guard.SYSCTL: SWAP})
    p = guard.Probe("/x", runner=runner, disk=lambda path: 40.5e9, loadavg=lambda: (2.5, 1, 1), clock=lambda: 1000.0)
    s = p.sample()
    assert s == {"t": 1000.0, "disk_free_gb": 40.5, "mem_free_pct": 63.0, "pageouts": 12345, "page_size": 4096,
                 "swap_used_mb": 1117.25, "load1": 2.5}
    assert [c[0] for c in runner.calls] == [guard.MEMORY_PRESSURE, guard.VM_STAT, guard.SYSCTL]
    assert all(os.path.isabs(c[0]) for c in runner.calls)
    # a tool that fails leaves None, never an exception
    s = guard.Probe("/x", runner=FakeRunner({}), disk=lambda path: 1 / 0, loadavg=lambda: 1 / 0).sample()
    assert [s[k] for k in ("disk_free_gb", "mem_free_pct", "pageouts", "swap_used_mb", "load1")] == [None] * 5


def test_existing_ancestor(tmp_path):
    assert guard.existing_ancestor(str(tmp_path / "a" / "b")) == str(tmp_path)


def sample(t=10_000.0, disk=50.0, mem=40.0, outs=500, swap=1000.0, load=1.0, page=4096):
    return {"t": t, "disk_free_gb": disk, "mem_free_pct": mem, "pageouts": outs, "page_size": page,
            "swap_used_mb": swap, "load1": load}


def history_with(tmp_path, *samples):
    h = guard.History(str(tmp_path / "h.json"))
    for s in samples:
        h.add(s)
    return h


NOON = datetime(2026, 11, 24, 12, 0)


def test_start_gate_passes_and_each_rule_blocks(tmp_path):
    th, _ = guard.thresholds()
    h = history_with(tmp_path, sample(t=10_000.0 - 400, outs=500))
    ok = guard.check_start(sample(), h, th, 3600, now_local=NOON)
    assert ok["ok"] and ok["reasons"] == [] and ok["measured"]["disk_free_gb"] == 50.0
    cases = [
        (sample(disk=37.9), "free disk 37.9 GB < 38 GB"),
        (sample(mem=24), "free memory 24% < 25%"),
        (sample(load=8.0), "load 8 >= 8"),
        (sample(outs=2500), "pageouts 1.17 MiB/min over the last 7 minutes (>= 1 MiB/min)"),   # 2000 pages in 400 s
        (sample(page=None), "page size not measurable (vm_stat)"),
        (sample(disk=None), "free disk not measurable"),
        (sample(mem=None), "free memory not measurable (memory_pressure)"),
    ]
    for s, reason in cases:
        r = guard.check_start(s, h, th, 3600, now_local=NOON)
        assert not r["ok"] and r["reasons"] == [reason], r
    # swap used is NOT a gate, however high; a few pageouts are not either
    assert guard.check_start(sample(swap=1_900.0), h, th, 3600, now_local=NOON)["ok"]
    assert guard.check_start(sample(outs=501), h, th, 3600, now_local=NOON)["ok"]


def test_pageout_rate_on_both_sides_of_the_threshold(tmp_path):
    th, _ = guard.thresholds()
    h = history_with(tmp_path, sample(t=10_000.0 - 360, outs=500))      # 6 minutes ago
    # 1 MiB/min over 6 minutes = 6 MiB = 1536 pages of 4 KiB
    below = guard.check_start(sample(outs=500 + 1535), h, th, 3600, now_local=NOON)
    assert below["ok"] and below["measured"]["pageout_mib_per_min"] == pytest.approx(0.9993, abs=1e-4)
    at = guard.check_start(sample(outs=500 + 1536), h, th, 3600, now_local=NOON)
    assert not at["ok"] and at["reasons"] == ["pageouts 1.00 MiB/min over the last 6 minutes (>= 1 MiB/min)"]
    # what the server saw on 3 Dec 2026 (14 pages in 10 minutes, 72 % free memory) no longer blocks
    h = history_with(tmp_path, sample(t=10_000.0 - 600, outs=500))
    seen = guard.check_start(sample(outs=514, mem=72.0), h, th, 3600, now_local=NOON)
    assert seen["ok"] and seen["measured"]["pageout_mib_per_min"] == pytest.approx(0.0055, abs=1e-4)
    # 16 KiB pages (Apple silicon) count four times as much; the threshold comes from jobs.json
    assert not guard.check_start(sample(outs=500 + 640, page=16384), h, th, 3600, now_local=NOON)["ok"]
    strict, _ = guard.thresholds({"pageout_start_mib_per_min": 0.001})
    assert not guard.check_start(sample(outs=514), h, strict, 3600, now_local=NOON)["ok"]
    # unreadable counter: fail closed
    r = guard.check_start(sample(outs=None), h, th, 3600, now_local=NOON)
    assert not r["ok"] and r["reasons"] == ["pageouts not measurable (vm_stat)"]
    assert r["measured"]["pageout_mib_per_min"] is None


def test_pageout_reference_window(tmp_path):
    th, _ = guard.thresholds()
    # no sample at all, only a too recent one, only a too old one: wait for the next tick
    for h in (history_with(tmp_path), history_with(tmp_path, sample(t=10_000.0 - 100)),
              history_with(tmp_path, sample(t=10_000.0 - 4000))):
        r = guard.check_start(sample(), h, th, 600, now_local=NOON)
        assert not r["ok"] and "next tick" in r["reasons"][0]
    # the counter went back (reboot): no usable reference either
    h = history_with(tmp_path, sample(t=10_000.0 - 600, outs=900))
    assert "next tick" in guard.check_start(sample(outs=10), h, th, 600, now_local=NOON)["reasons"][0]
    # the NEWEST sample in range is the reference (the older one would give ~11.7 MiB/min)
    h = history_with(tmp_path, sample(t=10_000.0 - 1200, outs=0), sample(t=10_000.0 - 600, outs=60_000))
    r = guard.check_start(sample(outs=60_000), h, th, 600, now_local=NOON)
    assert r["ok"] and r["measured"]["pageout_mib_per_min"] == 0


def test_history_keeps_one_sample_a_minute_and_survives_a_tick(tmp_path):
    path = tmp_path / "state" / "guard_samples.json"
    h = guard.History(str(path))
    h.add(sample(t=1000.0))
    h.add(sample(t=1030.0))                 # too close: skipped
    h.add(sample(t=1060.0, outs=None))      # unreadable: skipped
    h.add(sample(t=1100.0))
    h.save()
    again = guard.History(str(path))
    assert [x["t"] for x in again.samples] == [1000.0, 1100.0]
    for i in range(300):
        again.add(sample(t=2000.0 + 60 * i))
    assert len(again.samples) == guard.HISTORY_MAX
    path.write_text("not json")
    assert guard.History(str(path)).samples == []


def test_night_window_covers_the_whole_job():
    th, _ = guard.thresholds()
    at = lambda h, m: datetime(2026, 11, 24, h, m)  # noqa: E731
    assert not guard.overlaps_quiet_window(at(2, 0), 58 * 60, th)          # ends 02:58
    assert guard.overlaps_quiet_window(at(2, 30), 58 * 60, th)             # would run until 03:28
    assert guard.overlaps_quiet_window(at(4, 0), 60, th)
    assert not guard.overlaps_quiet_window(at(6, 30), 55 * 60, th)        # the window has just closed
    assert guard.overlaps_quiet_window(at(23, 0), 5 * 3600, th)           # into the next night
    assert not guard.overlaps_quiet_window(at(12, 0), 3600, th)
    th2, _ = guard.thresholds({"quiet_start": "23:00", "quiet_end": "01:00"})
    assert guard.overlaps_quiet_window(at(0, 30), 60, th2)                # a window across midnight
    r = guard.check_start(sample(), history_with_ok(), th, 58 * 60, now_local=at(2, 30))
    assert not r["ok"] and r["reasons"] == ["window 03:15-06:30 (the job could still run then)"]


def history_with_ok():
    h = guard.History("/nonexistent/h.json")
    h.add(sample(t=10_000.0 - 400))
    return h


class ScriptedProbe:
    def __init__(self, samples):
        self.samples = list(samples)
        self.now = samples[0]["t"]

    def clock(self):
        return self.now

    def sample(self):
        s = self.samples.pop(0)
        self.now = s["t"]
        return s


def test_sentinel_rules():
    th, _ = guard.thresholds()
    start = sample(t=0.0, swap=1000.0, outs=0)
    probe = ScriptedProbe([start])
    sen = guard.Sentinel(probe, th, start)
    assert not sen.due(29.0) and sen.due(30.0)

    def first_reason(s):
        p = ScriptedProbe([s])
        x = guard.Sentinel(p, th, start)
        return x.check()

    assert first_reason(sample(t=30.0, swap=1256.0, outs=0)) is None                     # +256 MB: still fine
    assert first_reason(sample(t=30.0, swap=1257.0, outs=0)) == "swap grew 257 MB since the start (> 256 MB)"
    # 16 MiB/min = 4096 pages of 4 KiB per minute = 2048 in 30 s
    assert first_reason(sample(t=30.0, outs=2048)) is None
    assert first_reason(sample(t=30.0, outs=2100)) == "pageouts 16 MiB/min (> 16)"
    assert first_reason(sample(t=30.0, mem=14.0, outs=0)) == "free memory 14% < 15%"
    assert first_reason(sample(t=30.0, disk=35.9, outs=0)) == "free disk 35.9 GB < 36 GB"
    # unreadable values never stop a job on their own
    assert first_reason({"t": 30.0, "disk_free_gb": None, "mem_free_pct": None, "pageouts": None, "page_size": None,
                         "swap_used_mb": None, "load1": None}) is None
    # the first reason is kept, with the measurements
    p = ScriptedProbe([sample(t=30.0, mem=10.0, outs=0), sample(t=60.0, outs=0)])
    sen = guard.Sentinel(p, th, start)
    assert sen.check() and sen.check() is None
    assert sen.stop_reason == "free memory 10% < 15%" and sen.stop_sample["mem_free_pct"] == 10.0 and sen.checks == 2


def test_sentinel_rate_is_between_consecutive_samples():
    th, _ = guard.thresholds()
    start = sample(t=0.0, outs=0)
    p = ScriptedProbe([sample(t=30.0, outs=1000), sample(t=60.0, outs=2000), sample(t=90.0, outs=6000)])
    sen = guard.Sentinel(p, th, start)
    assert sen.check() is None and sen.check() is None      # ~8 MiB/min each time
    assert "pageouts" in sen.check()                         # 4000 pages in 30 s ≈ 31 MiB/min


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS tools")
def test_real_probe_on_macos(tmp_path):
    s = guard.Probe(str(tmp_path)).sample()
    assert s["disk_free_gb"] > 0 and 0 <= s["mem_free_pct"] <= 100 and s["pageouts"] >= 0
    assert s["page_size"] in (4096, 16384) and s["swap_used_mb"] >= 0 and s["load1"] >= 0
