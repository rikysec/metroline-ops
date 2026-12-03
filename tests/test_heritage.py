"""The heritage layer of the 1000 cities (fleet/heritage_*.py): the per-city file and its share_c3_A, the Wikidata rule
(synthetic answers, no network), the shipped seed, the job (seed publication, adoption, idempotence, the slow refresh
with a fake SPARQL client, the guards) and its place in jobs.json. Offline, standard library only."""
import gzip
import importlib
import json
import math
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "fleet"))
import heritage_bake as B  # noqa: E402
import heritage_convert as C  # noqa: E402
import heritage_layer as L  # noqa: E402

GEN = "2026-12-03T00:00:00Z"
OLD = "2026-01-01T00:00:00Z"


# ------------------------------------------------------------------------------------------------ layer
def test_share_on_grid_and_on_lattice_agree_and_count_only_tier_a():
    centre = (45.0, 9.0)
    ky = L.KY
    grid = {"originLat": 45.05, "originLon": 8.95, "dLat": -100 / ky, "dLon": 100 / (ky * math.cos(math.radians(45.0))),
            "nRows": 100, "nCols": 100}
    geo = L.grid_geometry(grid)
    assert geo and geo["nRows"] == 100
    entries = [[45.0, 9.0, 1500, "whs_core"], [45.0, 9.0, 2900, "dense"]]            # tier B must not count
    g, gb = L.share_c3_A(entries, centre, geo)
    lat, lb = L.share_c3_A(entries, centre, None)
    assert (gb, lb) == ("grid", "lattice100")
    expect = 1500 ** 2 / 3000 ** 2                                                     # disc of 1.5 km inside the 3 km one
    assert g == pytest.approx(expect, abs=0.02) and lat == pytest.approx(expect, abs=0.02)
    assert L.share_c3_A([[45.0, 9.0, 2900, "dense"]], centre)[0] == 0.0
    assert L.share_c3_A([], centre, geo)[0] == 0.0
    assert L.share_c3_A([[46.0, 9.0, 1500, "wall"]], centre)[0] == 0.0               # far away
    full = L.share_c3_A([[45.0, 9.0, 4000, "whs_site"]], centre, geo)[0]
    assert full == 1.0


def test_grid_geometry_rejects_junk():
    assert L.grid_geometry({}) is None
    assert L.grid_geometry({"originLat": 1, "originLon": 2, "dLat": 0, "dLon": 1, "nRows": 2, "nCols": 2}) is None
    assert L.grid_geometry({"originLat": 1, "originLon": 2, "dLat": -1, "dLon": float("nan"), "nRows": 2, "nCols": 2}) is None


def good_doc(**kw):
    d = L.city_doc("x", GEN, "register", [[45.0, 9.0, 500, "dense_hi"]], 0.1, "grid", L.evidence_of([[0, 0, 1, "dense_hi"]], 5, 5))
    d.update(kw)
    return d


def test_validate_city_doc_refuses_unsafe_files():
    assert L.validate_city_doc(good_doc(), "x")
    for bad in (good_doc(cityId="y"), good_doc(schemaVersion=2), good_doc(generated="2026-12-03"),
                good_doc(coverage="all"), good_doc(share_c3_A=1.5), good_doc(share_c3_A=True),
                good_doc(entries=[[45.0, 9.0, 500, "castle"]]), good_doc(entries=[[95.0, 9.0, 500, "wall"]]),
                good_doc(entries=[[45.0, 9.0, 0, "wall"]]), good_doc(entries=[[45.0, 9.0]])):
        with pytest.raises(ValueError):
            L.validate_city_doc(bad, "x")


def test_catalogue_stamp_moves_with_any_city_stamp_and_ignores_updated():
    rows = [{"id": "a", "generated": GEN}, {"id": "b", "generated": None}]
    s1 = L.catalogue_stamp(rows)
    assert s1 == L.catalogue_stamp(list(reversed(rows)))
    assert s1 != L.catalogue_stamp([rows[0], {"id": "b", "generated": GEN}])
    d1, d2 = L.catalogue_doc(rows, "t1"), L.catalogue_doc(rows, "t2")
    assert L.same_catalogue(d1, d2) and d1["baked"] == 1 and d1["total"] == 2 and d1["layer"] == L.LAYER_VERSION
    assert not L.same_catalogue(d1, L.catalogue_doc([rows[0]], "t1"))


# ------------------------------------------------------------------------------------------------ the rule
def uri(q):
    return {"type": "uri", "value": "http://www.wikidata.org/entity/" + q}


def coord(lat, lon):
    return {"type": "literal", "value": f"Point({lon} {lat})"}


def item_rows(q, lat, lon, des=(), typ=()):
    rows = [{"s": uri(q), "coord": coord(lat, lon), "d": uri(d)} for d in des]
    rows += [{"s": uri(q), "coord": coord(lat, lon), "t": uri(t)} for t in typ]
    return rows


def test_designation_weights_follow_the_frozen_label_rules():
    w = B.designation_weight
    assert w("Q1", "Grade I listed building") == 1.0 and w("Q1", "Rijksmonument") == 1.0
    assert w("Q2", "listed building") == 0.5
    assert w("Q3", "local heritage register") == 0.25 and w("Q3", "contributing property") == 0.25
    assert w("Q4", "Natura 2000 site") == 0.0 and w("Q4", "tentative list") == 0.0
    assert w("Q5", None) == 0.0                                   # no English label
    assert w(B.WHS, "World Heritage Site") == 0.0 and w(B.WHS_PART, "part of a WHS") == 0.0


def test_build_city_rule_on_synthetic_answers():
    bbox = [44.9, 8.9, 45.1, 9.1]
    wh = B.wh_from_rows([{"s": uri("Q10"), "sLabel": {"value": "Historic Centre of Testville"}, "coord": coord(45.0, 9.0)},
                         {"s": uri("Q11"), "sLabel": {"value": "Some Mine"}, "coord": coord(45.08, 9.08)},
                         {"s": uri("Q12"), "sLabel": {"value": "Elsewhere"}, "coord": coord(10.0, 10.0)}])
    area = B.area_from_rows([{"s": uri("Q10"), "a": {"value": "3140000"}}])        # 1 km radius circle
    rows = []
    for i in range(30):                                            # 30 national monuments in a cluster -> dense_hi
        rows += item_rows(f"Q{100 + i}", 45.02 + (i % 6) * 0.0005, 9.02 + (i // 6) * 0.0005, des=["Q1"])
    for i in range(3):                                             # a wall with 3 pieces -> wall
        rows += item_rows(f"Q{200 + i}", 44.92 + i * 0.001, 8.92, typ=["Q16748868"])
    rows += item_rows("Q300", 45.07, 8.93, typ=["Q15243209"])      # historic district -> hdist
    rows += item_rows("Q301", 44.95, 9.07, des=["Q2"], typ=["Q839954"])   # archaeological, designated -> arch
    rows += item_rows("Q302", 45.0, 9.0, des=[B.WHS])              # the WHS item itself: already an entry
    rows += item_rows("Q10", 45.0, 9.0, des=[B.WHS])
    rows += item_rows("Q303", 44.99, 9.01, des=[B.WHS_PART])       # part of a WHS -> whs_part
    items = B.items_from_rows(rows)
    weights = {"Q1": 1.0, "Q2": 0.5, B.WHS: 0.0, B.WHS_PART: 0.0}
    ent, ev = B.build_city(bbox, wh, area, B.ItemIndex(items).in_bbox(bbox), weights)
    classes = sorted(e[3] for e in ent)
    assert classes.count("whs_core") == 1 and classes.count("whs_site") == 1 and classes.count("whs_part") == 1
    assert classes.count("dense_hi") >= 1 and classes.count("wall") == 1 and classes.count("hdist") == 1
    assert classes.count("arch") == 1
    core = next(e for e in ent if e[3] == "whs_core")
    assert core[2] == 1000                                          # equal-area circle of 3.14 km2
    assert ev["coverage"] == "register" and ev["weighted_items"] >= 30
    # the same inputs give the same answer, whatever order the rows arrived in
    ent2, _ = B.build_city(bbox, wh, area, B.ItemIndex(B.items_from_rows(list(reversed(rows)))).in_bbox(bbox), weights)
    assert ent2 == ent
    # a city with only a World Heritage entry is whs_only; with nothing it is none (no data, not "no heritage")
    e3, ev3 = B.build_city(bbox, wh, area, [], weights)
    assert ev3["coverage"] == "whs_only" and len(e3) == 2
    e4, ev4 = B.build_city([60.0, 20.0, 60.1, 20.1], wh, area, [], weights)
    assert e4 == [] and ev4["coverage"] == "none"


# ------------------------------------------------------------------------------------------------ the shipped seed
def test_shipped_seed_covers_the_1000_cities_and_is_small():
    seed = C.load_seed()
    assert seed is not None and seed["generated"] == GEN and seed["layer"] == L.LAYER_VERSION
    with open(os.path.join(ROOT, "fleet", "cities_top1000.json")) as f:
        cities = json.load(f)["cities"]
    assert set(seed["cities"]) == {c["id"] for c in cities} and len(cities) == 1000
    assert os.path.getsize(C.SEED_PATH) < 150_000
    total, biggest, cov = 0, 0, {}
    for c in cities:
        doc = C.seed_city_doc(seed, c["id"])
        assert doc is not None, c["id"]
        n = len(L.gz_bytes(doc))
        total, biggest = total + n, max(biggest, n)
        cov[doc["coverage"]] = cov.get(doc["coverage"], 0) + 1
    assert biggest < 4096 and total < 700_000                      # a few KB per city, the dense ones included
    assert cov == {"none": 652, "register": 276, "whs_only": 72}
    box = next(c["bbox"] for c in cities if c["id"] == "roma")
    rome = C.seed_city_doc(seed, "roma", box)
    assert rome["coverage"] == "register" and 0.3 < rome["share_c3_A"] < 0.9 and rome["shareBasis"] == "grid"
    assert any(e[3] == "whs_core" for e in rome["entries"])
    assert C.seed_city_doc(seed, "unknown") is None
    text = json.dumps(seed)
    assert "UNESCO" in seed["licence"] and "CC0" in seed["licence"] and "ODbL" in seed["licence"]
    assert '"rank"' not in text and '"population"' not in text
    assert rome["format"] == "metroline-heritage/1" and rome["bbox"] == box
    assert set(rome["grid"]) == {"originLat", "originLon", "dLat", "dLon", "nRows", "nCols"} and rome["grid"]["nRows"] > 100


# ------------------------------------------------------------------------------------------------ the job
def make_seed(path, ids, generated=GEN):
    cities = {}
    for i, cid in enumerate(ids):
        entries = [[45.0 + i * 0.01, 9.0, 800, "whs_core"]] if i % 2 == 0 else []
        cities[cid] = {"coverage": "whs_only" if entries else "none", "share_c3_A": 0.2 if entries else 0.0,
                       "shareBasis": "lattice100", "entries": entries,
                       "evidence": {"items": 40 + i, "weighted": 5, "tierA": len(entries), "tierB": 0}}
    seed = {"schemaVersion": 1, "layer": L.LAYER_VERSION, "generated": generated, "source": L.SOURCE,
            "licence": L.LICENCE, "cities": cities}
    with open(path, "wb") as f:
        f.write(L.gz_bytes(seed))


@pytest.fixture
def host(tmp_path, monkeypatch):
    home = tmp_path / "mtld"
    data, state = home / "data" / "demand", home / "state"
    data.mkdir(parents=True)
    state.mkdir()
    cities = [{"id": cid, "name": cid.title(), "country": "XX", "rank": i + 1, "lat": 45.0 + i * 0.01, "lon": 9.0,
               "radiusKm": 5, "population": 100 + i, "bbox": [44.9 + i * 0.01, 8.9, 45.1 + i * 0.01, 9.1]}
              for i, cid in enumerate(["alpha", "beta", "gamma", "delta"])]
    (tmp_path / "cities.json").write_text(json.dumps({"cities": cities}))
    make_seed(tmp_path / "seed.json.gz", ["alpha", "beta", "gamma"])           # delta: no seed
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "METROLINE_HOME": str(home),
           "METROLINE_OPS_STATE": str(state), "METROLINE_DATA": str(data)}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for mod in ("heritage_fleet", "mtl_paths"):
        sys.modules.pop(mod, None)
    fleet = importlib.import_module("heritage_fleet")

    def run(*args, client=None):
        argv = ["--cities", str(tmp_path / "cities.json"), "--seed", str(tmp_path / "seed.json.gz"), *args]
        return fleet.main(argv, client_factory=(lambda **kw: client) if client else None)

    run.data, run.state, run.fleet, run.tmp, run.cities = data, state, fleet, tmp_path, cities
    run.env = env
    return run


def served(host, cid):
    return L.read_gz_json(host.data / f"heritage_{cid}.json.gz")


def catalogue(host):
    return json.loads((host.data / "heritage_cities.json").read_text())


def test_seed_publication_is_complete_idempotent_and_stamped(host):
    assert host("--seed-only") == 0
    cat = catalogue(host)
    assert cat["baked"] == 3 and cat["total"] == 4 and cat["layer"] == L.LAYER_VERSION and len(cat["stamp"]) == 12
    rows = {r["id"]: r for r in cat["cities"]}
    assert rows["alpha"]["generated"] == GEN and rows["alpha"]["coverage"] == "whs_only" and rows["alpha"]["entries"] == 1
    assert rows["delta"]["generated"] is None and rows["delta"]["coverage"] is None
    assert not (host.data / "heritage_delta.json.gz").exists()
    doc = served(host, "alpha")
    assert doc["cityId"] == "alpha" and doc["generated"] == GEN and doc["entries"][0][3] == "whs_core"
    # idempotent: nothing is rewritten, the catalogue keeps its bytes (and its `updated`)
    mt = {p.name: p.stat().st_mtime_ns for p in host.data.iterdir()}
    cat_text = (host.data / "heritage_cities.json").read_text()
    assert host("--seed-only") == 0
    assert {p.name: p.stat().st_mtime_ns for p in host.data.iterdir()} == mt
    assert (host.data / "heritage_cities.json").read_text() == cat_text
    summary = json.loads((host.state / "heritage_fleet_summary.json").read_text())
    assert summary["baked"] == 3 and summary["total"] == 4 and summary["sources"]["seed"] == 3
    # a missing served file comes back from the seed; the catalogue stamp does not move
    os.remove(host.data / "heritage_beta.json.gz")
    assert host("--seed-only") == 0
    assert served(host, "beta")["generated"] == GEN and catalogue(host)["stamp"] == cat["stamp"]


def test_a_served_file_the_state_does_not_know_is_adopted_not_overwritten(host):
    newer = good_doc(cityId="alpha", generated="2027-02-01T00:00:00Z", entries=[[45.0, 9.0, 400, "wall"]])
    (host.data / "heritage_alpha.json.gz").write_bytes(L.gz_bytes(newer))
    (host.data / "heritage_beta.json.gz").write_bytes(b"not gzip")
    assert host("--seed-only") == 0
    assert served(host, "alpha")["generated"] == "2027-02-01T00:00:00Z"
    assert served(host, "beta")["generated"] == GEN                      # unreadable: replaced from the seed
    st = json.loads((host.state / "heritage_fleet.json").read_text())["cities"]
    assert st["alpha"]["source"] == "adopted" and st["beta"]["source"] == "seed"
    assert {r["id"]: r["generated"] for r in catalogue(host)["cities"]}["alpha"] == "2027-02-01T00:00:00Z"


def test_the_catalogue_never_shrinks(host):
    assert host("--seed-only") == 0
    cat = catalogue(host)
    cat["cities"].append({"id": "omega", "generated": GEN, "coverage": "none", "entries": 0, "share_c3_A": 0.0})
    (host.data / "heritage_cities.json").write_text(json.dumps(cat))
    before = (host.data / "heritage_cities.json").read_text()
    assert host("--catalogue-only") == 3
    assert (host.data / "heritage_cities.json").read_text() == before
    assert host("--catalogue-only", "--allow-catalogue-shrink") == 0
    assert "omega" not in {r["id"] for r in catalogue(host)["cities"]}


def test_a_broken_seed_publishes_nothing_and_does_not_crash(host):
    (host.tmp / "seed.json.gz").write_bytes(b"junk")
    assert host("--seed-only") == 0
    assert catalogue(host)["baked"] == 0 and not list(host.data.glob("heritage_*.json.gz"))


# ------------------------------------------------------------------------------------------------ the refresh
class FakeWikidata:
    """Answers the five query shapes with canned bindings; counts requests like the real client."""

    def __init__(self, max_queries=20, deadline=None, box_rows=None, fail_boxes=0, refuse=False):
        self.max_queries, self.used, self.box_rows, self.fail_boxes, self.refuse = max_queries, 0, box_rows, fail_boxes, refuse
        self.queries = []

    def run(self, query, timeout=70, attempts=3):
        if self.used >= self.max_queries:
            raise B.QueryBudget("cap")
        self.used += 1
        self.queries.append(query)
        if self.refuse:
            raise B.WikidataRefused("403")
        if "wikibase:box" in query:
            if self.fail_boxes:
                self.fail_boxes -= 1
                raise B.QueryFailed("HTTP 504")
            return self.box_rows
        if "psn:P2046" in query:
            return []
        if "VALUES ?d" in query:
            return [{"d": uri("Q1"), "dl": {"value": "Grade I listed building"}}]
        if "wdt:P1435 wd:Q9259" in query:
            return [{"s": uri(f"Q{9000 + i}"), "sLabel": {"value": f"Site {i}"}, "coord": coord(10 + i * 0.01, 50.0)}
                    for i in range(600)]
        raise AssertionError(query)


def cluster_rows(lat, lon, n=30):
    rows = []
    for i in range(n):
        rows += item_rows(f"Q{500 + i}", lat + (i % 6) * 0.0005, lon + (i // 6) * 0.0005, des=["Q1"])
    return rows


def age(host, cid, stamp):
    p = host.state / "heritage_fleet.json"
    st = json.loads(p.read_text())
    st["cities"][cid]["generated"] = stamp
    p.write_text(json.dumps(st))


def test_refresh_rebuilds_due_cities_within_the_query_cap(host):
    assert host("--seed-only") == 0
    age(host, "alpha", OLD)
    age(host, "beta", OLD)
    client = FakeWikidata(box_rows=cluster_rows(45.0, 9.0))
    assert host("--refresh-days", "180", "--max-cities", "5", client=client) == 0
    kinds = [("box" if "wikibase:box" in q else "area" if "psn:P2046" in q else "labels" if "VALUES ?d" in q else "wh")
             for q in client.queries]
    assert kinds.count("box") == 1 and kinds.count("labels") == 1 and kinds.count("wh") == 1 and client.used <= 20
    a, b, g = served(host, "alpha"), served(host, "beta"), served(host, "gamma")
    assert a["generated"] > GEN and b["generated"] > GEN and g["generated"] == GEN        # gamma was not due
    assert a["coverage"] == "register" and any(e[3] == "dense_hi" for e in a["entries"])
    assert a["share_c3_A"] > 0 and a["shareBasis"] == "lattice100"
    cat = catalogue(host)
    assert {r["id"]: r["generated"] for r in cat["cities"]}["alpha"] == a["generated"]
    assert cat["stamp"] != L.catalogue_stamp([{"id": r["id"], "generated": GEN if r["generated"] else None} for r in cat["cities"]])
    summary = json.loads((host.state / "heritage_fleet_summary.json").read_text())
    assert summary["queries"] == client.used and summary["sources"]["wikidata"] == 2
    # the caches spare the next run the World Heritage and label queries
    age(host, "alpha", OLD)
    client2 = FakeWikidata(box_rows=cluster_rows(45.0, 9.0))
    assert host("--refresh-days", "180", client=client2) == 0
    assert client2.used == 1


def test_a_refresh_that_looks_like_an_outage_is_not_published(host):
    assert host("--seed-only") == 0
    p = host.state / "heritage_fleet.json"
    st = json.loads(p.read_text())
    st["cities"]["alpha"].update(generated=OLD, coverage="register", weighted=200)
    p.write_text(json.dumps(st))
    before = served(host, "alpha")
    client = FakeWikidata(box_rows=item_rows("Q700", 45.0, 9.0, des=["Q1"]))            # 1 weighted item left
    assert host("--refresh-days", "180", client=client) == 0
    assert served(host, "alpha") == before
    st = json.loads(p.read_text())["cities"]["alpha"]
    assert st["error"].startswith("suspect") and st["generated"] == OLD
    # an empty answer for the whole batch is a failure too, and the run does not loop on it
    client = FakeWikidata(box_rows=[], fail_boxes=0)
    age(host, "beta", OLD)
    assert host("--refresh-days", "180", client=client) == 0
    assert served(host, "beta")["generated"] == GEN
    # the suspect city waits 30 days, the failed one a day: nothing is due now
    client = FakeWikidata(box_rows=cluster_rows(45.0, 9.0))
    assert host("--refresh-days", "180", client=client) == 0 and client.used == 0


def test_refresh_stops_on_403_and_respects_the_cap_and_failures(host):
    assert host("--seed-only") == 0
    for cid in ("alpha", "beta", "gamma"):
        age(host, cid, OLD)
    refused = FakeWikidata(refuse=True)
    assert host("--refresh-days", "180", client=refused) == 0
    assert refused.used == 1 and served(host, "alpha")["generated"] == GEN
    assert "403" in json.loads((host.state / "heritage_fleet_summary.json").read_text())["last_note"]
    capped = FakeWikidata(max_queries=2, box_rows=cluster_rows(45.0, 9.0))
    assert host("--refresh-days", "180", client=capped) == 0
    assert capped.used == 2 and served(host, "alpha")["generated"] == GEN               # wh + area spent the cap
    # a failing batch is halved and retried; every failure is counted against the cap
    flaky = FakeWikidata(box_rows=cluster_rows(45.0, 9.0), fail_boxes=1)
    assert host("--refresh-days", "180", "--max-queries", "20", client=flaky) == 0
    assert flaky.used <= 20
    assert any(served(host, c)["generated"] > GEN for c in ("alpha", "beta", "gamma"))


def test_the_wikidata_client_counts_retries_honours_403_and_the_user_agent(monkeypatch):
    import urllib.error
    calls = []

    class Resp:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.body

    def opener(req, timeout):
        calls.append(req)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 504, "gateway", {}, None)
        return Resp(json.dumps({"results": {"bindings": [{"x": 1}]}}).encode())

    sleeps = []
    w = B.Wikidata(max_queries=5, pause_s=5, opener=opener, sleep=sleeps.append)
    assert w.run("SELECT 1") == [{"x": 1}] and w.used == 2 and sleeps
    assert calls[0].get_header("User-agent") == B.UA and "metroline" in B.UA.lower()
    assert calls[0].full_url == "https://query.wikidata.org/sparql" and calls[0].data.startswith(b"query=")

    def refuse(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 403, "no", {}, None)
    with pytest.raises(B.WikidataRefused):
        B.Wikidata(opener=refuse, sleep=lambda s: None).run("SELECT 1")
    w2 = B.Wikidata(max_queries=1, opener=opener, sleep=lambda s: None)
    calls.clear()
    with pytest.raises(B.QueryBudget):
        w2.run("SELECT 1")                                   # the one allowed request failed with 504: no retry is left
    assert w2.used == 1
    with pytest.raises(B.QueryBudget):
        w2.run("SELECT 1")


def test_box_query_has_the_round_3_shape():
    q = B.q_boxes([{"bbox": [44.9, 8.9, 45.1, 9.1]}, {"bbox": [10.0, 20.0, 10.5, 20.5]}])
    assert q.count("wikibase:box") == 2 and 'hint:optimizer "None"' in q and "label" not in q.lower()
    assert "Point(8.9000 44.9000)" in q and "Point(9.1000 45.1000)" in q and "wdt:P1435 ?d" in q
    batches = host_batches()
    assert [[c['id'] for c in b] for b in batches] == [['heavy', 'a', 'b'], ['heavy2']]


def host_batches():
    import heritage_fleet as F
    state = {"cities": {"heavy": {"items": 2800}, "a": {"items": 50}, "b": {"items": 50}, "heavy2": {"items": 2900}}}
    queue = [{"id": "heavy"}, {"id": "a"}, {"id": "b"}, {"id": "heavy2"}]
    return F.make_batches(queue, state)


# ------------------------------------------------------------------------------------------------ the converter
def test_convert_round3_files_into_a_seed(tmp_path):
    r3 = tmp_path / "r3"
    r3.mkdir()
    cities = [{"id": "alpha", "lat": 45.0, "lon": 9.0}, {"id": "beta", "lat": 46.0, "lon": 9.0}]
    (r3 / "heritage_alpha.json").write_text(json.dumps({
        "entries": [[45.0, 9.0, 1500.4, "whs_core"], [45.0, 9.0, 500, "dense"]],
        "evidence": {"coverage": "register", "items_in_bbox": 77, "weighted_items": 40, "whs_core": 1}}))
    (r3 / "heritage_beta.json").write_text(json.dumps({"entries": [], "evidence": {"coverage": "none"}}))
    seed, missing = C.convert(str(r3), cities, None, GEN)
    assert not missing and set(seed["cities"]) == {"alpha", "beta"}
    a = seed["cities"]["alpha"]
    assert a["entries"][0] == [45.0, 9.0, 1500, "whs_core"] and a["coverage"] == "register"
    assert a["shareBasis"] == "lattice100" and a["share_c3_A"] == pytest.approx(0.25, abs=0.02)
    assert a["evidence"] == {"items": 77, "weighted": 40, "tierA": 1, "tierB": 1}
    assert seed["cities"]["beta"]["share_c3_A"] == 0.0
    _, missing = C.convert(str(r3), cities + [{"id": "gamma", "lat": 0, "lon": 0}], None, GEN)
    assert missing == ["gamma"]


def test_cli_converts_and_the_job_script_runs_as_a_subprocess(tmp_path):
    out = tmp_path / "state_home"
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "METROLINE_HOME": str(out)}
    r = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "fleet", "heritage_fleet.py"), "--seed-only"], cwd=ROOT,
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    data = out / "data" / "demand"
    assert len(list(data.glob("heritage_*.json.gz"))) == 1000
    cat = json.loads((data / "heritage_cities.json").read_text())
    assert cat["baked"] == cat["total"] == 1000
    r2 = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "fleet", "heritage_fleet.py"), "--seed-only"], cwd=ROOT,
                        env=env, capture_output=True, text=True, timeout=120)
    assert r2.returncode == 0 and "unchanged" in r2.stdout
    assert "nothing due" in r2.stdout or "0 seeded" in r2.stdout or "unchanged" in r2.stdout


# ------------------------------------------------------------------------------------------------ jobs.json
def test_heritage_job_is_light_slow_and_capped():
    with open(os.path.join(ROOT, "jobs.json")) as f:
        cfg = json.load(f)
    job = {j["id"]: j for j in cfg["jobs"]}["heritage_fleet"]
    assert not job.get("heavy") and job["every_minutes"] == 1440 and job["timeout_minutes"] >= 25
    cmd = job["cmd"]
    assert cmd[:2] == ["python3", "fleet/heritage_fleet.py"]
    opts = dict(zip(cmd[2::2], cmd[3::2]))
    assert int(opts["--max-queries"]) <= 20 and int(opts["--refresh-days"]) >= 90
    assert float(opts["--budget-minutes"]) < job["timeout_minutes"]
    # slow: at the cap per day a full turn of the 1000 cities takes weeks, and one run is at most 20 SPARQL requests
    assert 1000 / int(opts["--max-cities"]) >= 60
    assert "CC0" in job["note"]
