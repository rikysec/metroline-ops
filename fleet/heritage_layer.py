#!/usr/bin/env python3
"""
heritage_layer.py — the per-city heritage file the Pro cost engine reads (heritage_<id>.json.gz), its scalar
share_c3_A, the seed artefact and the catalogue (heritage_cities.json). Pure functions, standard library only, no
network: shared by heritage_bake.py (Wikidata), heritage_convert.py (round-3 files -> seed) and heritage_fleet.py (job).

Served per city (heritage_<id>.json.gz, gzip JSON, compact; the app requests it as ?v=<generated>):

    {"format": "metroline-heritage/1", "schemaVersion": 1, "layer": "heritage-v2", "cityId": "...",
     "generated": "2026-12-03T00:00:00Z", "bbox": [s, w, n, e], "grid": {the grid_<id> geometry, when shareBasis is grid},
     "coverage": "register" | "whs_only" | "none",       # none = no register data, NOT "no heritage" (engine: density
                                                         # prior; the few entries a none city may carry still count)
     "share_c3_A": 0.1234, "shareBasis": "grid" | "lattice100",
     "entries": [[lat, lon, radiusM, class], ...],        # rule: cell centre within radiusM of any entry is flagged
     "evidence": {"items": n, "weighted": n, "tierA": n, "tierB": n},
     "source": "Wikidata (CC0) ..."}

share_c3_A = share of the central 3 km disc around the city centre (cities_top1000.json lat/lon) that lies in a Tier-A
entry. With the city's grid_<id>.json.gz it is counted on the grid's own cell centres (the geometry the engine
rasterises on); without one, on a 100 m lattice (what the engine was calibrated with). Both are 100 m samples of the
same disc and differ by about a hundredth.

Licence: Wikidata structured data is CC0 1.0. UNESCO World Heritage Centre boundary / buffer-zone data are NOT used (its
own terms; the property list reaches this layer only through Wikidata's CC0 statements). No OpenStreetMap data.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
from datetime import datetime, timezone

SCHEMA = 1
FORMAT = "metroline-heritage/1"    # the client-side layer's tag (tools/cost-heritage in the app repository): same keys
LAYER_VERSION = "heritage-v2"      # the rule (SPEC of the round-3 layer); bumping it makes every client refetch
TIER_A = ("whs_core", "whs_site", "whs_part", "dense_hi", "wall")
TIER_B = ("dense", "hdist", "arch")
CLASSES = TIER_A + TIER_B
COVERAGES = ("register", "whs_only", "none")
DISC_RADIUS_M = 3000.0
LATTICE_M = 100.0
KY = 111320.0                      # metres per degree of latitude (the calibration's constant)
SOURCE = ("Wikidata (CC0 1.0): P1435 designations, P31 types, P625 coordinates, P2046 area. "
          "No UNESCO World Heritage Centre boundary data, no OpenStreetMap.")
LICENCE_SHORT = "CC0 1.0 (Wikidata). Contains Wikidata data."
LICENCE = ("Wikidata structured data: CC0 1.0 (https://www.wikidata.org/wiki/Wikidata:Licensing). UNESCO World Heritage "
           "Centre boundary/buffer data (its own terms of use) and OpenStreetMap (ODbL) are not used.")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_iso(value):
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        return True
    except (TypeError, ValueError):
        return False


def hav(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = math.sin((lat2 - lat1) * p / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2
    return 12742000.0 * math.asin(min(1.0, math.sqrt(a)))


# ---------------------------------------------------------------------------------------------- share_c3_A
def grid_geometry(grid):
    """The geometry keys of a grid_<id>.json(.gz) document, validated; None when unusable."""
    try:
        g = {k: grid[k] for k in ("originLat", "originLon", "dLat", "dLon", "nRows", "nCols")}
    except (KeyError, TypeError):
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in g.values()):
        return None
    if g["nRows"] < 1 or g["nCols"] < 1 or g["dLat"] == 0 or g["dLon"] == 0:
        return None
    return {k: (int(v) if k in ("nRows", "nCols") else float(v)) for k, v in g.items()}


def _index_range(origin, step, n, lo, hi):
    """Indices i in [0, n) whose centre origin + (i + 0.5) * step can lie in [lo, hi]."""
    a, b = (lo - origin) / step - 0.5, (hi - origin) / step - 0.5
    a, b = min(a, b), max(a, b)
    return range(max(0, int(math.floor(a))), min(n, int(math.ceil(b)) + 1))


def disc_points(centre, geometry=None, radius_m=DISC_RADIUS_M):
    """[(lat, lon)] of the sample points inside the disc: the grid's cell centres, else a 100 m lattice."""
    lat0, lon0 = centre
    kx = KY * math.cos(math.radians(lat0))
    r2 = radius_m * radius_m
    pts = []
    if geometry:
        g = geometry
        rows = _index_range(g["originLat"], g["dLat"], g["nRows"], lat0 - radius_m / KY, lat0 + radius_m / KY)
        cols = _index_range(g["originLon"], g["dLon"], g["nCols"], lon0 - radius_m / kx, lon0 + radius_m / kx)
        for r in rows:
            lat = g["originLat"] + (r + 0.5) * g["dLat"]
            dy = (lat - lat0) * KY
            for c in cols:
                lon = g["originLon"] + (c + 0.5) * g["dLon"]
                dx = (lon - lon0) * kx
                if dx * dx + dy * dy <= r2:
                    pts.append((lat, lon))
        return pts
    n = int(radius_m // LATTICE_M)
    for j in range(-n, n + 1):
        for i in range(-n, n + 1):
            x, y = i * LATTICE_M, j * LATTICE_M
            if x * x + y * y <= r2:
                pts.append((lat0 + y / KY, lon0 + x / kx))
    return pts


def share_c3_A(entries, centre, geometry=None):
    """(share, basis): fraction of the sample points of the central disc inside any Tier-A entry (0 without entries)."""
    pts = disc_points(centre, geometry)
    basis = "grid" if geometry else "lattice100"
    if not pts:
        return 0.0, basis
    lat0, lon0 = centre
    kx = KY * math.cos(math.radians(lat0))
    near = [(float(e[0]), float(e[1]), float(e[2]) ** 2) for e in entries
            if e[3] in TIER_A and hav(lat0, lon0, e[0], e[1]) <= DISC_RADIUS_M + float(e[2]) + 400.0]
    if not near:
        return 0.0, basis
    hit = 0
    for lat, lon in pts:
        for elat, elon, er2 in near:
            dy, dx = (lat - elat) * KY, (lon - elon) * kx
            if dx * dx + dy * dy <= er2:
                hit += 1
                break
    return round(hit / len(pts), 4), basis


# ---------------------------------------------------------------------------------------------- documents
def evidence_of(entries, items=0, weighted=0):
    a = sum(1 for e in entries if e[3] in TIER_A)
    return {"items": int(items), "weighted": int(weighted), "tierA": a, "tierB": len(entries) - a}


def coverage_of(weighted_items, whs_entries):
    """The round-3 rule: register from 30 weighted items, whs_only with a World Heritage entry, else none."""
    return "register" if weighted_items >= 30 else ("whs_only" if whs_entries > 0 else "none")


def city_doc(city_id, generated, coverage, entries, share, basis, evidence, bbox=None, grid=None):
    doc = {"format": FORMAT, "schemaVersion": SCHEMA, "layer": LAYER_VERSION, "cityId": city_id, "generated": generated,
           "coverage": coverage, "share_c3_A": share, "shareBasis": basis,
           "entries": [[round(float(e[0]), 5), round(float(e[1]), 5), int(round(float(e[2]))), e[3]] for e in entries],
           "evidence": evidence, "source": SOURCE, "licence": LICENCE_SHORT}
    if bbox:
        doc["bbox"] = [float(x) for x in bbox]
    if grid and basis == "grid":
        doc["grid"] = dict(grid)       # lets the app check the file belongs to the grid it loaded
    return doc


def validate_city_doc(doc, city_id=None):
    """Raises ValueError with the reason when a heritage file would not be safe to serve."""
    if not isinstance(doc, dict):
        raise ValueError("not an object")
    if doc.get("format", FORMAT) != FORMAT:
        raise ValueError(f"format {doc.get('format')!r}")
    if doc.get("schemaVersion") != SCHEMA:
        raise ValueError(f"schemaVersion {doc.get('schemaVersion')!r}")
    if city_id is not None and doc.get("cityId") != city_id:
        raise ValueError(f"cityId {doc.get('cityId')!r}")
    if not is_iso(doc.get("generated")):
        raise ValueError("generated is not an ISO UTC stamp")
    if doc.get("coverage") not in COVERAGES:
        raise ValueError(f"coverage {doc.get('coverage')!r}")
    s = doc.get("share_c3_A")
    if not isinstance(s, (int, float)) or isinstance(s, bool) or not 0.0 <= s <= 1.0:
        raise ValueError(f"share_c3_A {s!r}")
    ents = doc.get("entries")
    if not isinstance(ents, list):
        raise ValueError("entries is not a list")
    for e in ents:
        if not (isinstance(e, list) and len(e) == 4 and e[3] in CLASSES
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in e[:3])
                and -90 <= e[0] <= 90 and -180 <= e[1] <= 180 and 0 < e[2] <= 5000):
            raise ValueError(f"bad entry {e!r}")
    return doc


def dumps(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def gz_bytes(obj):
    return gzip.compress(dumps(obj), compresslevel=9, mtime=0)


def write_atomic(path, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def read_gz_json(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------------------------- catalogue
def catalogue_stamp(rows):
    """Short hash of (id, generated) over the cities: changes exactly when any city's file changes."""
    h = hashlib.sha256()
    h.update(LAYER_VERSION.encode())
    for r in sorted(rows, key=lambda r: r["id"]):
        h.update(f"|{r['id']}={r.get('generated') or ''}".encode())
    return h.hexdigest()[:12]


def catalogue_doc(rows, updated=None):
    """heritage_cities.json: the first file the app reads. `stamp` and `layer` version the client's cache; a city file
    is requested as heritage_<id>.json.gz?v=<generated>. A city with generated null has no file yet."""
    baked = sum(1 for r in rows if r.get("generated"))
    return {"schemaVersion": SCHEMA, "layer": LAYER_VERSION, "stamp": catalogue_stamp(rows),
            "updated": updated or now_iso(), "baked": baked, "total": len(rows), "source": SOURCE, "licence": LICENCE,
            "cities": rows}


def same_catalogue(a, b):
    """True when two catalogue documents differ at most in `updated` (so an idempotent run rewrites nothing)."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return {k: v for k, v in a.items() if k != "updated"} == {k: v for k, v in b.items() if k != "updated"}
