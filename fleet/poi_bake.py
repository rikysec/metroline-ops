#!/usr/bin/env python3
"""poi_bake.py — curated points of interest per city, baked once and served next to the demand grid.

For every city in cities.config.json this writes poi_<id>.json.gz: the attractors that generate trips of their
own on top of the residents + jobs of the GHSL grid (travellers at a station, fans at a stadium, visitors at a
mall, students on a campus, patients and visitors at a hospital). Each POI carries ONE number the engine uses,
`visitorsPerDay` (people entering it on an average day), its weekly profile and a display tier.

Sources: OpenStreetMap via Overpass (geometry + tags) and Wikidata via SPARQL (passengers/day P1373,
passengers/year P3872, visitors/year P1174, capacity P1083, platforms P1103, students P2196, beds P6801), plus
a small hand-kept override file (poi_overrides.json) for the hubs Wikidata leaves blank (Torino Porta Susa…).

CURATION (the point of baking instead of reading OSM live — see POI_REVIEW_2026-10-05.md; rules 2 after the POI audit
of 28 December 2026, `rules` in every file):
  • one POI per place: elements sharing a Wikidata item within 3 km, the same institution name nearby, or the same
    name within 400 m are merged; a group sits at its LARGEST member, never at the mean of its members;
  • Wikidata figures are read per statement: the latest year by P585 (never MAX), monthly series summed, deprecated
    and ended statements out, a 2020/2021 traffic count replaced by a larger one of 2014-2019, plausibility ceilings
    flagged in the log, items closed by P576/P3999/P5817 lend nothing (an airport also by P582);
  • rail stations: Wikidata, the sum of the complex's parts, or the override; otherwise 3 000/day; freight yards and
    signal posts are dropped;
  • airports: relations included, over the catalogue radius, at their largest terminal; military, heliports,
    seaplane bases, general aviation and closed fields dropped, each element on its own before it can be merged with
    the civil airport sharing its IATA code; without a count 8 000/day (international) or 2 000, also when the only
    count is from 2020 or 2021 and smaller;
  • universities: students × 0.7 (shared across the sites of an item, 40 000 at most per POI, 4 000 per site of a
    network), never for open or distance universities; farms, observatories and research institutes are not
    campuses; military, police, arts and sports academies, and small academies, capped at 4 000;
  • stadiums ≥ 10 000 seats at 0.09 × capacity; conference centres only with a capacity or a visitor count; malls
    with a footprint ≥ 10 000 m² (deduplicated, airport terminals out); hospitals with beds or a footprint ≥ 5 000 m²;
  • places under construction, planned or closed (OSM lifecycle tags, names in several languages) are dropped;
  • overrides (poi_overrides.json) apply only inside their own city, by item or name, and can add a POI at a point;
  • `names`: {app language: name} from OSM name:<lang> and Wikidata labels, only where it differs from `name`;
  • everything left over (a department, a clinic, a small arena) is dropped: it is already in the jobs layer.

Usage:  python3 poi_bake.py --out out_poi [--cities torino,milano]
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"]
WIKIDATA = "https://query.wikidata.org/sparql"
# Wikimedia User-Agent policy: client name + version + contact URL + library — never a bare/browser UA (that lands in
# the anonymous-scraper rate tier or gets blocked). The same string is sent to Overpass.
UA = "MetrolinePOIBot/1.1 (+https://metroline.app) python-urllib/3"
WIKIDATA_BATCH = 200   # QIDs per VALUES block (measured 0.9 s; hard max 500 — a GET of 500 already returns HTTP 431)

PROFILE = {"stadium": "eventPeak", "conference": "eventPeak", "mall": "weekend", "university": "weekday",
           "rail_station": "steady", "airport": "steady", "hospital": "steady"}
# Daily visitors from a size metric when no count exists (same spirit as the old client formula, calmer).
DEFAULT_VISITORS = {"rail_station": 3000, "hospital": 2000, "conference": 1500, "university": 4000}
# Ceilings for FOOTPRINT-based estimates: a campus or hospital drawn as a 25 ha landuse polygon is not 25 ha of
# building (Agraria at Grugliasco would have scored 64 000/day); real counts and overrides are never capped.
MIN_VISITORS = 500
AREA_CAP = {"university": 12_000, "hospital": 10_000, "mall": 40_000}
TIER_L, TIER_M = 50_000, 12_000
RULES_VERSION = 2               # written in every file ("rules"); the rescore of served files skips a file already at it
# A stadium's average day: about 41 events a year at 80 % of its capacity, spread over 365 days (41 × 0.8 / 365 ≈ 0.09).
# Big European stadiums host 25–45 events a year; the old 0.3 meant 110 sell-outs a year.
STADIUM_FACTOR = 0.09
CONFERENCE_FACTOR = 0.3
STUDENT_FACTOR = 0.7
BED_FACTOR = 6
# Plausibility ceilings on Wikidata figures (visitors a day, or the raw size). A figure above its ceiling is a unit or
# definition error (Borivali 2 821 000 a day, a distance university's national enrolment): it is not used, and the
# bake log flags it. The world's largest station complexes have their own, higher ceiling.
STATION_CEILING = 1_500_000
MEGA_HUB_CEILING = 4_000_000
MEGA_HUBS = {"Q801447", "Q428811", "Q173919", "Q801658", "Q801694", "Q20023052", "Q20023053", "Q986105"}  # Shinjuku,
#   Shibuya, Ikebukuro, Yokohama, Ōsaka, Umeda (2), Howrah
DAILY_CEILING = 400_000            # an airport's or a visitor attraction's yearly count / 365
STUDENT_CEILING = 60_000           # students at one place: above it the figure is a network or national total
CAPACITY_CEILING = {"stadium": 160_000, "conference": 100_000}
BEDS_CEILING = 12_000


def http_json(url, data=None, timeout=180, headers=None):
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def retry_after_s(ex, default):
    """Honour a Retry-After header (delta-seconds) on 429/503, else the given default."""
    try:
        v = ex.headers.get("Retry-After") if getattr(ex, "headers", None) else None
        return max(default, float(v)) if v and v.strip().isdigit() else default
    except Exception:
        return default


# Wall-clock limit set by the fleet (epoch seconds): no retry or sleep may be scheduled past it, so a run
# ends before the agent's timeout kills it mid-write. None = no limit (manual runs).
DEADLINE = None


def time_left():
    return float("inf") if DEADLINE is None else DEADLINE - time.time()


class OverpassBusy(Exception):
    """Overpass refused the query for load reasons (429 rate-limited / 504 dispatcher busy / timeouts) on every
    attempt, or the run's deadline leaves no room for another attempt: the caller should stop the run and come
    back later, not hammer the mirror."""


class OverpassIncomplete(Exception):
    """Overpass answered twice with a 'remark' (the query timed out or ran out of memory on the server): the element
    list is partial. A failure of this city only: nothing is baked, the city stays due and the run goes on."""


class WikidataRefused(Exception):
    """Wikidata answered 403: the User-Agent is blocked. Stop the run; retrying would make it worse."""


class WikidataIncomplete(Exception):
    """Some Wikidata batches never answered (outage, deadline): the city is not baked from a partial answer, which
    would be served for 90 days as complete. The fleet keeps the city due and publishes nothing for it."""


OVERPASS_STATUS = "https://overpass-api.de/api/status"
_overpass_dead = set()   # mirrors that timed out in this process: not tried again this run


def overpass_wait_for_slot(max_polls=5, max_wait=180):
    """Overpass fair use: ask /api/status for a free slot before each query (no Retry-After is ever sent). Returns
    the seconds waited (capped). Any failure to read the status is ignored (the query itself will tell)."""
    waited = 0.0
    for _ in range(max_polls):
        try:
            req = urllib.request.Request(OVERPASS_STATUS, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=10) as r:
                txt = r.read().decode("utf-8", "replace")
        except Exception:
            return waited
        m = re.search(r"(\d+) slots? available now", txt)
        if m and int(m.group(1)) >= 1:
            return waited
        waits = [int(x) for x in re.findall(r"in (\d+) seconds", txt)]
        pause = (min(waits) + 2) if waits else 20
        pause = min(max(pause, 2), 120)
        if waited + pause > max_wait or pause > time_left():
            return waited
        time.sleep(pause)
        waited += pause
    return waited


QUERY_VERSION = 2   # 2: aerodromes and terminals over the catalogue radius (airport_box), terminals selected


def airport_box(city):
    """bbox ∪ the square around the centre with side 2 × radiusKm: the airports of the city's catchment, which the
    tight bboxes of the pinned cities leave out (Barajas, El Prat, Heathrow). None without a centre and radius."""
    bbox = city["bbox"]
    if city.get("lat") is None or city.get("lon") is None or not city.get("radiusKm"):
        return None
    r = float(city["radiusKm"])
    dlat = r / 111.32
    dlon = r / (111.32 * max(0.05, math.cos(math.radians(city["lat"]))))
    return [round(min(bbox[0], city["lat"] - dlat), 4), round(min(bbox[1], city["lon"] - dlon), 4),
            round(max(bbox[2], city["lat"] + dlat), 4), round(max(bbox[3], city["lon"] + dlon), 4)]


def overpass_query(bbox, abox=None):
    s, w, n, e = bbox[0], bbox[1], bbox[2], bbox[3]
    bb = f"({s},{w},{n},{e})"
    ab = f"({abox[0]},{abox[1]},{abox[2]},{abox[3]})" if abox else bb
    big = (n - s) * (e - w) > 0.2
    return f"""[out:json][timeout:{90 if big else 60}][maxsize:{268435456 if big else 134217728}];(
nwr["aeroway"="aerodrome"]["name"]{ab};
nwr["aeroway"="terminal"]{ab};
nwr["railway"="station"]["name"]{bb};
nwr["leisure"="stadium"]["name"]{bb};
nwr["amenity"~"^(university|hospital|conference_centre)$"]["name"]{bb};
nwr["shop"="mall"]["name"]{bb};
);out tags bb qt;""", big


def overpass(bbox, retries=3, abox=None):
    """One request per city: tags + bounds only ("out tags bb qt"). Measured on the exact selection: the runtime is
    the bbox selection, not the output, and geometry doubles the bytes for nothing (the footprint estimate below
    uses the bounds). [timeout:60][maxsize:128 MiB]: the dispatcher admits a query only if its declared budget is
    at most half of what is free, so the defaults (180 s / 512 MiB) get 504 under load. Returns the element list,
    or raises OverpassBusy (429/503/504/timeouts on every attempt: stop the run) or OverpassIncomplete (a partial
    answer twice: skip this city); never returns None."""
    q, big = overpass_query(bbox, abox)
    body = ("data=" + urllib.parse.quote(q)).encode()
    load_errors = 0
    remarks = 0
    for attempt in range(retries):
        overpass_wait_for_slot()
        for ep in OVERPASS:
            if ep in _overpass_dead:
                continue
            primary = ep == OVERPASS[0]
            # client timeout = declared query timeout + transfer margin on the primary; a mirror that hangs is
            # given 60 s once and then skipped for the rest of the process
            timeout = (130 if big else 100) if primary else 60
            if timeout > time_left():
                raise OverpassBusy("run deadline reached before the next Overpass attempt")
            try:
                ans = http_json(ep, data=body, timeout=timeout)
            except urllib.error.HTTPError as ex:
                sys.stderr.write(f"  overpass {ep} attempt {attempt + 1}: HTTP {ex.code}\n")
                if ex.code == 400:
                    raise RuntimeError("Overpass rejected the query (400) — a bug, not load")
                if ex.code in (429, 503, 504):
                    load_errors += 1
                elif not primary:
                    _overpass_dead.add(ep)
                continue      # the next mirror, then the back-off: there is no answer to read
            except Exception as ex:
                sys.stderr.write(f"  overpass {ep} attempt {attempt + 1}: {ex}\n")
                load_errors += 1   # a read timeout is a load symptom too
                if not primary:
                    _overpass_dead.add(ep)
                continue
            # A 'remark' is a runtime error (query timed out, out of memory) with a PARTIAL element list: a failure,
            # never a city (it would be served for 90 days as complete). It is asked once more (the other mirror, or
            # the next attempt), then it is this city's failure, not the run's: OverpassIncomplete.
            remark = (str(ans.get("remark") or "").strip() or ("" if isinstance(ans.get("elements"), list) else "no elements")) \
                if isinstance(ans, dict) else "no JSON object"
            if remark:
                sys.stderr.write(f"  overpass {ep} attempt {attempt + 1}: incomplete answer ({remark[:160]})\n")
                remarks += 1
                if remarks >= 2:
                    raise OverpassIncomplete(f"Overpass answered a partial result twice ({remark[:160]})")
                continue
            return ans["elements"]
        if attempt < retries - 1:
            pause = 30 * (attempt + 1)
            if pause > time_left():
                raise OverpassBusy("run deadline reached while backing off from Overpass")
            time.sleep(pause)
    raise OverpassBusy(f"Overpass unavailable after {retries} attempts ({load_errors} load errors)")


# ---------------------------------------------------------------------------------------------- Wikidata (A3)
# One statement per row (p:/ps:/pq:), so the bake sees each figure with its date, precision and rank instead of the
# MAX over all years: a closed airport at its 2018 peak, a monthly series read as a year, a ×10 typo all came from
# MAX(). The rows are cached per item (poi_wd_rows.json.gz) and the rules below run on the cached rows, so a rule change
# needs no new query.
FIGURE_PROPS = ("P1373", "P3872", "P1174", "P1083", "P2196", "P6801")   # daily pax, annual pax, visitors/yr, capacity, students, beds
ANNUAL_PROPS = ("P3872", "P1174")                                       # counts per year: a monthly series is summed
TRAFFIC_PROPS = ("P1373", "P3872", "P1174")                             # passenger and visitor counts
PANDEMIC_YEARS = (2020, 2021)                                           # … whose latest year may be a lockdown year
PRE_PANDEMIC_FROM = 2014                                                # … then the last year from 2014 to 2019 counts
APP_LANGS = ("ar", "cs", "da", "de", "el", "en", "es", "fi", "fr", "hi", "id", "it", "ja", "ko", "nb", "nl", "pl", "pt",
             "ru", "sv", "th", "tr", "uk", "vi", "zh-Hans", "zh-Hant")
WD_LABEL_LANGS = ("ar", "cs", "da", "de", "el", "en", "es", "fi", "fr", "hi", "id", "it", "ja", "ko", "nb", "no", "nl", "pl",
                  "pt", "pt-br", "ru", "sv", "th", "tr", "uk", "vi", "zh", "zh-hans", "zh-cn", "zh-sg", "zh-hant", "zh-tw", "zh-hk")
# P5817 "state of use" values that mean the place is gone for good. Not "proposed" or "under construction": those go
# stale (Navi Mumbai is open and still says "proposed").
CLOSED_USE = {"Q11639308", "Q63065035", "Q111802839", "Q56651571", "Q104664889", "Q56556915", "Q30108381", "Q4663385",
              "Q11486291"}
WD_RANKS = {"PreferredRank": "preferred", "NormalRank": "normal", "DeprecatedRank": "deprecated"}


def _sparql(q):
    return http_json(WIKIDATA, data=("query=" + urllib.parse.quote(q)).encode(), timeout=70,
                     headers={"Accept": "application/sparql-results+json",
                              "Content-Type": "application/x-www-form-urlencoded"})["results"]["bindings"]


def _val(b, k):
    v = b.get(k, {}).get("value")
    return v if v not in (None, "") else None


def _qid(iri):
    return iri.rsplit("/", 1)[-1] if iri and "/entity/" in iri else None


def _day(v):
    """'2019-01-01T00:00:00Z' → '2019-01-01'; a blank node (unknown value) → '?'."""
    if not v:
        return None
    m = re.match(r"^(-?\d{4,})-(\d{2})-(\d{2})", v)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else "?"


def wd_queries(chunk):
    """The two SPARQL queries of one batch. The VALUES block is repeated inside every UNION branch: the query service
    does not push an outer VALUES into a union, and a branch with an unbound ?item scans the whole graph (timeout)."""
    vals = "VALUES ?item { " + " ".join("wd:" + x for x in chunk) + " } "
    pairs = " ".join(f"(p:{p} ps:{p} '{p}')" for p in FIGURE_PROPS)
    # rank and qualifiers inside each branch too: joined after the union, "?st wikibase:rank ?rank" was evaluated first
    tail = ("?st wikibase:rank ?rank . "
            "OPTIONAL { ?st pqv:P585 ?tv . ?tv wikibase:timeValue ?pit ; wikibase:timePrecision ?prec } "
            "OPTIONAL { ?st pq:P580 ?start } OPTIONAL { ?st pq:P582 ?end } ")
    q_st = ("SELECT ?item ?prop ?part ?val ?rank ?pit ?prec ?start ?end WHERE { "
            "{ " + vals + "VALUES (?p ?ps ?prop) { " + pairs + " } ?item ?p ?st . ?st ?ps ?val . " + tail + "} UNION "
            "{ " + vals + "?item wdt:P527 ?part . ?part p:P1373 ?st . ?st ps:P1373 ?val . " + tail +
            "BIND('P1373' AS ?prop) } UNION "
            "{ " + vals + "?part wdt:P361 ?item . ?part p:P1373 ?st . ?st ps:P1373 ?val . " + tail +
            "BIND('P1373' AS ?prop) } }")
    langs = ", ".join(f"'{x}'" for x in WD_LABEL_LANGS)
    branches = [f"{{ {vals}?item wdt:{k} ?v . BIND('{k}' AS ?k) }}" for k in ("P31", "P576", "P3999", "P582", "P5817", "P238")]
    branches.append("{ " + vals + "?item rdfs:label ?v . BIND(LANG(?v) AS ?lang) FILTER(?lang IN (" + langs + ")) "
                    "BIND('label' AS ?k) }")
    q_meta = "SELECT ?item ?k ?v ?lang WHERE { " + " UNION ".join(branches) + " }"
    return q_st, q_meta


def wd_parse(chunk, st_rows, meta_rows, fetched):
    """The two answers of one batch → {qid: entry}; every asked id gets an entry (an empty one = no data)."""
    out = {q: {"at": fetched, "st": [], "m": {}, "l": {}} for q in chunk}
    seen = set()
    for b in st_rows:
        q = _qid(_val(b, "item"))
        if q not in out:
            continue
        try:
            v = float(_val(b, "val"))
        except (TypeError, ValueError):
            continue    # unknown value (blank node) or not a number
        part = _qid(_val(b, "part"))
        prec = _val(b, "prec")
        row = {"p": _val(b, "prop"), "v": v, "r": WD_RANKS.get((_val(b, "rank") or "").rsplit("#", 1)[-1], "normal"),
               "t": _day(_val(b, "pit")), "pr": int(prec) if prec and prec.isdigit() else None,
               "s": _day(_val(b, "start")), "e": _day(_val(b, "end")), "part": part}
        key = (q, row["p"], part, v, row["r"], row["t"], row["s"], row["e"])
        if key in seen:
            continue      # the P527/P361 union returns a part twice
        seen.add(key)
        out[q]["st"].append(row)
    for b in meta_rows:
        q = _qid(_val(b, "item"))
        k, v = _val(b, "k"), _val(b, "v")
        if q not in out or not k or v is None:
            continue
        if k == "label":
            lang = _val(b, "lang")
            if lang:
                out[q]["l"][lang] = v
            continue
        if k in ("P31", "P5817"):
            v = _qid(v) or v
        elif k in ("P576", "P3999", "P582"):
            v = _day(v)
        lst = out[q]["m"].setdefault(k, [])
        if v not in lst:
            lst.append(v)
    return out


class WdCache:
    """Wikidata rows per item, gzip JSON {qid: entry}; `at` is the fetch day. Written atomically."""

    def __init__(self, path):
        self.path, self.rows, self.dirty = path, {}, False
        if path and os.path.exists(path):
            try:
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    doc = json.load(f)
                self.rows = doc.get("items", {}) if isinstance(doc, dict) else {}
            except (OSError, ValueError, EOFError) as ex:
                print(f"  Wikidata cache unreadable ({ex}) — starting empty")
                self.rows = {}

    def get(self, qid, max_age_days=None, today=None):
        e = self.rows.get(qid)
        if e is None:
            return None
        if max_age_days is not None:
            try:
                age = ((today or date.today()) - date.fromisoformat(e.get("at", "1970-01-01"))).days
            except ValueError:
                return None
            if age > max_age_days:
                return None
        return e

    def put(self, qid, entry):
        self.rows[qid] = entry
        self.dirty = True

    def save(self):
        if not (self.path and self.dirty):
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump({"schema": 1, "items": self.rows}, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, self.path)
        self.dirty = False


def wikidata(ids, cache=None, max_age_days=None):
    """Rows of the OSM elements' Wikidata items: two POSTs per batch (statements with their qualifiers; classes,
    closure dates, IATA, labels), strictly serial. Items in `cache` younger than `max_age_days` are not asked again
    (None = any age). A 5xx halves the batch and retries the SAME ids after the back-off. Returns (rows, complete):
    complete is False when a batch never answered or the deadline came first — the caller must not bake then."""
    ids = sorted(set(i for i in ids if i and re.match(r"^Q\d+$", i)))
    out, todo = {}, []
    for q in ids:
        e = cache.get(q, max_age_days) if cache is not None else None
        if e is not None:
            out[q] = e
        else:
            todo.append(q)
    batch = WIKIDATA_BATCH
    i = 0
    consecutive_failures = 0
    complete = True
    fetched = str(date.today())
    while i < len(todo):
        chunk = todo[i:i + batch]
        answers = None
        halved = False
        for attempt in range(5):
            if 140 > time_left():
                sys.stderr.write("  wikidata: run deadline reached — incomplete answer\n")
                return out, False
            try:
                q_st, q_meta = wd_queries(chunk)
                st_rows = _sparql(q_st)
                time.sleep(1.0)
                answers = (st_rows, _sparql(q_meta))
                break
            except urllib.error.HTTPError as ex:  # pragma: no cover
                sys.stderr.write(f"  wikidata attempt {attempt + 1}: HTTP {ex.code}\n")
                if ex.code == 403:
                    raise WikidataRefused("Wikidata refused the User-Agent (403) — stop, do not retry")
                pause = retry_after_s(ex, 5 * 2 ** attempt)
                if ex.code in (500, 502, 503, 504) and batch > 50:
                    batch //= 2
                    sys.stderr.write(f"  wikidata batch → {batch}\n")
                    halved = True
                    if pause <= time_left():
                        time.sleep(pause)
                    break   # rebuild the query with the smaller chunk, same i
                if attempt < 4 and pause <= time_left():
                    time.sleep(pause)
            except Exception as ex:  # pragma: no cover
                sys.stderr.write(f"  wikidata attempt {attempt + 1}: {ex}\n")
                pause = 5 * 2 ** attempt
                if attempt < 4 and pause <= time_left():
                    time.sleep(pause)
        if halved and answers is None:
            continue   # retry the same ids with the halved batch
        if answers is None:
            complete = False
            consecutive_failures += 1
            if consecutive_failures >= 3:
                sys.stderr.write("  wikidata: 3 consecutive failures — giving up (incomplete answer)\n")
                break
            i += len(chunk)
            continue
        consecutive_failures = 0
        for q, e in wd_parse(chunk, answers[0], answers[1], fetched).items():
            out[q] = e
            if cache is not None:
                cache.put(q, e)
        i += len(chunk)
        if i < len(todo):
            time.sleep(1.5)
    return out, complete


def _ymd(d):
    m = re.match(r"^(-?\d{4,})-(\d{2})-(\d{2})$", d or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _is_past(d, today):
    """A Wikidata date on or before today; an unknown value ('?') counts as past (dissolved, date unknown)."""
    if d == "?":
        return True
    t = _ymd(d)
    return bool(t) and t <= (today.year, today.month, today.day)


def pick_figure(rows, prop, today=None):
    """The figure of one property, as (value, year, how) or None — never MAX over the years:
    deprecated statements out; statements ended (P582) before today out when a current one exists; the latest year
    by P585 (else P580) wins, preferred rank then the largest value within that year; for annual counts (P3872,
    P1174) a year of month-precision statements is a monthly series: ≥ 6 months are summed and scaled to 12, fewer
    are not a year; an undated statement only when nothing is dated (preferred, then the largest). A traffic count
    whose latest year is 2020 or 2021 gives way to a larger count of the last year before (2014-2019: the pandemic
    years are not today's traffic), unless it is 0 (a place closed then, Atatürk); with no year before it, `how` says
    "pandemic year only" (an airport then takes its default if that is larger)."""
    today = today or date.today()
    s = [r for r in rows if r.get("p") == prop and r.get("r") != "deprecated" and r.get("v") is not None]
    if not s:
        return None
    current = [r for r in s if not (r.get("e") and _is_past(r["e"], today))]
    s = current or s

    def when(r):
        return _ymd(r.get("t")) or _ymd(r.get("s"))

    def best(rs):
        pref = [r for r in rs if r.get("r") == "preferred"]
        return max(pref or rs, key=lambda r: r["v"])

    dated = [r for r in s if when(r)]
    if not dated:
        r = best(s)
        return (r["v"], None, "undated")
    years = {}
    for r in dated:
        years.setdefault(when(r)[0], []).append(r)

    def year_value(y):
        rs = years[y]
        if prop in ANNUAL_PROPS:
            yearly = [r for r in rs if (r.get("pr") or 0) <= 9]          # year precision, or dated by P580 only
            months = {}
            for r in rs:
                if (r.get("pr") or 0) >= 10 and r.get("t"):
                    months.setdefault(_ymd(r["t"])[1], []).append(r)
            if yearly:
                return (best(yearly)["v"], y, "year")
            if len(months) >= 6:
                total = sum(best(v)["v"] for v in months.values())
                return (total * 12 / len(months), y, f"monthly {len(months)}")
            if len(months) == 1 and all((r.get("pr") or 0) >= 11 for r in rs):
                return (best(rs)["v"], y, "year")                        # a yearly figure dated by its last day
            return None       # 2-5 months of a year in progress: not a year, try the one before
        return (best(rs)["v"], y, "year")

    for y in sorted(years, reverse=True):
        got = year_value(y)
        if got is None:
            continue
        if prop in TRAFFIC_PROPS and y in PANDEMIC_YEARS and got[0] > 0:   # 0 = closed, not a lockdown
            for py in sorted((x for x in years if PRE_PANDEMIC_FROM <= x < min(PANDEMIC_YEARS)), reverse=True):
                before = year_value(py)
                if before is None:
                    continue
                if before[0] > got[0]:
                    # the latest count is a pandemic year (Bali 2020: a tenth of its traffic; Ipoh 2021): the last
                    # year before it is nearer today's traffic
                    return (before[0], py, before[2] + f", {y} pandemic year skipped")
                return got
            return (got[0], got[1], got[2] + ", pandemic year only")
        return got
    r = best(s)
    return (r["v"], None, "undated")


CLOSED_CLASS = {"Q96086516", "Q4663385", "Q11486291"}   # P31: former educational institution, former railway station,
#                                                         permanently closed school


def closed_reason(entry, today=None, ended=False):
    """Why the Wikidata item says the place is gone (P576 dissolved, P3999 closed, P5817 state of use, P31 a former
    institution or station), or None. A closure date older than a positive figure is history; so is any closure date
    when the state of use says in use (Charles de Gaulle–Étoile, closed in 1939). ended=True is the airport reading:
    an item end time (P582) counts too (Durban's old field) and "in use" does not reopen a field closed to passengers
    (Atatürk, now cargo); on a university or a hospital P582 is too often a misplaced qualifier (Üsküdar)."""
    today = today or date.today()
    m = (entry or {}).get("m", {})
    uses = m.get("P5817", [])
    for v in uses:
        if v in CLOSED_USE:
            return f"P5817 {v}"
    if uses and not ended:
        return None       # a state of use that is not "closed" (in use, proposed…) outweighs old closure dates
    # a closure date older than a positive figure of the item is history (a line closed in 1939, a station rebuilt)
    dated = [_ymd(r.get("t")) or _ymd(r.get("s")) for r in (entry or {}).get("st", [])
             if not r.get("part") and (r.get("v") or 0) > 0 and r.get("r") != "deprecated"]
    latest = max((d for d in dated if d), default=None)
    for k in ("P3999", "P576") + (("P582",) if ended else ()):
        for d in m.get(k, []):
            if _is_past(d, today) and not (latest and _ymd(d) and latest > _ymd(d)):
                return f"{k} {d}"
    for v in m.get("P31", []):
        if v in CLOSED_CLASS:
            return f"P31 {v}"
    return None


def wd_facts(entry, today=None):
    """The size signals of one item, each with the year it is for: {'daily': (v, year, how), 'annual': …,
    'visitors', 'capacity', 'students', 'beds', 'partsDaily': (sum, [part qids]) | None, 'p31': set, 'closed': str|None,
    'iata': str|None, 'labels': {lang: label}}."""
    entry = entry or {}
    rows = entry.get("st", [])
    own = [r for r in rows if not r.get("part")]
    f = {k: pick_figure(own, p, today) for k, p in (("daily", "P1373"), ("annual", "P3872"), ("visitors", "P1174"),
                                                    ("capacity", "P1083"), ("students", "P2196"), ("beds", "P6801"))}
    parts = {}
    for r in rows:
        if r.get("part"):
            parts.setdefault(r["part"], []).append(r)
    psum, pids = 0.0, []
    for pq, prow in sorted(parts.items()):
        fig = pick_figure(prow, "P1373", today)
        if fig and fig[0] > 0:
            psum += fig[0]
            pids.append(pq)
    f["partsDaily"] = (psum, pids) if pids else None
    m = entry.get("m", {})
    f["p31"] = set(m.get("P31", []))
    f["closed"] = closed_reason(entry, today)
    f["ended"] = closed_reason(entry, today, ended=True)      # airports only
    f["iata"] = (m.get("P238") or [None])[0]
    f["labels"] = dict(entry.get("l", {}))
    return f


def classify(t):
    if t.get("aeroway") == "aerodrome": return "airport"
    if t.get("aeroway") == "terminal": return "terminal"     # not a POI: the door of its airport
    if t.get("railway") == "station" and t.get("station") not in ("subway", "light_rail", "monorail", "funicular"): return "rail_station"
    if t.get("leisure") == "stadium": return "stadium"
    if t.get("amenity") == "university": return "university"
    if t.get("amenity") == "hospital": return "hospital"
    if t.get("shop") == "mall": return "mall"
    if t.get("amenity") == "conference_centre": return "conference"
    return None


def ring_area_m2(coords):
    if len(coords) < 3:
        return 0.0
    lat0 = sum(c[0] for c in coords) / len(coords)
    kx, ky = 111_320 * math.cos(math.radians(lat0)), 111_320
    pts = [(c[1] * kx, c[0] * ky) for c in coords]
    a = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]; x2, y2 = pts[(i + 1) % len(pts)]
        a += x1 * y2 - x2 * y1
    return abs(a) / 2


def meters(a, b):
    R = 6_371_000
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(min(1, math.sqrt(h)))


def fold(name):
    """Script-agnostic folding: NFKC + casefold, Latin diacritics stripped, everything that is not a word character
    dropped — so 'Barcelona - Sants' == 'Barcelona-Sants' and a Chinese or Arabic name keeps its characters (the old
    ASCII-only fold made every non-Latin name empty and merged unrelated places)."""
    n = unicodedata.normalize("NFKC", name or "").casefold()
    n = "".join(ch for ch in unicodedata.normalize("NFKD", n) if not unicodedata.combining(ch))
    return n


def institution_key(name):
    """'Università di Torino - Dipartimento di Fisica' → 'universita di torino' (the part before a separator)."""
    n = fold(name)
    n = re.split(r"\s[-–—:(]\s?|\s[-–—:(]|,", n)[0]
    n = re.sub(r"\b(dipartimento|facolta|sede|campus|aule?|segreteria|biblioteca|laboratorio|ufficio|polo|edificio|padiglione)\b.*", "", n)
    n = re.sub(r"[\W_]+", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def norm_name(name):
    """Override / duplicate key: folded, word characters only."""
    return re.sub(r"[\W_]+", "", fold(name))


# A space, no-break space, thin space or apostrophe between digit groups is a thousands separator ('60 000', "60'000").
_GROUP_SEP = re.compile(r"(?<=\d)[\s\u00a0\u2009\u202f'\u2019](?=\d{3}(?!\d))")


def parse_number(v):
    """A count as OSM or Wikidata writes it: '60,000', '60.000', '60 000' and "60'000" are all sixty thousand; '1,5' and
    '1.5' are one and a half; '41507 (2019)', '28000;30000' and '45.000-50.000' give their first figure. None when no
    figure is there. (The old parser read '60,000' as 60.0 and silently dropped the stadium.)"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = _GROUP_SEP.sub("", str(v).split(";")[0].strip())
    m = re.search(r"\d[\d.,]*", s)
    if not m:
        return None
    tok = m.group(0).rstrip(".,")
    if re.fullmatch(r"\d{1,3}(?:([.,])\d{3})(?:\1\d{3})*", tok):
        return float(re.sub(r"[.,]", "", tok))                     # 60,000 / 60.000 / 1.200.000
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+\.\d+", tok):
        return float(tok.replace(",", ""))                          # 1,234.5
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+,\d+", tok):
        return float(tok.replace(".", "").replace(",", "."))        # 1.234,5
    if re.fullmatch(r"\d+(?:[.,]\d+)?", tok):
        return float(tok.replace(",", "."))                         # 41507, 1,5, 12.25
    return float(re.match(r"\d+", tok).group(0))


def num(t, *keys):
    for k in keys:
        v = parse_number(t.get(k))
        if v is not None:
            return v
    return None


# ---------------------------------------------------------------------------------------------- lifecycle (A8)
# Places under construction, proposed, closed or abandoned generate no trips. OSM lifecycle tags first, then the name
# (checked on the folded name for Latin/Cyrillic and on the NFKC name for CJK, Hangul and Arabic, whose letters the
# fold decomposes). "(formerly X)" inside a name is a renamed place, not a closed one: "бывшая №17", "سابق" stay.
LIFECYCLE_KEYS = ("disused", "abandoned", "demolished", "razed", "removed", "destroyed", "construction", "proposed",
                  "planned")
CLOSED_STATUS = {"closed", "abandoned", "disused", "demolished", "construction", "proposed", "planned", "razed"}
LIFECYCLE_NAME = re.compile(
    r"^(?:former|abandoned|disused|demolished|defunct|closed|ehemalige[rsn]?|ancien(?:ne)?|antigu[oa]|бывш\w*|строящ\w*)\s"
    r"|[(（\[]\s*(?:closed|former(?: station)?|abandoned|disused|demolished|defunct|planned|proposed|under construction"
    r"|en construccion|en construction|in costruzione|em construcao|im bau|geschlossen|stillgelegt|cerrad[oa]"
    r"|fermee?|chius[oa]|закрыт[аоы]?|строится|в стадии строительства|u izgradnji|у изградњи|w budowie|in aanbouw"
    r"|ve vystavbe|insaat halinde|yap[iı]m asamasinda|в строительстве|у будівництві"
    r"|已?废弃|在建|拟建|规划\w*|筹建|停用|建设中|建設中|計画中|予定地?|공사중|폐역|폐쇄|مغلق|قيد الإنشاء)\s*[)）\]]"
    r"|\bunder construction\b|\ben construccion\b|\bin costruzione\b|\bem construcao\b|\bstillgelegt\b"
    r"|\bu izgradnji\b|\bw budowie\b|\bin aanbouw\b"
    r"|旧址$|跡地|قيد الإنشاء|قيد الانشاء")


def _date_parts(v):
    m = re.match(r"^\s*(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", str(v or ""))
    return tuple(int(x) for x in m.groups() if x) if m else None


def lifecycle_reason(t, name, today=None):
    """Why this element is not an operating place (a short reason), or None."""
    today = today or date.today()
    now = (today.year, today.month, today.day)
    for k in LIFECYCLE_KEYS:
        v = t.get(k)
        if v and v != "no":
            return f"{k}={v}"[:40]
    for k in ("operational_status", "status", "state"):
        if (t.get(k) or "").lower() in CLOSED_STATUS:
            return f"{k}={t[k]}"
    od = _date_parts(t.get("opening_date"))
    if od and od > now[:len(od)]:
        return f"opening_date={t['opening_date']}"
    for k in ("end_date", "closed_date", "demolished:date"):
        ed = _date_parts(t.get(k))
        if ed and ed <= now[:len(ed)]:
            return f"{k}={t[k]}"
    if name and (LIFECYCLE_NAME.search(fold(name)) or LIFECYCLE_NAME.search(unicodedata.normalize("NFKC", name).casefold())):
        return "name"
    return None


# Freight yards, marshalling yards, signal posts and depots are tagged railway=station but nobody boards there.
STATION_NONPAX = re.compile(
    r"сортировочн|грузов|сортувальн|调车场|编组站|货场|货运站|线路所|信号|貨物|操車場|güterbahnhof|guterbahnhof"
    r"|rangierbahnhof|betriebsbahnhof|betriebswerk|parkeisenbahn|\bfreight\b|\bgoods\b|marshalling|smistamento"
    r"|scalo merci|\bconcourse [a-z]\b|\brail depot\b|eisenbahnmuseum|bahnmuseum|feldbahnmuseum|railway museum")


def name_matches(rx, name):
    return bool(name) and bool(rx.search(fold(name)) or rx.search(unicodedata.normalize("NFKC", name).casefold()))


def _flag(ctx, name, qid, what, value, action):
    ctx.setdefault("flags", []).append({"name": name, "wikidata": qid, "what": what, "value": value, "action": action})


def wd_figure(ty, f, qid, name, ctx):
    """Visitors a day from the item's Wikidata figures: P1373 (daily), for a station the sum of its parts' P1373
    (Shinjuku has none of its own), P3872 (passengers a year), P1174 (visitors a year). The first one under its
    ceiling wins; a measured 0 stays 0 (the caller drops the place). (visitors, source) or (None, None)."""
    if not f or f.get("closed"):
        return None, None
    cands = []
    def only(fig):
        return " (pandemic year only)" if fig[2].endswith("pandemic year only") else ""
    d = f.get("daily")
    if d:
        cands.append((d[0], f"P1373 {d[1] or 'undated'}" + only(d)))
    parts = f.get("partsDaily")
    if ty == "rail_station" and parts and not (set(parts[1]) & ctx.get("station_qids", set())):
        cands.append((parts[0], f"P1373 parts {len(parts[1])}"))     # never when a part is a POI of its own
    a = f.get("annual")
    if a:
        cands.append((a[0] / 365, f"P3872 {a[1] or 'undated'}" + (" monthly" if a[2].startswith("monthly") else "")
                      + only(a)))
    v = f.get("visitors")
    if v:
        cands.append((v[0] / 365, f"P1174 {v[1] or 'undated'}" + only(v)))
    for val, src in cands:
        if ty == "rail_station":
            ceil = MEGA_HUB_CEILING if qid in MEGA_HUBS else STATION_CEILING
        else:
            ceil = DAILY_CEILING
        if val > ceil:
            _flag(ctx, name, qid, src, round(val), f"above the {ty} ceiling {ceil}: not used")
            continue
        return val, src
    return None, None


def wd_size(f, key, ceiling, name, qid, ctx, clamp=False):
    """A size (capacity, students, beds) from Wikidata under its ceiling; clamp=True keeps the ceiling instead."""
    fig = (f or {}).get(key)
    if not fig or (f or {}).get("closed"):
        return None
    if fig[0] > ceiling:
        _flag(ctx, name, qid, f"{key} {fig[1] or 'undated'}", round(fig[0]),
              f"above the ceiling {ceiling}: " + ("clamped" if clamp else "not used"))
        return float(ceiling) if clamp else None
    return fig[0] if fig[0] > 0 else None


# ---------------------------------------------------------------------------------------------- airports (A1, A2)
# An IATA code alone is not proof of a commercial airport: air bases, heliports, seaplane bases, flying clubs, closed
# fields and runway stands carry one too. Explicit signals only (OSM tags, Wikidata class, name); with none, an airport
# with an IATA code keeps a default, 8 000 a day with evidence of international traffic, else 2 000.
AIRPORT_P31_DROP = {
    "Q695850": "air base", "Q245016": "military base", "Q2886620": "military base", "Q62649420": "military base",
    "Q502074": "heliport", "Q534159": "heliport", "Q3143713": "seaplane base",
    "Q62782337": "general aviation", "Q3631092": "airstrip", "Q2265915": "glider field"}
AIRPORT_P31_INTL = {"Q644371"}                     # international airport
AIRPORT_P31_COMMERCIAL = {"Q644371", "Q94993988"}  # … and commercial traffic aerodrome
AIRPORT_NAME_DROP = [
    ("military", re.compile(
        r"\b(?:air ?base|air force|airforce|air station|naval air|military|militaire|militar|militare|"
        r"base aer(?:ea|ienne)|fliegerhorst|pangkalan udara|lanud|cfb|afb|raf|army|garrison|cantonment|barracks?|barraks)\b"
        r"|hava us|jet us|ana jet|基地|空军|軍用|军用|自衛隊|공군|비행단|군용|военн|војни|نظامی|عسكري|ایربیس|ائیر بیس")),
    ("heliport or seaplane base", re.compile(
        r"heliport|helipad|heliporto|helipuerto|hubschrauber|ヘリポート|直升机|헬기장|seaplane|water aerodrome"
        r"|vandflyveplads|hydrobase|wasserflug|hospital|klinikum|hopital")),
    ("general aviation", re.compile(
        r"\b(?:aero ?club|aeroclube|aero-?club|flying club|fliegerclub|segelflug|gliding|glider|airpark|air park|"
        r"airstrip|air strip|recreational|ultralight|flight school|flying school|aviation technology)\b"
        r"|通用机场|飞行学院|경비행장|ультралег")),
    ("not an airport", re.compile(
        r"\b(?:arrivals?|departures?|apron|runway|phase ii|phase 2|cargo|gate [a-z]?\d+)\b|\bterminal \d\b|موقف المدرج|المدرج")),
]
AIRPORT_NAME_INTL = re.compile(
    r"international|internacional|internazionale|internationale|uluslararasi|internasional|nemzetkozi|"
    r"国际机场|國際機場|国際空港|국제|междунар|الدولي|بين المللی|بین المللی|अंतरराष्ट्रीय|quoc te")
AIRPORT_TAGS_DROP = {"military", "private", "gliding", "airfield", "water", "heliport", "ultralight"}


def airport_verdict(name, tags, f, today=None):
    """('drop', reason) or ('keep', default visitors a day when no count is known). tags = the OSM tags of the
    airport's members merged (None in a rescore), f = wd_facts of its item (or {})."""
    today = today or date.today()
    tags, f = tags or {}, f or {}
    if f.get("ended"):
        return "drop", f"closed ({f['ended']})"
    a = f.get("annual")
    recent_pax = bool(a and a[0] > 0 and a[1] and a[1] >= today.year - 6)
    p31 = f.get("p31") or set()
    reason = None
    kind = (tags.get("aerodrome:type") or tags.get("aerodrome") or "").lower()
    if (tags.get("military") or "no") != "no" or tags.get("landuse") == "military":
        reason = "military (OSM)"
    elif any(k in AIRPORT_TAGS_DROP for k in re.split(r"[;,\s]+", kind) if k):
        reason = f"aerodrome type {kind} (OSM)"
    if not reason:
        hit = sorted(AIRPORT_P31_DROP[c] for c in p31 if c in AIRPORT_P31_DROP)
        if hit and not (p31 & AIRPORT_P31_COMMERCIAL):
            reason = hit[0] + " (Wikidata)"
    if not reason:
        for why, rx in AIRPORT_NAME_DROP:
            if name_matches(rx, name):
                reason = why + " (name)"
                break
    if reason and not (recent_pax and not reason.startswith("not an airport")):
        return "drop", reason
    intl = bool(p31 & AIRPORT_P31_INTL) or "international" in kind or name_matches(AIRPORT_NAME_INTL, name)
    return "keep", (8000.0 if intl else 2000.0)


# ---------------------------------------------------------------------------------------------- universities (A4)
STUDENT_VISITOR_CAP = 40_000     # visitors a day from students at one POI (≈ 57 000 students at 0.7)
SMALL_CAMPUS_CAP = 4_000         # an open university's exam centre, an academy without a student count
OPEN_UNIVERSITY_P31 = {"Q6755402", "Q1273097"}       # open university, virtual university (Q3351682 is "central
#                                                      university", India's federal ones: Jamia Millia, JNU, not open)
OPEN_UNIVERSITY_QIDS = {"Q2028659", "Q3694529", "Q483758", "Q6974654", "Q7894421", "Q10296832", "Q421739", "Q3679860",
                        "Q50379244"}   # IGNOU, AIOU, Anadolu, NOUN, Terbuka, Payame Noor, UNED, Arab Open University
OPEN_UNIVERSITY_NAME = re.compile(
    r"open university|national open|\bopen univ|distance (?:education|learning)|online university|virtual university"
    r"|universitas terbuka|universidad (?:nacional )?abierta|a distancia|universidade aberta|fernuniversit"
    r"|fernhochschule|teluq|teleuniversit|telematica|uninettuno|acikogretim|acik ogretim|acik ve uzaktan|uzaktan egitim"
    r"|^uned\b|\bignou\b|\baiou\b|\bunad\b|المفتوحة|پیام نور|اوپن یونیورسٹی|मुक्त विश्वविद्यालय|开放大学|广播电视大学"
    r"|放送大学|방송통신대|사이버대|открытый университет|дистанционн")
FIELD_SITE_NAME = re.compile(   # farms, experimental stations, observatories: not campuses whatever their size
    r"versuchs|\bfarm\b|\bferme\b|azienda agraria|fattoria|granja|农场|農場|试验站|实验站|试验基地|实验基地"
    r"|experimental (?:station|farm|garden|field)|field station|observator|sternwarte|osservatorio|天文台|обсерватор"
    r"|rasathane|arboretum|\bأرض\b")
RESEARCH_NAME = re.compile(
    r"research (?:centre|center|institute|station|park)|forschungs|institut de recherche|centre de recherche"
    r"|centro de investigaci|centro di ricerca|研究所|研究院|研究中心|科学院|научно-исследовательск|\bнии\b|\bран\b"
    r"|academy of sciences|akademie der wissenschaften|academie des sciences|accademia (?:nazionale )?dei lincei"
    r"|академия наук|akademia nauk|akademie ved|academia de ciencias")
TEACHING_NAME = re.compile(
    r"universit|universidad|universidade|universita|universite|university|大学|大學|college|колледж|университет"
    r"|universitesi|docencia|school|escuela|ecole|scuola|faculty|facultad|facolta|faculte|(?<!科)学院|대학")
# An academy is capped low when it trains soldiers, police, artists or athletes (small cohorts on a big ground: 육군사관학교
# has 121 ha), or when it is a small "academy" of any kind. A big academy without such a word is a university
# (РАНХиГС, AGH Kraków): the area rule applies.
SPECIAL_ACADEMY_NAME = re.compile(
    r"military|militar|militaire|militare|военн|陆军|海军|空军|国防|防衛大学|사관학교|군사|حربية|عسكرية|سپاه"
    r"|police|polizei|polizia|policia|politie|полиц|gendarm|жандарм|гражданской защиты|civil (?:defen[cs]e|protection)"
    r"|fine arts|belle arti|beaux-arts|bellas artes|kunstakademie|художеств|\bmusic|musik|musica|музык|conservator"
    r"|консерватор|ballet|балет|theat|театр|\bdance|tanzakademie|tanzhochschule|danza|\bsport|спорт|физической культуры"
    r"|физкульт")
ACADEMY_NAME = re.compile(r"academy|akademie|academia|academie|accademia|академия|akademi|академія|أكاديمية|اکادمی")
ACADEMY_AREA_M2 = 100_000      # an "academy" with at least this footprint (bounds × ratio) is scored as a campus


UNIVERSITY_WORD = re.compile(r"universit|大学|大學|университет")


def university_kind(name, f, qid, area=None):
    """'open' (open or distance university: its enrolment is national), 'field' (farm, observatory, experimental
    station), 'research' (a research institute that does not teach), 'academy' (a military, police, arts or sports
    academy, or a small academy, without a student count: capped low) or 'campus'. area = the footprint in m²."""
    p31 = (f or {}).get("p31") or set()
    if qid in OPEN_UNIVERSITY_QIDS or p31 & OPEN_UNIVERSITY_P31 or name_matches(OPEN_UNIVERSITY_NAME, name):
        return "open"
    if name_matches(FIELD_SITE_NAME, name):
        return "field"
    if name_matches(RESEARCH_NAME, name) and not name_matches(TEACHING_NAME, name):
        return "research"
    if not name_matches(UNIVERSITY_WORD, name):
        if name_matches(SPECIAL_ACADEMY_NAME, name):
            return "academy"
        if name_matches(ACADEMY_NAME, name) and (area or 0) < ACADEMY_AREA_M2:
            return "academy"
    return "campus"


def site_count(ctx, ty, qid):
    """How many POIs share this item's figure: its sites in this city, or across the fleet for a network."""
    if not qid:
        return 1
    return max(1, ctx.get("sites", {}).get((ty, qid), 1), ctx.get("network_sites", {}).get(qid, 1))


def score_place(ty, name, g, f, qid, ctx):
    """Visitors a day of one merged place: Wikidata figure, else a size rule, else a default. g = the OSM facts of the
    group (area, capacity, beds, iata, members), f = wd_facts of its item (or {}). Returns (visitors, source) or
    (None, reason): None = not an attractor."""
    default_airport = None
    if ty == "airport":
        verdict, x = airport_verdict(name, g.get("tags"), f, ctx.get("today"))
        if verdict == "drop":
            return None, x
        default_airport = x
    v, src = wd_figure(ty, f, qid, name, ctx)
    if v is not None and ty == "airport" and src.endswith("(pandemic year only)") and 0 < v < default_airport:
        # Kuantan, Ipoh: a 2021 count is a tenth of the airport's traffic; without an earlier year the default is nearer
        return default_airport, f"default airport ({src.split(' (')[0]} only, a pandemic year)"
    if v is not None:
        return v, src
    if ty == "airport":
        if not (g.get("iata") or (f or {}).get("iata")):
            return None, "no IATA code"
        if default_airport >= 8000:
            return default_airport, "default airport (international, no count)"
        return default_airport, "default airport (IATA, no count)"
    if ty == "rail_station":
        if name_matches(STATION_NONPAX, name):
            return None, "freight, yard or signal post"
        return float(DEFAULT_VISITORS[ty]), "default"
    if ty in ("stadium", "conference"):
        cap = wd_size(f, "capacity", CAPACITY_CEILING[ty], name, qid, ctx)
        osm_cap = g.get("capacity")
        if not cap and osm_cap and osm_cap <= CAPACITY_CEILING[ty]:
            cap = osm_cap
        if ty == "stadium":
            if not cap or cap < 10_000:
                return None, "stadium under 10 000 seats"
            return cap * STADIUM_FACTOR, f"capacity {cap:.0f}"
        # a conference centre is kept only with a measured size: without one it was a meeting room, a hall letter
        # or a company's office (99 % of them sat at a 1 500 default)
        if cap:
            return cap * CONFERENCE_FACTOR, f"capacity {cap:.0f}"
        return None, "conference centre without a capacity"
    if ty == "university":
        kind = university_kind(name, f, qid, g.get("area"))
        st = None if kind == "open" else wd_size(f, "students", STUDENT_CEILING, name, qid, ctx, clamp=True)
        if st:
            n = site_count(ctx, ty, qid)
            # a network (its item in places > 50 km apart) has more campuses than the top-1000 files show (Tecmilenio:
            # 2 served, about 30 in all): its share per site is capped like a small campus
            network = bool(qid) and ctx.get("network_sites", {}).get(qid, 1) > 1
            cap = SMALL_CAMPUS_CAP if network else STUDENT_VISITOR_CAP
            v = min(st / n * STUDENT_FACTOR, cap)
            return v, f"students {st:.0f}" + (f" / {n} sites" if n > 1 else "") + \
                (f" (network, capped {cap})" if network and st / n * STUDENT_FACTOR > cap else "")
        if kind in ("field", "research"):
            return None, "not a teaching campus"
        cap = SMALL_CAMPUS_CAP if kind in ("open", "academy") else AREA_CAP[ty]
        if g.get("area", 0) >= 5_000:
            v = g["area"] * 0.25
            return min(v, cap), f"area {g['area']:.0f} m2" + (f" (capped {cap}, {kind})" if v > cap and cap < AREA_CAP[ty] else "")
        if g.get("members", 1) >= 3:
            return float(DEFAULT_VISITORS[ty]), "default (multi-site)"
        return None, "small campus"
    if ty == "hospital":
        beds = wd_size(f, "beds", BEDS_CEILING, name, qid, ctx)
        if not beds and g.get("beds") and g["beds"] <= BEDS_CEILING:
            beds = g["beds"]
        if beds:
            n = site_count(ctx, ty, qid) if beds is not g.get("beds") else 1
            return beds / n * BED_FACTOR, f"beds {beds:.0f}" + (f" / {n} sites" if n > 1 else "")
        if g.get("area", 0) >= 5_000:
            return g["area"] * 0.12, f"area {g['area']:.0f} m2"
        return None, "small hospital"
    if ty == "mall":
        if name_matches(MALL_NOT, name):
            return None, "airport terminal, concourse or market"
        if g.get("area", 0) >= 10_000:
            return g["area"] * 0.6, f"area {g['area']:.0f} m2"
        return None, "small mall"
    return None, "unknown type"


# Airport terminals, station concourses and wholesale markets tagged shop=mall are not malls (Changi's terminals were
# three of Singapore's biggest "malls"); Jewel Changi Airport or Westfield Airport West are.
MALL_NOT = re.compile(
    r"(?:airport|aeroporto|aeroport|aeropuerto|flughafen|havalimani)\s*terminal|\bterminal\s*\d\b|\bconcourse\b"
    r"|\bdepartures?\b|\barrivals?\b|\bduty free\b|wholesale market|fruit (?:and|&) vegetable|تره بار|میوه و تره")
MALL_GENERIC = re.compile(
    r"\b(?:the|shopping|centre|center|mall|plaza|centro|comercial|commerciale|commercial|einkaufszentrum|galleria"
    r"|galerie|outlet|city|ttc|avm|torgovyi|tsentr)\b|购物中心|购物广场|广场|商场|ショッピングセンター|モール|쇼핑몰|торговый|центр")


def dedupe_malls(pois):
    """The same mall mapped twice (a node and its building, 'Dubai Mall' and 'The Dubai Mall'): the same name once the
    generic words are gone, within 250 m; or any two malls within 30 m. The bigger one stays. A name that only
    contains the other is NOT the same mall (Beverly Center and Beverly Connection, a mall and its numbered
    extension, the buildings of one complex: each has its own footprint and its own cap)."""
    def key(n):
        k = MALL_GENERIC.sub(" ", fold(n))
        return re.sub(r"[\W_]+", "", k)
    kept = []
    for p in sorted(pois, key=lambda p: -p["visitorsPerDay"]):
        if p["type"] == "mall":
            a = key(p["name"])
            dup = False
            for q in kept:
                if q["type"] != "mall":
                    continue
                d = meters((q["lat"], q["lon"]), (p["lat"], p["lon"]))
                b = key(q["name"])
                if d < 30 or (d < 250 and a and a == b):
                    dup = True
                    break
            if dup:
                continue
        kept.append(p)
    return kept


# ---------------------------------------------------------------------------------------------- names (A13)
# names: {app language: name} from OSM name:<lang>, else the Wikidata label, stored only where it differs from `name`
# (the local name, which stays the key). zh-Hans/zh-Hant read the plain "zh" only where that script is the local one.
_OSM_NAME_KEYS = {"nb": ("name:nb", "name:no"), "pt": ("name:pt", "name:pt-BR"),
                  "zh-Hans": ("name:zh-Hans", "name:zh-CN", "name:zh-SG"), "zh-Hant": ("name:zh-Hant", "name:zh-TW", "name:zh-HK")}
_WD_LABEL_KEYS = {"nb": ("nb", "no"), "pt": ("pt", "pt-br"), "zh-Hans": ("zh-hans", "zh-cn", "zh-sg"),
                  "zh-Hant": ("zh-hant", "zh-tw", "zh-hk")}
_ZH_PLAIN = {"zh-Hans": {"CN", "SG", "MY"}, "zh-Hant": {"TW", "HK", "MO"}}


def clean_name(n):
    """'A;B' → 'A' (two values in one tag), whitespace collapsed."""
    n = (n or "").split(";")[0]
    return re.sub(r"\s+", " ", n).strip()


def localized_names(name, tags=None, labels=None, country=None):
    tags, labels = tags or {}, labels or {}
    out = {}
    for lang in APP_LANGS:
        okeys = list(_OSM_NAME_KEYS.get(lang, (f"name:{lang}",)))
        wkeys = list(_WD_LABEL_KEYS.get(lang, (lang,)))
        if lang in _ZH_PLAIN and (country or "").upper() in _ZH_PLAIN[lang]:
            okeys.append("name:zh")
            wkeys.append("zh")
        v = next((clean_name(tags[k]) for k in okeys if tags.get(k)), None) \
            or next((clean_name(labels[k]) for k in wkeys if labels.get(k)), None)
        if v and v != name:
            out[lang] = v
    return out


def finish_visitors(ty, visitors, src):
    """Area cap, rounding and the noise floor: the visitors a POI is served with, or None (dropped)."""
    if src.startswith("area") and ty in AREA_CAP:
        visitors = min(visitors, AREA_CAP[ty])
    visitors = int(round(visitors))
    # A place with fewer than MIN_VISITORS people a day (a heliport with a yearly count in the hundreds, a tiny
    # clinic, a closed airport's 0) is not an attractor for a metro.
    return visitors if visitors >= MIN_VISITORS else None


def tier_of(visitors):
    return "L" if visitors >= TIER_L else ("M" if visitors >= TIER_M else "S")


def inside(bbox, lat, lon):
    return bbox[0] <= lat <= bbox[2] and bbox[1] <= lon <= bbox[3]


def place_airports(raws, terminals, city):
    """Airports: kept when inside the bbox or within radiusKm of the centre (the query box is wider), and moved to
    their largest passenger terminal (the door the 800 m reach is measured from), else they stay at the centre of their
    bounds. A terminal belongs to the airport whose bounds contain it (a node airport: within 2.5 km)."""
    bbox = city["bbox"]
    centre = (city["lat"], city["lon"]) if city.get("lat") is not None and city.get("lon") is not None else None
    reach = float(city.get("radiusKm") or 0) * 1000
    out = []
    for r in raws:
        if r["type"] != "airport":
            out.append(r)
            continue
        if not inside(bbox, r["lat"], r["lon"]) and not (centre and reach and meters(centre, (r["lat"], r["lon"])) <= reach):
            continue
        b = r.get("bounds")
        if b:
            mine = [t for t in terminals if b["minlat"] <= t["lat"] <= b["maxlat"] and b["minlon"] <= t["lon"] <= b["maxlon"]]
        else:
            mine = [t for t in terminals if meters((r["lat"], r["lon"]), (t["lat"], t["lon"])) <= 2500]
        if mine:
            t = max(mine, key=lambda t: (t["area"], -abs(t["lat"] - r["lat"])))
            r = dict(r, lat=t["lat"], lon=t["lon"], anchored="terminal")
        out.append(r)
    return out


# ---------------------------------------------------------------------------------------------- overrides (A7)
# poi_overrides.json: hand-curated figures for hubs Wikidata leaves blank or gets wrong. Each entry: city, name,
# visitorsPerDay, and optionally aliases, wikidata, osmId, matchBy, type, lat/lon, ifNoWikidata, and the source notes
# (OVERRIDE_KEYS). An override applies in its own city's file, and in another city's file only to a place inside its
# own city's bbox (a Torino QID gave a Belgrade station Porta Susa's 60 000; Saitama's Ōmiya is also in Tokyo's file).
# It matches a place of its type by Wikidata item or OSM id wherever the bake puts it (an airport sits at its
# terminal, kilometres from the curated point), else by name or alias; matchBy "wikidata", "osmId" or "name" allows
# only that key (two 大阪梅田 share a name). One with lat/lon matches by name only within 1.5 km of its point (also when
# one name contains the other) and, when nothing matches, is ADDED as a POI of its own (id override/<city>-<slug>),
# unless a POI of its type with its item is already there, so a renamed OSM station can no longer silently lose a
# curated hub and a found one is never counted twice. ifNoWikidata: only when the place has no Wikidata figure.
# Overrides of the baked city that match nothing are logged and returned (bake()['unmatchedOverrides']).
OVERRIDE_POINT_M = 1500
OVERRIDE_BBOX_MARGIN = 0.02     # degrees around the city's bbox
STADIUM_WORDS = re.compile(r"stadi|stadium|arena|\bpala|palasport|velodrom|coliseum|estadio|stade\b")
OVERRIDE_MATCH_BY = ("wikidata", "osmId", "name")
OVERRIDE_KEYS = {"city", "name", "visitorsPerDay", "aliases", "wikidata", "osmId", "matchBy", "type", "lat", "lon",
                 "ifNoWikidata", "action", "note",
                 # provenance, never read by the bake
                 "source", "sourceName", "year", "period", "yearNote", "basis", "arithmetic", "entriesPerDay",
                 "confidence", "alsoIn", "coordSources", "curated"}


def override_type(o):
    return o.get("type") or ("stadium" if STADIUM_WORDS.search(fold(o.get("name", ""))) else "rail_station")


def prepare_overrides(overrides):
    out = []
    for i, o in enumerate(overrides or []):
        if not isinstance(o, dict) or not o.get("city") or o.get("visitorsPerDay") is None or not o.get("name"):
            continue
        names = {norm_name(n) for n in [o["name"]] + list(o.get("aliases") or []) if n and norm_name(n)}
        osm = o.get("osmId")
        out.append(dict(o, _i=i, _names=names, _type=override_type(o), _by=o.get("matchBy"),
                        _osm=set(osm if isinstance(osm, list) else [osm]) if osm else set(),
                        _pt=(float(o["lat"]), float(o["lon"])) if o.get("lat") is not None and o.get("lon") is not None else None))
    return out


def validate_overrides(overrides, cities):
    """Problems of an override list (empty = valid). cities = {id: city entry with bbox[, lat, lon, radiusKm]}."""
    problems = []
    seen = {}
    for i, o in enumerate(overrides):
        def bad(msg):
            problems.append(f"#{i} {o.get('city') if isinstance(o, dict) else ''} {o.get('name') if isinstance(o, dict) else ''}: {msg}")
        if not isinstance(o, dict):
            bad("not an object")
            continue
        extra = set(o) - OVERRIDE_KEYS
        if extra:
            bad(f"unknown keys {sorted(extra)}")
        if o.get("city") not in cities:
            bad("city not in the fleet catalogue")
        if not isinstance(o.get("name"), str) or not o["name"].strip():
            bad("no name")
        v = o.get("visitorsPerDay")
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < MIN_VISITORS or v > MEGA_HUB_CEILING:
            bad(f"visitorsPerDay {v!r} outside {MIN_VISITORS}..{MEGA_HUB_CEILING}")
        if not isinstance(o.get("aliases", []), list) or not all(isinstance(a, str) and a for a in o.get("aliases", [])):
            bad("aliases must be a list of names")
        if o.get("wikidata") is not None and not re.fullmatch(r"Q\d+", str(o["wikidata"])):
            bad(f"wikidata {o['wikidata']!r}")
        if o.get("osmId") is not None and not re.fullmatch(r"(node|way|relation)/\d+", str(o["osmId"])):
            bad(f"osmId {o['osmId']!r}")
        by = o.get("matchBy")
        if by is not None and (by not in OVERRIDE_MATCH_BY or (by in ("wikidata", "osmId") and not o.get(by))):
            bad(f"matchBy {by!r} without its key")
        if o.get("type") is not None and o["type"] not in PROFILE:
            bad(f"type {o['type']!r}")
        if o.get("action") not in (None, "set", "add"):
            bad(f"action {o['action']!r}")
        has_pt = o.get("lat") is not None or o.get("lon") is not None
        if o.get("action") == "add" and not has_pt:
            bad("an added POI needs lat and lon")
        if has_pt:
            try:
                lat, lon = float(o["lat"]), float(o["lon"])
                box = airport_box(cities[o["city"]]) or cities[o["city"]]["bbox"]
                m = OVERRIDE_BBOX_MARGIN
                if not (box[0] - m <= lat <= box[2] + m and box[1] - m <= lon <= box[3] + m):
                    bad(f"point {lat},{lon} outside the city's reach")
            except (KeyError, TypeError, ValueError):
                bad("lat and lon must both be numbers")
        if o.get("ifNoWikidata") is not None and not isinstance(o["ifNoWikidata"], bool):
            bad("ifNoWikidata must be true or false")
        ty = override_type(o)
        by_name = by in (None, "name")       # a name that is not a key may repeat (the two 大阪梅田)
        for key in ([("wikidata", ty, o["wikidata"])] if o.get("wikidata") else []) + \
                   ([("osmId", ty, o["osmId"])] if o.get("osmId") else []) + \
                   [("name", ty, norm_name(n)) for n in [o.get("name") or ""] + list(o.get("aliases") or [])
                    if by_name and isinstance(n, str) and norm_name(n)]:
            k = (o.get("city"),) + key
            if k in seen and seen[k] != i:
                bad(f"same {key[0]} as #{seen[k]}")
            seen.setdefault(k, i)
    return problems


def override_in_scope(o, lat, lon, cid, city_bboxes):
    """Its own city's file, whatever the position (an airport of the radius box); another city's file only inside the
    override's city bbox (the same station in two overlapping city files)."""
    if o["city"] == cid:
        return True
    bb = (city_bboxes or {}).get(o["city"])
    if bb:
        m = OVERRIDE_BBOX_MARGIN
        return bb[0] - m <= lat <= bb[2] + m and bb[1] - m <= lon <= bb[3] + m
    return False


def match_override(ovs, ty, names, qid, lat, lon, cid, city_bboxes, ids=()):
    """The override for a place (its type, its names, its item, its OSM ids, its position), or None. The item first,
    then the OSM id (both without a distance limit), then the names."""
    scope = [o for o in ovs if o["_type"] == ty and override_in_scope(o, lat, lon, cid, city_bboxes)]
    if qid:
        for o in scope:
            if o.get("wikidata") == qid and o["_by"] in (None, "wikidata"):
                return o
    ids = set(ids or ())
    if ids:
        for o in scope:
            if o["_osm"] & ids and o["_by"] in (None, "osmId"):
                return o
    cand = [o for o in scope if o["_by"] in (None, "name")
            and (o["_pt"] is None or meters(o["_pt"], (lat, lon)) <= OVERRIDE_POINT_M)]
    nn = {norm_name(n) for n in names if n and norm_name(n)}
    for o in cand:
        if nn & o["_names"]:
            return o
    for o in cand:
        if o["_pt"] and any(len(a) >= 4 and len(b) >= 4 and (a in b or b in a) for a in nn for b in o["_names"]):
            return o
    return None


def add_overrides(pois, ovs, cid, matched):
    """The positioned overrides of city `cid` that matched nothing, added to `pois` (a new list) unless a POI of their
    type with their item, or their id, is already there. Returns (pois, added POIs, unmatched names)."""
    out = list(pois)
    present = {(p["type"], p.get("wikidata")) for p in out if p.get("wikidata")}
    ids = {p["id"] for p in out}
    added, unmatched = [], []
    for o in ovs:
        if o["city"] != cid or o["_i"] in matched:
            continue
        if not o["_pt"]:
            unmatched.append(o["name"])
            continue
        a = added_override_poi(o)
        if a["id"] in ids or (a["wikidata"] and (a["type"], a["wikidata"]) in present):
            print(f"  override not added, already there: {o['name']} ({a['wikidata'] or a['id']})")
            continue
        out.append(a)
        added.append(a)
        ids.add(a["id"])
        if a["wikidata"]:
            present.add((a["type"], a["wikidata"]))
    return out, added, unmatched


def check_unique_ids(pois, cid):
    seen = set()
    for p in pois:
        if p["id"] in seen:
            raise RuntimeError(f"{cid}: two POIs share the id {p['id']}")
        seen.add(p["id"])


def added_override_poi(o):
    slug = re.sub(r"[^a-z0-9]+", "-", fold(o["name"]).encode("ascii", "ignore").decode()).strip("-")
    if not slug:   # a name without Latin letters: the item, else a hash of city and name (never the file order)
        slug = (o.get("wikidata") or "").lower() or hashlib.sha1(f"{o['city']}|{o['name']}".encode("utf-8")).hexdigest()[:10]
    v = int(round(float(o["visitorsPerDay"])))
    ty = o["_type"]
    return dict(id=f"override/{o['city']}-{slug}", type=ty, name=o["name"], lat=round(o["_pt"][0], 6),
                lon=round(o["_pt"][1], 6), visitorsPerDay=v, profile=PROFILE[ty], tier=tier_of(v),
                wikidata=o.get("wikidata"), source="override (added)", merged=0)


def dedupe_stations(pois):
    """A station at the default within 300 m of a counted station whose name contains its name, or the reverse
    ('Paddington' next to 'London Paddington'), is the same station mapped twice. Both names need 4 characters:
    新大久保 (Shin-Ōkubo) contains 大久保 (Ōkubo) and is another station."""
    counted = [p for p in pois if p["type"] == "rail_station" and p["source"] != "default"]
    out = []
    for p in pois:
        if p["type"] == "rail_station" and p["source"] == "default":
            a = norm_name(p["name"])
            if any(meters((c["lat"], c["lon"]), (p["lat"], p["lon"])) < 300 and min(len(a), len(b)) >= 4
                   and (a in b or b in a) for c in counted for b in [norm_name(c["name"])]):
                continue
        out.append(p)
    return out


MERGE_NAME_M = 400              # the same place mapped twice: same name within 400 m
MERGE_KEY_M = {"university": 1500, "hospital": 400}   # same institution name (faculties of one university)
MERGE_QID_M = 3000              # same Wikidata item: one site within 3 km; farther apart they are separate sites


def merge_places(raws):
    """One group per place: elements of the same type sharing a Wikidata item within 3 km, the same institution
    name nearby, the same name within 400 m, or (airports) the same IATA code. Members are taken largest first, so a
    group sits at its largest member. A multi-site relation (university or hospital) only joins a group anchored
    inside its own box and never anchors one. Returns (groups, dropped multi-site relations)."""
    groups = []
    dropped_multisite = 0
    for r in sorted(raws, key=lambda r: (1 if r.get("multisite") else 0, -(r["area"] or 0), r["id"])):
        key = institution_key(r["name"]) if r["type"] in ("university", "hospital") else None
        nn = norm_name(r["name"])
        placed = False
        for g in groups:
            if g["type"] != r["type"]:
                continue
            d = meters((r["lat"], r["lon"]), (g["lat"], g["lon"]))
            if r.get("multisite"):
                b = r.get("bounds") or {}
                near = bool(b) and b["minlat"] <= g["lat"] <= b["maxlat"] and b["minlon"] <= g["lon"] <= b["maxlon"]
                key_near = qid_near = near
            else:
                near = d < MERGE_NAME_M
                key_near = d < MERGE_KEY_M.get(r["type"], MERGE_NAME_M)
                qid_near = d < MERGE_QID_M
            same_wd = bool(r["wd"]) and r["wd"] == g["wd"] and qid_near
            same_key = bool(key) and g["key"] == key and key_near
            # an airport's node, polygon and relation lie kilometres apart and share the IATA code or the name
            same_name = bool(nn) and nn == norm_name(g["name"]) and (near or (r["type"] == "airport" and d < 5000))
            same_iata = r["type"] == "airport" and bool(r["iata"]) and r["iata"] == g["iata"] and d < 8000
            if same_wd or same_key or same_name or same_iata:
                g["members"].append(r)
                if not r.get("multisite"):
                    g["area"] = max(g["area"], r["area"] or 0)
                if not g["wd"] and r["wd"]: g["wd"] = r["wd"]
                if not g["capacity"] and r["capacity"]: g["capacity"] = r["capacity"]
                if not g["beds"] and r["beds"]: g["beds"] = r["beds"]
                if not g["iata"] and r["iata"]: g["iata"] = r["iata"]
                placed = True
                break
        if not placed:
            if r.get("multisite"):
                dropped_multisite += 1
                continue
            groups.append(dict(type=r["type"], key=key, wd=r["wd"], lat=r["lat"], lon=r["lon"], area=r["area"] or 0,
                               name=r["name"], id=r["id"], iata=r["iata"], capacity=r["capacity"], beds=r["beds"],
                               members=[r]))
    return groups, dropped_multisite


def absorb_faculties(pois):
    """A university building scored by its footprint, within 3 km of a POI of the same institution scored by its
    students, is part of that enrolment: it is not counted again (Sapienza, UNAM, Zagreb counted 1.5–2×). Not when that
    POI holds only a network's capped share per site: the city's other buildings are not in it (King's College
    London: Waterloo at 4 000, Strand and Guy's on their own footprint)."""
    counted = [p for p in pois if p["type"] == "university" and p["source"].startswith("students")
               and "(network" not in p["source"] and p.get("_key")]
    out = []
    for p in pois:
        if p["type"] == "university" and p["source"].startswith("area") and p.get("_key") and any(
                c["_key"] == p["_key"] and meters((c["lat"], c["lon"]), (p["lat"], p["lon"])) < MERGE_QID_M
                for c in counted):
            continue
        out.append(p)
    return out


def network_index(docs, far_m=50_000, site_m=MERGE_QID_M):
    """{qid: number of sites} for the university and hospital items that appear in places more than 50 km apart
    across the served files (a university network or a national system: Tecmilenio, an open university, a hospital
    chain). docs = iterable of served POI documents. Sites closer than 3 km are one site."""
    pos = {}
    for doc in docs:
        for p in (doc or {}).get("pois", []):
            if isinstance(p, dict) and p.get("wikidata") and p.get("type") in ("university", "hospital"):
                pos.setdefault(p["wikidata"], []).append((p["lat"], p["lon"]))
    out = {}
    for q, pts in pos.items():
        sites = []
        for pt in pts:
            if not any(meters(pt, s) < site_m for s in sites):
                sites.append(pt)
        if len(sites) > 1 and max(meters(a, b) for a in sites for b in sites) > far_m:
            out[q] = len(sites)
    return out


class NoOsmCache(Exception):
    """A rebuild without Overpass (rescore) found no cached Overpass answer for the city."""


def osm_cache_paths(out_dir, cid):
    """(current, legacy): poi_<id>.osm.json.gz = {fetched, query, elements}; poi_<id>.osm.json = the bare element list
    of the first fleet (its modification time is when it was fetched)."""
    return os.path.join(out_dir, f"poi_{cid}.osm.json.gz"), os.path.join(out_dir, f"poi_{cid}.osm.json")


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_osm_cache(out_dir, cid):
    """(elements, fetched ISO time, query version) of the cached Overpass answer, or None (absent or unreadable:
    never deleted here, a new answer replaces it)."""
    cur, legacy = osm_cache_paths(out_dir, cid)
    if os.path.exists(cur):
        try:
            with gzip.open(cur, "rt", encoding="utf-8") as f:
                doc = json.load(f)
            if isinstance(doc, dict) and isinstance(doc.get("elements"), list):
                return doc["elements"], doc.get("fetched") or _iso(os.path.getmtime(cur)), int(doc.get("query") or 1)
        except (OSError, ValueError, EOFError) as ex:
            print(f"  OSM cache unreadable ({ex})")
    if os.path.exists(legacy):
        try:
            with open(legacy) as f:
                els = json.load(f)
            if isinstance(els, list):
                return els, _iso(os.path.getmtime(legacy)), 1
        except (OSError, ValueError) as ex:
            print(f"  OSM cache unreadable ({ex})")
    return None


def save_osm_cache(out_dir, cid, els, fetched):
    cur, legacy = osm_cache_paths(out_dir, cid)
    os.makedirs(out_dir, exist_ok=True)
    with gzip.open(cur + ".tmp", "wt", encoding="utf-8") as f:
        json.dump({"fetched": fetched, "query": QUERY_VERSION, "elements": els}, f, separators=(",", ":"))
    os.replace(cur + ".tmp", cur)
    if os.path.exists(legacy):
        os.remove(legacy)         # superseded by the answer just written


def age_days(iso, now=None):
    try:
        t = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return float("inf")
    return ((now or datetime.now(timezone.utc)) - t).total_seconds() / 86400


def bake(city, out_dir, overrides, wd_cache=None, wd_max_age_days=30, today=None, network_sites=None,
         city_bboxes=None, osm_max_age_days=14, overpass_allowed=True, out_path=None):
    """Bake one city into out_dir/poi_<id>.json.gz (or out_path). city = {id, bbox[, lat, lon, radiusKm, country]}.
    The cached Overpass answer is reused when it is at most osm_max_age_days old (None = any age); with
    overpass_allowed=False (a rescore) the cache is the only source and NoOsmCache is raised without one."""
    cid, bbox = city["id"], city["bbox"]
    cached = load_osm_cache(out_dir, cid)
    els = None
    if cached and (osm_max_age_days is None or not overpass_allowed or age_days(cached[1]) <= osm_max_age_days):
        els, fetched, qv = cached
        print(f"  OSM: {len(els)} elements (cached {fetched}, query v{qv})")
    elif not overpass_allowed:
        raise NoOsmCache(f"{cid}: no cached Overpass answer")
    if els is None:
        els = overpass(bbox, abox=airport_box(city))   # raises OverpassBusy when the mirrors are saturated
        fetched = _iso(time.time())
        save_osm_cache(out_dir, cid, els, fetched)
        print(f"  OSM: {len(els)} elements")

    raws, terminals = [], []
    lifecycle = 0
    for e in els:
        t = e.get("tags", {}); ty = classify(t)
        if not ty:
            continue
        if lifecycle_reason(t, t.get("name")):
            lifecycle += 1
            continue
        lat = e.get("lat") or (e.get("center") or {}).get("lat"); lon = e.get("lon") or (e.get("center") or {}).get("lon")
        geom = e.get("geometry")
        area = ring_area_m2([(p["lat"], p["lon"]) for p in geom]) if e["type"] == "way" and geom else 0.0
        if e["type"] == "relation" and geom:
            # legacy "out center geom" answer: footprint = Σ outer rings; position = centroid of the LARGEST outer ring
            rings = [[(p["lat"], p["lon"]) for p in m["geometry"]] for m in e.get("members", [])
                     if m.get("type") == "way" and m.get("role") in ("outer", "") and m.get("geometry")]
            areas = [ring_area_m2(r) for r in rings]
            if rings:
                area = sum(areas)
                big = rings[max(range(len(rings)), key=lambda i: areas[i])]
                lat = sum(c[0] for c in big) / len(big); lon = sum(c[1] for c in big) / len(big)
        b = e.get("bounds")
        if b and (lat is None or lon is None):
            lat = (b["minlat"] + b["maxlat"]) / 2; lon = (b["minlon"] + b["maxlon"]) / 2
        if b and not area:
            # "out tags bb": footprint from the bounding rectangle × the polygon/box ratio measured on the 8 cities'
            # geometry answers (1 105 ways: median 0.54; 172 multipolygon relations: median 0.44, mean 0.40 — a
            # campus relation's box spans several buildings).
            dlat = (b["maxlat"] - b["minlat"]) * 111_320.0
            dlon = (b["maxlon"] - b["minlon"]) * 111_320.0 * math.cos(math.radians((b["minlat"] + b["maxlat"]) / 2))
            area = (0.40 if e["type"] == "relation" else 0.55) * dlat * dlon
        if (lat is None or lon is None) and geom:
            lat = sum(p["lat"] for p in geom) / len(geom); lon = sum(p["lon"] for p in geom) / len(geom)
        if lat is None or lon is None:
            continue
        if ty == "terminal":
            terminals.append(dict(lat=lat, lon=lon, area=area or 0, bounds=b))
            continue
        # A university or hospital relation whose box spans more than 1.5 km (a university with several sites, a
        # hospital trust) has no single door: it may only ENRICH a group anchored by one of its buildings. Never an
        # airport: the airfield IS the relation (Orly, Linate, Schiphol were all dropped by this rule).
        multisite = False
        if e["type"] == "relation" and b and ty in ("university", "hospital"):
            diag = meters((b["minlat"], b["minlon"]), (b["maxlat"], b["maxlon"]))
            multisite = diag > 1500
        raws.append(dict(id=f"{e['type']}/{e['id']}", type=ty, name=clean_name(t.get("name")) or ty, lat=lat, lon=lon,
                         wd=t.get("wikidata"), iata=t.get("iata"), area=area, multisite=multisite, bounds=b,
                         tags=(t if ty == "airport" else None),
                         names={k: v for k, v in t.items() if k.startswith("name:")},
                         capacity=num(t, "capacity", "seats"), beds=num(t, "beds", "hospital:beds")))

    if lifecycle:
        print(f"  closed, planned or under construction: {lifecycle} dropped")
    raws = place_airports(raws, terminals, city)
    today = today or date.today()
    rows, complete = wikidata([r["wd"] for r in raws if r["wd"]], cache=wd_cache, max_age_days=wd_max_age_days)
    if wd_cache is not None:
        wd_cache.save()        # the batches that answered are kept even when the city is not baked
    if not complete:
        raise WikidataIncomplete(f"{cid}: Wikidata answered only part of the batches — nothing baked")
    wd = {q: wd_facts(e, today) for q, e in rows.items()}
    print(f"  Wikidata: {sum(1 for e in rows.values() if e.get('st') or e.get('m'))} items with data")
    ctx = {"today": today, "flags": [], "station_qids": {r["wd"] for r in raws if r["type"] == "rail_station" and r["wd"]}}

    # An air base, heliport or closed field sharing the IATA code (and the runway) of a civil airport must not join
    # its group: pooled first-wins, its military tag dropped the civil airport, or the civil airport was served under
    # the base's name and point (Jodhpur, Zaragoza). Each aerodrome element is judged on its own tags and item first.
    pre_dropped = 0
    civil = []
    for r in raws:
        if r["type"] == "airport":
            verdict, why = airport_verdict(r["name"], r.get("tags"), wd.get(r["wd"] or "", {}), today)
            if verdict == "drop":
                pre_dropped += 1
                print(f"  airport element dropped before merging: {r['name']} ({why})")
                continue
        civil.append(r)
    raws = civil
    groups, dropped_multisite = merge_places(raws)
    if dropped_multisite:
        print(f"  multi-site relations without a building of their own: {dropped_multisite} dropped")
    # same item, several sites of this city (a campus 3 km from another): the enrolment or the beds are shared
    sites = {}
    for g in groups:
        if g["wd"] and g["type"] in ("university", "hospital"):
            sites[(g["type"], g["wd"])] = sites.get((g["type"], g["wd"]), 0) + 1
    ctx["sites"] = sites
    ctx["network_sites"] = dict(network_sites or {})

    pois, dropped = [], ({"airport": pre_dropped} if pre_dropped else {})
    ovs = prepare_overrides(overrides)
    matched = set()
    for g in groups:
        ty = g["type"]; w = wd.get(g["wd"] or "", {})
        name = g["name"]
        # the group takes the name of its member with the shortest institution name (the institution itself)
        # (its position stays the one of its largest member: the mean of the members put Peking University 11 km off
        # and Mines Paris 168 km away)
        if ty in ("university", "hospital") and len(g["members"]) > 1:
            name = min((m["name"] for m in g["members"]), key=lambda n: (len(institution_key(n)), len(n)))
        ov = match_override(ovs, ty, [name] + [m["name"] for m in g["members"]], g["wd"], g["lat"], g["lon"], cid,
                            city_bboxes, ids=[m["id"] for m in g["members"]])
        if ov is not None:
            matched.add(ov["_i"])
            if ov.get("ifNoWikidata") and wd_figure(ty, w, g["wd"], name, {})[0] is not None:
                ov = None     # Wikidata has a figure: the override steps back
        if ov:
            visitors, src = float(ov["visitorsPerDay"]), "override"
        else:
            tags = {}
            for m in g["members"]:
                tags.update({k: v for k, v in (m.get("tags") or {}).items() if k not in tags})
            visitors, src = score_place(ty, name, {"area": g["area"], "capacity": g["capacity"], "beds": g["beds"],
                                                   "iata": g["iata"] or tags.get("iata"), "members": len(g["members"]),
                                                   "tags": tags}, w, g["wd"], ctx)
        if visitors is None:
            dropped[ty] = dropped.get(ty, 0) + 1; continue
        visitors = finish_visitors(ty, visitors, src)
        if visitors is None:
            dropped[ty] = dropped.get(ty, 0) + 1; continue
        if w.get("closed"):
            _flag(ctx, name, g["wd"], "closed", w["closed"],
                  "Wikidata figures not used (an open place with a closed item: check its OSM wikidata tag)")
        tier = tier_of(visitors)
        shown = (ov.get("name") if ov else None) or name
        name_tags = {}
        for m in g["members"]:
            name_tags.update({k: v for k, v in (m.get("names") or {}).items() if k not in name_tags})
        poi = dict(id=g["id"], type=ty, name=shown, lat=round(g["lat"], 6), lon=round(g["lon"], 6),
                   visitorsPerDay=visitors, profile=PROFILE[ty], tier=tier, wikidata=g["wd"], source=src,
                   merged=len(g["members"]), _ov=(ov["_i"] if ov else None), _key=g["key"])
        names = localized_names(shown, name_tags, w.get("labels"), city.get("country"))
        if names:
            poi["names"] = names
        pois.append(poi)
    # Two groups that resolved to the SAME override are the same place mapped twice (node + area far apart,
    # "Paddington" + "London Paddington"): keep the first, drop the rest.
    seen_ov, deduped = set(), []
    for p in pois:
        key = p.pop("_ov", None)
        if key is not None:
            if key in seen_ov:
                continue
            seen_ov.add(key)
        deduped.append(p)
    deduped, added, unmatched = add_overrides(deduped, ovs, cid, matched)
    for a in added:
        print(f"  override added (no OSM match): {a['name']} {a['visitorsPerDay']}/day")
    if unmatched:
        print(f"  OVERRIDES THAT MATCH NOTHING ({len(unmatched)}): " + ", ".join(unmatched))
    pois = dedupe_malls(dedupe_stations(absorb_faculties(deduped)))
    check_unique_ids(pois, cid)
    for p in pois:
        p.pop("_key", None)
    pois.sort(key=lambda p: -p["visitorsPerDay"])
    out = dict(cityId=cid, generated=str(date.today()), schemaVersion=1, rules=RULES_VERSION, osmDate=fetched[:10],
               source="OpenStreetMap (Overpass) + Wikidata; curated by tools/ghsl-bake/poi_bake.py", pois=pois)
    path = out_path or os.path.join(out_dir, f"poi_{cid}.json.gz")
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    by_type = {}
    for p in pois:
        by_type.setdefault(p["type"], [0, 0]); by_type[p["type"]][0] += 1; by_type[p["type"]][1] += p["visitorsPerDay"]
    print(f"  → {path}: {len(pois)} POI (dropped {dropped}) size={os.path.getsize(path)//1024} KB")
    for ty, (n, v) in sorted(by_type.items(), key=lambda kv: -kv[1][1]):
        print(f"     {ty:13s} n={n:3d} visitors/day={v:8d}")
    for p in pois[:8]:
        print(f"     {p['visitorsPerDay']:7d} {p['tier']} {p['type']:12s} {p['name'][:40]:40s} [{p['source']}]")
    gaps = [p for p in pois if p["type"] == "rail_station" and p["source"] == "default"]
    if gaps:
        print(f"     stations without a count (default {DEFAULT_VISITORS['rail_station']}/day): " + ", ".join(p["name"] for p in gaps[:12]))
    for fl in ctx["flags"][:40]:
        print(f"     FLAG {fl['name'][:40]} [{fl['wikidata']}] {fl['what']} = {fl['value']}: {fl['action']}")
    return dict(cityId=cid, path=path, count=len(pois), visitorsPerDay=sum(p["visitorsPerDay"] for p in pois),
                dropped=dropped, generated=out["generated"], osmElements=len(els), flags=ctx["flags"],
                unmatchedOverrides=unmatched, osmFetched=fetched)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--config", default=os.path.join(HERE, "cities.config.json"))
    ap.add_argument("--overrides", default=os.path.join(HERE, "poi_overrides.json"))
    ap.add_argument("--cities", default=None)
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    overrides = json.load(open(a.overrides)) if os.path.exists(a.overrides) else []
    want = set(a.cities.split(",")) if a.cities else None
    for c in cfg["cities"]:
        if want and c["id"] not in want:
            continue
        print(f"== {c['id']}", flush=True)
        bake(c, a.out, overrides)
        time.sleep(3)


if __name__ == "__main__":
    main()
