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
    # the rescore asked Overpass nothing, so no city records a query version: all three wait for the current query,
    # by rank, whatever their clock (beta's cached answer is of the current query, but a rescore never raises it)
    assert all("query" not in v for v in st.values())
    F = load_fleet(host, monkeypatch)
    state = json.loads((host.state / "poi_fleet.json").read_text())
    assert [c["id"] for c in F.build_queue(host.cities, state, None, 75, 35)] == ["alpha", "beta", "gamma"]
    # once they all have an answer of the current query, the refresh clock is the Overpass answer: alpha is due at
    # 80 days (oldest first), beta is not
    for v in state["cities"].values():
        v["query"] = F.poi_bake.QUERY_VERSION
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
    assert st["alpha"]["fails"] == 1 and "fails" not in st["beta"]                # a failed bake, counted in a row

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
    assert st["alpha"]["fails"] == 1      # a Wikidata failure is not counted: the answer is cached, no new query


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
    q = F.poi_bake.QUERY_VERSION     # all on the current query: the stale group alone (oldest clock first)
    state = {"cities": {
        "alpha": {"generated": older, "osmAt": older, "error": "Overpass answered a partial result twice",
                  "last_attempt": iso(now - timedelta(hours=3)), "query": q},
        "beta": {"generated": old, "osmAt": old, "query": q},
        "gamma": {"generated": older, "error": "old failure", "last_attempt": iso(now - timedelta(days=3)), "query": q}}}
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


# ------------------------------------------------------------------- the Overpass query version (catch-up of v2)
def _city(cid, rank):
    return {"id": cid, "name": cid, "country": "XX", "rank": rank, "lat": 1.0, "lon": 2.0, "radiusKm": 5,
            "bbox": [0.9, 1.9, 1.1, 2.1]}


def _ago(now, days):
    return iso(now - timedelta(days=days))


def test_the_queue_puts_the_outdated_query_between_never_baked_and_stale(host, monkeypatch):
    F = load_fleet(host, monkeypatch)
    Q = F.poi_bake.QUERY_VERSION
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cities = [_city(f"c{i}", i) for i in range(9, 0, -1)]          # listed against rank order: the sort is real
    state = {"cities": {
        "c1": {"generated": _ago(now, 100), "osmAt": _ago(now, 100), "query": Q},       # stale, current query
        "c2": {"generated": _ago(now, 5), "osmAt": _ago(now, 5)},                       # fresh, no record: outdated
        "c3": {"generated": _ago(now, 5), "query": Q - 1, "error": "partial", "last_attempt": _ago(now, 0.1)},
        "c4": {"generated": _ago(now, 120), "osmAt": _ago(now, 120), "query": Q},       # stale, older clock
        # c5: never baked
        "c6": {"generated": _ago(now, 200), "osmAt": _ago(now, 200), "query": 1},       # outdated AND stale
        "c7": {"error": "boom", "last_attempt": _ago(now, 0.1)},                        # never baked, failed today
        "c8": {"generated": _ago(now, 5), "osmAt": _ago(now, 5), "query": Q + 1},       # a newer record is current
        "c9": {"generated": _ago(now, 10), "query": str(Q)},                            # malformed: outdated
    }}
    q = [c["id"] for c in F.build_queue(cities, state, None, 90, 35)]
    # never-baked by rank (the failure last), outdated by rank (the failure last), then stale by clock
    assert q == ["c5", "c7", "c2", "c6", "c9", "c3", "c4", "c1"]
    assert len(q) == len(set(q))                                   # c6 is outdated and stale: it appears once
    assert [c["id"] for c in F.build_queue(cities, state, None, 90, 4)] == ["c5", "c7", "c2", "c6"]
    assert [c["id"] for c in F.build_queue(cities, state, "c8,c1", 90, 1)] == ["c8", "c1"]   # --only unchanged
    # a day after its failure, c3 is back at its rank within the outdated group
    state["cities"]["c3"]["last_attempt"] = _ago(now, 2)
    assert [c["id"] for c in F.build_queue(cities, state, None, 90, 35)][2:6] == ["c2", "c3", "c6", "c9"]


def _queue_before_the_query_version(cities, state, refresh_days, max_cities):
    """build_queue as it was before the query version was recorded (never-baked by rank, then stale by clock)."""
    cs = state["cities"]

    def failed_today(c):
        st = cs.get(c["id"], {})
        return 1 if st.get("error") and _days(st.get("last_attempt", "")) < 1 else 0
    never = sorted((c for c in cities if not cs.get(c["id"], {}).get("generated")),
                   key=lambda c: (failed_today(c), c.get("rank", 10**6)))

    def clock(c):
        st = cs.get(c["id"], {})
        return st.get("osmAt") or st["generated"]
    stale = sorted((c for c in cities if cs.get(c["id"], {}).get("generated") and _days(clock(c)) >= refresh_days),
                   key=lambda c: (failed_today(c), clock(c)))
    return (never + stale)[:max_cities]


def _days(stamp):
    try:
        return (datetime.now(timezone.utc) - datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
                .replace(tzinfo=timezone.utc)).days
    except ValueError:
        return 10**6


def test_the_catch_up_ends_by_itself(host, monkeypatch):
    """Once every baked city has an answer of the current query, the queue is exactly the old one."""
    import random
    F = load_fleet(host, monkeypatch)
    Q = F.poi_bake.QUERY_VERSION
    now = datetime.now(timezone.utc).replace(microsecond=0)
    rng = random.Random(28)
    cities = [_city(f"k{i:03d}", i + 1) for i in range(120)]
    rng.shuffle(cities)
    for trial in range(20):
        state = {"cities": {}}
        for c in cities:
            kind = rng.random()
            if kind < 0.15:
                continue                                                       # never baked, no entry
            st = {} if kind < 0.25 else {"generated": _ago(now, rng.randint(0, 200)), "query": Q}
            if st and rng.random() < 0.5:
                st["osmAt"] = _ago(now, rng.randint(0, 200))
            if rng.random() < 0.2:
                st.update(error="x", last_attempt=_ago(now, rng.choice((0.2, 3))))
            if rng.random() < 0.3:
                st["fails"] = rng.randint(1, 6)                                # no effect once on the current query
            state["cities"][c["id"]] = st
        for cap in (35, 500):
            want = [c["id"] for c in _queue_before_the_query_version(cities, state, 90, cap)]
            assert [c["id"] for c in F.build_queue(cities, state, None, 90, cap)] == want
    assert F.outdated_query_count(cities, state) == 0


def _fake_overpass(F, monkeypatch):
    B = F.poi_bake
    monkeypatch.setattr(B.time, "sleep", lambda s: None)
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    monkeypatch.setattr(B, "overpass_wait_for_slot", lambda *a, **k: 0.0)
    monkeypatch.setattr(B, "_overpass_dead", set())
    asked = []

    def answer(url, data=None, timeout=0, headers=None):
        asked.append(url)
        return {"elements": ELEMENTS}
    monkeypatch.setattr(B, "http_json", answer)
    return asked


def test_a_bake_records_the_query_of_its_answer_and_an_older_cached_query_is_asked_again(host, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    recent = _ago(now, 10)                                           # not stale: only the query makes them due
    for cid in ("alpha", "beta", "gamma"):
        seed(host, cid, recent)
    cached_at = _ago(now, 2)
    write_gz(host.work / "poi_beta.osm.json.gz", {"fetched": cached_at, "query": 2, "elements": ELEMENTS})
    write_gz(host.work / "poi_gamma.osm.json.gz", {"fetched": cached_at, "query": 1, "elements": ELEMENTS})
    assert host("--adopt-only").returncode == 0
    st = state_of(host)
    assert all("query" not in st[cid] for cid in ("alpha", "beta", "gamma"))     # an adoption records none
    summary = json.loads((host.state / "poi_fleet_summary.json").read_text())
    assert summary["outdated_query"] == 3 and summary["query_version"] == 2

    F = load_fleet(host, monkeypatch)
    assert F.poi_bake.QUERY_VERSION == 2
    asked = _fake_overpass(F, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["poi_fleet.py", "--cities", str(host.tmp / "cities.json"),
                                      "--overrides", str(host.tmp / "overrides.json"), "--budget-minutes", "30"])
    assert F.main() == 0
    st = state_of(host)
    # alpha: no cache, a live answer; beta: its 2-day-old answer of query 2 reused (no request); gamma: its 1-day-old
    # answer of query 1 NOT reused, asked again
    assert len(asked) == 2
    assert {cid: st[cid].get("query") for cid in st} == {"alpha": 2, "beta": 2, "gamma": 2}
    assert st["beta"]["osmAt"] == cached_at and st["gamma"]["osmAt"] > cached_at and st["alpha"]["osmAt"] > recent
    g = read_gz(host.work / "poi_gamma.osm.json.gz")
    assert g["query"] == 2 and g["fetched"] > cached_at
    summary = json.loads((host.state / "poi_fleet_summary.json").read_text())
    assert summary["outdated_query"] == 0 and "older than" not in summary["last_note"]
    assert "3 baked" in summary["last_note"]
    # caught up: nothing is due any more (the catch-up ended by itself)
    assert F.build_queue(host.cities, json.loads((host.state / "poi_fleet.json").read_text()), None, 90, 35) == []


def test_the_reuse_rule_of_a_cached_answer(host, monkeypatch):
    F = load_fleet(host, monkeypatch)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    fresh, old = _ago(now, 3), _ago(now, 20)
    assert F.osm_reuse((ELEMENTS, fresh, 2), False, False) is True
    assert F.osm_reuse((ELEMENTS, fresh, 1), False, False) is False          # older query: asked again
    assert F.osm_reuse((ELEMENTS, old, 2), False, False) is False            # past the 14 days
    assert F.osm_reuse((ELEMENTS, fresh, 2), False, True) is False           # --only asks again
    assert F.osm_reuse(None, False, False) is False
    assert F.osm_reuse((ELEMENTS, old, 1), True, False) is True              # a rescore takes any answer
    assert F.osm_reuse(None, True, False) is False
    # the bake follows the decision: ASK_OVERPASS makes it ask even with a fresh cache
    write_gz(host.work / "poi_alpha.osm.json.gz", {"fetched": fresh, "query": 1, "elements": ELEMENTS})
    asked = _fake_overpass(F, monkeypatch)
    r = F.poi_bake.bake(F.bake_city(host.cities[0]), str(host.work), [], osm_max_age_days=F.ASK_OVERPASS)
    assert len(asked) == 1 and r["osmFetched"] > fresh


def test_a_rescore_an_adoption_or_a_catalogue_rewrite_never_raises_the_query(host, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    recent = _ago(now, 10)
    for cid in ("alpha", "beta", "gamma"):
        seed(host, cid, recent, osm_fetched=recent)                    # cached answers of query 2
    p = host.work / "poi_gamma.osm.json.gz"
    write_gz(p, {"fetched": recent, "elements": ELEMENTS})            # an answer without "query": version 1
    state = {"cities": {"alpha": {"generated": recent, "osmAt": recent},             # no record
                        "beta": {"generated": recent, "osmAt": recent, "query": 1},
                        "gamma": {"generated": recent, "osmAt": recent, "query": 2}}}
    (host.state / "poi_fleet.json").write_text(json.dumps(state))
    r = host("--rescore", "--budget-minutes", "5")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "3 rescored" in r.stdout
    st = state_of(host)
    # alpha and beta were rebuilt from answers of query 2, but a rescore asked Overpass nothing; gamma's file now
    # comes from an answer of query 1 (missing = 1): its record follows it down, never up
    assert "query" not in st["alpha"] and st["beta"]["query"] == 1 and st["gamma"]["query"] == 1
    assert all(st[cid]["osmAt"] == recent for cid in st)
    summary = json.loads((host.state / "poi_fleet_summary.json").read_text())
    assert summary["outdated_query"] == 3 and "3 cities still on an Overpass query older than v2" in summary["last_note"]

    # a newer served stamp (fleet/poi_rescore.py) is adopted with the query record as it was, by every entry point
    st["gamma"]["query"] = 2
    (host.state / "poi_fleet.json").write_text(json.dumps({"cities": st}))
    newer = iso(now + timedelta(hours=1))
    cat = json.loads((host.data / "poi_cities.json").read_text())
    for e in cat["cities"]:
        e["generated"] = newer
    (host.data / "poi_cities.json").write_text(json.dumps(cat))
    for args in (("--catalogue-only",), ("--adopt-only",)):
        r = host(*args)
        assert r.returncode == 0, r.stdout + r.stderr
        after = state_of(host)
        assert all(after[cid]["generated"] == newer for cid in after)
        assert {cid: after[cid].get("query") for cid in after} == {"alpha": None, "beta": 1, "gamma": 2}
    summary = json.loads((host.state / "poi_fleet_summary.json").read_text())
    assert summary["outdated_query"] == 2


def test_the_recorded_query_rule(host, monkeypatch):
    F = load_fleet(host, monkeypatch)
    assert F.recorded_query(None, 2, False) == 2 and F.recorded_query(1, 2, False) == 2     # a bake records its answer
    assert F.recorded_query(None, 2, True) is None                                           # a rescore never raises
    assert F.recorded_query(1, 2, True) == 1 and F.recorded_query(2, 1, True) == 1 and F.recorded_query(2, 2, True) == 2
    assert F.query_outdated({}) and F.query_outdated({"query": 1}) and F.query_outdated({"query": True})
    assert not F.query_outdated({"query": F.poi_bake.QUERY_VERSION})


def test_an_outdated_city_leaves_the_catch_up_after_three_failed_bakes(host, monkeypatch):
    F = load_fleet(host, monkeypatch)
    Q = F.poi_bake.QUERY_VERSION
    assert F.CATCHUP_MAX_FAILS == 3
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cities = [_city(f"c{i}", i) for i in range(1, 7)]
    state = {"cities": {
        "c1": {"generated": _ago(now, 5), "fails": 3, "error": "partial", "last_attempt": _ago(now, 2)},   # out, fresh
        "c2": {"generated": _ago(now, 5), "fails": 2},                                  # 2 in a row: still in
        "c3": {"generated": _ago(now, 150), "osmAt": _ago(now, 150), "query": 1, "fails": 7},   # out, stale by clock
        "c4": {"generated": _ago(now, 120), "osmAt": _ago(now, 120), "query": Q, "fails": 9},   # current: stale group
        "c5": {"generated": _ago(now, 5), "fails": True},                               # malformed counts: 0
        "c6": {"generated": _ago(now, 5), "fails": "3"},
    }}
    assert [c["id"] for c in F.build_queue(cities, state, None, 90, 35)] == ["c2", "c5", "c6", "c3", "c4"]
    assert F.outdated_query_count(cities, state) == 5 and F.outdated_query_count(cities, state, waiting=True) == 2
    assert not F.in_catch_up(state["cities"]["c4"]) and F.failures_in_a_row({"fails": -1}) == 0
    assert [c["id"] for c in F.build_queue(cities, state, "c1", 90, 35)] == ["c1"]          # --only unchanged


def test_a_city_whose_current_query_keeps_failing_waits_for_its_clock(host, monkeypatch):
    """A remark twice, then a busy Overpass, then a remark: three failed bakes in a row, and the city no longer
    heads every run before the refresh; a good bake later records the query and clears the count."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    recent = _ago(now, 10)                                           # not stale: only the query makes them due
    for cid in ("alpha", "beta", "gamma"):
        seed(host, cid, recent)
    assert host("--adopt-only").returncode == 0
    F = load_fleet(host, monkeypatch)
    B = F.poi_bake
    monkeypatch.setattr(B.time, "sleep", lambda s: None)
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    monkeypatch.setattr(B, "overpass_wait_for_slot", lambda *a, **k: 0.0)
    monkeypatch.setattr(B, "_overpass_dead", set())
    mode, asked = {"v": "ok"}, []

    def answer(url, data=None, timeout=0, headers=None):
        asked.append(url)
        if mode["v"] == "busy":
            raise B.urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        if mode["v"] == "remark" or (mode["v"] == "remark-first" and len(asked) <= 2):
            return {"elements": ELEMENTS[:1], "remark": "runtime error: Query timed out"}
        return {"elements": ELEMENTS}
    monkeypatch.setattr(B, "http_json", answer)
    argv = ["poi_fleet.py", "--cities", str(host.tmp / "cities.json"), "--overrides", str(host.tmp / "overrides.json"),
            "--budget-minutes", "30"]
    monkeypatch.setattr(sys, "argv", argv)

    def run(m):
        mode["v"] = m
        del asked[:]
        assert F.main() == 0
        return state_of(host), json.loads((host.state / "poi_fleet_summary.json").read_text())
    st, _ = run("remark-first")                                      # alpha: a remark twice; beta, gamma baked
    assert st["alpha"]["fails"] == 1 and st["beta"]["query"] == st["gamma"]["query"] == 2
    st, _ = run("busy")                                              # alpha alone in the catch-up: busy, run stopped
    assert st["alpha"]["fails"] == 2 and len(asked) == 3 * len(B.OVERPASS)
    st, summary = run("remark")
    assert st["alpha"]["fails"] == 3 and "query" not in st["alpha"]
    assert summary["outdated_query"] == 1 and summary["outdated_query_waiting"] == 1
    assert "1 cities still on an Overpass query older than v2 (1 after 3 failed bakes in a row, back on the refresh " \
           "clock)" in summary["last_note"]
    # out of the catch-up: its clock is 10 days old, so nothing is due and the next run asks Overpass nothing
    st, summary = run("ok")
    assert asked == [] and "nothing due" in summary["last_note"] and st["alpha"]["fails"] == 3
    # a rescore asks nothing: its failures are not counted
    monkeypatch.setattr(B, "bake", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(sys, "argv", argv + ["--rescore"])
    assert F.main() == 0
    st = state_of(host)
    assert "boom" in st["beta"]["error"] and "fails" not in st["beta"] and st["alpha"]["fails"] == 3
    monkeypatch.undo()
    # once its clock says it is due, it is rebaked in the stale group with the current query, and the count goes
    F = load_fleet(host, monkeypatch)
    asked = _fake_overpass(F, monkeypatch)
    state = json.loads((host.state / "poi_fleet.json").read_text())
    old = _ago(now, 100)
    state["cities"]["alpha"].update(generated=old, osmAt=old)
    for cid in ("beta", "gamma"):
        state["cities"][cid].pop("error", None)
    (host.state / "poi_fleet.json").write_text(json.dumps(state))
    assert [c["id"] for c in F.build_queue(host.cities, state, None, 90, 35)] == ["alpha"]
    monkeypatch.setattr(sys, "argv", argv)
    assert F.main() == 0
    st = state_of(host)
    assert len(asked) == 1 and st["alpha"]["query"] == 2 and "fails" not in st["alpha"] and "error" not in st["alpha"]
    summary = json.loads((host.state / "poi_fleet_summary.json").read_text())
    assert summary["outdated_query"] == 0 and summary["outdated_query_waiting"] == 0
