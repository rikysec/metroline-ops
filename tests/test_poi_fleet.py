"""fleet/poi_fleet.py with the POI rules 2: long-lived caches, --rescore without Overpass, a partial answer keeps the
city due, newer served stamps (fleet/poi_rescore.py) adopted. Offline: Overpass and Wikidata are fakes, or never
reached (fixtures without Wikidata ids)."""
import gzip
import importlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def write_gz(path, obj):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(obj, f)


def read_gz(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


ELEMENTS = [{"type": "node", "id": 1, "lat": 1.0, "lon": 2.0, "tags": {"name": "Central", "railway": "station"}},
            {"type": "way", "id": 2, "bounds": {"minlat": 0.99, "minlon": 1.99, "maxlat": 0.992, "maxlon": 1.993},
             "tags": {"name": "Big Mall", "shop": "mall"}}]


@pytest.fixture
def host(tmp_path):
    home = tmp_path / "mtld"
    data, state = home / "data" / "demand", home / "state"
    work = state / "poi_work"
    data.mkdir(parents=True)
    work.mkdir(parents=True)
    cities = [{"id": cid, "name": cid.title(), "country": "XX", "rank": i + 1, "lat": 1.0, "lon": 2.0,
               "radiusKm": 5, "population": 100 + i, "bbox": [0.9, 1.9, 1.1, 2.1], "pinned": cid == "alpha"}
              for i, cid in enumerate(["alpha", "beta", "gamma"])]
    (tmp_path / "cities.json").write_text(json.dumps({"cities": cities}))
    (tmp_path / "overrides.json").write_text("[]")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "METROLINE_HOME": str(home),
           "METROLINE_OPS_STATE": str(state), "METROLINE_DATA": str(data)}

    def run(*args):
        return subprocess.run([sys.executable, "-B", os.path.join(ROOT, "fleet", "poi_fleet.py"),
                               "--cities", str(tmp_path / "cities.json"), "--overrides", str(tmp_path / "overrides.json"),
                               *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    run.data, run.state, run.work, run.env, run.cities, run.tmp = data, state, work, env, cities, tmp_path
    return run


def load_fleet(host, monkeypatch):
    for k, v in host.env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.syspath_prepend(os.path.join(ROOT, "fleet"))
    for mod in ("poi_fleet", "poi_bake", "mtl_paths"):
        sys.modules.pop(mod, None)
    return importlib.import_module("poi_fleet")


def seed(host, cid, generated, osm_fetched=None, legacy=False):
    """A served file + catalogue entry + state entry, and optionally a cached Overpass answer."""
    write_gz(host.data / f"poi_{cid}.json.gz", {"cityId": cid, "schemaVersion": 1, "generated": generated[:10],
                                                 "pois": [{"name": "old", "visitorsPerDay": 7}]})
    if osm_fetched:
        if legacy:
            p = host.work / f"poi_{cid}.osm.json"
            p.write_text(json.dumps(ELEMENTS))
            t = datetime.strptime(osm_fetched, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            os.utime(p, (t, t))
        else:
            write_gz(host.work / f"poi_{cid}.osm.json.gz", {"fetched": osm_fetched, "query": 2, "elements": ELEMENTS})


def state_of(host):
    return json.loads((host.state / "poi_fleet.json").read_text())["cities"]


def test_rescore_rebuilds_cached_cities_without_overpass_and_keeps_the_clock(host, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = iso(now - timedelta(days=80))
    seed(host, "alpha", old, osm_fetched=old, legacy=True)            # the first fleet's bare list, 80 days old
    seed(host, "beta", iso(now - timedelta(days=5)), osm_fetched=iso(now - timedelta(days=5)))
    seed(host, "gamma", old)                                          # served, but no cached answer
    r = host("--adopt-only")
    assert r.returncode == 0, r.stdout + r.stderr
    r = host("--rescore", "--budget-minutes", "5")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2 rescored" in r.stdout and "gamma" not in r.stdout.split("==", 1)[1].split("run:")[0].replace("skipped", "")
    st = state_of(host)
    assert st["alpha"]["osmAt"] == old and st["alpha"]["generated"] > old and st["alpha"]["rules"] == 2
    assert st["gamma"]["generated"] == old[:10] + "T00:00:00Z" and "osmAt" not in st["gamma"]
    doc = read_gz(host.data / "poi_alpha.json.gz")
    assert doc["rules"] == 2 and doc["osmDate"] == old[:10] and {p["name"] for p in doc["pois"]} == {"Central", "Big Mall"}
    assert read_gz(host.data / "poi_gamma.json.gz")["pois"][0]["name"] == "old"          # untouched
    # caches kept (the legacy one is still there: a rescore writes no new answer and deletes nothing)
    assert (host.work / "poi_alpha.osm.json").exists() and (host.work / "poi_beta.osm.json.gz").exists()
    cat = json.loads((host.data / "poi_cities.json").read_text())
    entry = {e["id"]: e for e in cat["cities"]}
    assert entry["alpha"]["generated"] == st["alpha"]["generated"] and entry["alpha"]["count"] == 2
    # the refresh clock is the Overpass answer: alpha is due at 80 days (oldest first), beta is not
    F = load_fleet(host, monkeypatch)
    state = json.loads((host.state / "poi_fleet.json").read_text())
    assert [c["id"] for c in F.build_queue(host.cities, state, None, 75, 35)] == ["gamma", "alpha"]


def test_a_partial_answer_publishes_nothing_and_the_city_stays_due(host, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = iso(now - timedelta(days=120))
    for cid in ("alpha", "beta", "gamma"):
        seed(host, cid, old)
    assert host("--adopt-only").returncode == 0
    before = (host.data / "poi_alpha.json.gz").read_bytes()
    F = load_fleet(host, monkeypatch)
    B = F.poi_bake
    monkeypatch.setattr(B.time, "sleep", lambda s: None)
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    monkeypatch.setattr(B, "overpass_wait_for_slot", lambda *a, **k: 0.0)
    monkeypatch.setattr(B, "_overpass_dead", set())
    asked = []

    def remark_for_alpha(url, data=None, timeout=0, headers=None):
        # the first city (alpha) gets a partial answer on both mirrors; the next ones get a clean answer
        asked.append(url)
        if len(asked) <= 2:
            return {"elements": ELEMENTS[:1], "remark": "runtime error: Query timed out"}
        return {"elements": ELEMENTS}
    monkeypatch.setattr(B, "http_json", remark_for_alpha)
    monkeypatch.setattr(sys, "argv", ["poi_fleet.py", "--cities", str(host.tmp / "cities.json"),
                                      "--overrides", str(host.tmp / "overrides.json"), "--budget-minutes", "30"])
    assert F.main() == 0
    st = state_of(host)
    assert "partial" in st["alpha"]["error"].lower() and st["alpha"]["generated"] == old[:10] + "T00:00:00Z"
    assert (host.data / "poi_alpha.json.gz").read_bytes() == before
    assert not (host.work / "poi_alpha.osm.json.gz").exists()                     # a remark is never cached
    # a remark skips the city, not the run: beta and gamma are baked with one request each
    assert len(asked) == 4 and "error" not in st["beta"] and st["beta"]["generated"] > old
    assert st["gamma"]["count"] == 2

    # Wikidata incomplete: the Overpass answer is cached, nothing is published, the city stays due
    write_gz(host.work / "poi_alpha.osm.json.gz",
             {"fetched": iso(now), "query": 2,
              "elements": [dict(ELEMENTS[0], tags={"name": "Central", "railway": "station", "wikidata": "Q1"})]})
    monkeypatch.setattr(B, "wikidata", lambda ids, **k: ({}, False))
    assert F.main() == 0
    st = state_of(host)
    assert "wikidata" in st["alpha"]["error"].lower() and st["alpha"]["generated"] == old[:10] + "T00:00:00Z"
    assert (host.data / "poi_alpha.json.gz").read_bytes() == before
    assert (host.work / "poi_alpha.osm.json.gz").exists()                          # reused by the next run


def test_a_busy_overpass_stops_the_run_after_one_city(host, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = iso(now - timedelta(days=120))
    for cid in ("alpha", "beta", "gamma"):
        seed(host, cid, old)
    assert host("--adopt-only").returncode == 0
    F = load_fleet(host, monkeypatch)
    B = F.poi_bake
    monkeypatch.setattr(B.time, "sleep", lambda s: None)
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    monkeypatch.setattr(B, "overpass_wait_for_slot", lambda *a, **k: 0.0)
    monkeypatch.setattr(B, "_overpass_dead", set())
    asked = []

    def rate_limited(url, data=None, timeout=0, headers=None):
        asked.append(url)
        raise B.urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
    monkeypatch.setattr(B, "http_json", rate_limited)
    monkeypatch.setattr(sys, "argv", ["poi_fleet.py", "--cities", str(host.tmp / "cities.json"),
                                      "--overrides", str(host.tmp / "overrides.json"), "--budget-minutes", "30"])
    assert F.main() == 0
    st = state_of(host)
    assert "unavailable" in st["alpha"]["error"] and len(asked) == 3 * len(B.OVERPASS)
    assert "last_attempt" not in st["beta"] and "last_attempt" not in st["gamma"]   # nobody else was asked
    summary = json.loads((host.state / "poi_fleet_summary.json").read_text())
    assert "overpass busy at alpha" in summary["last_note"]


def test_a_city_that_failed_today_goes_after_the_others(host, monkeypatch):
    F = load_fleet(host, monkeypatch)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old, older = iso(now - timedelta(days=100)), iso(now - timedelta(days=130))
    state = {"cities": {
        "alpha": {"generated": older, "osmAt": older, "error": "Overpass answered a partial result twice",
                  "last_attempt": iso(now - timedelta(hours=3))},
        "beta": {"generated": old, "osmAt": old},
        "gamma": {"generated": older, "error": "old failure", "last_attempt": iso(now - timedelta(days=3))}}}
    assert [c["id"] for c in F.build_queue(host.cities, state, None, 90, 35)] == ["gamma", "beta", "alpha"]
    state["cities"]["alpha"]["last_attempt"] = iso(now - timedelta(days=2))     # a day later it is first again
    assert [c["id"] for c in F.build_queue(host.cities, state, None, 90, 35)][0] == "alpha"


def test_a_bake_passes_the_city_centre_radius_and_country(host, monkeypatch):
    F = load_fleet(host, monkeypatch)
    c = dict(host.cities[0])
    assert F.bake_city(c) == {"id": "alpha", "bbox": [0.9, 1.9, 1.1, 2.1], "lat": 1.0, "lon": 2.0, "radiusKm": 5,
                              "country": "XX"}
    pinned = json.load(open(os.path.join(ROOT, "fleet", "cities_top1000.json")))["cities"]
    for c in (c for c in pinned if c.get("pinned")):                  # the 8 pinned cities: same path, radius box
        box = F.poi_bake.airport_box(F.bake_city(c))
        assert box and box[0] < c["bbox"][0] and box[2] > c["bbox"][2]


def test_reconcile_adopts_a_newer_served_stamp_and_keeps_the_clock(host, monkeypatch):
    F = load_fleet(host, monkeypatch)
    state = {"cities": {"alpha": {"generated": "2026-10-05T10:00:00Z", "count": 9, "visitorsPerDay": 90},
                        "beta": {"generated": "2026-12-20T10:00:00Z", "osmAt": "2026-12-20T10:00:00Z"}}}
    cat = {"cities": [{"id": "alpha", "generated": "2026-12-29T08:00:00Z", "count": 5, "visitorsPerDay": 50},
                      {"id": "beta", "generated": "2026-12-01T00:00:00Z", "count": 1}]}
    (host.data / "poi_cities.json").write_text(json.dumps(cat))
    assert F.reconcile_served(host.cities, state) == ["alpha"]
    a = state["cities"]["alpha"]
    assert a == {"generated": "2026-12-29T08:00:00Z", "count": 5, "visitorsPerDay": 50, "osmAt": "2026-10-05T10:00:00Z"}
    assert state["cities"]["beta"]["generated"] == "2026-12-20T10:00:00Z"


def test_overpass_answers_are_kept_longer_than_the_refresh(host, monkeypatch):
    F = load_fleet(host, monkeypatch)
    for name, days in (("poi_a.osm.json.gz", 100), ("poi_b.osm.json", 150), ("poi_c.osm.json.gz", 250), ("x.tmp", 0)):
        p = host.work / name
        p.write_text("{}")
        t = time.time() - days * 86400
        os.utime(p, (t, t))
    F.prune_osm_cache()
    assert sorted(os.listdir(host.work)) == ["poi_a.osm.json.gz", "poi_b.osm.json"]
    assert F.OSM_KEEP_DAYS > 90 and F.OSM_REUSE_DAYS == 14


def test_the_empty_catalogue_entries_carry_their_real_size():
    cities = {c["id"]: c for c in json.load(open(os.path.join(ROOT, "fleet", "cities_top1000.json")))["cities"]}
    assert cities["sahiwal"]["population"] == 57374 and cities["sahiwal"]["populationGeoNames"] == 538344
    assert cities["nowrangapur"]["population"] == 36945
    assert "populationNote" in cities["mohammadpur"] and len(cities) == 1000
