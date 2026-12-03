#!/usr/bin/env python3
"""
heritage_convert.py — turns the round-3 heritage files (one heritage_<id>.json per city, Wikidata CC0, rule v2) into the
seed artefact fleet/heritage_seed/heritage_seed.json.gz that heritage_fleet.py publishes as heritage_<id>.json.gz.
A development tool: run it by hand when the seed has to be rebuilt; the data host never runs it.

    python3 fleet/heritage_convert.py --round3 <folder with heritage_<id>.json> [--grids <folder with grid_<id>.json.gz>]
                                      [--generated 2026-12-03T00:00:00Z] [--out fleet/heritage_seed/heritage_seed.json.gz]
    python3 fleet/heritage_convert.py --check-raw <round3 heritage folder>     # replay raw/ through heritage_bake

What is kept per city: coverage, entries [lat, lon, radiusM, class] (all tiers: the engine's Tier-B weight is a
parameter, not a bake decision), a four-number evidence block, and share_c3_A computed on the grid geometry of
grid_<id>.json.gz when the folder has it (else on the 100 m lattice the engine was calibrated with). The round-3
bbox, rule text and per-class counts are dropped: the app needs none of them. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import heritage_layer as L  # noqa: E402

SEED_PATH = os.path.join(HERE, "heritage_seed", "heritage_seed.json.gz")
SEED_GENERATED = "2026-12-03T00:00:00Z"        # the round-3 Wikidata snapshot


def convert_city(rec, city, geometry):
    """One seed record from a round-3 heritage_<id>.json document, the city's catalogue row and its grid geometry."""
    ev = rec.get("evidence", {})
    entries = [[round(float(e[0]), 5), round(float(e[1]), 5), int(round(float(e[2]))), e[3]] for e in rec["entries"]]
    coverage = ev.get("coverage", "none")
    share, basis = L.share_c3_A(entries, (city["lat"], city["lon"]), geometry)
    out = {"coverage": coverage, "share_c3_A": share, "shareBasis": basis, "entries": entries,
           "evidence": L.evidence_of(entries, ev.get("items_in_bbox", 0), ev.get("weighted_items", 0))}
    if geometry:
        out["grid"] = geometry
    return out


def convert(round3_dir, cities, grids_dir=None, generated=SEED_GENERATED):
    out, missing = {}, []
    for c in cities:
        p = os.path.join(round3_dir, f"heritage_{c['id']}.json")
        if not os.path.exists(p):
            missing.append(c["id"])
            continue
        with open(p) as f:
            rec = json.load(f)
        geometry = None
        if grids_dir:
            gp = os.path.join(grids_dir, f"grid_{c['id']}.json.gz")
            if os.path.exists(gp):
                geometry = L.grid_geometry(L.read_gz_json(gp))
        out[c["id"]] = convert_city(rec, c, geometry)
    return {"schemaVersion": L.SCHEMA, "layer": L.LAYER_VERSION, "generated": generated, "source": L.SOURCE,
            "licence": L.LICENCE, "cities": out}, missing


def load_seed(path=SEED_PATH):
    """The seed document, or None when it is absent or unreadable."""
    try:
        doc = L.read_gz_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("schemaVersion") != L.SCHEMA or not isinstance(doc.get("cities"), dict) \
            or not L.is_iso(doc.get("generated")):
        return None
    return doc


def seed_city_doc(seed, city_id, bbox=None):
    """The served document of one city from the seed (validated), or None. bbox: the city's catalogue box."""
    rec = seed["cities"].get(city_id)
    if not isinstance(rec, dict):
        return None
    try:
        doc = L.city_doc(city_id, seed["generated"], rec.get("coverage"), rec.get("entries") or [], rec.get("share_c3_A"),
                         rec.get("shareBasis", "lattice100"), rec.get("evidence", {}), bbox, rec.get("grid"))
        return L.validate_city_doc(doc, city_id)
    except (ValueError, TypeError):
        return None


def check_raw(folder, cities, ordered=False):
    """Replays the round-3 raw SPARQL answers through heritage_bake and compares with the round-3 entries."""
    import heritage_bake as B
    raw = os.path.join(folder, "raw")

    def load(name):
        with open(os.path.join(raw, name)) as f:
            return json.load(f)

    labels = {}
    area_rows = []
    for x in load("des.json"):
        if x["dl"]["value"] == "area":
            area_rows.append({"s": x["d"], "a": x["a"]})
        else:
            labels[B.qid(x["d"]["value"])] = x["dl"]["value"]
    weights = {d: B.designation_weight(d, l) for d, l in labels.items()}
    wh, area = B.wh_from_rows(load("wh.json")), B.area_from_rows(area_rows)
    items = {}
    for b in ("e1b", "h2", "h3", "r1", "n1", "m1", "m2a", "m2b", "m3a", "m3b"):
        B.items_from_rows(load(b + ".json"), items)
    index = B.ItemIndex(items, keep_order=ordered)
    report = {"cities": 0, "identical": 0, "same_counts": 0, "different": []}
    for c in cities:
        with open(os.path.join(folder, f"heritage_{c['id']}.json")) as f:
            ref = json.load(f)
        ent, ev = B.build_city(c["bbox"], wh, area, index.in_bbox(c["bbox"]), weights)
        report["cities"] += 1
        a = sorted(tuple(e) for e in ent)
        b = sorted(tuple(e) for e in ref["entries"])
        if a == b and ev["coverage"] == ref["evidence"]["coverage"]:
            report["identical"] += 1
        else:
            if len(a) == len(b):
                report["same_counts"] += 1
            report["different"].append((c["id"], len(a), len(b), ev["coverage"], ref["evidence"]["coverage"]))
    return report


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--round3", help="folder with the round-3 heritage_<id>.json files")
    ap.add_argument("--grids", help="folder with grid_<id>.json.gz (optional; the share is then counted on the grid)")
    ap.add_argument("--cities", default=os.path.join(HERE, "cities_top1000.json"))
    ap.add_argument("--generated", default=SEED_GENERATED)
    ap.add_argument("--out", default=SEED_PATH)
    ap.add_argument("--check-raw", metavar="ROUND3_DIR", help="replay raw/ through heritage_bake and compare")
    ap.add_argument("--ordered", action="store_true", help="with --check-raw: keep the raw answers' row order")
    a = ap.parse_args(argv)
    with open(a.cities) as f:
        cities = json.load(f)["cities"]
    if a.check_raw:
        r = check_raw(a.check_raw, cities, ordered=a.ordered)
        print(json.dumps({k: v for k, v in r.items() if k != "different"}), "different:", r["different"][:20])
        return 0
    if not a.round3 or not L.is_iso(a.generated):
        ap.error("--round3 and a valid --generated are required")
    seed, missing = convert(a.round3, cities, a.grids, a.generated)
    if missing:
        print(f"missing round-3 files for {len(missing)} cities: {missing[:10]}", file=sys.stderr)
        return 2
    L.write_atomic(a.out, L.gz_bytes(seed))
    n = sum(len(v["entries"]) for v in seed["cities"].values())
    basis = {}
    for v in seed["cities"].values():
        basis[v["shareBasis"]] = basis.get(v["shareBasis"], 0) + 1
    print(f"{len(seed['cities'])} cities, {n} entries, {os.path.getsize(a.out)} bytes -> {a.out}; share basis {basis}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
