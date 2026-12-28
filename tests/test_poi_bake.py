"""fleet/poi_bake.py rules, offline: every network call (Overpass, Wikidata, the Overpass status page) is replaced by a
fake, and the elements are tiny hand-made fixtures in the shape of an "out tags bb qt" answer."""
import gzip
import json
import os
import sys
import urllib.error
from datetime import date

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "fleet"))
import poi_bake as B  # noqa: E402


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """No sleep, no status poll, and any real HTTP call fails the test."""
    monkeypatch.setattr(B.time, "sleep", lambda s: None)
    monkeypatch.setattr(B, "overpass_wait_for_slot", lambda *a, **k: 0.0)
    monkeypatch.setattr(B, "DEADLINE", None)

    def no_network(*a, **k):
        raise AssertionError("network call in an offline test")
    monkeypatch.setattr(B, "http_json", no_network)
    monkeypatch.setattr(B.urllib.request, "urlopen", no_network)


def node(i, name, lat=45.0, lon=7.0, **tags):
    return {"type": "node", "id": i, "lat": lat, "lon": lon, "tags": dict(name=name, **tags)}


def way(i, name, s, w, n, e, **tags):
    return {"type": "way", "id": i, "bounds": {"minlat": s, "minlon": w, "maxlat": n, "maxlon": e},
            "tags": dict(name=name, **tags)}


def rel(i, name, s, w, n, e, **tags):
    d = way(i, name, s, w, n, e, **tags)
    d["type"] = "relation"
    return d


def bake_fixture(tmp_path, elements, wd=None, city=None, overrides=(), **kw):
    """Bake a city from a cached Overpass answer; Wikidata answered by `wd` ({qid: facts}) without HTTP."""
    city = dict(city or {"id": "testcity", "bbox": [44.9, 6.9, 45.2, 7.2]})
    with open(tmp_path / f"poi_{city['id']}.osm.json", "w") as f:
        json.dump(elements, f)
    B.wikidata = lambda ids, *a, **k: ({q: v for q, v in (wd or {}).items() if q in set(ids)}, True)
    r = B.bake(city, str(tmp_path), list(overrides), **kw)
    with gzip.open(r["path"], "rt") as f:
        return r, json.load(f)


@pytest.fixture(autouse=True)
def restore_wikidata():
    real = B.wikidata
    yield
    B.wikidata = real


# ------------------------------------------------------------------------------------------------ numbers (A9)
@pytest.mark.parametrize("raw,want", [
    ("60,000", 60000), ("60.000", 60000), ("60 000", 60000), ("60\u00a0000", 60000), ("60\u202f000", 60000),
    ("60'000", 60000), ("1.200.000", 1200000), ("1,234.5", 1234.5), ("1.234,5", 1234.5), ("1,5", 1.5),
    ("12.25", 12.25), ("41507 (2019)", 41507), ("28000;30000", 28000), ("45.000-50.000", 45000),
    ("ca. 5000", 5000), ("800", 800), (1200, 1200), (12.5, 12.5), ("", None), ("unknown", None), (None, None),
    (True, None),
])
def test_parse_number_reads_thousands_separators(raw, want):
    assert B.parse_number(raw) == want


def test_num_takes_the_first_key_that_parses():
    assert B.num({"capacity": "n/a", "seats": "41 507"}, "capacity", "seats") == 41507
    assert B.num({}, "beds") is None


def test_a_stadium_written_with_a_thousands_comma_is_kept(tmp_path):
    els = [way(1, "Stadio", 45.0, 7.0, 45.002, 7.003, leisure="stadium", capacity="41,507")]
    r, doc = bake_fixture(tmp_path, els)
    assert [p["name"] for p in doc["pois"]] == ["Stadio"]


# ------------------------------------------------------------------------------------------------ lifecycle (A8)
@pytest.mark.parametrize("tags,name", [
    ({"disused": "yes"}, "Old Station"), ({"construction": "yes"}, "New Station"), ({"proposed": "yes"}, "X"),
    ({"operational_status": "closed"}, "X"), ({"opening_date": "2099-01"}, "X"), ({"end_date": "2019-04-06"}, "X"),
    ({}, "DHL Newlands (Closed)"), ({}, "Embakasi (former station)"), ({}, "Former Ford City Mall"),
    ({}, "Abandoned Hawthorne Plaza"), ({}, "Infinito Open Mall (en construcción)"), ({}, "浏阳（废弃）"),
    ({}, "司赵站（已废弃）"), ({}, "汕头市中心医院(在建)"), ({}, "汕头大学东校区3期项目(规划)"), ({}, "孙村社区卫生服务中心旧址"),
    ({}, "Antigua Estación de Tranvías"), ({}, "Бывший Томский военно-медицинский институт"),
    ({}, "former Durban International Airport"), ({}, "天津市第三中心医院（东丽院区）（建设中）"),
])
def test_closed_planned_and_building_sites_are_recognised(tags, name):
    assert B.lifecycle_reason(tags, name, today=date(2026, 12, 28))


@pytest.mark.parametrize("tags,name", [
    ({}, "Клиническая Больница №7 (бывшая №17)"),                 # renamed, still open
    ({}, "(بیمارستان ساعی( شیر و خورشید سابق"),                     # "formerly Red Lion and Sun"
    ({}, "مستشفي غمرة العسكري ( الاسرائيلي سابقا) بالشرابية"),
    ({}, "The Meath Primary Care Centre (Former Meath Hospital)"),
    ({}, "ITM ANTIGUO CUM"), ({}, "邮政科学研究规划院"), ({}, "Kapalıçarşı"), ({}, "跡見学園女子大学"),
    ({"construction": "no"}, "Torino Porta Nuova"), ({"opening_date": "1864"}, "X"), ({"end_date": "2099"}, "X"),
])
def test_renamed_or_open_places_are_not_lifecycle(tags, name):
    assert B.lifecycle_reason(tags, name, today=date(2026, 12, 28)) is None


def test_the_bake_drops_lifecycle_elements(tmp_path):
    els = [node(1, "Torino Porta Nuova", railway="station"),
           node(2, "Torino Dora (former station)", railway="station"),
           node(3, "Nuova Stazione", lat=45.01, railway="station", construction="yes")]
    r, doc = bake_fixture(tmp_path, els)
    assert [p["name"] for p in doc["pois"]] == ["Torino Porta Nuova"]


# ------------------------------------------------------------------------------------------------ robustness (A14)
def test_an_overpass_remark_is_a_failure_not_a_city(monkeypatch):
    calls = []

    def fake(url, data=None, timeout=0, headers=None):
        calls.append(url)
        return {"elements": [node(1, "half", railway="station")],
                "remark": 'runtime error: Query timed out in "query" at line 3 after 61 seconds.'}
    monkeypatch.setattr(B, "http_json", fake)
    with pytest.raises(B.OverpassBusy):
        B.overpass([44.9, 6.9, 45.2, 7.2])
    assert len(calls) >= 2                                   # retried, never returned the partial list


def test_overpass_returns_the_elements_of_a_clean_answer(monkeypatch):
    monkeypatch.setattr(B, "http_json", lambda *a, **k: {"elements": [node(1, "ok", railway="station")]})
    assert [e["id"] for e in B.overpass([44.9, 6.9, 45.2, 7.2])] == [1]


def test_wikidata_reports_an_incomplete_answer(monkeypatch):
    def down(*a, **k):
        raise urllib.error.URLError("unreachable")
    monkeypatch.setattr(B, "http_json", down)
    out, complete = B.wikidata(["Q1", "Q2"])
    assert complete is False and out == {}


def test_a_partial_wikidata_answer_bakes_nothing(tmp_path):
    with open(tmp_path / "poi_testcity.osm.json", "w") as f:
        json.dump([node(1, "Torino Porta Nuova", railway="station", wikidata="Q1")], f)
    B.wikidata = lambda ids, *a, **k: ({}, False)
    with pytest.raises(B.WikidataIncomplete):
        B.bake({"id": "testcity", "bbox": [44.9, 6.9, 45.2, 7.2]}, str(tmp_path), [])
    assert not os.path.exists(tmp_path / "poi_testcity.json.gz")
