"""fleet/poi_rescore.py: the POI rules 2 applied to served files without Overpass. Offline: a served folder in the shape
of the 28 December files, Wikidata from a pre-filled row cache (or a fake _sparql), every other network call fails."""
import gzip
import json
import os
import sys
from datetime import date

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "fleet"))
import poi_bake as B  # noqa: E402
import poi_rescore as R  # noqa: E402

THIS_YEAR = date.today().year


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(B.time, "sleep", lambda s: None)
    monkeypatch.setattr(B, "DEADLINE", None)

    def no_network(*a, **k):
        raise AssertionError("network call in an offline test")
    monkeypatch.setattr(B, "http_json", no_network)
    monkeypatch.setattr(B.urllib.request, "urlopen", no_network)
    real_overpass = B.overpass
    yield
    B.overpass = real_overpass


def stmt(p, v, t=None, pr=9, r="normal", part=None):
    return {"p": p, "v": float(v), "r": r, "t": t, "pr": pr if t else None, "s": None, "e": None, "part": part}


def entry(*rows, p31=(), labels=None, closed=None, iata=None):
    m = {}
    if p31:
        m["P31"] = list(p31)
    if closed:
        m.update(closed)
    if iata:
        m["P238"] = [iata]
    return {"at": "2026-12-20", "st": list(rows), "m": m, "l": dict(labels or {})}


def poi(i, ty, name, lat, lon, v, src, qid=None, merged=1):
    return {"id": i, "type": ty, "name": name, "lat": lat, "lon": lon, "visitorsPerDay": v, "profile": B.PROFILE[ty],
            "tier": B.tier_of(v), "wikidata": qid, "source": src, "merged": merged}


BETA = {"id": "beta", "name": "Beta", "country": "RS", "lat": 44.8, "lon": 20.45, "radiusKm": 12,
        "bbox": [44.7, 20.3, 44.9, 20.6]}
TORINO = {"id": "torino", "name": "Torino", "country": "IT", "lat": 45.07, "lon": 7.68, "radiusKm": 12,
          "bbox": [44.98, 7.55, 45.15, 7.78]}
GAMMA = {"id": "gamma", "name": "Gamma", "country": "RS", "lat": 43.32, "lon": 21.9, "radiusKm": 8,
         "bbox": [43.25, 21.8, 43.4, 22.0]}

BETA_POIS = [
    poi("node/1", "rail_station", "Torino Porta Susa", 44.806919, 20.417845, 60000, "override", "Q801271"),
    poi("node/2", "rail_station", "Rakovica", 44.74, 20.44, 3000, "default", "Q2"),
    poi("node/3", "rail_station", "Novi Beograd", 44.81, 20.40, 100000, "P3872", "Q3"),
    poi("way/4", "stadium", "Rajko Mitic", 44.783, 20.465, 16000, "capacity"),
    poi("way/5", "conference", "Sava Centar", 44.808, 20.43, 1500, "default"),
    poi("way/6", "conference", "Hall B", 44.81, 20.44, 4500, "capacity"),
    poi("way/7", "airport", "Batajnica Air Base", 44.93, 20.25, 8000, "default airport (IATA, no count)"),
    poi("way/8", "airport", "Nikola Tesla International Airport", 44.82, 20.29, 30000, "P3872", "Q4"),
    poi("way/9", "airport", "Old Field Airport", 44.75, 20.35, 9000, "P3872", "Q5"),
    poi("way/10", "airport", "Smallfield Airport", 44.72, 20.5, 8000, "default airport (IATA, no count)"),
    poi("way/11", "university", "IGNOU Regional Centre", 44.80, 20.46, 32963, "students", "Q2028659"),
    poi("way/12", "university", "Network University", 44.79, 20.47, 21000, "students", "Q6"),
    poi("way/13", "university", "Agricultural Experimental Farm", 44.85, 20.55, 12000, "area 148336 m2"),
    poi("way/14", "mall", "Airport Terminal 2", 44.821, 20.291, 18000, "area 30000 m2"),
    poi("way/15", "mall", "Usce Shopping Center", 44.8155, 20.4365, 30000, "area 50000 m2"),
    poi("way/16", "mall", "Usce", 44.8156, 20.4366, 12000, "area 20000 m2"),
    poi("way/17", "hospital", "Far Hospital", 46.5, 20.45, 9000, "area 75000 m2"),
    poi("way/18", "hospital", "Clinical Centre", 44.79, 20.455, 12000, "beds", "Q7"),
    poi("way/19", "hospital", "Bolnica (u izgradnji)", 44.77, 20.45, 6000, "area 50000 m2"),
    poi("node/20", "rail_station", "Novi Beograd", 44.812, 20.401, 100000, "P3872", "Q3"),
]
GAMMA_POIS = [poi("way/1", "university", "Network University Gamma", 43.32, 21.9, 4000,
                  "students 30000 / 2 sites (network, capped 4000)", "Q6")]

ROWS = {
    "Q801271": entry(stmt("P1373", 30000, "2019-01-01"), labels={"en": "Beograd Centar", "de": "Belgrad Zentrum"}),
    "Q2": entry(stmt("P1373", 5000, "2020-01-01", part="Q20"), stmt("P1373", 2000, "2021-01-01", part="Q21")),
    "Q3": entry(stmt("P3872", 36_500_000, "2010-01-01"), stmt("P3872", 3_650_000, "2022-01-01")),
    "Q4": entry(stmt("P3872", 6_300_000, f"{THIS_YEAR - 2}-01-01"), p31=["Q644371"], iata="BEG"),
    "Q5": entry(stmt("P3872", 3_285_000, "2015-01-01"), closed={"P3999": ["2019-04-06"]}),
    "Q2028659": entry(stmt("P2196", 3_000_000, "2020-01-01"), p31=["Q3351682"]),
    "Q6": entry(stmt("P2196", 30000, "2021-01-01")),
    "Q7": entry(labels={"en": "Clinical Centre", "sr": "Klinički centar"}),
}

OVERRIDES = [
    {"city": "torino", "name": "Torino Porta Susa", "wikidata": "Q782123", "type": "rail_station", "visitorsPerDay": 60000},
    {"city": "beta", "name": "Prokop", "type": "rail_station", "lat": 44.7876, "lon": 20.4573, "visitorsPerDay": 20000},
    {"city": "beta", "name": "Nowhere Station", "visitorsPerDay": 5000},
]


def write_gz(path, obj):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(obj, f)


def read_gz(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture
def served(tmp_path):
    d = tmp_path / "demand"
    d.mkdir()
    write_gz(d / "poi_beta.json.gz", {"cityId": "beta", "generated": "2026-10-05", "schemaVersion": 1,
                                      "source": "OpenStreetMap (Overpass) + Wikidata", "pois": BETA_POIS})
    write_gz(d / "poi_gamma.json.gz", {"cityId": "gamma", "generated": "2026-12-27", "schemaVersion": 1, "rules": 2,
                                       "osmDate": "2026-12-27", "pois": GAMMA_POIS})
    cat = {"schemaVersion": 1, "updated": "2026-12-28T00:25:30Z", "baked": 2, "total": 2, "source": "x",
           "cities": [dict({k: v for k, v in c.items() if k != "bbox"}, generated="2026-10-05T10:45:11Z",
                           count=len(p), visitorsPerDay=sum(x["visitorsPerDay"] for x in p))
                      for c, p in ((BETA, BETA_POIS), (GAMMA, GAMMA_POIS))]}
    (d / "poi_cities.json").write_text(json.dumps(cat, separators=(",", ":")) + "\n")
    (tmp_path / "cities.json").write_text(json.dumps({"cities": [BETA, TORINO, GAMMA]}))
    (tmp_path / "overrides.json").write_text(json.dumps(OVERRIDES))
    cache = B.WdCache(str(tmp_path / "wd.json.gz"))
    for q, e in ROWS.items():
        cache.put(q, e)
    cache.save()
    return tmp_path


def run(served, *extra):
    return R.main(["--dir", str(served / "demand"), "--cities", str(served / "cities.json"),
                   "--overrides", str(served / "overrides.json"), "--wd-cache", str(served / "wd.json.gz"),
                   "--work", str(served / "work"), *extra])


def by_name(doc):
    out = {}
    for p in doc["pois"]:
        out.setdefault(p["name"], []).append(p)
    return out


def test_dry_run_reports_and_changes_nothing(served):
    before = {p.name: p.read_bytes() for p in (served / "demand").iterdir()}
    assert run(served, "--dry-run") == 0
    assert {p.name: p.read_bytes() for p in (served / "demand").iterdir()} == before
    rep = json.loads((served / "work" / "report.json").read_text())
    assert rep["summary"]["dryRun"] and rep["summary"]["written"] == 0
    assert rep["summary"]["skipped"] == {"gamma": "already at rules 2"}
    beta = rep["cities"]["beta"]
    assert beta["before"]["count"] == len(BETA_POIS) and beta["after"]["count"] < len(BETA_POIS)
    assert "Nowhere Station" in beta["unmatchedOverrides"]
    assert "beta:" in (served / "work" / "report.txt").read_text()
    assert not (served / "work" / "backup").exists()


def test_rules_2_applied_to_a_served_file(served):
    assert run(served) == 0
    doc = read_gz(served / "demand" / "poi_beta.json.gz")
    n = by_name(doc)
    assert doc["rules"] == 2 and doc["schemaVersion"] == 1 and doc["osmDate"] == "2026-10-05"
    # the Belgrade "Torino Porta Susa": its own label and figure, not the Torino override
    assert "Torino Porta Susa" not in n
    bc = n["Beograd Centar"][0]
    assert bc["visitorsPerDay"] == 30000 and bc["source"] == "P1373 2019" and bc["names"] == {"de": "Belgrad Zentrum"}
    # station parts summed; latest year, not MAX; the same item twice within 3 km is one place
    assert n["Rakovica"][0]["visitorsPerDay"] == 7000 and n["Rakovica"][0]["source"] == "P1373 parts 2"
    assert len(n["Novi Beograd"]) == 1 and n["Novi Beograd"][0]["visitorsPerDay"] == 10000
    # stadium at 0.09 × capacity (16 000 / 0.3 seats); conference centres need a size
    assert n["Rajko Mitic"][0]["visitorsPerDay"] == 4800 and n["Rajko Mitic"][0]["source"] == "capacity 53333"
    assert "Sava Centar" not in n and n["Hall B"][0]["visitorsPerDay"] == 4500
    # airports: an air base and a closed field out, a count by date, no international evidence → 2 000
    assert "Batajnica Air Base" not in n and "Old Field Airport" not in n
    assert n["Nikola Tesla International Airport"][0]["visitorsPerDay"] == round(6_300_000 / 365)
    assert n["Smallfield Airport"][0]["visitorsPerDay"] == 2000
    # universities: no enrolment for an open university, a network shares its students, a farm is no campus
    assert n["IGNOU Regional Centre"][0]["visitorsPerDay"] == 4000
    assert n["IGNOU Regional Centre"][0]["source"] == "default (open university)"
    assert n["Network University"][0]["visitorsPerDay"] == 4000             # 30 000 / 2 × 0.7, capped per site
    assert n["Network University"][0]["source"] == "students 30000 / 2 sites (network, capped 4000)"
    assert "Agricultural Experimental Farm" not in n
    # malls: a terminal out, the same mall twice once; far, planned places out; beds read back from rules 1
    assert "Airport Terminal 2" not in n and "Usce" not in n and n["Usce Shopping Center"][0]["visitorsPerDay"] == 30000
    assert "Far Hospital" not in n and "Bolnica (u izgradnji)" not in n
    cc = n["Clinical Centre"][0]
    assert cc["visitorsPerDay"] == 12000 and cc["source"] == "beds 2000" and "names" not in cc   # no app language
    # a positioned override added; tiers recomputed; sorted by visitors
    pk = n["Prokop"][0]
    assert pk["id"] == "override/beta-prokop" and pk["visitorsPerDay"] == 20000 and pk["source"] == "override (added)"
    assert all(p["tier"] == B.tier_of(p["visitorsPerDay"]) for p in doc["pois"])
    assert [p["visitorsPerDay"] for p in doc["pois"]] == sorted((p["visitorsPerDay"] for p in doc["pois"]), reverse=True)
    # catalogue: count, visitors and stamp of the rescored city; the other untouched
    cat = json.loads((served / "demand" / "poi_cities.json").read_text())
    e = {x["id"]: x for x in cat["cities"]}
    assert e["beta"]["count"] == len(doc["pois"]) and e["beta"]["visitorsPerDay"] == sum(p["visitorsPerDay"] for p in doc["pois"])
    assert e["beta"]["generated"] > "2026-12-28" and e["gamma"]["generated"] == "2026-10-05T10:45:11Z"
    # backups of everything rewritten
    assert sorted(os.listdir(served / "work" / "backup")) == ["poi_beta.json.gz", "poi_cities.json"]
    assert read_gz(served / "work" / "backup" / "poi_beta.json.gz")["pois"] == BETA_POIS


def test_running_twice_changes_nothing(served):
    assert run(served) == 0
    after = {p.name: p.read_bytes() for p in (served / "demand").iterdir()}
    assert run(served, "--work", str(served / "work2")) == 0
    assert {p.name: p.read_bytes() for p in (served / "demand").iterdir()} == after
    assert run(served, "--force", "--work", str(served / "work3")) == 0          # rules 2 again: same content
    assert {p.name: p.read_bytes() for p in (served / "demand").iterdir()} == after
    rep = json.loads((served / "work3" / "report.json").read_text())
    assert rep["summary"]["rescored"] == 2 and rep["summary"]["written"] == 0


def test_missing_items_are_fetched_in_batches_and_an_incomplete_answer_leaves_the_city(served, monkeypatch):
    cache = B.WdCache(str(served / "wd.json.gz"))
    del cache.rows["Q4"]
    cache.dirty = True
    cache.save()
    asked = []

    def fake_sparql(q):
        asked.append(q)
        if "SELECT ?item ?prop" in q:
            return [{"item": {"value": "http://www.wikidata.org/entity/Q4"}, "prop": {"value": "P3872"},
                     "val": {"value": "6300000"}, "rank": {"value": "http://wikiba.se/ontology#NormalRank"},
                     "pit": {"value": f"{THIS_YEAR - 2}-01-01T00:00:00Z"}, "prec": {"value": "9"}}]
        return [{"item": {"value": "http://www.wikidata.org/entity/Q4"}, "k": {"value": "P31"},
                 "v": {"value": "http://www.wikidata.org/entity/Q644371"}}]
    monkeypatch.setattr(B, "_sparql", fake_sparql)
    assert run(served, "--dry-run") == 0
    assert len(asked) == 2 and "wd:Q4 " in asked[0] and "wd:Q2 " not in asked[0]
    assert B.WdCache(str(served / "wd.json.gz")).get("Q4") is not None              # cached for the next run

    cache = B.WdCache(str(served / "wd.json.gz"))
    del cache.rows["Q4"]
    cache.dirty = True
    cache.save()

    def down(q):
        raise OSError("service unavailable")
    monkeypatch.setattr(B, "_sparql", down)
    before = (served / "demand" / "poi_beta.json.gz").read_bytes()
    assert run(served, "--work", str(served / "w2")) == 0
    assert (served / "demand" / "poi_beta.json.gz").read_bytes() == before
    rep = json.loads((served / "w2" / "report.json").read_text())
    assert rep["summary"]["skipped"]["beta"].startswith("Wikidata incomplete") and not rep["summary"]["wikidataComplete"]


def test_only_the_named_files_and_never_overpass(served, monkeypatch):
    other = served / "elsewhere"
    other.mkdir()
    write_gz(other / "poi_delta.json.gz", {"cityId": "delta", "generated": "2026-10-05", "schemaVersion": 1, "pois": []})
    f = served / "demand" / "poi_beta.json.gz"
    assert R.main([str(f), "--cities", str(served / "cities.json"), "--overrides", str(served / "overrides.json"),
                   "--wd-cache", str(served / "wd.json.gz"), "--work", str(served / "w"), "--dry-run"]) == 0
    rep = json.loads((served / "w" / "report.json").read_text())
    assert list(rep["cities"]) == ["beta"]
    with pytest.raises(RuntimeError):
        B.overpass([0, 0, 1, 1])
    with pytest.raises(SystemExit):
        R.main(["--dry-run"])


def test_restore_puts_the_files_back_with_a_new_stamp(served):
    original = (served / "demand" / "poi_beta.json.gz").read_bytes()
    assert run(served) == 0
    rescored = json.loads((served / "demand" / "poi_cities.json").read_text())
    stamp = {e["id"]: e["generated"] for e in rescored["cities"]}["beta"]
    assert run(served, "--restore", str(served / "work" / "backup"), "--work", str(served / "undo")) == 0
    assert (served / "demand" / "poi_beta.json.gz").read_bytes() == original
    cat = {e["id"]: e for e in json.loads((served / "demand" / "poi_cities.json").read_text())["cities"]}
    assert cat["beta"]["generated"] >= stamp and cat["beta"]["count"] == len(BETA_POIS)
    assert cat["beta"]["visitorsPerDay"] == sum(p["visitorsPerDay"] for p in BETA_POIS)
    assert cat["gamma"]["generated"] == "2026-10-05T10:45:11Z"
    assert read_gz(served / "undo" / "backup" / "poi_beta.json.gz")["rules"] == 2          # the undo can be undone


def test_source_strings_give_the_size_back():
    g = R.facts_from_source({"source": "capacity", "visitorsPerDay": 21000})
    assert round(g["capacity"]) == 70000
    assert R.facts_from_source({"source": "capacity 41507", "visitorsPerDay": 3736})["capacity"] == 41507
    assert R.facts_from_source({"source": "area 69197 m2", "visitorsPerDay": 8304})["area"] == 69197
    assert R.facts_from_source({"source": "area 50000 m2 (capped 4000, academy)", "visitorsPerDay": 4000})["area"] == 50000
    assert R.facts_from_source({"source": "beds", "visitorsPerDay": 15012})["beds"] == 2502
    assert R.facts_from_source({"source": "default airport (IATA, no count)", "visitorsPerDay": 8000})["iata"]
    assert R.facts_from_source({"source": "default (multi-site)", "visitorsPerDay": 4000, "merged": 1})["members"] == 3


def test_overrides_by_osm_id_and_by_item_at_any_distance_are_applied_once(served):
    """The curated SETs of the hub file: an osmId override on a served POI without an item, a matchBy-wikidata one
    that must not land on a namesake, and a positioned override whose item is already served 3 km from its point."""
    ovs = OVERRIDES + [
        {"city": "beta", "name": "Rakovica", "osmId": "node/2", "matchBy": "osmId", "visitorsPerDay": 41000},
        {"city": "beta", "name": "Novi Beograd", "wikidata": "Q99", "matchBy": "wikidata", "visitorsPerDay": 77000},
        {"city": "beta", "name": "Beograd Nikola Tesla", "wikidata": "Q4", "type": "airport", "lat": 44.85,
         "lon": 20.31, "visitorsPerDay": 15000}]
    (served / "overrides.json").write_text(json.dumps(ovs))
    assert run(served) == 0
    doc = read_gz(served / "demand" / "poi_beta.json.gz")
    by = {p["id"]: p for p in doc["pois"]}
    assert by["node/2"]["visitorsPerDay"] == 41000 and by["node/2"]["source"] == "override"
    assert by["node/3"]["visitorsPerDay"] == 10000                              # its own figure: Q99 is not it
    assert by["way/8"]["visitorsPerDay"] == 15000 and by["way/8"]["name"] == "Beograd Nikola Tesla"
    assert not any(p["id"].startswith("override/beta-beograd") for p in doc["pois"])
    rep = json.loads((served / "work" / "report.json").read_text())["cities"]["beta"]
    assert rep["unmatchedOverrides"] == ["Nowhere Station", "Novi Beograd"]
    assert run(served, "--force", "--work", str(served / "again")) == 0           # idempotent with them too
    assert json.loads((served / "again" / "report.json").read_text())["summary"]["written"] == 0
