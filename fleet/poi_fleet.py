#!/usr/bin/env python3
"""
poi_fleet.py — bakes the POI layer (poi_<city>.json.gz) of the world's most populous cities, a few per run, and keeps
the catalogue the app reads (poi_cities.json) up to date. Designed to be called by the ops agent twice a day with a
time budget; it is resumable, idempotent and polite to Overpass/Wikidata.

    python3 fleet/poi_fleet.py [--budget-minutes 50] [--max-cities 35] [--refresh-days 90] [--only id,id]
                               [--adopt-only] [--allow-catalogue-shrink] [--rescore]

Served poi_<city>.json.gz files the state does not know (a seeded folder) are adopted first, with the bake stamp they
were served with: the 'generated' of the served poi_cities.json, else the file's own date, else its modification time
(never "today"), so the 90-day refresh keeps its original schedule; the adoption asks Overpass nothing. An adopted
file records no Overpass query version, so it is rebaked once with the current query, by rank, within the usual cap
(the order of work below). --adopt-only does just that. poi_cities.json is never rewritten when it would list fewer cities or
fewer baked cities than the served one (unless --allow-catalogue-shrink): the run reports it and exits with 3.

Order of work: never-baked cities by rank first, then the cities whose file was built from an Overpass answer of an
older query than poi_bake.QUERY_VERSION (the state's "query"; none recorded = older), by rank, then the ones whose
bake is older than --refresh-days (oldest first). The middle group is a catch-up within the same --max-cities cap
(the Overpass rate does not change) and ends by itself: once every city has an answer of the current query the order
is the one of the first and last groups only. Only a bake from an answer of the current query records it; a rescore
or an adoption never raises it, and a cached answer of an older query is never reused instead of asking Overpass. An
outdated city whose bake failed CATCHUP_MAX_FAILS times in a row (the state's "fails", reset by a bake that succeeds)
leaves the middle group and waits for its refresh clock as before (it still counts as outdated), so a city whose
current query always fails cannot head every run, or stop every run, forever.
After each city the file is moved atomically into the served folder and poi_cities.json is regenerated, so the app
sees every city as soon as it is done. A busy Overpass (429/503/504/timeouts on every attempt) or a refused Wikidata
User-Agent ends the run early: the next run tries again. The run never schedules work past its deadline (the bake
reads `poi_bake.DEADLINE`), so the agent's timeout never kills it mid-city. An Overpass 'remark' (a partial answer)
twice for one city skips that city only. A city that failed in the last day goes after the others of its group.
Standard library only.

Caches (STATE/poi_work): the raw Overpass answer of every city (poi_<id>.osm.json.gz, kept OSM_KEEP_DAYS = 200 days,
longer than the refresh, reused by a bake for OSM_REUSE_DAYS = 14 when it comes from the current query) and the
Wikidata rows per item (poi_wd_rows.json.gz, re-asked after WD_MAX_AGE_DAYS = 30). --rescore rebuilds every city that has a cached Overpass answer (or the --only
ids) with the current rules: no Overpass query at all, Wikidata only for items missing from the cache, no cache ever
deleted; the refresh clock (osmAt, the date of the Overpass answer) does not move. A partial Wikidata answer (which
stops the run) or an Overpass 'remark' (which skips the city) publishes nothing: the city stays due. Each run first adopts newer stamps of the served catalogue
(written by fleet/poi_rescore.py), so a rescore of the served files is not undone by the next catalogue write.

Paths: fleet/mtl_paths.py (env set by the agent: METROLINE_OPS_STATE, default ~/mtld/state; METROLINE_DATA, default
~/mtld/data/demand — the folder Caddy serves as /demand/).
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import poi_bake  # noqa: E402
import mtl_paths  # noqa: E402

_PATHS = mtl_paths.resolve()
REPO, STATE, DATA = _PATHS["repo"], _PATHS["state"], _PATHS["data"]
WORK = os.path.join(STATE, "poi_work")
STATE_FILE = os.path.join(STATE, "poi_fleet.json")
SUMMARY_FILE = os.path.join(STATE, "poi_fleet_summary.json")
CATALOGUE_SCHEMA = 1
OSM_KEEP_DAYS = 200          # raw Overpass answers are kept longer than the refresh period (a rescore needs them)
OSM_REUSE_DAYS = 14          # … and reused by a bake for this long (rebake after an override edit is free)
WD_MAX_AGE_DAYS = 30         # Wikidata rows per item are re-asked after this many days (a rescore takes any age)
WD_CACHE = "poi_wd_rows.json.gz"
SLEEP_BETWEEN_CITIES_S = 60  # Overpass dispatcher penalty is capped at 60 s: a fixed floor between queries keeps the slot clean
CITY_RESERVE_S = 12 * 60     # a city is not started with less than this left: one worst-case Overpass round
ASK_OVERPASS = float("-inf")  # an osm_max_age_days no cached answer meets: poi_bake.bake asks Overpass
CATCHUP_MAX_FAILS = 3        # an outdated city whose bake failed this many times in a row leaves the catch-up (in_catch_up)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def write_json_atomic(path, obj, compact=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        if compact:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def load_cities(path):
    doc = read_json(path, None)
    if not doc or "cities" not in doc:
        sys.exit(f"city list not readable: {path}")
    return doc["cities"]


def days_since(iso):
    try:
        return (datetime.now(timezone.utc) - datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).days
    except Exception:
        return 10**6


def query_outdated(st):
    """True when the city's file was built from an Overpass answer of an older query than poi_bake.QUERY_VERSION.
    No record counts as older: every file baked before the state recorded the query (and every adopted one)."""
    q = st.get("query")
    return isinstance(q, bool) or not isinstance(q, int) or q < poi_bake.QUERY_VERSION


def failures_in_a_row(st):
    """The state's "fails": the bakes of the city that failed in a row since its last good one (0 when absent)."""
    f = st.get("fails")
    return f if isinstance(f, int) and not isinstance(f, bool) and f > 0 else 0


def in_catch_up(st):
    """An outdated city keeps its catch-up place (before the stale ones) until its bake has failed CATCHUP_MAX_FAILS
    times in a row: then it waits for its refresh clock as before the query version was recorded (each attempt still
    asks the current query). Without this, a city whose current query always fails (a remark twice, or a busy
    Overpass every time) would take a place before the refresh in every run, or stop every run, for good."""
    return query_outdated(st) and failures_in_a_row(st) < CATCHUP_MAX_FAILS


def outdated_query_count(cities, state, waiting=False):
    """Baked cities of the list whose file comes from an older query (the catch-up still to do; never-baked cities
    are total - baked); waiting=True: only those that left the catch-up after CATCHUP_MAX_FAILS failed bakes."""
    cs = state.get("cities", {})
    return sum(1 for c in cities if cs.get(c["id"], {}).get("generated") and query_outdated(cs[c["id"]])
               and (not waiting or not in_catch_up(cs[c["id"]])))


def osm_reuse(cached, rescore, forced):
    """Whether the bake rebuilds from the cached Overpass answer (poi_bake.load_osm_cache: elements, fetched, query)
    instead of asking Overpass. A rescore always does (it never asks), a forced rebake (--only) never; otherwise an
    answer at most OSM_REUSE_DAYS old, and only from the current query: an older query lacks what the new one selects
    (relation airports, the radius box), so its answer is asked again whatever its age. The 200-day keep is for
    --rescore."""
    if rescore:
        return bool(cached)
    if forced or not cached:
        return False
    return poi_bake.age_days(cached[1]) <= OSM_REUSE_DAYS and cached[2] >= poi_bake.QUERY_VERSION


def recorded_query(old, used, rescore):
    """The query version the state records once a city's file was rebuilt from an answer of version `used`
    (poi_bake.QUERY_VERSION for a live answer, the cache's own "query" for a cached one, a missing one being 1).
    None = no record (outdated). A rescore asked Overpass nothing: it never raises the record, so a city without one
    stays without and one with a record keeps min(record, used)."""
    if not rescore:
        return used
    if isinstance(old, bool) or not isinstance(old, int):
        return None
    return min(old, used)


class CatalogueShrink(Exception):
    """A rewrite of poi_cities.json would drop cities, or baked cities, that the served one lists."""


def served_catalogue():
    """{id: entry} of the served poi_cities.json, or {} when it is absent or unreadable."""
    doc = read_json(os.path.join(DATA, "poi_cities.json"), None)
    out = {}
    if isinstance(doc, dict) and isinstance(doc.get("cities"), list):
        for e in doc["cities"]:
            if isinstance(e, dict) and isinstance(e.get("id"), str):
                out.setdefault(e["id"], e)
    return out


def _is_iso(value):
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        return True
    except (TypeError, ValueError):
        return False


def write_catalogue(cities, state, allow_shrink=False):
    """poi_cities.json — what the app downloads first: every city of the fleet with its bake stamp (null = not yet).
    Raises CatalogueShrink (nothing written) when a city, or a baked city, of the served catalogue would be lost."""
    out = []
    for c in cities:
        st = state.get("cities", {}).get(c["id"], {})
        out.append({
            "id": c["id"], "name": c["name"], "names": c.get("names", [c["name"]]), "country": c.get("country"),
            "lat": c["lat"], "lon": c["lon"], "radiusKm": c.get("radiusKm"), "population": c.get("population"),
            "rank": c.get("rank"), "generated": st.get("generated"), "count": st.get("count"),
            "visitorsPerDay": st.get("visitorsPerDay"),
        })
    baked = sum(1 for e in out if e["generated"])
    ids = {e["id"] for e in out}
    baked_ids = {e["id"] for e in out if e["generated"]}
    lost = [cid for cid, e in served_catalogue().items() if cid not in ids or (e.get("generated") and cid not in baked_ids)]
    if lost and not allow_shrink:
        raise CatalogueShrink(f"poi_cities.json NOT rewritten: it would drop {len(lost)} served (or baked) cities "
                              f"({', '.join(lost[:5])}{'…' if len(lost) > 5 else ''}); --allow-catalogue-shrink forces it")
    doc = {"schemaVersion": CATALOGUE_SCHEMA, "updated": now_iso(), "baked": baked, "total": len(out),
           "source": "GeoNames cities15000 (CC BY 4.0); OpenStreetMap contributors (ODbL); Wikidata (CC0)",
           "cities": out}
    write_json_atomic(os.path.join(DATA, "poi_cities.json"), doc, compact=True)
    return baked


def write_summary(state, cities, note):
    cs = state.get("cities", {})
    baked = [v for v in cs.values() if v.get("generated")]
    failed = {k: v.get("error") for k, v in cs.items() if v.get("error")}
    oldest = min((v["generated"] for v in baked), default=None)
    summary = {
        "updated": now_iso(), "total": len(cities), "baked": len(baked), "failed": len(failed),
        "oldest_bake": oldest, "last_run": state.get("last_run"), "last_note": note,
        "last_cities": state.get("last_cities", []), "recent_failures": dict(list(failed.items())[-10:]),
        "query_version": poi_bake.QUERY_VERSION, "outdated_query": outdated_query_count(cities, state),
        "outdated_query_waiting": outdated_query_count(cities, state, waiting=True),
    }
    write_json_atomic(SUMMARY_FILE, summary)
    return summary


def prune_osm_cache():
    """Overpass answers older than OSM_KEEP_DAYS (and stray .tmp files) go; a rescore run never calls this."""
    try:
        cutoff = time.time() - OSM_KEEP_DAYS * 86400
        for name in os.listdir(WORK):
            p = os.path.join(WORK, name)
            if ((name.endswith(".osm.json") or name.endswith(".osm.json.gz")) and os.path.getmtime(p) < cutoff) \
                    or name.endswith(".tmp"):
                os.remove(p)
    except FileNotFoundError:
        pass


def cached_city_ids(cities):
    return [c["id"] for c in cities if any(os.path.exists(x) for x in poi_bake.osm_cache_paths(WORK, c["id"]))]


def reconcile_served(cities, state):
    """A served catalogue entry newer than the state (fleet/poi_rescore.py rewrote the file) is adopted: its stamp,
    count and visitors; the refresh clock osmAt keeps the date of the Overpass answer and the recorded query version
    stays as it was (a served-file rescore asks Overpass nothing). Returns the adopted ids."""
    served = served_catalogue()
    out = []
    for c in cities:
        e = served.get(c["id"]) or {}
        st = state["cities"].setdefault(c["id"], {})
        gen = e.get("generated")
        if not _is_iso(gen) or not st.get("generated") or gen <= st["generated"]:
            continue
        st.setdefault("osmAt", st["generated"])
        st.update(generated=gen, count=e.get("count"), visitorsPerDay=e.get("visitorsPerDay"))
        out.append(c["id"])
    return out


def network_sites_from_served(cities):
    """poi_bake.network_index over the served files (network items: one enrolment shared by its sites)."""
    def docs():
        for c in cities:
            p = os.path.join(DATA, f"poi_{c['id']}.json.gz")
            try:
                with gzip.open(p, "rt", encoding="utf-8") as f:
                    yield json.load(f)
            except (OSError, ValueError, EOFError):
                continue
    return poi_bake.network_index(docs())


def bake_city(c):
    return {"id": c["id"], "bbox": c["bbox"], "lat": c.get("lat"), "lon": c.get("lon"), "radiusKm": c.get("radiusKm"),
            "country": c.get("country")}


def adopt_served_files(cities, state):
    """Files already in the served folder but unknown to the state (a seeded folder, or the first 8 cities copied by
    hand) count as baked, with the stamp they were served with (see the docstring), and with no query version (an
    outdated one: the next bake asks Overpass with the current query). Returns the adopted ids."""
    served = served_catalogue()
    adopted = []
    for c in cities:
        p = os.path.join(DATA, f"poi_{c['id']}.json.gz")
        st = state["cities"].setdefault(c["id"], {})
        if st.get("generated") or not os.path.exists(p):
            continue
        try:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                doc = json.load(f)
            if not isinstance(doc, dict) or not isinstance(doc.get("pois"), list):
                raise ValueError("no pois list")
            if doc.get("cityId") not in (None, c["id"]):
                raise ValueError(f"cityId {doc.get('cityId')!r}")
            gen = (served.get(c["id"]) or {}).get("generated")
            if not _is_iso(gen):
                gen = str(doc.get("generated") or "")
                if len(gen) == 10 and _is_iso(gen + "T00:00:00Z"):
                    gen += "T00:00:00Z"
                elif not _is_iso(gen):
                    gen = datetime.fromtimestamp(os.path.getmtime(p), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            st.update(generated=gen, count=len(doc["pois"]),
                      visitorsPerDay=sum(x.get("visitorsPerDay", 0) for x in doc["pois"] if isinstance(x, dict)),
                      adopted=True)
            st.pop("error", None)
            adopted.append(c["id"])
        except Exception as e:  # noqa: BLE001
            st["error"] = f"unreadable served file: {e}"
    return adopted


def build_queue(cities, state, only, refresh_days, max_cities):
    """--only = exactly those ids (unknown ids are an error); else never-baked by rank, then the baked cities whose
    answer came from an older Overpass query (in_catch_up) by rank, then the other stale ones (oldest first). The
    groups are disjoint (a city appears once) and the middle one empties itself: with every city on the current query
    the queue is never-baked + stale, as before the query version was recorded. An outdated city out of the catch-up
    (CATCHUP_MAX_FAILS failed bakes in a row) is in the stale group when its clock says so."""
    if only:
        want = [x.strip() for x in only.split(",") if x.strip()]
        known = {c["id"]: c for c in cities}
        unknown = [w for w in want if w not in known]
        if unknown:
            raise SystemExit(f"--only: unknown city ids {unknown}")
        return [known[w] for w in want]
    cs = state["cities"]

    def failed_today(c):
        # a city that failed in the last day goes after the others of its group (never-baked, outdated query and
        # stale alike): a city whose query always times out must not head every run
        st = cs.get(c["id"], {})
        return 1 if st.get("error") and days_since(st.get("last_attempt", "")) < 1 else 0

    def by_rank(c):
        return (failed_today(c), c.get("rank", 10**6))
    never = sorted((c for c in cities if not cs.get(c["id"], {}).get("generated")), key=by_rank)
    baked = [c for c in cities if cs.get(c["id"], {}).get("generated")]
    outdated = sorted((c for c in baked if in_catch_up(cs[c["id"]])), key=by_rank)

    def clock(c):     # the date of the Overpass answer, else the bake stamp
        st = cs.get(c["id"], {})
        return st.get("osmAt") or st["generated"]
    stale = sorted((c for c in baked if not in_catch_up(cs[c["id"]]) and days_since(clock(c)) >= refresh_days),
                   key=lambda c: (failed_today(c), clock(c)))
    return (never + outdated + stale)[:max_cities]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cities", default=os.path.join(HERE, "cities_top1000.json"))
    ap.add_argument("--overrides", default=os.path.join(HERE, "poi_overrides.json"))
    ap.add_argument("--budget-minutes", type=float, default=50)
    ap.add_argument("--max-cities", type=int, default=35)
    ap.add_argument("--refresh-days", type=int, default=90)
    ap.add_argument("--only", default=None, help="comma-separated ids to (re)bake now, ignoring the schedule")
    ap.add_argument("--catalogue-only", action="store_true", help="just rewrite poi_cities.json and exit")
    ap.add_argument("--adopt-only", action="store_true", help="adopt the served files into the state and stop")
    ap.add_argument("--allow-catalogue-shrink", action="store_true",
                    help="let poi_cities.json drop cities (or baked cities) the served one lists")
    ap.add_argument("--rescore", action="store_true",
                    help="rebuild the cities with a cached Overpass answer (or --only) with the current rules: no "
                         "Overpass, Wikidata only for missing items, no cache deleted, refresh clock unchanged")
    a = ap.parse_args()

    os.makedirs(WORK, exist_ok=True)
    os.makedirs(DATA, exist_ok=True)
    cities = load_cities(a.cities)
    overrides = read_json(a.overrides, [])
    state = read_json(STATE_FILE, {"cities": {}})
    if not isinstance(state, dict) or not isinstance(state.get("cities"), dict):
        state = {"cities": {}}
    adopted = adopt_served_files(cities, state)
    if adopted:
        write_json_atomic(STATE_FILE, state)
        print(f"adopted {len(adopted)} served POI files into the state", flush=True)
    newer = reconcile_served(cities, state)
    if newer:
        write_json_atomic(STATE_FILE, state)
        print(f"adopted the newer served stamp of {len(newer)} cities (rescored files)", flush=True)

    if a.adopt_only:
        write_json_atomic(STATE_FILE, state)
        s = write_summary(state, cities, f"adopted {len(adopted)} served POI files")
        print(f"adoption: {len(adopted)} adopted; baked {s['baked']}/{s['total']}; oldest bake {s['oldest_bake']}")
        return 0

    if a.catalogue_only:
        try:
            n = write_catalogue(cities, state, a.allow_catalogue_shrink)
        except CatalogueShrink as e:
            write_json_atomic(STATE_FILE, state)
            write_summary(state, cities, str(e))
            print(str(e))
            return 3
        write_json_atomic(STATE_FILE, state)
        write_summary(state, cities, f"catalogue rewritten ({n} baked)")
        print(f"catalogue: {n}/{len(cities)} baked")
        return 0

    if a.rescore:
        cached = set(cached_city_ids(cities))
        if a.only:
            queue = build_queue(cities, state, a.only, a.refresh_days, a.max_cities)
        else:
            queue = [c for c in cities if c["id"] in cached]
    else:
        queue = build_queue(cities, state, a.only, a.refresh_days, a.max_cities)
    deadline = time.time() + a.budget_minutes * 60
    wd_cache = poi_bake.WdCache(os.path.join(WORK, WD_CACHE))
    network = network_sites_from_served(cities)
    bboxes = {c["id"]: c["bbox"] for c in cities}
    unmatched, flags = {}, 0
    poi_bake.DEADLINE = deadline + 5 * 60   # in-flight retries may spill a little past the budget, never past the agent's timeout
    done, note, refused = [], "", ""

    def catalogue():
        nonlocal refused
        try:
            return write_catalogue(cities, state, a.allow_catalogue_shrink)
        except CatalogueShrink as e:
            if not refused:
                print("  " + str(e), flush=True)
            refused = str(e)
            return None

    def failed(st):
        # a failed bake of a run that may ask Overpass, counted in a row (in_catch_up); a rescore asks nothing, and a
        # Wikidata failure leaves an answer of the current query in the cache (the next run reuses it, no new query)
        if not a.rescore:
            st["fails"] = failures_in_a_row(st) + 1

    state["last_run"] = now_iso()
    touched_network = False
    reserve = 3 * 60 if a.rescore else CITY_RESERVE_S
    for c in queue:
        if touched_network:
            time.sleep(SLEEP_BETWEEN_CITIES_S)   # the inter-city floor applies whatever the previous outcome was
            touched_network = False
        if time.time() > deadline - reserve:
            note = f"budget exhausted after {len(done)} cities"; break
        st = state["cities"].setdefault(c["id"], {})
        st["last_attempt"] = now_iso()
        # the fleet decides whether the cached answer is used (osm_reuse) and the bake follows: None = take the cache
        # whatever its age, ASK_OVERPASS = ask again. A forced rebake (--only) and an answer of an older query ask
        # Overpass again; the old answer is replaced, never deleted first
        cached = poi_bake.load_osm_cache(WORK, c["id"])
        reuse = osm_reuse(cached, a.rescore, bool(a.only))
        used_query = cached[2] if reuse else poi_bake.QUERY_VERSION   # a live answer is saved with QUERY_VERSION
        touched_network = not a.rescore and not reuse
        print(f"== {c['id']} (rank {c.get('rank')}, {c.get('name')}, {c.get('country')})", flush=True)
        if cached and not a.rescore and not reuse and cached[2] < poi_bake.QUERY_VERSION:
            print(f"  cached answer of query v{cached[2]} < v{poi_bake.QUERY_VERSION}: asking Overpass again", flush=True)
        try:
            r = poi_bake.bake(bake_city(c), WORK, overrides, wd_cache=wd_cache,
                              wd_max_age_days=None if a.rescore else WD_MAX_AGE_DAYS, network_sites=network,
                              city_bboxes=bboxes, osm_max_age_days=None if a.rescore or reuse else ASK_OVERPASS,
                              overpass_allowed=not a.rescore)
        except poi_bake.NoOsmCache as e:
            print(f"  skipped: {e}", flush=True)
            continue
        except poi_bake.OverpassBusy as e:
            st["error"] = str(e)[:300]
            failed(st)
            note = f"overpass busy at {c['id']} — stopping this run"
            print("  " + note, flush=True)
            break
        except poi_bake.OverpassIncomplete as e:
            # a partial answer (remark) twice for this city: nothing published, the city stays due, the run goes on
            st["error"] = str(e)[:300]
            failed(st)
            print(f"  {st['error']} — skipped, the city stays due", flush=True)
            continue
        except poi_bake.WikidataRefused as e:
            st["error"] = str(e)[:300]
            note = f"wikidata refused the user agent at {c['id']} — stopping this run (fix the UA, then rerun)"
            print("  " + note, flush=True)
            break
        except poi_bake.WikidataIncomplete as e:
            # nothing published, the served file and its stamp stay: the city is still due and the cached Overpass
            # answer is reused by the next run (no second query)
            st["error"] = str(e)[:300]
            note = f"wikidata incomplete at {c['id']} — stopping this run, the city stays due"
            print("  " + note, flush=True)
            break
        except Exception as e:  # noqa: BLE001
            st["error"] = f"{type(e).__name__}: {e}"[:300]
            failed(st)
            print(f"  ERROR {st['error']}", flush=True)
            continue
        if not r:
            st["error"] = "bake produced nothing"
            failed(st)
            continue
        src = os.path.join(WORK, f"poi_{c['id']}.json.gz")
        dst = os.path.join(DATA, f"poi_{c['id']}.json.gz")
        os.replace(src, dst)   # same volume (both under ~/mtld): an atomic rename, never a half-written served file
        st.update(generated=now_iso(), count=r["count"], visitorsPerDay=r["visitorsPerDay"], osmElements=r["osmElements"],
                  dropped=r["dropped"], bytes=os.path.getsize(dst), osmAt=r.get("osmFetched") or now_iso(),
                  rules=poi_bake.RULES_VERSION, flags=len(r.get("flags") or []))
        q = recorded_query(st.get("query"), used_query, a.rescore)
        if q is None:
            st.pop("query", None)
        else:
            st["query"] = q
        if r.get("unmatchedOverrides"):
            unmatched[c["id"]] = r["unmatchedOverrides"]
        flags += len(r.get("flags") or [])
        st.pop("error", None)
        st.pop("adopted", None)
        if not a.rescore:
            st.pop("fails", None)     # a good bake of the current query: the catch-up rule starts again from 0
        done.append(c["id"])
        state["last_cities"] = done[-20:]
        write_json_atomic(STATE_FILE, state)
        catalogue()

    wd_cache.save()
    if not note:
        note = (f"{len(done)} rescored" if a.rescore else f"{len(done)} baked") if queue else "nothing due"
    if flags:
        note += f"; {flags} Wikidata figures flagged"
    behind = outdated_query_count(cities, state)
    if behind:
        note += f"; {behind} cities still on an Overpass query older than v{poi_bake.QUERY_VERSION}"
        waiting = outdated_query_count(cities, state, waiting=True)
        if waiting:
            note += f" ({waiting} after {CATCHUP_MAX_FAILS} failed bakes in a row, back on the refresh clock)"
    if unmatched:
        note += "; overrides matching nothing: " + "; ".join(f"{k}: {', '.join(v)}" for k, v in unmatched.items())
        print("  overrides matching nothing: " + json.dumps(unmatched, ensure_ascii=False), flush=True)
    write_json_atomic(STATE_FILE, state)
    baked = catalogue()
    if refused:
        note += "; " + refused
    if not a.rescore:
        prune_osm_cache()
    s = write_summary(state, cities, note)
    print(f"run: {note}; catalogue {baked if baked is not None else 'NOT rewritten'}/{len(cities)} baked; "
          f"failed {s['failed']}", flush=True)
    return 3 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
