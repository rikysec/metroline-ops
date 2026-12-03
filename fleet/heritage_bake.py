#!/usr/bin/env python3
"""
heritage_bake.py — the heritage layer of a city, rebuilt from Wikidata (CC0). A standard-library port of the frozen
round-3 builder (rule v2: World Heritage properties, clusters of designated monuments, walled centres, historic
districts, archaeological sites), plus the SPARQL side with the same etiquette as poi_bake.py.

Pure part (no network): `build_city(bbox, wh, area, items, weights)` -> (entries, evidence). It takes the rows exactly as
the SPARQL JSON bindings give them, so the round-3 raw answers can be replayed through it (tests/…, heritage_convert.py
--check-raw) and must reproduce the round-3 files.

Network part: `Wikidata` runs the queries (POST, one at a time, a generic project User-Agent, Retry-After honoured,
403 stops the run, a hard cap of queries per run that retries count against):
  * wh      all World Heritage properties with coordinates (1 query; kept 60 days)
  * area    their normalised P2046 areas (1 query; kept 60 days)
  * labels  English labels of the designation items seen in the boxes (VALUES chunks; kept 180 days, new ones only)
  * boxes   heritage candidates inside the bboxes of a batch of cities (wikibase:box union, optimizer hint first,
            no label service: labels made 25 heavy cities fail with HTTP 500 in the round-3 measurements)

Designation weights come from the English label of the designation item (regex lists below, frozen with the layer): a
designation without an English label weighs 0, as in the round-3 build.
"""
from __future__ import annotations

import collections
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from heritage_layer import coverage_of, hav

WIKIDATA = "https://query.wikidata.org/sparql"
# Wikimedia User-Agent policy: client name + version + contact URL + library; the project name only.
UA = "MetrolineHeritageBot/1.0 (+https://metroline.app) python-urllib/3"

T_DENSE = 8.0
T_HI = 24.0
R_DENSE = 500.0
K_DENSE = 400.0
SEED_SPACING = 350.0
MAX_ARCH = 40
MAX_DENSE = 250

URBAN_KW = re.compile(r"historic (centre|center|city|town|area|district|quarter|core|ensemble)|old (town|city|quarter|medina)|"
                      r"\bmedina\b|centro storico|altstadt|ancient city|walled city|citadel|historic urban|city of |"
                      r"historic (cent|town)|kremlin|vieille ville|casco|centro hist|downtown|castle district|old and new towns|"
                      r"historic and archaeological|historic ensemble|urban ensemble|historic areas of|historic monuments of",
                      re.I)
EXCL_DES = re.compile(r"tentative|candidate|public art|remarkable contemporary|natura|special area|special protection|"
                      r"site of community|ramsar|geolog|without legal protection|intangible|documentary|award|"
                      r"heritage of portuguese influence|cultural heritage preservation in norway", re.I)
WEAK_DES = re.compile(r"contributing property|part of (a )?(quebec )?(heritage|cultural)|part of cultural heritage|"
                      r"interior protected|partial heritage|included in protected|asset of historic|"
                      r"monument on kulturstyrelsen", re.I)
HIGH_DES = re.compile(r"grade i listed|grade ii\*|category a|classified historical|monument historique classé|scheduled monument|"
                      r"national historic landmark|national treasure|important cultural property|federal|national significance|"
                      r"national importance|national level|national monument|national architectural|national heritage|"
                      r"historic monument$|bien de interés cultural|monument of culture|state protected monument|"
                      r"cultural heritage of china|national register of historic places listed place$|historic site of japan|"
                      r"national historic site|rijksmonument|beschermd monument|classified heritage|world heritage", re.I)
LOCAL_DES = re.compile(r"local|municipal|city plan|urban protection|property of local|historically valuable|sub area|"
                       r"cultural asset of local|bé amb|heritage new zealand category 2|"
                       r"cultural heritage recognized by the municipal|conpresp|nyc|new york city landmark|los angeles historic", re.I)
WHS, WHS_PART = "Q9259", "Q43113623"
TYPES = {"Q839954": "archaeological site", "Q16748868": "city wall", "Q82117": "city gate", "Q15243209": "historic district",
         "Q1081138": "historic site", "Q2065736": "cultural property"}


def qid(u):
    return u.rsplit("/", 1)[-1]


def point(wkt):
    m = re.match(r"Point\(([-\d.eE+]+) ([-\d.eE+]+)\)", wkt)
    return (float(m[2]), float(m[1])) if m else None


def designation_weight(qid_, label):
    """Weight of one designation item from its English label (None label = no English label = 0)."""
    if qid_ in (WHS, WHS_PART) or label is None:
        return 0.0
    if EXCL_DES.search(label):
        return 0.0
    if WEAK_DES.search(label) or LOCAL_DES.search(label):
        return 0.25
    if HIGH_DES.search(label):
        return 1.0
    return 0.5


# ------------------------------------------------------------------------------------------ rows -> structures
def wh_from_rows(rows):
    """{qid: {label, pts}} from the World Heritage query rows (?s ?sLabel ?coord)."""
    wh = {}
    for x in rows:
        q = qid(x["s"]["value"])
        d = wh.setdefault(q, {"label": x.get("sLabel", {}).get("value", ""), "pts": set()})
        if "coord" in x and point(x["coord"]["value"]):
            d["pts"].add(point(x["coord"]["value"]))
    return wh


def area_from_rows(rows):
    """{qid: m2} (?s ?a); several values for one item: the last row wins, as in the round-3 build."""
    return {qid(x["s"]["value"]): float(x["a"]["value"]) for x in rows if "a" in x}


def items_from_rows(rows, items=None):
    """Merge box-query rows (?s ?coord ?d ?t) into {(qid, (lat, lon)): {q, p, des, typ}}."""
    items = {} if items is None else items
    for x in rows:
        if "coord" not in x:
            continue
        p = point(x["coord"]["value"])
        if p is None:
            continue
        q = qid(x["s"]["value"])
        it = items.setdefault((q, p), {"q": q, "p": p, "des": set(), "typ": set()})
        if "d" in x:
            it["des"].add(qid(x["d"]["value"]))
        if "t" in x:
            it["typ"].add(qid(x["t"]["value"]))
    return items


class ItemIndex:
    """Items bucketed in 0.5-degree cells: a bbox query looks only at its own cells."""

    def __init__(self, items, keep_order=False):
        """keep_order: iterate in the items' insertion order (replaying a round-3 answer); default: sorted, so a bake
        does not depend on the order Wikidata streamed its rows in."""
        self.keep_order = keep_order
        self.cells = collections.defaultdict(list)
        for k, it in enumerate(items.values()):
            it["_i"] = k
            self.cells[(math.floor(it["p"][0] * 2), math.floor(it["p"][1] * 2))].append(it)

    def in_bbox(self, bbox):
        s, w, n, e = bbox
        out = []
        for i in range(math.floor(s * 2), math.floor(n * 2) + 1):
            for j in range(math.floor(w * 2), math.floor(e * 2) + 1):
                for it in self.cells.get((i, j), ()):
                    if s <= it["p"][0] <= n and w <= it["p"][1] <= e:
                        out.append(it)
        # a stable order: the dense clustering and the arch cap depend on it
        out.sort(key=(lambda it: it["_i"]) if self.keep_order else (lambda it: (it["q"], it["p"])))
        return out


# ------------------------------------------------------------------------------------------ entries
def whs_entries(wh, area, bbox):
    s, w, n, e = bbox
    out, ev = [], collections.Counter()
    for q in sorted(wh):
        d = wh[q]
        for (lat, lon) in sorted(d["pts"]):
            if not (s <= lat <= n and w <= lon <= e):
                continue
            a = area.get(q)
            urban = bool(URBAN_KW.search(d["label"]))
            if urban and (a is None or 0.15e6 <= a <= 150e6):
                r = 1000.0 if a is None else min(1600.0, max(400.0, math.sqrt(a / math.pi)))
                c = "whs_core"
            elif a is not None and 0.3e6 <= a <= 30e6:
                r = min(1200.0, max(250.0, math.sqrt(a / math.pi)))
                c = "whs_site"
            elif a is not None and a > 30e6:
                r, c = 400.0, "whs_site"
            else:
                r, c = 250.0, "whs_site"
            out.append([round(lat, 5), round(lon, 5), round(r), c, q])
            ev[c] += 1
    return out, ev


def dense_entries(pts, wts):
    """Greedy density seeds on weighted items (pts: [(lat, lon)], wts: [w]); dense_hi from T_HI, dense from T_DENSE."""
    n = len(pts)
    if n == 0:
        return []
    lat0 = sum(p[0] for p in pts) / n
    kx, ky = 111320.0 * math.cos(math.radians(lat0)), 110540.0
    xy = [(p[1] * kx, p[0] * ky) for p in pts]
    cell = 400.0
    gx = [int(math.floor(x / cell)) for x, _ in xy]
    gy = [int(math.floor(y / cell)) for _, y in xy]
    h = collections.defaultdict(list)
    for i in range(n):
        h[(gx[i], gy[i])].append(i)

    def near(i, rad):
        res = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in h.get((gx[i] + dx, gy[i] + dy), ()):
                    if (xy[j][0] - xy[i][0]) ** 2 + (xy[j][1] - xy[i][1]) ** 2 <= rad * rad:
                        res.append(j)
        return res

    nb = [near(i, K_DENSE) for i in range(n)]
    dens = [sum(wts[j] for j in nb[i]) for i in range(n)]
    order = sorted(range(n), key=lambda i: -dens[i])          # stable, like the round-3 argsort(-D, "stable")
    out, taken = [], []
    for i in order:
        if dens[i] < T_DENSE or len(out) >= MAX_DENSE:
            break
        if any((xy[i][0] - tx) ** 2 + (xy[i][1] - ty) ** 2 < SEED_SPACING ** 2 for tx, ty in taken):
            continue
        members = nb[i]
        wsum = sum(wts[j] for j in members)
        cy = sum(pts[j][0] * wts[j] for j in members) / wsum
        cx = sum(pts[j][1] * wts[j] for j in members) / wsum
        out.append([round(cy, 5), round(cx, 5), int(R_DENSE), "dense_hi" if dens[i] >= T_HI else "dense"])
        taken.append(xy[i])
    return out


def wall_entries(wallpts):
    out, used = [], set()
    if len(wallpts) < 3:
        return out
    for i, (a, b) in enumerate(wallpts):
        if i in used:
            continue
        grp = [j for j, (c, d) in enumerate(wallpts) if j not in used and hav(a, b, c, d) <= 1500]
        if len(grp) >= 3:
            cy = sum(wallpts[j][0] for j in grp) / len(grp)
            cx = sum(wallpts[j][1] for j in grp) / len(grp)
            r = max(hav(cy, cx, wallpts[j][0], wallpts[j][1]) for j in grp)
            out.append([round(cy, 5), round(cx, 5), int(min(1500, max(500, r))), "wall"])
            used.update(grp)
    return out


def build_city(bbox, wh, area, bbox_items, weights):
    """(entries, evidence) of one city. bbox_items: the items inside the bbox (ItemIndex.in_bbox); weights: {designation
    qid: weight}. Same rule as the round-3 build.py (frozen v2)."""
    ent, ev = [], collections.Counter()
    we, wev = whs_entries(wh, area, bbox)
    ent += [x[:4] for x in we]
    ev.update(wev)
    pts, wts, wall, arch, hd, parts = [], [], [], [], [], []
    for it in bbox_items:
        p, ds = it["p"], it["des"]
        if WHS in ds and it["q"] in wh:
            continue
        if WHS_PART in ds:
            parts.append(p)
        dw = max([weights.get(d, 0.0) for d in ds] or [0.0])
        tw = 0.5 if it["typ"] & {"Q839954", "Q2065736", "Q1081138"} else 0.0
        weight = max(dw, tw)
        if weight > 0:
            pts.append(p)
            wts.append(weight)
        if it["typ"] & {"Q16748868", "Q82117"}:
            wall.append(p)
        if "Q15243209" in it["typ"]:
            hd.append(p)
        if "Q839954" in it["typ"] and dw > 0:
            arch.append(p)
    ev["items_in_bbox"] = len(bbox_items)
    ev["weighted_items"] = len(pts)
    for p in parts:
        ent.append([round(p[0], 5), round(p[1], 5), 250, "whs_part"])
        ev["whs_part"] += 1
    de = dense_entries(pts, wts)
    ent += de
    ev["dense"] = sum(1 for x in de if x[3] == "dense")
    ev["dense_hi"] = sum(1 for x in de if x[3] == "dense_hi")
    we2 = wall_entries(wall)
    ent += we2
    ev["wall"] = len(we2)
    for p in hd:
        ent.append([round(p[0], 5), round(p[1], 5), 400, "hdist"])
        ev["hdist"] += 1
    ac = 0
    for p in arch:
        if ac >= MAX_ARCH:
            break
        if any(hav(p[0], p[1], x[0], x[1]) <= x[2] for x in ent):
            continue
        ent.append([round(p[0], 5), round(p[1], 5), 250, "arch"])
        ac += 1
    ev["arch"] = ac
    ev["coverage"] = coverage_of(ev["weighted_items"], ev["whs_core"] + ev["whs_site"] + ev["whs_part"])
    return ent, dict(ev)


def designations_of(items):
    """Every designation qid seen in a set of items."""
    out = set()
    for it in items.values() if isinstance(items, dict) else items:
        out |= it["des"]
    return out


# ------------------------------------------------------------------------------------------ SPARQL text
def q_wh():
    return ("SELECT ?s ?sLabel ?coord WHERE { ?s wdt:P1435 wd:Q9259 . OPTIONAL { ?s wdt:P625 ?coord } "
            'SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul". } }')


def q_area():
    return "SELECT ?s ?a WHERE { ?s wdt:P1435 wd:Q9259 . ?s p:P2046/psn:P2046/wikibase:quantityAmount ?a . }"


def q_labels(ids):
    return ("SELECT ?d ?dl WHERE { VALUES ?d { " + " ".join("wd:" + x for x in ids) + " } ?d rdfs:label ?dl . "
            'FILTER(LANG(?dl)="en") }')


def q_boxes(cities):
    parts = []
    for c in cities:
        s, w, n, e = c["bbox"]
        parts.append('{ SERVICE wikibase:box { ?s wdt:P625 ?coord . bd:serviceParam wikibase:cornerSouthWest "Point(%.4f %.4f)"^^geo:wktLiteral . '
                     'bd:serviceParam wikibase:cornerNorthEast "Point(%.4f %.4f)"^^geo:wktLiteral } }' % (w, s, e, n))
    vals = " ".join("wd:" + k for k in TYPES)
    return ("SELECT ?s ?coord ?d ?t WHERE {\n  hint:Query hint:optimizer \"None\" .\n  " + "\n  UNION ".join(parts) +
            "\n  { ?s wdt:P1435 ?d } UNION { ?s wdt:P31 ?t . VALUES ?t { %s } }\n}" % vals)


# ------------------------------------------------------------------------------------------ network
class WikidataRefused(Exception):
    """HTTP 403: the User-Agent is blocked. Stop the run; retrying makes it worse."""


class QueryBudget(Exception):
    """The run's cap of SPARQL requests is spent."""


class QueryFailed(Exception):
    """A query failed on every attempt (timeout, 5xx, bad JSON)."""


class Wikidata:
    """Serial SPARQL client. Every request, a retry included, counts against `max_queries`."""

    def __init__(self, max_queries=20, deadline=None, pause_s=5.0, opener=None, sleep=time.sleep, clock=time.time):
        self.max_queries, self.deadline, self.pause_s = max_queries, deadline, pause_s
        self.used = 0
        self._opener = opener or urllib.request.urlopen
        self._sleep, self._clock = sleep, clock
        self._last = None

    def left(self):
        return self.max_queries - self.used

    def time_left(self):
        return float("inf") if self.deadline is None else self.deadline - self._clock()

    def run(self, query, timeout=70, attempts=3):
        """The `results.bindings` of a query. Raises QueryBudget / WikidataRefused / QueryFailed."""
        last_err = "no attempt"
        for attempt in range(attempts):
            if self.used >= self.max_queries:
                raise QueryBudget(f"{self.max_queries} queries spent")
            if self.time_left() < timeout + 5:
                raise QueryBudget("run deadline reached")
            if self._last is not None:
                wait = self.pause_s - (self._clock() - self._last)
                if wait > 0:
                    self._sleep(wait)
            self.used += 1
            self._last = self._clock()
            req = urllib.request.Request(
                WIKIDATA, data=("query=" + urllib.parse.quote(query)).encode(),
                headers={"User-Agent": UA, "Accept": "application/sparql-results+json",
                         "Content-Type": "application/x-www-form-urlencoded"})
            try:
                with self._opener(req, timeout=timeout) as r:
                    return json.loads(r.read().decode("utf-8"))["results"]["bindings"]
            except urllib.error.HTTPError as ex:
                last_err = f"HTTP {ex.code}"
                sys.stderr.write(f"  wikidata attempt {attempt + 1}: {last_err}\n")
                if ex.code == 403:
                    raise WikidataRefused("Wikidata refused the User-Agent (403) — stop, do not retry")
                pause = _retry_after(ex, 10 * 2 ** attempt)
                if ex.code in (429, 500, 502, 503, 504) and attempt < attempts - 1 and pause <= max(0, self.time_left() - timeout - 5):
                    self._sleep(pause)
                    continue
                raise QueryFailed(last_err)
            except Exception as ex:  # noqa: BLE001  timeouts, resets, bad JSON
                last_err = f"{type(ex).__name__}: {ex}"[:200]
                sys.stderr.write(f"  wikidata attempt {attempt + 1}: {last_err}\n")
                if attempt < attempts - 1:
                    self._sleep(10 * 2 ** attempt)
                    continue
        raise QueryFailed(last_err)


def _retry_after(ex, default):
    try:
        return min(300.0, float(ex.headers.get("Retry-After")))
    except (AttributeError, TypeError, ValueError):
        return default
