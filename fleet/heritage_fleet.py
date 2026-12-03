#!/usr/bin/env python3
"""
heritage_fleet.py — serves the heritage layer of the 1000 cities (heritage_<id>.json.gz + heritage_cities.json): the
input of the Pro construction-cost engine ("heritage core" flag of stations, shafts and running tunnel, and the
saturation share share_c3_A). A light job (no raster work, a few KB per city): not "heavy" for the guard.

    python3 fleet/heritage_fleet.py [--seed-only] [--max-cities 12] [--max-queries 20] [--refresh-days 180]
                                    [--budget-minutes 20] [--only id,id] [--catalogue-only] [--allow-catalogue-shrink]

1. SEED (no network, idempotent). fleet/heritage_seed/heritage_seed.json.gz is the round-3 layer (Wikidata CC0 snapshot
   of 3 December 2026, rule v2) already converted by heritage_convert.py: 1000 cities, 99 KB. A city whose served file
   is missing is published from it with the seed's own bake stamp. Served files the state does not know (another host,
   a manual copy) are adopted with the stamp they carry; nothing newer is ever overwritten by the seed.
2. REFRESH (slow, Wikidata only). Cities whose stamp is older than --refresh-days (oldest first, at most --max-cities
   per run) are rebuilt from Wikidata with heritage_bake: the box queries of a batch of cities (batches sized by the
   items each city had last time), the designation labels not seen yet, the World Heritage list (cached 60 days). At
   most --max-queries SPARQL requests per run (retries count), serial, 5 s apart, generic project User-Agent, 403
   stops the run. A rebuild that looks like an outage (an empty answer, or a register city losing more than half of its
   weighted items or its register altogether) is NOT published: the old file stays and the city waits 30 days.
3. CATALOGUE heritage_cities.json: `layer` + `stamp` version the client's cache (the stamp changes exactly when a city
   file changes), every city has `generated`, which the app puts in the request (heritage_<id>.json.gz?v=<generated>),
   so a new bake is a new CDN cache entry and nothing is purged. It is never rewritten with fewer cities or fewer baked
   cities than the served one (exit 3) unless --allow-catalogue-shrink, and not at all when nothing changed.

Licence: Wikidata CC0 1.0. UNESCO World Heritage Centre boundary data (own terms) and OpenStreetMap are not used.
Paths: fleet/mtl_paths.py (METROLINE_OPS_STATE, METROLINE_DATA). Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import heritage_bake as B  # noqa: E402
import heritage_convert as C  # noqa: E402
import heritage_layer as L  # noqa: E402
import mtl_paths  # noqa: E402

_PATHS = mtl_paths.resolve()
STATE_DIR, DATA = _PATHS["state"], _PATHS["data"]
WORK = os.path.join(STATE_DIR, "heritage_work")
STATE_FILE = os.path.join(STATE_DIR, "heritage_fleet.json")
SUMMARY_FILE = os.path.join(STATE_DIR, "heritage_fleet_summary.json")
CATALOGUE = "heritage_cities.json"
WH_CACHE_DAYS = 60
LABEL_CACHE_DAYS = 180
SUSPECT_WAIT_DAYS = 30
BATCH_ITEMS = 3000          # estimated items per box query (Wikidata cuts at ~60 s: 25 dense cities took 58 s in round 3)
BATCH_CITIES = 40
LABEL_CHUNK = 200
MIN_ITEMS_EST = 100


def days_since(iso):
    try:
        return (datetime.now(timezone.utc) - datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).days
    except Exception:  # noqa: BLE001
        return 10 ** 6


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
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


def city_path(cid):
    return os.path.join(DATA, f"heritage_{cid}.json.gz")


def load_cities(path):
    doc = read_json(path, None)
    if not isinstance(doc, dict) or not isinstance(doc.get("cities"), list):
        sys.exit(f"city list not readable: {path}")
    return doc["cities"]


def new_state():
    return {"cities": {}}


def load_state():
    st = read_json(STATE_FILE, None)
    return st if isinstance(st, dict) and isinstance(st.get("cities"), dict) else new_state()


def served_catalogue():
    doc = read_json(os.path.join(DATA, CATALOGUE), None)
    out = {}
    if isinstance(doc, dict) and isinstance(doc.get("cities"), list):
        for e in doc["cities"]:
            if isinstance(e, dict) and isinstance(e.get("id"), str):
                out.setdefault(e["id"], e)
    return out


def remember(st, doc, source, nbytes):
    """The per-city facts the catalogue and the next refresh need."""
    st.update(generated=doc["generated"], source=source, coverage=doc["coverage"], share_c3_A=doc["share_c3_A"],
              entries=len(doc["entries"]), items=doc.get("evidence", {}).get("items", 0),
              weighted=doc.get("evidence", {}).get("weighted", 0), bytes=nbytes)
    st.pop("error", None)
    st.pop("adopted", None)


def publish(cid, doc, st, source):
    doc = L.validate_city_doc(doc, cid)
    data = L.gz_bytes(doc)
    L.write_atomic(city_path(cid), data)       # same volume: atomic rename, never a half-written served file
    remember(st, doc, source, len(data))


# ---------------------------------------------------------------------------------------------- 1. seed + adoption
def adopt_served(cities, state):
    """Served files unknown to the state count as baked with the stamp they carry. Returns the adopted ids."""
    adopted = []
    for c in cities:
        st = state["cities"].setdefault(c["id"], {})
        p = city_path(c["id"])
        if st.get("generated") or not os.path.exists(p):
            continue
        try:
            doc = L.validate_city_doc(L.read_gz_json(p), c["id"])
            remember(st, doc, "adopted", os.path.getsize(p))
            st["adopted"] = True
            adopted.append(c["id"])
        except Exception as e:  # noqa: BLE001
            st["error"] = f"unreadable served file: {e}"[:300]
    return adopted


def publish_seed(cities, state, seed):
    """Publishes the seed's document of every city whose file is missing. Returns the ids published."""
    done = []
    if not seed:
        return done
    for c in cities:
        st = state["cities"].setdefault(c["id"], {})
        if os.path.exists(city_path(c["id"])) and st.get("generated"):
            continue
        doc = C.seed_city_doc(seed, c["id"], c.get("bbox"))
        if doc is None:
            continue
        publish(c["id"], doc, st, "seed")
        done.append(c["id"])
    return done


# ---------------------------------------------------------------------------------------------- 2. refresh
def due_cities(cities, state, only, refresh_days, max_cities):
    """--only = exactly those ids; else cities with a stamp older than refresh_days, oldest first (a suspect or failed
    rebuild waits: a day after an error, SUSPECT_WAIT_DAYS after a rejected one)."""
    cs = state["cities"]
    if only:
        known = {c["id"]: c for c in cities}
        want = [x.strip() for x in only.split(",") if x.strip()]
        unknown = [w for w in want if w not in known]
        if unknown:
            raise SystemExit(f"--only: unknown city ids {unknown}")
        return [known[w] for w in want]
    out = []
    for c in cities:
        st = cs.get(c["id"], {})
        if not st.get("generated") or days_since(st["generated"]) < refresh_days:
            continue
        wait = SUSPECT_WAIT_DAYS if str(st.get("error", "")).startswith("suspect") else 1
        if st.get("error") and days_since(st.get("last_attempt", "")) < wait:
            continue
        out.append(c)
    out.sort(key=lambda c: (cs[c["id"]]["generated"], c.get("rank", 10 ** 6)))
    return out[:max_cities]


def make_batches(queue, state):
    """Cities grouped so that the estimated items of a box query stay under BATCH_ITEMS (a heavy city goes alone)."""
    batches, cur, est = [], [], 0
    for c in queue:
        e = max(MIN_ITEMS_EST, int(state["cities"].get(c["id"], {}).get("items") or 0))
        if cur and (est + e > BATCH_ITEMS or len(cur) >= BATCH_CITIES):
            batches.append(cur)
            cur, est = [], 0
        cur.append(c)
        est += e
    if cur:
        batches.append(cur)
    return batches


def cached(name, days):
    doc = read_json(os.path.join(WORK, name), None)
    if isinstance(doc, dict) and L.is_iso(doc.get("fetched")) and days_since(doc["fetched"]) < days:
        return doc
    return None


def get_wh(client):
    """(wh, area) from the cache (60 days) or two queries."""
    doc = cached("wh.json", WH_CACHE_DAYS)
    if doc:
        wh = {q: {"label": v["label"], "pts": {tuple(p) for p in v["pts"]}} for q, v in doc["wh"].items()}
        return wh, doc["area"]
    wh = B.wh_from_rows(client.run(B.q_wh(), timeout=120))
    area = B.area_from_rows(client.run(B.q_area(), timeout=120))
    if len(wh) < 500:                      # 3 344 are expected: a short answer is an outage, not a list
        raise B.QueryFailed(f"World Heritage list too short ({len(wh)} items)")
    write_json_atomic(os.path.join(WORK, "wh.json"), {
        "fetched": L.now_iso(), "area": area,
        "wh": {q: {"label": v["label"], "pts": sorted(v["pts"])} for q, v in wh.items()}}, compact=True)
    return wh, area


def get_labels(client, needed):
    """{designation qid: weight} for `needed`, querying only the labels not cached (cache 180 days)."""
    doc = cached("labels.json", LABEL_CACHE_DAYS) or {"fetched": L.now_iso(), "labels": {}}
    labels = doc["labels"]
    missing = sorted(q for q in needed if q not in labels)
    for i in range(0, len(missing), LABEL_CHUNK):
        chunk = missing[i:i + LABEL_CHUNK]
        rows = client.run(B.q_labels(chunk))
        got = {B.qid(x["d"]["value"]): x["dl"]["value"] for x in rows if "dl" in x}
        for q in chunk:
            labels[q] = got.get(q)          # None: no English label (weight 0, not asked again)
        write_json_atomic(os.path.join(WORK, "labels.json"), {"fetched": doc["fetched"], "labels": labels}, compact=True)
    return {q: B.designation_weight(q, labels.get(q)) for q in needed}


def grid_geometry_of(cid):
    p = os.path.join(DATA, f"grid_{cid}.json.gz")
    if not os.path.exists(p):
        return None
    try:
        return L.grid_geometry(L.read_gz_json(p))
    except Exception:  # noqa: BLE001
        return None


def suspect_reason(old, coverage, weighted):
    """Why a rebuild must not replace the old file, or None."""
    ow = int(old.get("weighted") or 0)
    if old.get("coverage") == "register":
        if coverage != "register":
            return f"register -> {coverage}"
        if ow >= 30 and weighted < ow * 0.5:
            return f"weighted items {ow} -> {weighted}"
    return None


def bake_batch(batch, wh, area, client, state, now):
    """Builds and publishes the cities of one batch from one box query. Returns (rebuilt ids, failed {id: why})."""
    rows = client.run(B.q_boxes(batch), timeout=75)
    if not rows:
        raise B.QueryFailed("empty answer for a batch of cities")
    items = B.items_from_rows(rows)
    weights = get_labels(client, B.designations_of(items))
    index = B.ItemIndex(items)
    ok, bad = [], {}
    for c in batch:
        st = state["cities"].setdefault(c["id"], {})
        entries, ev = B.build_city(c["bbox"], wh, area, index.in_bbox(c["bbox"]), weights)
        why = suspect_reason(st, ev["coverage"], ev["weighted_items"])
        if why:
            bad[c["id"]] = f"suspect rebuild kept out: {why}"
            continue
        geometry = grid_geometry_of(c["id"])
        share, basis = L.share_c3_A(entries, (c["lat"], c["lon"]), geometry)
        doc = L.city_doc(c["id"], now, ev["coverage"], entries, share, basis,
                         L.evidence_of(entries, ev["items_in_bbox"], ev["weighted_items"]), c["bbox"], geometry)
        publish(c["id"], doc, st, "wikidata")
        ok.append(c["id"])
    return ok, bad


def refresh(queue, state, client, on_city_done=None, quiet=False):
    """Rebuilds `queue` from Wikidata within the client's query cap. Returns (rebuilt, note)."""
    rebuilt, note = [], ""
    if not queue:
        return rebuilt, "nothing due"
    stack = list(reversed(make_batches(queue, state)))
    consecutive = 0
    try:
        wh, area = get_wh(client)
    except B.WikidataRefused as e:
        return rebuilt, str(e)
    except (B.QueryFailed, B.QueryBudget) as e:
        return rebuilt, f"world heritage list unavailable: {e}"
    while stack:
        batch = stack.pop()
        now = L.now_iso()
        for c in batch:
            state["cities"].setdefault(c["id"], {})["last_attempt"] = now
        if not quiet:
            print(f"== batch of {len(batch)}: {', '.join(c['id'] for c in batch[:6])}{'…' if len(batch) > 6 else ''}", flush=True)
        try:
            ok, bad = bake_batch(batch, wh, area, client, state, now)
        except B.WikidataRefused as e:
            note = f"{e}"
            break
        except B.QueryBudget as e:
            note = f"stopped: {e}"
            break
        except B.QueryFailed as e:
            consecutive += 1
            if len(batch) > 1 and consecutive < 3:           # a lighter query may pass: halve and retry
                half = len(batch) // 2
                stack.append(batch[half:])
                stack.append(batch[:half])
                continue
            for c in batch:
                state["cities"][c["id"]]["error"] = f"wikidata: {e}"[:300]
            if consecutive >= 3:
                note = "wikidata failing on 3 consecutive queries — stopping this run"
                break
            continue
        consecutive = 0
        for cid, why in bad.items():
            state["cities"][cid]["error"] = why
        rebuilt += ok
        if on_city_done:
            on_city_done()
    if not note:
        note = f"{len(rebuilt)} rebuilt"
    return rebuilt, note


# ---------------------------------------------------------------------------------------------- 3. catalogue + summary
class CatalogueShrink(Exception):
    pass


def catalogue_rows(cities, state):
    rows = []
    for c in cities:
        st = state["cities"].get(c["id"], {})
        have = bool(st.get("generated")) and os.path.exists(city_path(c["id"]))
        rows.append({"id": c["id"], "generated": st["generated"] if have else None,
                     "coverage": st.get("coverage") if have else None, "entries": st.get("entries") if have else None,
                     "share_c3_A": st.get("share_c3_A") if have else None})
    return rows


def write_catalogue(cities, state, allow_shrink=False):
    """Writes heritage_cities.json when its content changed. Returns True when written."""
    rows = catalogue_rows(cities, state)
    ids = {r["id"] for r in rows}
    baked_ids = {r["id"] for r in rows if r["generated"]}
    lost = [cid for cid, e in served_catalogue().items() if cid not in ids or (e.get("generated") and cid not in baked_ids)]
    if lost and not allow_shrink:
        raise CatalogueShrink(f"{CATALOGUE} NOT rewritten: it would drop {len(lost)} served (or baked) cities "
                              f"({', '.join(lost[:5])}{'…' if len(lost) > 5 else ''}); --allow-catalogue-shrink forces it")
    doc = L.catalogue_doc(rows)
    if L.same_catalogue(read_json(os.path.join(DATA, CATALOGUE), None), doc):
        return False
    write_json_atomic(os.path.join(DATA, CATALOGUE), doc, compact=True)
    return True


def write_summary(state, cities, note, queries, seeded, rebuilt, adopted):
    cs = state["cities"]
    baked = [v for k, v in cs.items() if v.get("generated") and k in {c["id"] for c in cities}]
    failed = {k: v.get("error") for k, v in cs.items() if v.get("error")}
    summary = {"updated": L.now_iso(), "total": len(cities), "baked": len(baked), "failed": len(failed),
               "oldest_bake": min((v["generated"] for v in baked), default=None),
               "sources": {s: sum(1 for v in baked if v.get("source") == s) for s in ("seed", "wikidata", "adopted")},
               "last_run": state.get("last_run"), "last_note": note, "queries": queries,
               "seeded": len(seeded), "adopted": len(adopted), "rebuilt": rebuilt[-20:],
               "recent_failures": dict(list(failed.items())[-10:])}
    write_json_atomic(SUMMARY_FILE, summary)
    return summary


# ---------------------------------------------------------------------------------------------- main
def main(argv=None, client_factory=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--cities", default=os.path.join(HERE, "cities_top1000.json"))
    ap.add_argument("--seed", default=C.SEED_PATH)
    ap.add_argument("--seed-only", action="store_true", help="publish the seed and the catalogue, no network")
    ap.add_argument("--catalogue-only", action="store_true", help="just rewrite heritage_cities.json and exit")
    ap.add_argument("--budget-minutes", type=float, default=20)
    ap.add_argument("--max-cities", type=int, default=12)
    ap.add_argument("--max-queries", type=int, default=20)
    ap.add_argument("--refresh-days", type=int, default=180)
    ap.add_argument("--only", default=None, help="comma-separated ids to rebuild from Wikidata now, ignoring the schedule")
    ap.add_argument("--allow-catalogue-shrink", action="store_true")
    a = ap.parse_args(argv)

    os.makedirs(WORK, exist_ok=True)
    os.makedirs(DATA, exist_ok=True)
    cities = load_cities(a.cities)
    state = load_state()
    state["last_run"] = L.now_iso()
    adopted = adopt_served(cities, state)
    seeded = [] if a.catalogue_only else publish_seed(cities, state, C.load_seed(a.seed))
    if adopted or seeded:
        print(f"adopted {len(adopted)} served files, published {len(seeded)} from the seed", flush=True)
    write_json_atomic(STATE_FILE, state)

    rebuilt, note, queries = [], "", 0
    if not a.seed_only and not a.catalogue_only:
        queue = due_cities(cities, state, a.only, a.refresh_days, a.max_cities)
        if queue:
            deadline = time.time() + a.budget_minutes * 60
            client = (client_factory or B.Wikidata)(max_queries=a.max_queries, deadline=deadline)
            refused = {"n": 0}

            def checkpoint():
                write_json_atomic(STATE_FILE, state)
                try:
                    write_catalogue(cities, state, a.allow_catalogue_shrink)
                except CatalogueShrink as e:
                    refused["n"] = 1
                    print("  " + str(e), flush=True)

            rebuilt, note = refresh(queue, state, client, on_city_done=checkpoint)
            queries = client.used
    if not note:
        note = f"{len(seeded)} seeded" if seeded else ("catalogue only" if a.catalogue_only else "nothing due")
    write_json_atomic(STATE_FILE, state)
    rc = 0
    try:
        wrote = write_catalogue(cities, state, a.allow_catalogue_shrink)
    except CatalogueShrink as e:
        note += "; " + str(e)
        wrote, rc = None, 3
    s = write_summary(state, cities, note, queries, seeded, rebuilt, adopted)
    print(f"run: {note}; catalogue {'unchanged' if wrote is False else ('NOT rewritten' if wrote is None else 'written')}; "
          f"baked {s['baked']}/{s['total']}; queries {queries}; failed {s['failed']}", flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
