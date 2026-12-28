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


def stmt(p, v, t=None, pr=9, r="normal", e=None, part=None, s=None):
    """One Wikidata statement row as wd_parse stores it."""
    return {"p": p, "v": float(v), "r": r, "t": t, "pr": pr if t else None, "s": s, "e": e, "part": part}


def wd_entry(*rows, p31=(), labels=None, iata=None, closed=None, at="2026-12-01"):
    m = {}
    if p31:
        m["P31"] = list(p31)
    if iata:
        m["P238"] = [iata]
    if closed:
        m.update(closed)
    return {"at": at, "st": list(rows), "m": m, "l": dict(labels or {})}


def bake_fixture(tmp_path, elements, wd=None, city=None, overrides=(), **kw):
    """Bake a city from a cached Overpass answer; Wikidata answered by `wd` ({qid: wd_entry}) without HTTP."""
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
    ({}, "Bolnica (u izgradnji)"), ({}, "Stadion Miejski (w budowie)"), ({}, "Station Lelylaan (in aanbouw)"),
    ({}, "Şehir Hastanesi (inşaat halinde)"), ({}, "Nemocnice (ve výstavbě)"),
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
    monkeypatch.setattr(B, "_overpass_dead", set())
    with pytest.raises(B.OverpassIncomplete):
        B.overpass([44.9, 6.9, 45.2, 7.2])
    assert calls == B.OVERPASS                    # asked once more on the other mirror, never returned the partial list


def test_a_remark_on_the_primary_is_asked_again_on_the_mirror(monkeypatch):
    calls = []

    def fake(url, data=None, timeout=0, headers=None):
        calls.append(url)
        if url == B.OVERPASS[0]:
            return {"elements": [node(1, "half", railway="station")], "remark": "runtime error: out of memory"}
        return {"elements": [node(1, "full", railway="station"), node(2, "second", railway="station")]}
    monkeypatch.setattr(B, "http_json", fake)
    monkeypatch.setattr(B, "_overpass_dead", set())
    assert [e["id"] for e in B.overpass([44.9, 6.9, 45.2, 7.2])] == [1, 2] and calls == B.OVERPASS


def test_overpass_returns_the_elements_of_a_clean_answer(monkeypatch):
    monkeypatch.setattr(B, "http_json", lambda *a, **k: {"elements": [node(1, "ok", railway="station")]})
    assert [e["id"] for e in B.overpass([44.9, 6.9, 45.2, 7.2])] == [1]


@pytest.mark.parametrize("code", [429, 503, 504])
def test_a_busy_overpass_is_retried_on_both_mirrors_then_stops_the_run(monkeypatch, code):
    """The HTTPError branch has no answer to read: it goes on to the mirror and the back-off, then OverpassBusy (an
    UnboundLocalError here used to look like a per-city error, and the run went on hammering a server saying 429)."""
    calls, pauses = [], []

    def busy(url, data=None, timeout=0, headers=None):
        calls.append(url)
        raise urllib.error.HTTPError(url, code, "busy", {}, None)
    monkeypatch.setattr(B, "http_json", busy)
    monkeypatch.setattr(B, "_overpass_dead", set())
    monkeypatch.setattr(B.time, "sleep", pauses.append)
    with pytest.raises(B.OverpassBusy, match="3 attempts"):
        B.overpass([44.9, 6.9, 45.2, 7.2])
    assert calls == B.OVERPASS * 3 and pauses == [30, 60]


def test_a_busy_primary_falls_back_to_the_mirror(monkeypatch):
    def primary_busy(url, data=None, timeout=0, headers=None):
        if url == B.OVERPASS[0]:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        return {"elements": [node(7, "from the mirror", railway="station")]}
    monkeypatch.setattr(B, "http_json", primary_busy)
    monkeypatch.setattr(B, "_overpass_dead", set())
    assert [e["id"] for e in B.overpass([44.9, 6.9, 45.2, 7.2])] == [7]


def test_a_broken_mirror_is_not_asked_again_and_a_400_is_a_bug(monkeypatch):
    calls = []

    def fake(url, data=None, timeout=0, headers=None):
        calls.append(url)
        if url == B.OVERPASS[1]:
            raise urllib.error.HTTPError(url, 500, "broken", {}, None)
        raise urllib.error.HTTPError(url, 504, "busy", {}, None)
    monkeypatch.setattr(B, "http_json", fake)
    monkeypatch.setattr(B, "_overpass_dead", set())
    with pytest.raises(B.OverpassBusy):
        B.overpass([44.9, 6.9, 45.2, 7.2])
    assert calls == B.OVERPASS + [B.OVERPASS[0]] * 2

    def bad_query(url, data=None, timeout=0, headers=None):
        raise urllib.error.HTTPError(url, 400, "bad request", {}, None)
    monkeypatch.setattr(B, "http_json", bad_query)
    with pytest.raises(RuntimeError, match="400"):
        B.overpass([44.9, 6.9, 45.2, 7.2])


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


# ------------------------------------------------------------------------------------------------ Wikidata figures (A3)
TODAY = date(2026, 12, 28)


def test_the_latest_year_wins_not_the_largest_value():
    rows = [stmt("P2196", 44730, "2018-01-01", r="preferred"), stmt("P2196", 50481, "2025-01-01")]
    assert B.pick_figure(rows, "P2196", TODAY)[:2] == (50481, 2025)


def test_deprecated_and_ended_statements_are_not_used():
    rows = [stmt("P1083", 120000, e="1990-01-01"), stmt("P1083", 71200), stmt("P1083", 67052),
            stmt("P1083", 999999, r="deprecated")]
    assert B.pick_figure(rows, "P1083", TODAY)[0] == 71200
    assert B.pick_figure([stmt("P1083", 120000, e="1990-01-01")], "P1083", TODAY)[0] == 120000   # the only one


def test_an_undated_statement_counts_only_when_nothing_is_dated():
    rows = [stmt("P1373", 993300), stmt("P1373", 2050273, "2005-01-01")]
    assert B.pick_figure(rows, "P1373", TODAY)[:2] == (2050273, 2005)
    assert B.pick_figure([stmt("P1373", 993300), stmt("P1373", 5, r="preferred")], "P1373", TODAY)[0] == 5


def test_a_monthly_series_is_summed_and_a_partial_year_skipped():
    rows = [stmt("P3872", 1000, f"2025-{m:02d}-01", pr=10) for m in range(1, 13)]
    rows += [stmt("P3872", 5000, f"2026-{m:02d}-01", pr=10) for m in range(1, 4)]       # 3 months of 2026: not a year
    v, year, how = B.pick_figure(rows, "P3872", TODAY)
    assert (v, year) == (12000, 2025) and how == "monthly 12"
    rows8 = [stmt("P3872", 1000, f"2024-{m:02d}-01", pr=10) for m in range(1, 9)]
    assert B.pick_figure(rows8, "P3872", TODAY)[0] == 12000                             # 8 months scaled to 12
    assert B.pick_figure([stmt("P3872", 9e6, "2019-12-31", pr=11)], "P3872", TODAY)[:2] == (9e6, 2019)
    assert B.pick_figure(rows + [stmt("P3872", 13000, "2025-01-01")], "P3872", TODAY)[0] == 13000   # yearly first


def test_a_pandemic_year_gives_way_to_2019():
    bali = [stmt("P3872", 24_000_000, "2019-01-01"), stmt("P3872", 2_700_000, "2020-01-01"),
            stmt("P3872", 18_000_000, "2018-01-01")]
    assert B.pick_figure(bali, "P3872", TODAY)[:2] == (24_000_000, 2019)
    assert "pandemic" in B.pick_figure(bali, "P3872", TODAY)[2]
    assert B.pick_figure(bali + [stmt("P3872", 23_000_000, "2023-01-01")], "P3872", TODAY)[:2] == (23_000_000, 2023)
    assert B.pick_figure([stmt("P3872", 2_700_000, "2021-01-01")], "P3872", TODAY)[:2] == (2_700_000, 2021)  # nothing older
    assert B.pick_figure([stmt("P3872", 5e6, "2019-01-01"), stmt("P3872", 0, "2020-01-01")], "P3872", TODAY)[0] == 0
    students = [stmt("P2196", 30000, "2019-01-01"), stmt("P2196", 20000, "2021-01-01")]
    assert B.pick_figure(students, "P2196", TODAY)[:2] == (20000, 2021)          # not a traffic count
    # no 2019 statement: the last year before the pandemic counts (Ipoh: 2018 and 2021 only)
    ipoh = [stmt("P3872", 315_673, "2018-01-01"), stmt("P3872", 34_928, "2021-01-01"), stmt("P3872", 100_050, "2020-01-01"),
            stmt("P3872", 222_606, "2015-01-01")]
    assert B.pick_figure(ipoh, "P3872", TODAY)[:2] == (315_673, 2018)
    assert B.pick_figure([stmt("P3872", 9e6, "2010-01-01"), stmt("P3872", 1e5, "2021-01-01")], "P3872", TODAY)[2] \
        == "year, pandemic year only"                                                  # 2010 is too old to stand in


def test_an_airport_with_only_a_lockdown_year_count_takes_its_default(tmp_path):
    els = [node(1, "Lapangan Terbang Sultan Haji Ahmad Shah", lat=45.05, lon=7.05, aeroway="aerodrome", iata="KUA",
                wikidata="Q1"),
           node(2, "Lapangan Terbang Lama", lat=45.06, lon=7.06, aeroway="aerodrome", iata="LMA", wikidata="Q2"),
           node(3, "Busy International Airport", lat=45.07, lon=7.07, aeroway="aerodrome", iata="BIA", wikidata="Q3")]
    wd = {"Q1": wd_entry(stmt("P3872", 258_816, "2018-01-01"), stmt("P3872", 20_865, "2021-01-01")),
          "Q2": wd_entry(stmt("P3872", 60_000, "2021-01-01")),
          "Q3": wd_entry(stmt("P3872", 9_125_000, "2021-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd, city=CITY)
    by = {p["name"]: p for p in doc["pois"]}
    assert by["Lapangan Terbang Sultan Haji Ahmad Shah"]["visitorsPerDay"] == round(258_816 / 365)
    assert by["Lapangan Terbang Lama"]["visitorsPerDay"] == 2000
    assert by["Lapangan Terbang Lama"]["source"] == "default airport (P3872 2021 only, a pandemic year)"
    assert by["Busy International Airport"]["visitorsPerDay"] == 25000            # above its default: the count stands


def test_closure_signals():
    assert B.closed_reason({"m": {"P3999": ["2019-04-06"]}}, TODAY) == "P3999 2019-04-06"
    assert B.closed_reason({"m": {"P576": ["?"]}}, TODAY)                                   # date unknown: closed
    assert B.closed_reason({"m": {"P582": ["2030-01-01"]}}, TODAY) is None                  # not yet
    assert B.closed_reason({"m": {"P5817": ["Q11639308"]}}, TODAY)                          # decommissioned
    assert B.closed_reason({"m": {"P5817": ["Q811683"]}}, TODAY) is None                    # "proposed" goes stale
    assert B.closed_reason({"m": {"P31": ["Q3918", "Q96086516"]}}, TODAY) == "P31 Q96086516"  # former institution
    # an item end time closes an airport only: on a university it is too often a misplaced qualifier
    assert B.closed_reason({"m": {"P582": ["2022-07-19"]}}, TODAY) is None
    assert B.closed_reason({"m": {"P582": ["2022-07-19"]}}, TODAY, ended=True) == "P582 2022-07-19"
    uni = B.wd_facts(wd_entry(stmt("P2196", 21117), closed={"P582": ["2022-07-19"]}), TODAY)
    assert uni["closed"] is None and uni["students"][0] == 21117 and uni["ended"]
    # Charles de Gaulle–Étoile: closed during the war, in use today; a figure after the closure date is history
    assert B.closed_reason({"m": {"P3999": ["1939-09-02", "1942-10-06"], "P5817": ["Q55654238"]}}, TODAY) is None
    assert B.closed_reason({"st": [stmt("P1373", 40000, "2022-01-01")], "m": {"P3999": ["1940-12-20"]}}, TODAY) is None
    assert B.closed_reason({"st": [stmt("P3872", 0, "2020-01-01")], "m": {"P3999": ["2019-04-06"]}}, TODAY)  # Atatürk
    assert B.closed_reason({"m": {"P31": ["Q4663385"], "P5817": ["Q11639308"], "P3999": ["1940-12-20"]}}, TODAY)


def test_a_central_university_is_not_an_open_university():
    f = B.wd_facts(wd_entry(stmt("P2196", 22893, "2023-01-01"), p31=["Q3351682"]), TODAY)
    assert B.university_kind("Jamia Millia Islamia", f, "Q2340211") == "campus"
    assert B.university_kind("Indira Gandhi National Open University", f, "Q2028659") == "open"
    assert B.university_kind("X", B.wd_facts(wd_entry(p31=["Q6755402"]), TODAY), "Q9") == "open"


def sample_rows():
    with open(os.path.join(ROOT, "tests", "fixtures", "poi_sparql_sample.json")) as f:
        d = json.load(f)
    ids = sorted({b["item"]["value"].rsplit("/", 1)[1] for b in d["st"] + d["meta"]})
    return B.wd_parse(ids, d["st"], d["meta"], "2026-12-28")


def test_real_answers_parse_into_dated_figures():
    rows = sample_rows()
    shinjuku = B.wd_facts(rows["Q801447"], TODAY)
    assert shinjuku["daily"] is None and round(shinjuku["partsDaily"][0]) == 2117554 and len(shinjuku["partsDaily"][1]) == 5
    chennai = B.wd_facts(rows["Q502670"], TODAY)
    assert chennai["annual"][1] == 2022 and chennai["annual"][2] == "monthly 12" and 16e6 < chennai["annual"][0] < 17e6
    ataturk = B.wd_facts(rows["Q86473"], TODAY)
    assert ataturk["ended"] == "P3999 2019-04-06" and ataturk["annual"][0] == 0 and ataturk["iata"] == "ISL"
    assert ataturk["closed"] is None             # "in use" (cargo): not closed for what is not an airport
    assert B.wd_facts(rows["Q4945508"], TODAY)["daily"][:2] == (2821000, 2017)
    assert B.wd_facts(rows["Q16952"], TODAY)["students"][:2] == (50481, 2025)
    assert B.wd_facts(rows["Q1266839"], TODAY)["ended"] == "P5817 Q11639308"            # Durban: decommissioned
    assert rows["Q782123"]["l"]["en"] == "Torino Porta Susa railway station"


def test_wikidata_uses_the_cache_and_asks_only_for_the_rest(tmp_path, monkeypatch):
    with open(os.path.join(ROOT, "tests", "fixtures", "poi_sparql_sample.json")) as f:
        d = json.load(f)
    asked = []

    def fake_sparql(q):
        asked.append(sorted(set(x for x in q.split() if x.startswith("wd:Q"))))
        return d["st"] if "?prop" in q.split("WHERE")[0] else d["meta"]
    monkeypatch.setattr(B, "_sparql", fake_sparql)
    cache = B.WdCache(str(tmp_path / "wd.json.gz"))
    cache.put("Q801447", {"at": "2026-12-20", "st": [], "m": {}, "l": {}})
    cache.put("Q86473", {"at": "2026-01-01", "st": [], "m": {}, "l": {}})          # too old for a 30-day bake
    rows, complete = B.wikidata(["Q801447", "Q86473", "Q502670"], cache=cache, max_age_days=30)
    assert complete and asked == [["wd:Q502670", "wd:Q86473"], ["wd:Q502670", "wd:Q86473"]]
    assert rows["Q801447"]["st"] == [] and rows["Q86473"]["m"]["P3999"] == ["2019-04-06"]
    cache.save()
    again = B.WdCache(str(tmp_path / "wd.json.gz"))
    assert again.get("Q502670")["st"] and again.get("Q86473", 30) is not None
    asked.clear()
    rows, complete = B.wikidata(["Q801447", "Q86473"], cache=again, max_age_days=None)     # a rescore: any age
    assert complete and asked == []


def test_station_ceilings_parts_and_freight_yards(tmp_path):
    els = [node(1, "Borivali", railway="station", wikidata="Q4945508"),
           node(2, "新宿", lat=45.01, railway="station", wikidata="Q801447"),
           node(3, "Big Hub", lat=45.02, railway="station", wikidata="Q9"),
           node(4, "Hub Part", lat=45.03, railway="station", wikidata="Q91"),
           node(5, "Москва-Сортировочная-Киевская", lat=45.04, railway="station"),
           node(6, "東京貨物ターミナル", lat=45.05, railway="station")]
    wd = {"Q4945508": wd_entry(stmt("P1373", 2821000, "2017-01-01")),
          "Q801447": wd_entry(*[stmt("P1373", v, "2024-01-01", part=p) for p, v in
                                (("Q11", 666809), ("Q12", 654492), ("Q13", 439840))]),
          "Q9": wd_entry(stmt("P1373", 80000, "2020-01-01", part="Q91"), stmt("P1373", 70000, "2020-01-01", part="Q92")),
          "Q91": wd_entry(stmt("P1373", 80000, "2020-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd)
    by = {p["name"]: p for p in doc["pois"]}
    assert by["Borivali"]["visitorsPerDay"] == 3000 and by["Borivali"]["source"] == "default"
    assert any(f["wikidata"] == "Q4945508" and "ceiling" in f["action"] for f in r["flags"])
    assert by["新宿"]["visitorsPerDay"] == 666809 + 654492 + 439840 and by["新宿"]["source"] == "P1373 parts 3"
    assert by["Big Hub"]["source"] == "default"            # its part is a POI of its own: never counted twice
    assert by["Hub Part"]["visitorsPerDay"] == 80000
    assert "Москва-Сортировочная-Киевская" not in by and "東京貨物ターミナル" not in by


def test_a_measured_zero_drops_the_place_and_closed_items_lend_no_figure(tmp_path):
    els = [way(1, "Gone Mall", 45.0, 7.0, 45.003, 7.004, shop="mall", wikidata="Q1"),
           way(2, "Old Uni", 45.01, 7.0, 45.012, 7.003, amenity="university", wikidata="Q2"),
           node(3, "Empty Hall", lat=45.02, amenity="conference_centre", wikidata="Q3")]
    wd = {"Q1": wd_entry(stmt("P1174", 0, "2023-01-01")),
          "Q2": wd_entry(stmt("P2196", 40000, "2015-01-01"), closed={"P576": ["2019-01-01"]})}
    r, doc = bake_fixture(tmp_path, els, wd)
    by = {p["name"]: p for p in doc["pois"]}
    assert "Gone Mall" not in by
    assert by["Old Uni"]["source"].startswith("area")      # the dissolved institution's enrolment is not used
    assert any(f["what"] == "closed" for f in r["flags"])


def test_students_above_the_ceiling_are_clamped_and_flagged(tmp_path):
    els = [node(1, "Arizona State University", amenity="university", wikidata="Q670897")]
    wd = {"Q670897": wd_entry(stmt("P2196", 95010, "2023-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd)
    assert doc["pois"][0]["visitorsPerDay"] == B.STUDENT_VISITOR_CAP          # 60 000 × 0.7 = 42 000 → the POI cap
    assert any("clamped" in f["action"] for f in r["flags"])


# ------------------------------------------------------------------------------------------------ airports (A1, A2)
CITY = {"id": "testcity", "bbox": [45.0, 7.0, 45.1, 7.1], "lat": 45.05, "lon": 7.05, "radiusKm": 20}


def test_the_query_selects_aerodromes_and_terminals_over_the_radius():
    box = B.airport_box(CITY)
    assert box[0] < 45.0 - 0.1 and box[3] > 7.1 + 0.1                 # 20 km beyond the tight bbox
    q, _ = B.overpass_query(CITY["bbox"], box)
    assert f'nwr["aeroway"="aerodrome"]["name"]({box[0]},{box[1]},{box[2]},{box[3]})' in q
    assert f'nwr["aeroway"="terminal"]({box[0]},{box[1]},{box[2]},{box[3]})' in q
    assert 'nwr["railway"="station"]["name"](45.0,7.0,45.1,7.1)' in q
    assert B.airport_box({"id": "x", "bbox": [1, 2, 3, 4]}) is None


def test_a_relation_airport_is_kept_and_sits_at_its_largest_terminal(tmp_path):
    els = [rel(1, "Aéroport de Paris-Orly", 45.02, 7.02, 45.05, 7.06, aeroway="aerodrome", iata="ORY", wikidata="Q1"),
           way(2, "Orly 4", 45.040, 7.040, 45.041, 7.041, aeroway="terminal"),
           way(3, "Orly 1-2-3", 45.030, 7.030, 45.033, 7.034, aeroway="terminal")]
    wd = {"Q1": wd_entry(stmt("P3872", 33_100_000, "2023-01-01"), p31=["Q644371"])}
    r, doc = bake_fixture(tmp_path, els, wd, city=CITY)
    [p] = doc["pois"]
    assert p["visitorsPerDay"] == round(33_100_000 / 365) and p["source"] == "P3872 2023"
    assert (p["lat"], p["lon"]) == (45.0315, 7.032)                      # the larger terminal, not the airfield centre


def test_airports_beyond_the_bbox_count_within_the_radius_only(tmp_path):
    els = [node(1, "Madrid-Barajas", lat=45.20, lon=7.05, aeroway="aerodrome", iata="MAD"),     # 16.7 km out
           node(2, "Far Field", lat=45.30, lon=7.05, aeroway="aerodrome", iata="FAR")]            # 27.8 km out
    r, doc = bake_fixture(tmp_path, els, city=CITY)
    assert [p["name"] for p in doc["pois"]] == ["Madrid-Barajas"]


@pytest.mark.parametrize("name,tags,entry", [
    ("Base Aérea de Zaragoza", {}, None),
    ("Paya Lebar Air Base", {}, None),
    ("横田基地", {}, None),
    ("1. Ana Jet Üs Komutanlığı", {}, None),
    ("Some Field", {"military": "airfield"}, None),
    ("Some Field", {"aerodrome:type": "military"}, None),
    ("Some Field", {}, wd_entry(p31=["Q695850"])),
    ("East 34th Street Heliport", {}, None),
    ("Boston Harbor Seaplane Base", {}, None),
    ("Southport Flying Club", {}, None),
    ("Jinnah International Airport Arrivals", {}, None),
    ("İstanbul Atatürk Havalimanı", {}, wd_entry(stmt("P3872", 0, "2020-01-01"), closed={"P3999": ["2019-04-06"]})),
])
def test_non_commercial_airfields_are_dropped(tmp_path, name, tags, entry):
    els = [node(1, name, lat=45.05, lon=7.05, aeroway="aerodrome", iata="XXX", wikidata="Q5", **tags)]
    r, doc = bake_fixture(tmp_path, els, {"Q5": entry} if entry else None, city=CITY)
    assert doc["pois"] == []


def test_airport_defaults_and_joint_use(tmp_path):
    els = [node(1, "Yangon International Airport", lat=45.05, lon=7.05, aeroway="aerodrome", iata="RGN"),
           node(2, "Regional Field", lat=45.06, lon=7.06, aeroway="aerodrome", iata="RGF"),
           node(3, "평양국제비행장", lat=45.07, lon=7.07, aeroway="aerodrome", iata="FNJ", wikidata="Q491767"),
           node(4, "Joint Air Base", lat=45.08, lon=7.08, aeroway="aerodrome", iata="JAB", wikidata="Q7"),
           node(5, "No Code Field", lat=45.09, lon=7.09, aeroway="aerodrome")]
    wd = {"Q491767": wd_entry(p31=["Q644371"]),
          "Q7": wd_entry(stmt("P3872", 3_650_000, "2024-01-01"), p31=["Q695850"])}
    r, doc = bake_fixture(tmp_path, els, wd, city=CITY)
    by = {p["name"]: p for p in doc["pois"]}
    assert by["Yangon International Airport"]["visitorsPerDay"] == 8000
    assert by["Yangon International Airport"]["source"] == "default airport (international, no count)"
    assert by["Regional Field"]["visitorsPerDay"] == 2000
    assert by["평양국제비행장"]["visitorsPerDay"] == 8000
    assert by["Joint Air Base"]["visitorsPerDay"] == 10000              # passengers counted: a civil airport too
    assert "No Code Field" not in by


def test_an_air_base_sharing_the_iata_code_does_not_take_the_civil_airport_with_it(tmp_path):
    """Jodhpur: the civil airport and the air base share JDH and the runway; the base is the larger polygon. Zaragoza:
    the base has its own air-base item, the civil airport a 2024 count. Each element is judged before merging."""
    jodhpur = [way(10, "Jodhpur Airbase", 45.035, 7.03, 45.065, 7.07, aeroway="aerodrome", iata="JDH",
                   military="airfield"),
               way(11, "Amrita Devi Bishnoi Airport Jodhpur", 45.050, 7.045, 45.054, 7.051, aeroway="aerodrome",
                   iata="JDH", **{"aerodrome:type": "public"})]
    r, doc = bake_fixture(tmp_path, jodhpur, city=CITY)
    [p] = doc["pois"]
    assert (p["name"], p["visitorsPerDay"], p["id"]) == ("Amrita Devi Bishnoi Airport Jodhpur", 2000, "way/11")
    assert (p["lat"], p["lon"]) == (45.052, 7.048) and r["dropped"].get("airport") == 1

    zaragoza = [way(20, "Base Aérea de Zaragoza", 45.03, 7.02, 45.07, 7.08, aeroway="aerodrome", iata="ZAZ",
                    wikidata="Q4381026"),
                way(21, "Aeropuerto de Zaragoza", 45.046, 7.044, 45.054, 7.056, aeroway="aerodrome", iata="ZAZ",
                    wikidata="Q704823")]
    wd = {"Q4381026": wd_entry(p31=["Q695850"]),
          "Q704823": wd_entry(stmt("P3872", 627_000, "2024-01-01"), p31=["Q1248784"])}
    r, doc = bake_fixture(tmp_path, zaragoza, wd, city=CITY)
    [p] = doc["pois"]
    assert (p["name"], p["wikidata"], p["visitorsPerDay"]) == ("Aeropuerto de Zaragoza", "Q704823", round(627_000 / 365))
    assert (p["lat"], p["lon"]) == (45.05, 7.05)


def test_an_airport_mapped_as_node_and_relation_is_one_poi(tmp_path):
    els = [rel(1, "Schiphol", 45.02, 7.02, 45.06, 7.07, aeroway="aerodrome", iata="AMS"),
           node(2, "Amsterdam Airport Schiphol", lat=45.045, lon=7.045, aeroway="aerodrome", iata="AMS", wikidata="Q9694")]
    wd = {"Q9694": wd_entry(stmt("P3872", 66_800_000, "2024-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd, city=CITY)
    [p] = doc["pois"]
    assert p["wikidata"] == "Q9694" and p["visitorsPerDay"] == round(66_800_000 / 365) and p["merged"] == 2


# ------------------------------------------------------------------------------------------------ universities, merge (A4, A5)
def test_an_open_university_gets_no_enrolment(tmp_path):
    els = [way(1, "Indira Gandhi National Open University", 45.0, 7.0, 45.003, 7.004, amenity="university",
               wikidata="Q2028659"),
           way(2, "دانشگاه پیام نور", 45.05, 7.05, 45.053, 7.054, amenity="university"),
           way(3, "National Open University of Nigeria", 45.1, 7.1, 45.1006, 7.1006, amenity="university",
               wikidata="Q6974654")]
    wd = {"Q2028659": wd_entry(stmt("P2196", 3000000, "2014-01-01")),
          "Q6974654": wd_entry(stmt("P2196", 464000, "2020-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd, city={"id": "testcity", "bbox": [44.9, 6.9, 45.2, 7.2]})
    by = {p["name"]: p for p in doc["pois"]}
    assert by["Indira Gandhi National Open University"]["visitorsPerDay"] == B.SMALL_CAMPUS_CAP
    assert by["دانشگاه پیام نور"]["visitorsPerDay"] == B.SMALL_CAMPUS_CAP
    assert "National Open University of Nigeria" not in by                     # 2 900 m²: no campus to speak of
    assert not any(p["source"].startswith("students") for p in doc["pois"])


def test_a_network_shares_its_enrolment_across_its_sites(tmp_path):
    els = [node(1, "Tecmilenio", amenity="university", wikidata="Q16644552")]
    wd = {"Q16644552": wd_entry(stmt("P2196", 20000, "2022-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd, network_sites={"Q16644552": 4})
    assert doc["pois"][0]["visitorsPerDay"] == 3500 and doc["pois"][0]["source"] == "students 20000 / 4 sites"


def test_same_item_far_apart_is_two_sites_at_their_own_place(tmp_path):
    # Peking University: main campus and a site 11 km away, one QID. Not averaged, not given the enrolment twice.
    els = [way(1, "北京大学", 45.00, 7.00, 45.01, 7.01, amenity="university", wikidata="Q16952"),
           way(2, "北京大学昌平校区", 45.10, 7.00, 45.102, 7.002, amenity="university", wikidata="Q16952"),
           node(3, "北京大学 东门", lat=45.006, lon=7.006, amenity="university", wikidata="Q16952")]
    wd = {"Q16952": wd_entry(stmt("P2196", 40000, "2025-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd)
    by = {p["id"]: p for p in doc["pois"]}
    assert set(by) == {"way/1", "way/2"}
    assert by["way/1"]["merged"] == 2 and (by["way/1"]["lat"], by["way/1"]["lon"]) == (45.005, 7.005)
    assert by["way/1"]["visitorsPerDay"] == by["way/2"]["visitorsPerDay"] == 14000      # 40 000 / 2 × 0.7
    assert (by["way/2"]["lat"], by["way/2"]["lon"]) == (45.101, 7.001)


def test_a_multisite_relation_joins_only_a_group_inside_its_box(tmp_path):
    els = [rel(1, "Technische Universität München", 45.00, 7.00, 45.10, 7.10, amenity="university", wikidata="Q157808"),
           way(2, "Technische Universität München - Stammgelände", 45.02, 7.02, 45.024, 7.025, amenity="university"),
           way(3, "Technische Universität München", 45.50, 7.50, 45.503, 7.504, amenity="university")]
    r, doc = bake_fixture(tmp_path, els, {"Q157808": wd_entry(stmt("P2196", 50000, "2024-01-01"))},
                          city={"id": "testcity", "bbox": [44.9, 6.9, 45.6, 7.6]})
    by = {p["id"]: p for p in doc["pois"]}
    assert by["way/2"]["wikidata"] == "Q157808" and by["way/2"]["merged"] == 2      # enriched: inside the box
    assert by["way/3"]["merged"] == 1 and by["way/3"]["wikidata"] is None           # same name, outside the box


@pytest.mark.parametrize("name,kept", [
    ("BOKU Wien, Versuchsgarten Groß-Enzersdorf", False), ("Ukulinga Research Farm", False),
    ("Forschungsinstitut für Wildtierkunde und Ökologie", False), ("Kandilli Rasathanesi", False),
    ("中国科学院水生生物研究所", False), ("中国科学技术大学苏州研究院", True), ("Universität Wien", True),
    ("Centro de Investigación y Docencia Económicas", True), ("西安邮电大学长安校区", True), ("华北水利水电大学", True),
])
def test_field_sites_and_research_institutes_are_not_campuses(tmp_path, name, kept):
    els = [way(1, name, 45.0, 7.0, 45.01, 7.01, amenity="university")]
    r, doc = bake_fixture(tmp_path, els)
    assert bool(doc["pois"]) == kept
    if kept:
        assert doc["pois"][0]["visitorsPerDay"] == B.AREA_CAP["university"]


def test_an_academy_without_students_is_capped_low(tmp_path):
    els = [way(1, "Военная академия РВСН", 45.0, 7.0, 45.01, 7.01, amenity="university")]
    r, doc = bake_fixture(tmp_path, els)
    assert doc["pois"][0]["visitorsPerDay"] == B.SMALL_CAMPUS_CAP and "academy" in doc["pois"][0]["source"]


@pytest.mark.parametrize("name,area_deg,want", [
    # (name, side of the bounds in degrees: 0.004 ≈ 0.55 × 445 m × 315 m ≈ 77 000 m²; 0.006 ≈ 173 000 m²)
    ("Российская академия народного хозяйства и государственной службы", 0.006, 12000),   # a big university
    ("Akademia Górniczo-Hutnicza", 0.006, 12000),
    ("Pan-American Christian Academy", 0.004, 4000),                                         # a small academy
    ("Escuela Militar de Ingenieros", 0.006, 4000),                                          # military: always
    ("육군사관학교", 0.006, 4000),
    ("NABA – Nuova Accademia di Belle Arti Milano", 0.006, 4000),
    ("Академия наук", 0.006, None),                                                          # research, not teaching
])
def test_only_military_arts_sport_or_small_academies_are_capped(tmp_path, name, area_deg, want):
    els = [way(1, name, 45.0, 7.0, 45.0 + area_deg, 7.0 + area_deg, amenity="university")]
    r, doc = bake_fixture(tmp_path, els)
    assert (doc["pois"][0]["visitorsPerDay"] if doc["pois"] else None) == want


def test_a_network_site_is_capped_like_a_small_campus(tmp_path):
    els = [node(1, "Tecmilenio", amenity="university", wikidata="Q16644552")]
    wd = {"Q16644552": wd_entry(stmt("P2196", 61522, "2022-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd, network_sites={"Q16644552": 2})
    p = doc["pois"][0]
    assert p["visitorsPerDay"] == B.SMALL_CAMPUS_CAP and p["source"] == "students 60000 / 2 sites (network, capped 4000)"
    r, doc = bake_fixture(tmp_path, els, wd)                                    # one site, no network: the enrolment
    assert doc["pois"][0]["visitorsPerDay"] == 40000


def test_a_network_share_does_not_absorb_the_other_buildings_of_the_city(tmp_path):
    els = [node(1, "King's College London, Waterloo Campus", amenity="university", wikidata="Q245247"),
           way(2, "King's College London, Strand Campus", 45.014, 7.0, 45.018, 7.005, amenity="university")]
    wd = {"Q245247": wd_entry(stmt("P2196", 18630, "2023-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd, network_sites={"Q245247": 2})
    by = {p["id"]: p["visitorsPerDay"] for p in doc["pois"]}
    assert by["node/1"] == B.SMALL_CAMPUS_CAP and by["way/2"] > B.SMALL_CAMPUS_CAP
    r, doc = bake_fixture(tmp_path, els, wd)                          # no network: the building is in the enrolment
    assert [p["id"] for p in doc["pois"]] == ["node/1"]


def test_a_longer_station_name_is_not_a_duplicate_of_a_short_one(tmp_path):
    els = [node(1, "大久保", railway="station", wikidata="Q1"), node(2, "新大久保", lat=45.001, railway="station"),
           node(3, "Paddington", lat=45.1, railway="station"), node(4, "London Paddington", lat=45.1005,
                                                                    railway="station", wikidata="Q2")]
    wd = {"Q1": wd_entry(stmt("P1373", 20000, "2023-01-01")), "Q2": wd_entry(stmt("P1373", 90000, "2023-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd)
    assert sorted(p["name"] for p in doc["pois"]) == ["London Paddington", "大久保", "新大久保"]


def test_network_index_counts_sites_of_items_far_apart():
    docs = [{"pois": [{"type": "university", "wikidata": "Q1", "lat": 19.4, "lon": -99.1},
                      {"type": "university", "wikidata": "Q1", "lat": 19.41, "lon": -99.1},      # same site (1.1 km)
                      {"type": "university", "wikidata": "Q2", "lat": 19.4, "lon": -99.1},
                      {"type": "university", "wikidata": "Q2", "lat": 19.5, "lon": -99.1}]},      # 11 km: not a network
            {"pois": [{"type": "university", "wikidata": "Q1", "lat": 25.7, "lon": -100.3},
                      {"type": "rail_station", "wikidata": "Q3", "lat": 0, "lon": 0}]}]
    assert B.network_index(docs) == {"Q1": 2}


def test_a_faculty_of_a_counted_university_is_not_counted_again(tmp_path):
    els = [node(1, "Sapienza Università di Roma", amenity="university", wikidata="Q209344"),
           way(2, "Sapienza Università di Roma - Facoltà di Ingegneria", 45.02, 7.0, 45.025, 7.005, amenity="university"),
           way(3, "Politecnico", 45.03, 7.0, 45.035, 7.005, amenity="university")]
    wd = {"Q209344": wd_entry(stmt("P2196", 50000, "2024-01-01"))}
    r, doc = bake_fixture(tmp_path, els, wd)
    assert sorted(p["name"] for p in doc["pois"]) == ["Politecnico", "Sapienza Università di Roma"]


# ------------------------------------------------------------------------------------------------ overrides (A7)
TORINO_BOX = [45.0, 7.58, 45.13, 7.75]
BELGRADE_BOX = [44.7, 20.3, 44.9, 20.6]


def test_a_qid_override_stays_inside_its_own_city(tmp_path):
    ov = [{"city": "torino", "name": "Torino Porta Susa", "wikidata": "Q801271", "visitorsPerDay": 60000}]
    els = [node(1, "Нови Београд", lat=44.8069, lon=20.4178, railway="station", wikidata="Q801271")]
    city = {"id": "belgrade", "bbox": BELGRADE_BOX}
    r, doc = bake_fixture(tmp_path, els, city=city, overrides=ov,
                          city_bboxes={"torino": TORINO_BOX, "belgrade": BELGRADE_BOX})
    assert doc["pois"][0]["name"] == "Нови Београд" and doc["pois"][0]["visitorsPerDay"] == 3000
    r, doc = bake_fixture(tmp_path, els, city=city, overrides=ov)          # no catalogue: the city id decides
    assert doc["pois"][0]["visitorsPerDay"] == 3000 and r["unmatchedOverrides"] == []


def test_an_override_applies_in_a_neighbouring_file_inside_its_city(tmp_path):
    ov = [{"city": "torino", "name": "Torino Porta Susa", "wikidata": "Q782123", "visitorsPerDay": 60000}]
    els = [node(1, "Torino Porta Susa", lat=45.0717, lon=7.6653, railway="station", wikidata="Q782123")]
    r, doc = bake_fixture(tmp_path, els, city={"id": "moncalieri", "bbox": [44.95, 7.6, 45.1, 7.75]}, overrides=ov,
                          city_bboxes={"torino": TORINO_BOX})
    assert doc["pois"][0]["visitorsPerDay"] == 60000 and doc["pois"][0]["source"] == "override"


def test_a_typed_override_never_lands_on_a_mall_and_a_positioned_one_is_added(tmp_path):
    ov = [{"city": "newyork", "name": "Atlantic Terminal", "aliases": ["Atlantic Avenue–Barclays Center"],
           "wikidata": "Q4816574", "type": "rail_station", "lat": 40.684226, "lon": -73.977234, "visitorsPerDay": 90000},
          {"city": "newyork", "name": "Jamaica", "visitorsPerDay": 100000}]
    els = [way(1, "Atlantic Terminal", 40.6835, -73.9780, 40.6850, -73.9760, shop="mall")]
    r, doc = bake_fixture(tmp_path, els, city={"id": "newyork", "bbox": [40.5, -74.3, 40.95, -73.7]}, overrides=ov)
    by = {p["id"]: p for p in doc["pois"]}
    assert by["way/1"]["type"] == "mall" and by["way/1"]["source"].startswith("area")
    added = by["override/newyork-atlantic-terminal"]
    assert added["type"] == "rail_station" and added["visitorsPerDay"] == 90000 and added["wikidata"] == "Q4816574"
    assert added["source"] == "override (added)" and added["tier"] == "L"
    assert r["unmatchedOverrides"] == ["Jamaica"]                           # no point, no match: logged


def test_a_positioned_override_matches_a_renamed_station_nearby(tmp_path):
    ov = [{"city": "paris", "name": "La Défense", "type": "rail_station", "lat": 48.892222, "lon": 2.236944,
           "visitorsPerDay": 150000}]
    els = [node(1, "Gare de La Défense", lat=48.8918, lon=2.2380, railway="station"),
           node(2, "La Défense", lat=48.80, lon=2.30, railway="station")]          # 11 km away: not it
    r, doc = bake_fixture(tmp_path, els, city={"id": "paris", "bbox": [48.7, 2.1, 48.95, 2.5]}, overrides=ov)
    by = {p["id"]: p for p in doc["pois"]}
    assert by["node/1"]["visitorsPerDay"] == 150000 and by["node/2"]["visitorsPerDay"] == 3000
    assert not any(p["id"].startswith("override/") for p in doc["pois"])


def test_if_no_wikidata_lets_a_counted_station_keep_its_figure(tmp_path):
    ov = [{"city": "testcity", "name": "Roma Termini", "visitorsPerDay": 480000, "ifNoWikidata": True},
          {"city": "testcity", "name": "Roma Tiburtina", "visitorsPerDay": 140000, "ifNoWikidata": True}]
    els = [node(1, "Roma Termini", railway="station", wikidata="Q1"), node(2, "Roma Tiburtina", lat=45.01, railway="station")]
    r, doc = bake_fixture(tmp_path, els, {"Q1": wd_entry(stmt("P1373", 450000, "2019-01-01"))}, overrides=ov)
    by = {p["name"]: p for p in doc["pois"]}
    assert by["Roma Termini"]["visitorsPerDay"] == 450000 and by["Roma Tiburtina"]["visitorsPerDay"] == 140000
    assert r["unmatchedOverrides"] == []


def test_the_same_station_mapped_twice_is_one_poi(tmp_path):
    ov = [{"city": "testcity", "name": "London Paddington", "visitorsPerDay": 100000}]
    els = [node(1, "London Paddington", railway="station"), node(2, "Paddington", lat=45.001, railway="station"),
           node(3, "Paddington Basin", lat=45.03, railway="station")]
    r, doc = bake_fixture(tmp_path, els, overrides=ov)
    assert sorted(p["name"] for p in doc["pois"]) == ["London Paddington", "Paddington Basin"]


def test_an_item_matches_at_any_distance_and_a_found_place_is_never_added_twice(tmp_path):
    """Soekarno-Hatta: the bake now finds the relation (its item, no iata) and anchors it 2.3 km from the curated
    point, outside the city's bbox but inside its radius. The positioned override must SET it, not ADD a second one."""
    jakarta = {"id": "jakarta", "bbox": [-6.40, 106.70, -6.05, 107.00], "lat": -6.2, "lon": 106.85, "radiusKm": 30}
    els = [rel(30, "Bandar Udara Internasional Soekarno-Hatta", -6.1556, 106.6209, -6.0956, 106.6909,
               aeroway="aerodrome", wikidata="Q749497")]
    wd = {"Q749497": wd_entry(stmt("P3872", 54_809_500, "2024-01-01"), p31=["Q644371"])}
    ov = [{"city": "jakarta", "name": "Bandar Udara Internasional Soekarno-Hatta", "wikidata": "Q749497",
           "type": "airport", "lat": -6.1100, "lon": 106.6700, "visitorsPerDay": 150163},
          {"city": "jakarta", "name": "Soekarno-Hatta (old entry)", "wikidata": "Q749497", "type": "airport",
           "lat": -6.12, "lon": 106.66, "visitorsPerDay": 99999}]
    r, doc = bake_fixture(tmp_path, els, wd, city=jakarta, overrides=ov)
    [p] = doc["pois"]
    assert (p["id"], p["visitorsPerDay"], p["source"]) == ("relation/30", 150163, "override")
    # nothing found: the first positioned entry is added once, the second with the same item is not
    r, doc = bake_fixture(tmp_path, [], city=jakarta, overrides=ov)
    assert [(p["id"], p["visitorsPerDay"]) for p in doc["pois"]] == [
        ("override/jakarta-bandar-udara-internasional-soekarno-hatta", 150163)]


def test_match_by_restricts_the_key_and_osm_ids_match_any_member(tmp_path):
    osaka = {"id": "osaka", "bbox": [44.9, 6.9, 45.2, 7.2]}
    els = [node(1, "大阪梅田", railway="station", wikidata="Q1"),                       # Hankyu
           node(2, "大阪梅田", lat=45.005, railway="station", wikidata="Q2"),          # Hanshin, 560 m away
           node(3, "서울", lat=45.05, railway="station"),                             # the city's name, no item
           node(4, "서울", lat=45.1, railway="station")]                              # another station of that name
    ov = [{"city": "osaka", "name": "大阪梅田", "wikidata": "Q1", "matchBy": "wikidata", "visitorsPerDay": 451568},
          {"city": "osaka", "name": "大阪梅田", "wikidata": "Q2", "matchBy": "wikidata", "visitorsPerDay": 99000},
          {"city": "osaka", "name": "서울", "osmId": "node/3", "matchBy": "osmId", "visitorsPerDay": 380000}]
    r, doc = bake_fixture(tmp_path, els, city=osaka, overrides=ov)
    by = {p["id"]: p["visitorsPerDay"] for p in doc["pois"]}
    assert by == {"node/1": 451568, "node/2": 99000, "node/3": 380000, "node/4": 3000}
    assert r["unmatchedOverrides"] == []
    o = B.prepare_overrides(ov)
    assert B.match_override(o, "rail_station", ["大阪梅田"], None, 45.0, 7.0, "osaka", None) is None   # no name match
    assert B.match_override(o, "rail_station", ["x"], None, 45.0, 7.0, "osaka", None, ids=["way/9", "node/3"]) is o[2]


def test_an_added_poi_id_does_not_depend_on_the_file_order():
    a = {"city": "tokyo", "name": "新宿", "type": "rail_station", "lat": 35.69, "lon": 139.70, "visitorsPerDay": 5000}
    b = dict(a, name="池袋", wikidata="Q801658")
    first = [B.added_override_poi(o)["id"] for o in B.prepare_overrides([a, b])]
    second = [B.added_override_poi(o)["id"] for o in B.prepare_overrides([b, a])][::-1]
    assert first == second and first[1] == "override/tokyo-q801658" and not first[0].endswith("-n0")
    with pytest.raises(RuntimeError, match="share the id"):
        B.check_unique_ids([{"id": "x"}, {"id": "x"}], "tokyo")


def test_override_entries_are_validated():
    cities = {"paris": {"id": "paris", "bbox": [48.8, 2.2, 48.9, 2.45], "lat": 48.85, "lon": 2.35, "radiusKm": 20}}
    good = {"city": "paris", "name": "Gare du Nord", "wikidata": "Q745942", "matchBy": "wikidata",
            "visitorsPerDay": 700000, "source": "https://example.org", "year": 2024}
    assert B.validate_overrides([good], cities) == []
    bad = [dict(good, city="lutece"), dict(good, wikidta="Q1", wikidata="Q2"), dict(good, visitorsPerDay="lots",
           wikidata="Q3"), dict(good, matchBy="osmId", wikidata="Q4"), dict(good, action="add", wikidata="Q5"),
           dict(good, lat=40.0, lon=2.3, wikidata="Q6"), dict(good, type="castle", wikidata="Q7"), dict(good)]
    problems = B.validate_overrides([good] + bad, cities)
    for i, word in enumerate(["catalogue", "unknown keys", "visitorsPerDay", "matchBy", "needs lat", "reach", "type",
                              "same wikidata"], start=1):
        assert any(x.startswith(f"#{i} ") and word in x for x in problems), (i, word, problems)


def test_every_shipped_override_is_valid_and_names_a_fleet_city():
    with open(os.path.join(ROOT, "fleet", "poi_overrides.json")) as f:
        raw = json.load(f)
    with open(os.path.join(ROOT, "fleet", "cities_top1000.json")) as f:
        cities = {c["id"]: c for c in json.load(f)["cities"]}
    assert isinstance(raw, list) and raw
    assert B.validate_overrides(raw, cities) == []
    assert len(B.prepare_overrides(raw)) == len(raw)
    ids = [B.added_override_poi(o)["id"] for o in B.prepare_overrides(raw) if o["_pt"]]
    assert len(ids) == len(set(ids))


def test_the_shipped_overrides_are_well_formed_and_the_dead_ones_match_again():
    with open(os.path.join(ROOT, "fleet", "poi_overrides.json")) as f:
        raw = json.load(f)
    ovs = B.prepare_overrides(raw)
    assert len(ovs) == len(raw)
    keys = [(o["city"], o["wikidata"]) for o in raw if o.get("wikidata")]
    assert len(keys) == len(set(keys))
    assert next(o for o in raw if o["name"] == "Torino Porta Susa")["wikidata"] == "Q782123"
    assert not any(o.get("wikidata") == "Q801271" for o in raw)                    # the Belgrade station
    assert all(o.get("type") for o in raw if "lat" in o)
    # (city, served name, item, OSM id, position in the files of 28 Dec 2026) → (override name, figure)
    served = [("milano", "Milano Bovisa Politecnico", "Q801180", "node/9635608901", 45.5027, 9.1597,
               "Milano Bovisa Politecnico", 25000),
              ("paris", "Gare Montparnasse", "Q631114", "node/65331500", 48.8412, 2.3201, "Gare Montparnasse", 192247),
              ("paris", "Paris Gare de l'Est", "Q757180", "node/2506241285", 48.8768, 2.3592, "Paris Gare de l'Est",
               118773),
              ("madrid", "Madrid-Chamartín-Clara Campoamor", None, "node/9821007500", 40.4722, -3.6826,
               "Madrid-Chamartín-Clara Campoamor", 121644),
              ("madrid", "Madrid-Puerta de Atocha-Almudena Grandes", None, "node/1", 40.4065, -3.6895,
               "Madrid-Puerta de Atocha", 300000),
              ("barcelona", "Barcelona-Passeig de Gràcia", "Q800446", "node/7201979113", 41.3919, 2.1650,
               "Barcelona-Passeig de Gràcia", 50000),
              ("newyork", "New York Penn Station", None, "node/2", 40.7506, -73.9935, "Pennsylvania Station", 600000),
              ("paris", "La Défense", None, "node/3", 48.8920, 2.2380, "La Défense", 241643),
              ("newyork", "World Trade Center", None, "node/4", 40.7118, -74.0110, "World Trade Center", 73251),
              ("newyork", "Jamaica", None, "node/5", 40.6996, -73.8083, "Jamaica", 100000)]
    for cid, name, qid, osm, lat, lon, want, v in served:
        o = B.match_override(ovs, "rail_station", [name], qid, lat, lon, cid, None, ids=[osm])
        assert o is not None and (o["name"], o["visitorsPerDay"]) == (want, v), (cid, name)
    assert B.match_override(ovs, "mall", ["Atlantic Terminal"], None, 40.6843, -73.9772, "newyork", None) is None
    pala = next(o for o in ovs if o["name"] == "Pala Alpitour")
    assert pala["_type"] == "stadium" and pala["_pt"]
    # no stadium override keeps the retired 0.3 factor: each is at most 0.09 × a 80 000-seat stadium
    assert all(o["visitorsPerDay"] <= 0.09 * 80_000 for o in ovs if o["_type"] == "stadium")


def test_the_curated_hubs_carry_their_source():
    with open(os.path.join(ROOT, "fleet", "poi_overrides.json")) as f:
        raw = json.load(f)
    curated = [o for o in raw if o.get("action")]
    assert len(curated) == 143 and sum(o["action"] == "add" for o in curated) == 9
    for o in curated:
        assert o.get("source") and o.get("sourceName") and o.get("basis") and o.get("confidence"), o["name"]
        assert o["action"] == "add" or o.get("matchBy") in ("wikidata", "osmId"), o["name"]
        assert (o["action"] == "add") == ("lat" in o), o["name"]


# ------------------------------------------------------------------------------------------------ stadiums, conference, malls, names
def test_a_stadium_counts_about_41_events_a_year(tmp_path):
    els = [way(1, "Allianz Arena", 45.0, 7.0, 45.002, 7.003, leisure="stadium", capacity="75 024")]
    r, doc = bake_fixture(tmp_path, els)
    assert doc["pois"][0]["visitorsPerDay"] == round(75024 * 0.09) and doc["pois"][0]["source"] == "capacity 75024"
    assert 0.08 <= B.STADIUM_FACTOR <= 0.10


def test_conference_centres_need_a_measured_size(tmp_path):
    els = [node(1, "貸会議室 A", amenity="conference_centre"),
           node(2, "Messe", lat=45.01, amenity="conference_centre", capacity="12000"),
           node(3, "Expo", lat=45.02, amenity="conference_centre", wikidata="Q3")]
    r, doc = bake_fixture(tmp_path, els, {"Q3": wd_entry(stmt("P1174", 1_825_000, "2023-01-01"))})
    by = {p["name"]: p for p in doc["pois"]}
    assert set(by) == {"Messe", "Expo"} and by["Messe"]["visitorsPerDay"] == 3600 and by["Expo"]["visitorsPerDay"] == 5000


def test_malls_mapped_twice_and_airport_terminals(tmp_path):
    els = [way(1, "The Dubai Mall", 45.0, 7.0, 45.004, 7.005, shop="mall"),
           way(2, "Dubai Mall", 45.001, 7.001, 45.003, 7.003, shop="mall"),                   # inside it
           way(3, "Souk Al Bahar", 45.003, 7.006, 45.005, 7.009, shop="mall"),                # a neighbour
           way(4, "Changi Airport Terminal 2", 45.05, 7.05, 45.055, 7.055, shop="mall"),
           way(5, "Jewel Changi Airport", 45.06, 7.06, 45.063, 7.063, shop="mall"),
           way(6, "Westfield Airport West Shopping Centre", 45.08, 7.08, 45.083, 7.083, shop="mall"),
           way(7, "Beverly Center", 45.1, 7.1, 45.103, 7.103, shop="mall"),
           way(8, "Beverly Connection Shopping Center", 45.1035, 7.1, 45.106, 7.103, shop="mall")]   # across the street
    r, doc = bake_fixture(tmp_path, els)
    names = sorted(p["name"] for p in doc["pois"])
    assert names == ["Beverly Center", "Beverly Connection Shopping Center", "Jewel Changi Airport", "Souk Al Bahar",
                     "The Dubai Mall", "Westfield Airport West Shopping Centre"]


def test_localized_names_come_from_osm_then_wikidata_and_only_when_they_differ():
    tags = {"name:en": "Shinjuku Station", "name:ja": "新宿", "name:zh": "新宿站", "name:ko": "신주쿠역"}
    labels = {"it": "stazione di Shinjuku", "en": "Shinjuku (label)", "zh-hant": "新宿車站", "fr": "gare de Shinjuku"}
    n = B.localized_names("新宿", tags, labels, "JP")
    assert n["en"] == "Shinjuku Station" and n["it"] == "stazione di Shinjuku" and n["ko"] == "신주쿠역"
    assert "ja" not in n                                          # the same as the name: not stored
    assert n["zh-Hant"] == "新宿車站" and "zh-Hans" not in n           # plain zh is not read outside CN/SG/MY
    assert B.localized_names("北京站", {"name:zh": "北京站", "name:en": "Beijing"}, {}, "CN") == {"en": "Beijing"}
    assert B.localized_names("上海", {"name:zh": "上海虹桥"}, {}, "CN")["zh-Hans"] == "上海虹桥"
    assert set(B.APP_LANGS) >= {"en", "it", "ja", "zh-Hans", "zh-Hant"} and len(B.APP_LANGS) == 26


def test_the_bake_writes_names_and_cleans_two_values_in_one_tag(tmp_path):
    els = [node(1, "東京;Tokyo", railway="station", wikidata="Q1", **{"name:en": "Tokyo Station"})]
    r, doc = bake_fixture(tmp_path, els, {"Q1": wd_entry(labels={"de": "Bahnhof Tokio", "ja": "東京"})})
    [p] = doc["pois"]
    assert p["name"] == "東京" and p["names"] == {"en": "Tokyo Station", "de": "Bahnhof Tokio"}
    assert doc["schemaVersion"] == 1
