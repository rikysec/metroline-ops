#!/usr/bin/env python3
"""
poi_rescore.py — applies the POI rules 2 (fleet/poi_bake.py) to SERVED poi_<city>.json.gz files, without Overpass:
every rule that needs only the served POI (its type, name, position, Wikidata item and the figure its `source` names)
and Wikidata. The next bake of each city with the current Overpass query (fleet/poi_fleet.py rebakes first the cities
whose file comes from an older query, then the 90-day refresh) brings what needs OSM again: relation airports, the
terminals, the radius box, OSM name:<lang> and lifecycle tags.

    python3 fleet/poi_rescore.py --served --dry-run          # the served folder (fleet/mtl_paths.py): report only
    python3 fleet/poi_rescore.py --served                    # rewrite the files and poi_cities.json
    python3 fleet/poi_rescore.py --dir FOLDER [--only id,id] [--index-dir FOLDER]
    python3 fleet/poi_rescore.py FILE.json.gz [FILE.json.gz …] [--catalogue …/poi_cities.json]

Works only on the files, or the directory, named on the command line. Per POI, from the served file:
  • airports: military, heliports, seaplane bases, general aviation, runway stands and closed fields (names,
    Wikidata class, P3999/P576/P582) are dropped; counts re-read by date (monthly series summed); defaults 8 000
    (international) or 2 000;
  • Wikidata figures re-read per statement (latest year, ceilings), station complexes summed over their parts;
  • universities: open/distance universities lose their enrolment, network items share it across their sites,
    40 000 a day at most from students, farms/observatories/research institutes dropped, academies capped;
  • overrides re-matched with the scoped, typed mechanism (the Belgrade "Torino Porta Susa" goes back to its own
    name, the Wikidata label, and figure), the positioned ones added where missing; a POI that only an override sized
    and that no override matches now (the Atlantic Terminal mall) is sized again from Wikidata or dropped until the
    next bake measures it;
  • lifecycle names, freight yards, conference centres without a capacity, airport-terminal malls dropped;
    same-item duplicates within 3 km, the same station or mall mapped twice merged;
  • stadiums at 0.09 × capacity (the capacity read back from the source string, or from 0.3 × of rules 1);
  • names from Wikidata labels; POIs other than airports beyond max(25, 1.5 × radiusKm) km of the city (a position
    averaged across distant sites by rules 1) dropped. Positions inside that reach stay as served.
Then tier, count, visitors and the stamp of poi_cities.json.

Undo:   python3 fleet/poi_rescore.py --served --restore ~/mtld/state/poi_rescore/<stamp>/backup
        (the files back, each catalogue entry with a new stamp so the apps download them again).

Safety: --dry-run changes nothing served: it writes the report and fills the Wikidata row cache (so the real run
asks Wikidata nothing again). Every file rewritten is first copied to <work>/backup/, then replaced
atomically (same folder, os.replace); a file is rewritten only when its content changes, and files already at rules
2 are skipped (--force rescores them anyway): running it twice changes nothing. Wikidata is asked in batches of
poi_bake.WIKIDATA_BATCH for the items missing from the row cache, within --budget-minutes; a city with an item that
could not be fetched is left as it is (reported). Overpass is never called.

The report: <work>/report.json (per city: before/after count and visitors, the biggest changes, dropped and added
POIs, flags) and <work>/report.txt; <work> defaults to STATE/poi_rescore/<UTC stamp>/ (fleet/mtl_paths.py).
Standard library only, Python >= 3.9.
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import re
import shutil
import sys
import time
from datetime import date, datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import poi_bake as B  # noqa: E402
import mtl_paths  # noqa: E402

FAR_FACTOR, FAR_MIN_KM = 1.5, 25.0     # the app's PoiCatalogue.reach: max(25, 1.5 × radiusKm)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_gz(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def gz_bytes(doc):
    """Deterministic bytes (no gzip timestamp): the same content gives the same file."""
    return gzip.compress(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0)


def write_atomic(path, data, backup_dir=None):
    if backup_dir and os.path.exists(path):
        os.makedirs(backup_dir, exist_ok=True)
        shutil.copy2(path, os.path.join(backup_dir, os.path.basename(path)))
    tmp = path + ".rescore.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def facts_from_source(p):
    """What the served POI still says about its size: the `source` string names the rule and, from rules 2 on, the
    raw figure ('area 41040 m2', 'capacity 41507', 'beds 1200'). Rules 1 wrote 'capacity' and 'beds' bare: the figure
    is read back from the visitors (capacity × 0.3, beds × 6)."""
    src = str(p.get("source") or "")
    v = float(p.get("visitorsPerDay") or 0)
    g = {"area": 0.0, "capacity": None, "beds": None, "iata": None, "members": int(p.get("merged") or 1), "tags": None}
    m = re.match(r"^(area|capacity|beds)\s+([\d.]+)", src)
    if m:
        g[{"area": "area", "capacity": "capacity", "beds": "beds"}[m.group(1)]] = float(m.group(2))
    elif src == "capacity":
        g["capacity"] = v / 0.3
    elif src == "beds":
        g["beds"] = v / B.BED_FACTOR
    if src.startswith("default airport"):
        g["iata"] = "?"          # it was kept for its IATA code
    if src.startswith("default (multi-site)"):
        g["members"] = max(3, g["members"])
    return g


def label_name(f, country=None):
    labels = (f or {}).get("labels") or {}
    return labels.get("en") or next(iter(sorted(labels.values())), None)


def rescore_doc(doc, entry, rows, overrides, network, city_bboxes, today=None):
    """(new document, report) for one served document. rows = {qid: poi_bake row entry} (must hold every item of the
    document), overrides = poi_bake.prepare_overrides(...), entry = the city's catalogue entry (lat, lon, radiusKm,
    country)."""
    today = today or date.today()
    cid = doc.get("cityId") or entry.get("id")
    country = entry.get("country")
    centre = (entry["lat"], entry["lon"]) if entry.get("lat") is not None and entry.get("lon") is not None else None
    reach_m = max(FAR_MIN_KM, FAR_FACTOR * float(entry.get("radiusKm") or 12)) * 1000
    old = [p for p in doc.get("pois", []) if isinstance(p, dict) and p.get("type") in B.PROFILE]
    facts = {q: B.wd_facts(e, today) for q, e in rows.items()}
    ctx = {"today": today, "flags": [], "network_sites": dict(network or {}),
           "station_qids": {p["wikidata"] for p in old if p["type"] == "rail_station" and p.get("wikidata")}}
    dropped, kept = [], []

    def drop(p, why):
        dropped.append({"id": p.get("id"), "type": p["type"], "name": p.get("name"), "visitorsPerDay": p.get("visitorsPerDay"),
                        "why": why})

    # same item, same type, within 3 km: one place (the bigger stays); farther apart: separate sites
    by_vis = sorted(old, key=lambda p: -(p.get("visitorsPerDay") or 0))
    first = []
    for p in by_vis:
        q = p.get("wikidata")
        twin = q and next((k for k in first if k["type"] == p["type"] and k.get("wikidata") == q and
                           B.meters((k["lat"], k["lon"]), (p["lat"], p["lon"])) < B.MERGE_QID_M), None)
        if twin:
            drop(p, f"same item as {twin.get('id')} within 3 km")
            continue
        first.append(p)
    sites = {}
    for p in first:
        if p.get("wikidata") and p["type"] in ("university", "hospital"):
            k = (p["type"], p["wikidata"])
            sites[k] = sites.get(k, 0) + 1
    ctx["sites"] = sites

    matched = set()
    for p in first:
        ty, name, qid = p["type"], p.get("name") or p["type"], p.get("wikidata")
        f = facts.get(qid, {}) if qid else {}
        old_src = str(p.get("source") or "")
        if B.lifecycle_reason({}, name, today):
            drop(p, "closed, planned or under construction (name)")
            continue
        if ty != "airport" and centre and B.meters(centre, (p["lat"], p["lon"])) > reach_m:
            drop(p, f"{B.meters(centre, (p['lat'], p['lon'])) / 1000:.0f} km from the city: beyond its reach")
            continue
        names = [name]
        lab = label_name(f, country)
        if old_src.startswith("override") and lab:
            names.append(lab)
        # the name an override of ANOTHER city gave this place (Belgrade's "Torino Porta Susa")
        foreign = old_src.startswith("override") and any(
            B.norm_name(name) in o["_names"] and o["city"] != cid for o in overrides)
        ov = B.match_override(overrides, ty, names, qid, p["lat"], p["lon"], cid, city_bboxes, ids=[p.get("id")])
        if ov is not None:
            matched.add(ov["_i"])
            if ov.get("ifNoWikidata") and B.wd_figure(ty, f, qid, name, {})[0] is not None:
                ov = None
        shown = name
        if ov:
            visitors = float(ov["visitorsPerDay"])
            src = "override (added)" if old_src.startswith("override (added)") else "override"
            shown = ov.get("name") or name
        else:
            if old_src.startswith("override") and not old_src.startswith("override (added)"):
                # no override applies here any more: the figure comes back from Wikidata (or the station default);
                # the OSM size the place had is not in the served file
                if foreign:
                    shown = lab or name
                visitors, src = B.score_place(ty, shown, {"area": 0, "members": 1}, f, qid, ctx)
                if visitors is None:
                    drop(p, "no override applies and nothing else sizes it here (the next bake measures it)")
                    continue
            elif old_src.startswith("override (added)"):
                drop(p, "an added override that no longer exists")
                continue
            else:
                g = facts_from_source(p)
                visitors, src = B.score_place(ty, name, g, f, qid, ctx)
                if visitors is None and ty == "university" and src == "small campus" and old_src.startswith(
                        ("students", "default (open university)", "default (no student count)")):
                    # the enrolment no longer applies (open university, or no figure left): the served file has no
                    # footprint to fall back on, the small-campus figure stands in until the next bake
                    kind = B.university_kind(name, f, qid, g.get("area"))
                    visitors = float(B.SMALL_CAMPUS_CAP)
                    src = "default (open university)" if kind == "open" else "default (no student count)"
        if visitors is None:
            drop(p, src)
            continue
        v = B.finish_visitors(ty, visitors, src)
        if v is None:
            drop(p, f"under {B.MIN_VISITORS} a day ({src})")
            continue
        if src == old_src and abs(v - (p.get("visitorsPerDay") or 0)) <= 1:
            v = p["visitorsPerDay"]       # the same rule on a size rounded in the source string: no change
        if f.get("closed"):
            B._flag(ctx, shown, qid, "closed", f["closed"],
                    "Wikidata figures not used (an open place with a closed item: check its OSM wikidata tag)")
        n = dict(p, name=shown, visitorsPerDay=v, tier=B.tier_of(v), source=src, profile=B.PROFILE[ty])
        n.pop("names", None)
        loc = B.localized_names(shown, None, f.get("labels"), country)
        if loc:
            n["names"] = loc
        n["_key"] = B.institution_key(shown) if ty in ("university", "hospital") else None
        n["_ov"] = ov["_i"] if ov else None
        kept.append(n)

    # two POIs on one override: the same place twice
    seen, deduped = set(), []
    for p in kept:
        k = p.pop("_ov", None)
        if k is not None:
            if k in seen:
                drop(p, "a second POI on the same override")
                continue
            seen.add(k)
        deduped.append(p)
    deduped, new_pois, unmatched = B.add_overrides(deduped, overrides, cid, matched)
    added = [{"id": a["id"], "name": a["name"], "visitorsPerDay": a["visitorsPerDay"]} for a in new_pois]
    before_ids = {p["id"] for p in deduped}
    pois = B.dedupe_malls(B.dedupe_stations(B.absorb_faculties(deduped)))
    after_ids = {p["id"] for p in pois}
    for p in deduped:
        if p["id"] not in after_ids and p["id"] in before_ids:
            drop(p, "the same station, mall or faculty mapped twice")
    for p in pois:
        p.pop("_key", None)
    pois.sort(key=lambda p: (-p["visitorsPerDay"], p["id"]))
    B.check_unique_ids(pois, cid)

    new = {k: v for k, v in doc.items() if k != "pois"}
    new.update(cityId=cid, generated=str(today), schemaVersion=1, rules=B.RULES_VERSION,
               osmDate=doc.get("osmDate") or doc.get("generated"), pois=pois)

    oldv = {p.get("id"): p.get("visitorsPerDay", 0) for p in old}
    changes = []
    for p in pois:
        b = oldv.get(p["id"])
        if b is None or b != p["visitorsPerDay"]:
            changes.append({"id": p["id"], "type": p["type"], "name": p["name"], "before": b, "after": p["visitorsPerDay"],
                            "source": p["source"]})
    changes.sort(key=lambda c: -abs((c["after"] or 0) - (c["before"] or 0)))
    report = {"city": cid, "before": {"count": len(old), "visitorsPerDay": sum(p.get("visitorsPerDay", 0) for p in old)},
              "after": {"count": len(pois), "visitorsPerDay": sum(p["visitorsPerDay"] for p in pois)},
              "dropped": sorted(dropped, key=lambda d: -(d.get("visitorsPerDay") or 0)), "added": added,
              "changed": changes, "flags": ctx["flags"], "unmatchedOverrides": unmatched,
              "top": [{"name": p["name"], "type": p["type"], "visitorsPerDay": p["visitorsPerDay"], "source": p["source"]}
                      for p in pois[:12]]}
    return new, report


def restore(backup_dir, data_dir, cat_path, work, dry_run=False):
    """Undo a run: every poi_<id>.json.gz of backup_dir goes back into data_dir (the current file is backed up in turn),
    and its catalogue entry gets the restored count and visitors with a NEW stamp, so the apps download it again and
    the next fleet run adopts it (an old stamp would leave the rescored copy in every client's cache)."""
    names = sorted(n for n in os.listdir(backup_dir) if re.match(r"^poi_.+\.json\.gz$", n))
    docs = {}
    for n in names:
        try:
            docs[n] = read_gz(os.path.join(backup_dir, n))
        except (OSError, ValueError, EOFError) as ex:
            sys.exit(f"backup file unreadable, nothing restored: {n} ({ex})")
    print(f"{len(docs)} files to restore from {backup_dir}{' (dry run)' if dry_run else ''}")
    if dry_run:
        return 0
    for n in names:
        with open(os.path.join(backup_dir, n), "rb") as f:
            write_atomic(os.path.join(data_dir, n), f.read(), os.path.join(work, "backup"))
    if os.path.exists(cat_path):
        with open(cat_path) as f:
            catalogue = json.load(f)
        stamp_iso = now_iso()
        by_id = {(d.get("cityId") or n[4:-8]): d for n, d in docs.items()}
        for e in catalogue.get("cities", []):
            d = by_id.get(e.get("id")) if isinstance(e, dict) else None
            if d is not None:
                pois = [p for p in d.get("pois", []) if isinstance(p, dict)]
                e.update(generated=stamp_iso, count=len(pois), visitorsPerDay=sum(p.get("visitorsPerDay", 0) for p in pois))
        catalogue["updated"] = stamp_iso
        data = (json.dumps(catalogue, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        write_atomic(cat_path, data, os.path.join(work, "backup"))
    print(f"restored {len(docs)} files; what they replaced is in {os.path.join(work, 'backup')}")
    return 0


def _no_overpass(*a, **k):
    raise RuntimeError("poi_rescore never calls Overpass")


def same_content(a, b):
    """Equal apart from the stamp of the rescore itself."""
    strip = lambda d: {k: v for k, v in d.items() if k not in ("generated",)}  # noqa: E731
    return strip(a) == strip(b)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="*", help="served poi_<id>.json.gz files (default: every one in --dir)")
    ap.add_argument("--dir", help="the served folder (poi_*.json.gz and poi_cities.json)")
    ap.add_argument("--served", action="store_true", help="--dir is the served folder of fleet/mtl_paths.py")
    ap.add_argument("--index-dir", help="the folder whose files count the sites of a university network "
                                        "(default: --dir; give the served folder when rescoring copies)")
    ap.add_argument("--catalogue", help="poi_cities.json to update (default: <dir>/poi_cities.json, if present)")
    ap.add_argument("--cities", default=os.path.join(HERE, "cities_top1000.json"), help="city list (bboxes)")
    ap.add_argument("--overrides", default=os.path.join(HERE, "poi_overrides.json"))
    ap.add_argument("--only", help="comma-separated city ids")
    ap.add_argument("--dry-run", action="store_true", help="change nothing served: the report (and the row cache)")
    ap.add_argument("--force", action="store_true", help="rescore files already at the current rules too")
    ap.add_argument("--budget-minutes", type=float, default=50, help="wall-clock budget (Wikidata stops before it)")
    ap.add_argument("--work", help="report and backups (default STATE/poi_rescore/<UTC stamp>)")
    ap.add_argument("--wd-cache", help="Wikidata row cache (default STATE/poi_work/poi_wd_rows.json.gz)")
    ap.add_argument("--restore", metavar="BACKUP_DIR",
                    help="put the city files of an earlier run's backup folder back into --dir, with a new stamp")
    a = ap.parse_args(argv)
    paths = mtl_paths.resolve()
    if a.served:
        a.dir = paths["data"]
    if not a.dir and not a.files:
        ap.error("name the served folder (--served or --dir) or the files to rescore")
    B.overpass = _no_overpass           # never: the rescore works on what is served and on Wikidata only
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    work = a.work or os.path.join(paths["state"], "poi_rescore", stamp + ("-dry" if a.dry_run else "")
                                  + ("-restore" if a.restore else ""))
    os.makedirs(work, exist_ok=True)
    if a.restore:
        if not a.dir:
            ap.error("--restore needs the served folder (--served or --dir)")
        return restore(a.restore, a.dir, a.catalogue or os.path.join(a.dir, "poi_cities.json"), work, a.dry_run)
    B.DEADLINE = time.time() + a.budget_minutes * 60

    files = [os.path.abspath(f) for f in a.files] if a.files else sorted(glob.glob(os.path.join(a.dir, "poi_*.json.gz")))
    files = [f for f in files if re.match(r"^poi_.+\.json\.gz$", os.path.basename(f))
             and not os.path.basename(f).endswith(".osm.json.gz")]
    only = {x.strip() for x in a.only.split(",")} if a.only else None
    cat_path = a.catalogue or (os.path.join(a.dir, "poi_cities.json") if a.dir else None)
    catalogue = None
    if cat_path and os.path.exists(cat_path):
        with open(cat_path) as f:
            catalogue = json.load(f)
    entries = {e["id"]: e for e in (catalogue or {}).get("cities", []) if isinstance(e, dict) and e.get("id")}
    try:
        with open(a.cities) as f:
            city_list = json.load(f)["cities"]
    except (OSError, ValueError, KeyError):
        city_list = []
    bboxes = {c["id"]: c["bbox"] for c in city_list if c.get("bbox")}
    for c in city_list:
        entries.setdefault(c["id"], {k: c.get(k) for k in ("id", "lat", "lon", "radiusKm", "country")})
    try:
        with open(a.overrides) as f:
            overrides = B.prepare_overrides(json.load(f))
    except (OSError, ValueError):
        sys.exit(f"overrides not readable: {a.overrides}")

    docs = {}
    for path in files:
        try:
            doc = read_gz(path)
        except (OSError, ValueError, EOFError) as ex:
            print(f"unreadable, skipped: {path} ({ex})")
            continue
        cid = doc.get("cityId") or os.path.basename(path)[4:-8]
        docs[cid] = (path, doc)
    # the network index looks at every served file of the folder, not only the ones rescored now
    index_docs = [d for _, d in docs.values()]
    index_dir = a.index_dir or a.dir
    if index_dir:
        for p in glob.glob(os.path.join(index_dir, "poi_*.json.gz")):
            if p.endswith(".osm.json.gz") or os.path.basename(p)[4:-8] in docs:
                continue     # a city being rescored counts with the copy given
            try:
                index_docs.append(read_gz(p))
            except (OSError, ValueError, EOFError):
                pass
    network = B.network_index(index_docs)

    todo, skipped = {}, {}
    for cid, (path, doc) in sorted(docs.items()):
        if only and cid not in only:
            continue
        if not a.force and int(doc.get("rules") or 1) >= B.RULES_VERSION:
            skipped[cid] = f"already at rules {doc.get('rules')}"
            continue
        todo[cid] = (path, doc)
    qids = sorted({p["wikidata"] for _, d in todo.values() for p in d.get("pois", [])
                   if isinstance(p, dict) and p.get("wikidata")})
    cache = B.WdCache(a.wd_cache or os.path.join(paths["state"], "poi_work", "poi_wd_rows.json.gz"))
    missing = [q for q in qids if cache.get(q) is None]
    print(f"{len(todo)} files to rescore ({len(skipped)} skipped), {len(qids)} Wikidata items, {len(missing)} to fetch",
          flush=True)
    rows, complete = B.wikidata(qids, cache=cache, max_age_days=None)
    cache.save()
    if not complete:
        print(f"Wikidata incomplete: {sum(1 for q in qids if q not in rows)} items missing — their cities are left as they are")

    reports, written = {}, []
    today = date.today()
    new_entries = {}
    for cid, (path, doc) in todo.items():
        need = {p["wikidata"] for p in doc.get("pois", []) if isinstance(p, dict) and p.get("wikidata")}
        if not need <= set(rows):
            skipped[cid] = f"Wikidata incomplete ({len(need - set(rows))} items)"
            continue
        new, rep = rescore_doc(doc, entries.get(cid, {"id": cid}), {q: rows[q] for q in need}, overrides, network,
                               bboxes, today)
        reports[cid] = rep
        if same_content(new, doc):
            continue
        new_entries[cid] = new
        if not a.dry_run:
            write_atomic(path, gz_bytes(new), os.path.join(work, "backup"))
            written.append(cid)

    if catalogue is not None and written and not a.dry_run:
        stamp_iso = now_iso()
        for e in catalogue.get("cities", []):
            if isinstance(e, dict) and e.get("id") in new_entries and e["id"] in written:
                pois = new_entries[e["id"]]["pois"]
                e.update(generated=stamp_iso, count=len(pois), visitorsPerDay=sum(p["visitorsPerDay"] for p in pois))
        catalogue["updated"] = stamp_iso
        data = (json.dumps(catalogue, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        write_atomic(cat_path, data, os.path.join(work, "backup"))

    summary = {"dryRun": a.dry_run, "files": len(docs), "rescored": len(reports), "written": len(written),
               "skipped": skipped, "wikidataComplete": complete, "networkItems": len(network),
               "before": {"count": sum(r["before"]["count"] for r in reports.values()),
                          "visitorsPerDay": sum(r["before"]["visitorsPerDay"] for r in reports.values())},
               "after": {"count": sum(r["after"]["count"] for r in reports.values()),
                         "visitorsPerDay": sum(r["after"]["visitorsPerDay"] for r in reports.values())}}
    with open(os.path.join(work, "report.json"), "w") as f:
        json.dump({"summary": summary, "cities": reports}, f, ensure_ascii=False, indent=1)
    with open(os.path.join(work, "report.txt"), "w") as f:
        f.write(text_report(summary, reports))
    print(text_report(summary, reports, short=True))
    print(f"report: {os.path.join(work, 'report.txt')}")
    return 0


def text_report(summary, reports, short=False):
    out = [f"POI rescore ({'dry run' if summary['dryRun'] else 'written'}): {summary['rescored']} cities rescored, "
           f"{summary['written']} files written, {len(summary['skipped'])} skipped; POIs {summary['before']['count']} → "
           f"{summary['after']['count']}, visitors/day {summary['before']['visitorsPerDay']:,} → "
           f"{summary['after']['visitorsPerDay']:,}"]
    order = sorted(reports.values(), key=lambda r: -abs(r["after"]["visitorsPerDay"] - r["before"]["visitorsPerDay"]))
    for r in (order[:20] if short else sorted(reports.values(), key=lambda r: r["city"])):
        b, a = r["before"], r["after"]
        out.append(f"{r['city']}: {b['count']} → {a['count']} POIs, {b['visitorsPerDay']:,} → {a['visitorsPerDay']:,}/day"
                   f"; dropped {len(r['dropped'])}, added {len(r['added'])}, flags {len(r['flags'])}")
        if short:
            continue
        for c in r["changed"][:10]:
            out.append(f"    {c['type']:12s} {c['name'][:48]:48s} {c['before'] if c['before'] is not None else '—':>8} → "
                       f"{c['after']:>8}  [{c['source']}]")
        for d in r["dropped"][:10]:
            out.append(f"    DROP {d['type']:12s} {str(d['name'])[:44]:44s} {d['visitorsPerDay']:>8}  ({d['why']})")
        for x in r["added"]:
            out.append(f"    ADD  {x['name']} {x['visitorsPerDay']}")
        for fl in r["flags"][:6]:
            out.append(f"    FLAG {str(fl['name'])[:40]} [{fl['wikidata']}] {fl['what']} = {fl['value']}: {fl['action']}")
        if r["unmatchedOverrides"]:
            out.append("    overrides matching nothing: " + ", ".join(r["unmatchedOverrides"]))
    if summary["skipped"] and not short:
        out.append("skipped: " + ", ".join(f"{k} ({v})" for k, v in sorted(summary["skipped"].items())))
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    sys.exit(main())
