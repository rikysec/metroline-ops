"""fleet/layer_sources.py, offline: boxes, Geofabrik cover plans and tile selection, the disk gate, resumable downloads
(an HTTP server on 127.0.0.1 with Range, cut connections, 429 and redirects), manifests and idempotency, the OSM tag
rules and — when numpy, rasterio and osmium are installed (the deployed environment has them) — the OSM clip, the
raster clip and one GHSL run on tiny synthetic fixtures. Nothing here touches the network."""
import hashlib
import http.server
import importlib
import json
import os
import subprocess
import sys
import threading
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "fleet"))
sys.path.insert(1, os.path.join(ROOT, "agent"))


def _has(*mods):
    for m in mods:
        try:
            importlib.import_module(m)
        except Exception:  # noqa: BLE001
            return False
    return True


needs_osmium = pytest.mark.skipif(not _has("numpy", "osmium"), reason="numpy + osmium not installed here")
needs_raster = pytest.mark.skipif(not _has("numpy", "rasterio"), reason="numpy + rasterio not installed here")
GB = 1_000_000_000


@pytest.fixture
def ls(tmp_path, monkeypatch):
    """The module with its state folder in tmp_path (paths are resolved at import)."""
    monkeypatch.setenv("METROLINE_OPS_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("METROLINE_OPS_REPO", ROOT)
    for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    import layer_sources
    mod = importlib.reload(layer_sources)
    yield mod


def limits(ls, budget=100 * 10**6, cap=50 * 10**6, free=500 * GB, clock=None, deadline=1e12, sleeps=None, run_s=None):
    th, _ = ls.guard.thresholds()
    return ls.Limits(budget, deadline, cap, th, free_bytes=lambda: free, clock=clock or (lambda: 0.0),
                     sleep=(sleeps.append if sleeps is not None else (lambda s: None)), run_s=run_s)


# ---------------------------------------------------------------------------------------------- a local server
class Server:
    """127.0.0.1 HTTP server: files with Range support, a 307 redirect, one cut connection, one 429."""

    def __init__(self):
        self.files, self.redirects, self.log = {}, {}, []
        self.cut_next = {}       # path -> bytes to send before dropping the connection (once)
        self.busy_next = {}      # path -> number of 429 answers to give first
        self.busy_code = {}      # path -> the status of those answers instead of 429 (e.g. 503)
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self, body):
                path = self.path
                outer.log.append((self.command, path, self.headers.get("Range"), self.headers.get("User-Agent")))
                if path in outer.redirects:
                    self.send_response(307)
                    self.send_header("Location", outer.redirects[path])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if outer.busy_next.get(path):
                    outer.busy_next[path] -= 1
                    self.send_response(outer.busy_code.get(path, 429))
                    self.send_header("Retry-After", "1")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                data = outer.files.get(path)
                if data is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start = 0
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    start = int(rng[6:].split("-")[0])
                    if start >= len(data):
                        self.send_response(416)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                else:
                    self.send_response(200)
                self.send_header("Content-Length", str(len(data) - start))
                self.send_header("ETag", '"' + hashlib.md5(data).hexdigest()[:12] + '"')
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if not body:
                    return
                cut = outer.cut_next.pop(path, None)
                if cut is not None:
                    self.wfile.write(data[start:start + cut])
                    self.wfile.flush()
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                self.wfile.write(data[start:])

            def do_GET(self):
                self._serve(True)

            def do_HEAD(self):
                self._serve(False)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = Server()
    yield s
    s.close()


# ---------------------------------------------------------------------------------------------- boxes and plans
def square(x0, y0, x1, y1):
    return {"type": "Polygon", "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}


def test_expand_bbox_and_points(ls):
    box = ls.expand_bbox([45.0, 9.0, 45.2, 9.3], 3)
    assert box[0] == pytest.approx(45.0 - 3 / 111.32, abs=1e-6) and box[2] == pytest.approx(45.2 + 3 / 111.32, abs=1e-6)
    dlon = 3 / (111.32 * __import__("math").cos(__import__("math").radians(45.1)))
    assert box[1] == pytest.approx(9.0 - dlon, abs=1e-6) and box[3] == pytest.approx(9.3 + dlon, abs=1e-6)
    pts = ls.bbox_points([45.0, 9.0, 45.2, 9.3], step_km=1.0)
    assert (9.0, 45.0) in pts and (9.3, 45.2) in pts           # corners included
    assert len(pts) == len(set(pts)) and 500 < len(pts) < 700   # about one per km² over ~22 × 24 km


def test_geometry_contains_holes_and_multipolygons(ls):
    poly = {"type": "Polygon", "coordinates": [square(0, 0, 10, 10)["coordinates"][0], square(4, 4, 6, 6)["coordinates"][0]]}
    assert ls.geometry_contains(poly, 1, 1) and not ls.geometry_contains(poly, 5, 5) and not ls.geometry_contains(poly, 11, 1)
    multi = {"type": "MultiPolygon", "coordinates": [square(0, 0, 1, 1)["coordinates"], square(5, 5, 6, 6)["coordinates"]]}
    assert ls.geometry_contains(multi, 5.5, 5.5) and not ls.geometry_contains(multi, 3, 3)
    assert not ls.geometry_contains({"type": "Point", "coordinates": [0, 0]}, 0, 0)


def test_plan_cover_picks_the_smallest_single_extract(ls):
    pts = ls.bbox_points([45.0, 9.0, 45.1, 9.1])
    cands = [{"id": "country", "geometry": square(5, 40, 15, 50)}, {"id": "region", "geometry": square(8, 44, 10, 46)},
             {"id": "elsewhere", "geometry": square(20, 20, 21, 21)}]
    plan = ls.plan_cover(cands, pts, {"country": 900, "region": 100, "elsewhere": 1}, cap_bytes=1000)
    assert plan == {"ids": ["region"], "bytes": 100}


def test_plan_cover_unions_neighbours_when_the_parent_is_too_big_or_dearer(ls):
    pts = ls.bbox_points([45.0, 9.0, 45.1, 9.1])       # straddles lon 9.05
    cands = [{"id": "parent", "geometry": square(8, 44, 10, 46)}, {"id": "west", "geometry": square(8, 44, 9.05, 46)},
             {"id": "east", "geometry": square(9.05, 44, 10, 46)}, {"id": "tiny", "geometry": square(9.0, 45.0, 9.01, 45.01)}]
    sizes = {"parent": 5000, "west": 100, "east": 120, "tiny": 1}
    assert ls.plan_cover(cands, pts, sizes, cap_bytes=1000) == {"ids": ["east", "west"], "bytes": 220}
    sizes["parent"] = 200                                  # now the parent alone downloads less than the two halves
    assert ls.plan_cover(cands, pts, sizes, cap_bytes=1000) == {"ids": ["parent"], "bytes": 200}


def test_plan_cover_reports_the_cap_and_holes(ls):
    pts = ls.bbox_points([45.0, 9.0, 45.1, 9.1])
    cands = [{"id": "big", "geometry": square(8, 44, 10, 46)}, {"id": "half", "geometry": square(8, 44, 9.05, 46)}]
    plan = ls.plan_cover(cands, pts, {"big": 3000, "half": 10}, cap_bytes=1000)
    assert plan["ids"] is None and "cap" in plan["reason"] and "3000" not in plan["reason"]
    plan = ls.plan_cover([cands[1]], pts, {"half": 10}, cap_bytes=1000)
    assert plan["ids"] is None and "covers" in plan["reason"]


def test_box_inside_needs_every_edge_inside_and_no_border_or_enclave_across(ls):
    box = [45.0, 9.0, 45.1, 9.1]
    assert ls.box_inside(square(8, 44, 10, 46), box)
    assert not ls.box_inside(square(9.05, 44, 10, 46), box)                       # a border crosses the box
    holed = {"type": "Polygon", "coordinates": [square(8, 44, 10, 46)["coordinates"][0],
                                                square(9.04, 45.04, 9.06, 45.06)["coordinates"][0]]}
    assert not ls.box_inside(holed, box)                                          # an enclave inside the box
    two = {"type": "MultiPolygon", "coordinates": [square(8, 44, 9.05, 46)["coordinates"],
                                                   square(9.05, 44, 10, 46)["coordinates"]]}
    assert ls.box_inside(two, box)                           # two parts of one extract that together cover it
    gap = {"type": "MultiPolygon", "coordinates": [square(8, 44, 9.04, 46)["coordinates"],
                                                   square(9.06, 44, 10, 46)["coordinates"]]}
    assert not ls.box_inside(gap, box)                       # a strait between the parts crosses the box
    assert not ls.box_inside({"type": "Point"}, box) and not ls.box_inside(None, box)


def test_candidate_extracts_uses_the_polygon_not_just_the_bbox(ls):
    clip = [47.0, 8.5, 47.1, 8.6]
    pts = ls.bbox_points(clip)
    ring = {"type": "Polygon", "coordinates": [[[8, 44], [12, 44], [12, 48], [8, 44]]]}   # its bbox covers, it does not
    feats = [{"id": "tri", "geometry": ring}, {"id": "sq", "geometry": square(8, 46, 9, 48)}]
    assert [f["id"] for f in ls.candidate_extracts(feats, clip, pts)] == ["sq"]


def test_tile_selection(ls):
    london = ls.expand_bbox([51.4, -0.35, 51.62, 0.08], 3)
    assert [t[0] for t in ls.glo30_tiles(london)] == ["N51W001", "N51E000"]
    assert ls.glo30_tiles(london)[0][1].endswith("Copernicus_DSM_COG_10_N51_00_W001_00_DEM.tif")
    assert ls.glo30_tiles(london)[0][2].endswith("AUXFILES/Copernicus_DSM_COG_10_N51_00_W001_00_WBM.tif")
    assert [t[0] for t in ls.worldcover_tiles(london)] == ["N51W003", "N51E000"]
    gebco = ls.gebco_tiles(london)
    assert [g[1].rsplit("/", 1)[1] for g in gebco] == ["gebco_2026_n90.0_s0.0_w-90.0_e0.0_geotiff.tif",
                                                     "gebco_2026_n90.0_s0.0_w0.0_e90.0_geotiff.tif"]
    sydney = [-34.1, 150.9, -33.7, 151.4]
    assert [g[1].rsplit("/", 1)[1] for g in ls.gebco_tiles(sydney)] == ["gebco_2026_n0.0_s-90.0_w90.0_e180.0_geotiff.tif"]
    assert [t[0] for t in ls.glo30_tiles(sydney)] == ["S35E150", "S35E151", "S34E150", "S34E151"]
    tiles = ls.load_ghsl_tiles()
    assert ls.ghsl_tiles_for_bbox(tiles, london) == ["R4_C18", "R4_C19"]
    import ghsl_fleet                                          # the grid fleet's own rule gives the same tiles
    for box in (london, ls.expand_bbox([40.6, -74.05, 40.9, -73.85], 3), sydney):
        assert ls.ghsl_tiles_for_bbox(tiles, box) == ghsl_fleet.tiles_for_bbox(tiles, box)
    assert ls.ghsl_tile_url("ghsl_built_h", "R5_C19").endswith(
        "GHS_BUILT_H_GLOBE_R2023A/GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_4326_3ss/V1-0/tiles/"
        "GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_4326_3ss_V1_0_R5_C19.zip")


def test_vs30_window_is_south_up_on_grid_nodes(ls):
    win, geo = ls.vs30_window([45.38, 9.05, 45.56, 9.3])
    c0, r0, w, h = win
    assert c0 == int((9.05 + 180) * 120) and r0 == int((45.38 + 56) * 120)
    assert (w, h) == (31, 24)       # every 30" node from 9.05 to 9.30 E, and from 45.375 to 45.5667 N
    west, north, step = geo
    assert west == pytest.approx(-180 + c0 / 120 - 1 / 240) and north == pytest.approx(-56 + (r0 + h - 1) / 120 + 1 / 240)
    assert ls.vs30_window([-80, 0, -70, 1]) == (None, None)    # south of the grid


def test_grid_geometry_is_the_demand_grid(ls):
    import ghsl_bake
    bbox = [45.0, 7.58, 45.13, 7.75]
    assert ls.grid_geometry(bbox) == ghsl_bake.target_grid_for_bbox(bbox, 100 / ghsl_bake.METERS_PER_DEG_LAT)


# ---------------------------------------------------------------------------------------------- disk gate, limits
def test_disk_gate_is_guard_start_plus_twice_the_file(ls):
    th, _ = ls.guard.thresholds({"disk_start_gb": 38, "disk_stop_gb": 36})
    size = 600 * 10**6
    lim = ls.Limits(10**9, 1e12, 10**9, th, free_bytes=lambda: 39.1 * GB)
    ok, why = lim.disk_gate(size)
    assert not ok and "39.1 GB < 39.2 GB" in why
    assert ls.Limits(10**9, 1e12, 10**9, th, free_bytes=lambda: 39.3 * GB).disk_gate(size) == (True, "")

    def broken():
        raise OSError("no statfs")
    assert ls.Limits(10**9, 1e12, 10**9, th, free_bytes=broken).disk_gate(1)[0] is False      # fail closed
    assert ls.Limits(10**9, 1e12, 10**9, th, free_bytes=broken).disk_still_ok(1) is True       # never stops on that alone
    assert ls.Limits(10**9, 1e12, 10**9, th, free_bytes=lambda: 36.5 * GB).disk_still_ok(600 * 10**6) is False


def test_thresholds_come_from_jobs_json(ls, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "jobs.json").write_text(json.dumps({"guard": {"disk_start_gb": 50, "disk_stop_gb": 45}, "jobs": []}))
    monkeypatch.setattr(ls, "REPO", str(repo))
    th = ls.guard_thresholds()
    assert th["disk_start_gb"] == 50 and th["disk_stop_gb"] == 45


# ---------------------------------------------------------------------------------------------- downloads
def payload(n):
    return bytes((i * 7 + 3) % 251 for i in range(n))


def test_download_resumes_after_a_deadline_and_verifies_md5(ls, server, tmp_path):
    data = payload(3 * (1 << 20) + 12345)
    server.files["/x.bin"] = data
    calls = {"n": 0}

    def clock():                       # the deadline passes after two 1 MiB chunks
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 10.0
    http = ls.Http(limits(ls, clock=clock, deadline=5.0))
    dest = str(tmp_path / "dl" / "x.bin")
    with pytest.raises(ls.Deferred, match="deadline"):
        ls.download(http, server.url + "/x.bin", dest, len(data), md5=hashlib.md5(data).hexdigest())
    assert os.path.getsize(dest + ".part") == 2 * (1 << 20) and not os.path.exists(dest)
    http2 = ls.Http(limits(ls))
    got = ls.download(http2, server.url + "/x.bin", dest, len(data), md5=hashlib.md5(data).hexdigest())
    assert open(dest, "rb").read() == data and not os.path.exists(dest + ".part") and not os.path.exists(dest + ".part.json")
    assert got["sha256"] == hashlib.sha256(data).hexdigest() and got["md5Verified"] and got["downloadedNow"] == len(data) - 2 * (1 << 20)
    assert server.log[-1][2] == f"bytes={2 * (1 << 20)}-"                      # resumed with Range
    assert all(ua == ls.UA and "@" not in ua for _, _, _, ua in server.log)  # the project's User-Agent, no address
    assert http2.limits.used == len(data) - 2 * (1 << 20)                    # only the new bytes are charged
    # a second call finds the file and checks it again without the network
    n = len(server.log)
    assert ls.download(http2, server.url + "/x.bin", dest, len(data), md5=hashlib.md5(data).hexdigest())["downloadedNow"] == 0
    assert len(server.log) == n


def test_download_survives_a_cut_connection_and_a_429(ls, server, tmp_path):
    data = payload(3 * (1 << 20))
    server.files["/y.bin"] = data
    server.cut_next["/y.bin"] = (1 << 20) + 500
    server.busy_next["/y.bin"] = 1
    sleeps = []
    http = ls.Http(limits(ls, sleeps=sleeps))
    dest = str(tmp_path / "y.bin")
    got = ls.download(http, server.url + "/y.bin", dest, len(data))
    assert open(dest, "rb").read() == data and got["bytes"] == len(data)
    assert 1 in sleeps                                     # Retry-After honoured
    ranges = [r for m, p, r, _ in server.log if p == "/y.bin" and m == "GET"]
    assert ranges[0] is None and any(r and r.startswith("bytes=") for r in ranges[1:])


def test_download_md5_mismatch_and_bad_zip_remove_the_part(ls, server, tmp_path):
    data = payload(200_000)
    server.files["/z.bin"] = data
    http = ls.Http(limits(ls))
    dest = str(tmp_path / "z.bin")
    with pytest.raises(ls.SourceError, match="md5"):
        ls.download(http, server.url + "/z.bin", dest, len(data), md5="0" * 32)
    assert not os.path.exists(dest) and not os.path.exists(dest + ".part")
    with pytest.raises(ls.SourceError):
        ls.download(http, server.url + "/z.bin", dest, len(data), validate=ls.check_zip)
    assert not os.path.exists(dest) and not os.path.exists(dest + ".part")


def test_download_refuses_cap_budget_and_disk_before_any_request(ls, server, tmp_path):
    server.files["/big.bin"] = payload(1000)
    dest = str(tmp_path / "big.bin")
    for lim, match in ((limits(ls, cap=999), "cap"), (limits(ls, budget=999), "budget"),
                       (limits(ls, free=38 * GB + 1500), "free disk")):
        with pytest.raises(ls.Deferred, match=match):
            ls.download(ls.Http(lim), server.url + "/big.bin", dest, 1000)
    assert server.log == []


def test_resolve_extract_follows_the_dated_redirect_and_md5(ls, server):
    data = payload(5000)
    server.files["/europe/x/x-261201.osm.pbf"] = data
    server.files["/europe/x/x-261201.osm.pbf.md5"] = f"{hashlib.md5(data).hexdigest()}  x-261201.osm.pbf\n".encode()
    server.redirects["/europe/x/x-latest.osm.pbf"] = server.url + "/europe/x/x-261201.osm.pbf"
    http = ls.Http(limits(ls))
    info = ls.resolve_extract(http, server.url + "/europe/x/x-latest.osm.pbf")
    assert info["url"].endswith("/europe/x/x-261201.osm.pbf") and info["bytes"] == 5000 and info["date"] == "2026-12-01"
    md5 = ls.parse_md5(http.get_small(info["url"] + ".md5", 1000).decode(), "x-261201.osm.pbf")
    assert md5 == hashlib.md5(data).hexdigest()
    with pytest.raises(ls.SourceError):
        ls.parse_md5(f"{md5}  other.osm.pbf", "x-261201.osm.pbf")
    with pytest.raises(ls.SourceError):
        ls.parse_md5("<html>", "x-261201.osm.pbf")
    with pytest.raises(ls.SourceError):
        ls.resolve_extract(http, server.url + "/missing-latest.osm.pbf")


def test_index_features_keep_only_public_pbf_with_geometry(ls):
    doc = {"features": [
        {"properties": {"id": "a", "urls": {"pbf": "https://download.geofabrik.de/a/a-latest.osm.pbf"}}, "geometry": square(0, 0, 1, 1)},
        {"properties": {"id": "b", "urls": {"pbf": "https://osm-internal.download.geofabrik.de/b.osm.pbf"}}, "geometry": square(0, 0, 1, 1)},
        {"properties": {"id": "c", "urls": {"pbf": "https://download.geofabrik.de/c-latest.osm.pbf"}}, "geometry": None}]}
    feats = ls.index_features(doc)
    assert [f["id"] for f in feats] == ["a"] and feats[0]["bbox"] == [0, 0, 1, 1]


# ---------------------------------------------------------------------------------------------- manifests
def test_manifest_and_needs_run(ls, tmp_path):
    city = {"id": "testcity", "name": "Test", "bbox": [45.0, 9.0, 45.1, 9.1]}
    m = ls.Manifest(city, root=str(tmp_path / "lr"), margin_km=3)
    os.makedirs(m.dir)
    p = os.path.join(m.dir, "gebco_2026_x.tif")
    open(p, "wb").write(b"clip")
    m.set("gebco", {"status": "done", "sourceVersion": ls.SOURCES["gebco"]["version"], "fetched": ls.now_iso(),
                    "files": [ls.file_entry(p)], "inputs": []})
    m.save()
    doc = json.load(open(m.path))
    e = doc["sources"]["gebco"]
    assert doc["cityId"] == "testcity" and doc["clipBbox"] == ls.expand_bbox(city["bbox"], 3) and doc["grid"]["nRows"] == 112
    for k in ("licence", "licenceUrl", "attribution", "citation"):
        assert e[k] == ls.SOURCES["gebco"][k]
    m2 = ls.Manifest(city, root=str(tmp_path / "lr"))
    now = ls.parse_iso(ls.now_iso())
    v = ls.SOURCES["gebco"]["version"]
    assert m2.files_intact("gebco", deep=True)
    assert ls.needs_run(m2.entry("gebco"), v, 0, now, True) == (False, "up to date")
    assert ls.needs_run(m2.entry("gebco"), v + "-next", 0, now, True)[0]
    open(p, "wb").write(b"changed!")
    assert not m2.files_intact("gebco") and ls.needs_run(m2.entry("gebco"), v, 0, now, m2.files_intact("gebco"))[0]
    assert ls.needs_run(m2.entry("gebco"), v, 90, now + 91 * 86400, True) == (True, "older than 90 days")
    err = {"status": "error", "lastAttempt": ls.now_iso()}
    assert ls.needs_run(err, v, 0, now + 60, True)[0] is False
    assert ls.needs_run(err, v, 0, now + ls.ERROR_RETRY_S + 1, True)[0] is True
    assert ls.needs_run({"status": "waiting"}, v, 0, now, True)[0] is True
    # repeated failures back off: 6 h, then 24 h, then every 72 h (a failure that repeats is not retried every run)
    again = dict(err, failures=2)
    assert ls.needs_run(again, v, 0, now + ls.ERROR_RETRY_S + 1, True)[0] is False
    assert ls.needs_run(again, v, 0, now + 4 * ls.ERROR_RETRY_S + 1, True)[0] is True
    stuck = dict(err, failures=9)
    assert ls.needs_run(stuck, v, 0, now + 4 * ls.ERROR_RETRY_S + 1, True)[0] is False
    assert ls.needs_run(stuck, v, 0, now + 12 * ls.ERROR_RETRY_S + 1, True)[0] is True


def test_every_source_has_a_licence_and_attribution(ls):
    for sid, meta in ls.SOURCES.items():
        for k in ("title", "method", "version", "urlPattern", "licence", "licenceUrl", "attribution", "citation"):
            assert meta.get(k), (sid, k)
        assert "@" not in meta["urlPattern"] and meta["urlPattern"].startswith("https://")   # no credentials, TLS only
    assert ls.SOURCES["osm"]["licence"] == "ODbL-1.0" and ls.SOURCES["worldcover"]["licence"] == "CC-BY-4.0"
    assert all(ls.SOURCES[s]["licence"] == "CC-BY-4.0" for s in ("ghsl_built_s_2020", "ghsl_built_s_1975", "ghsl_built_h"))
    assert "1304" in ls.SOURCES["pelletier"]["datasetId"] and ls.SOURCES["pelletier"]["method"] == "owner"


def test_paths_live_in_the_private_state_folder(tmp_path):
    code = ("import sys, json; sys.path.insert(0, 'fleet'); import layer_sources as l;"
            "print(json.dumps([l.ROOT, l.DL_DIR, l.TILE_DIR, l.SUMMARY_FILE, l.CATALOGUE]))")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    state = str(tmp_path / "mtld" / "state")
    assert json.loads(out.stdout) == [os.path.join(state, "layer_src"), os.path.join(state, "layer_src", "_dl"),
                                      os.path.join(state, "layer_src", "_tiles"),
                                      os.path.join(state, "layer_sources_summary.json"),
                                      os.path.join(state, "layer_src", "sources.json")]
    text = open(os.path.join(ROOT, "fleet", "layer_sources.py"), encoding="utf-8").read()
    assert "overpass" not in text.lower().replace("no overpass", "")         # OSM only from extracts
    assert "METROLINE_DATA" not in text and "/demand" not in text.replace("data.metroline.app/demand", "")


# ---------------------------------------------------------------------------------------------- OSM rules and clip
def test_osm_tag_rules(ls):
    assert ls.want_way({"highway": "residential"}) and ls.want_way({"railway": "subway", "tunnel": "yes", "layer": "-2"})
    assert ls.want_way({"waterway": "stream", "tunnel": "culvert"}) and ls.want_way({"natural": "water"})
    assert ls.want_way({"landuse": "cemetery"}) and ls.want_way({"building": "train_station", "railway": "station"})
    assert not ls.want_way({"building": "yes"}) and not ls.want_way({"natural": "tree_row"}) and not ls.want_way({})
    assert ls.want_node({"highway": "bus_stop"}) and ls.want_node({"railway": "subway_entrance"})
    assert ls.want_node({"historic": "castle"}) and not ls.want_node({"amenity": "bench"})
    assert ls.relation_kind({"type": "multipolygon", "landuse": "industrial"}) == "area"
    assert ls.relation_kind({"type": "multipolygon", "building": "yes"}) is None
    assert ls.relation_kind({"type": "route", "route": "light_rail"}) == "keep"
    assert ls.relation_kind({"type": "route", "route": "bus"}) is None
    assert ls.relation_kind({"type": "route_master", "route_master": "subway"}) == "keep"
    assert ls.relation_kind({"type": "public_transport", "public_transport": "stop_area"}) == "keep"


OPL = """n1 v1 x9.05 y45.05 Thighway=bus_stop
n2 v1 x9.02 y45.02
n3 v1 x9.2 y45.02
n4 v1 x9.03 y45.03
n5 v1 x9.04 y45.04
n6 v1 x9.045 y45.04
n7 v1 x9.045 y45.045
n8 v1 x9.3 y45.3
n9 v1 x9.31 y45.3
n10 v1 x9.5 y45.5 Thistoric=memorial
n11 v1 x9.06 y45.06 Thistoric=castle
n12 v1 x9.07 y45.07
w1 v1 Thighway=primary Nn2,n3
w2 v1 Tbuilding=yes Nn4,n5,n6,n4
w3 v1 Trailway=subway,tunnel=yes,layer=-2 Nn4,n7
w4 v1 T Nn5,n8,n9,n5
w5 v1 Thighway=residential Nn8,n9
w6 v1 T Nn2,n7
r1 v1 Ttype=multipolygon,landuse=cemetery Mw4@outer
r2 v1 Ttype=route,route=subway Mw3@,w5@,n1@stop
r3 v1 Ttype=route,route=bus Mw1@
r4 v1 Ttype=multipolygon,building=yes Mw2@outer
"""


def ids(path):
    import osmium
    out = {"n": set(), "w": set(), "r": set()}
    for o in osmium.FileProcessor(path):
        out[o.type_str()].add(o.id)
    return out


@needs_osmium
def test_clip_osm_keeps_complete_ways_areas_and_rail_routes(ls, tmp_path):
    raw = tmp_path / "raw.opl"
    raw.write_text(OPL)
    a, b = str(tmp_path / "a.osm.pbf"), str(tmp_path / "b.osm.pbf")
    counts = ls.clip_osm(str(raw), [{"id": "a", "bbox": [45.0, 9.0, 45.1, 9.1], "out": a},
                                    {"id": "b", "bbox": [45.25, 9.25, 45.35, 9.35], "out": b}])
    got = ids(a)
    assert got["n"] == {1, 2, 3, 4, 5, 7, 8, 9, 11}       # n3 (outside) completes w1; n8/n9 complete the cemetery
    assert got["w"] == {1, 3, 4} and got["r"] == {1, 2}   # no building, no untagged w6, no bus route, no w5 (outside)
    assert counts["a"] == {"nodes": 9, "ways": 3, "relations": 2}
    got = ids(b)
    assert got["w"] == {4, 5} and got["n"] == {5, 8, 9} and got["r"] == {1, 2}
    # merging two clips writes shared objects once
    m = str(tmp_path / "m.osm.pbf")
    ls.merge_osm([a, b], m)
    got = ids(m)
    assert got["w"] == {1, 3, 4, 5} and got["r"] == {1, 2} and got["n"] == {1, 2, 3, 4, 5, 7, 8, 9, 11}


@needs_osmium
def test_clip_osm_many_boxes_in_one_pass_equal_one_box_at_a_time(ls, tmp_path):
    raw = tmp_path / "raw.opl"
    raw.write_text(OPL)
    boxes = {"a": [45.0, 9.0, 45.1, 9.1], "b": [45.25, 9.25, 45.35, 9.35], "c": [45.0, 9.0, 45.1, 9.1],
             "d": [45.03, 9.03, 45.05, 9.05], "far": [10.0, 10.0, 10.1, 10.1]}
    together = ls.clip_osm(str(raw), [{"id": k, "bbox": b, "out": str(tmp_path / f"t_{k}.osm.pbf")} for k, b in boxes.items()])
    for k, b in boxes.items():
        alone = ls.clip_osm(str(raw), [{"id": k, "bbox": b, "out": str(tmp_path / f"a_{k}.osm.pbf")}])
        assert together[k] == alone[k] and ids(str(tmp_path / f"t_{k}.osm.pbf")) == ids(str(tmp_path / f"a_{k}.osm.pbf"))
    assert together["far"] == {"nodes": 0, "ways": 0, "relations": 0}


@needs_osmium
def test_clip_osm_postpones_the_last_boxes_beyond_the_memory_bound(ls, tmp_path):
    raw = tmp_path / "raw.opl"
    raw.write_text(OPL)
    targets = [{"id": "a", "bbox": [45.0, 9.0, 45.1, 9.1], "out": str(tmp_path / "a.osm.pbf")},     # 8 nodes inside
               {"id": "b", "bbox": [45.25, 9.25, 45.35, 9.35], "out": str(tmp_path / "b.osm.pbf")}]  # 2 nodes inside
    got = ls.clip_osm(str(raw), targets, max_ids=5)
    assert list(got) == ["a"] and not os.path.exists(targets[1]["out"])      # the first box always stays
    assert ids(targets[0]["out"])["w"] == {1, 3, 4}
    assert list(ls.clip_osm(str(raw), targets, max_ids=10)) == ["a", "b"]


@needs_osmium
def test_clip_osm_refuses_an_unsorted_extract(ls, tmp_path):
    raw = tmp_path / "raw.opl"
    raw.write_text("n2 v1 x9.02 y45.02\nn1 v1 x9.05 y45.05\n")
    with pytest.raises(ls.SourceError, match="sorted"):
        ls.clip_osm(str(raw), [{"id": "a", "bbox": [45.0, 9.0, 45.1, 9.1], "out": str(tmp_path / "a.osm.pbf")}])


# ---------------------------------------------------------------------------------------------- rasters
def make_zip_tif(path_zip, west=9.0, north=46.0, size=120, res=1 / 120):
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin
    tif = str(path_zip) + ".tif"
    data = (np.arange(size)[:, None] * 1000 + np.arange(size)[None, :]).astype("uint32")
    with rasterio.open(tif, "w", driver="GTiff", width=size, height=size, count=1, dtype="uint32", crs="EPSG:4326",
                       transform=from_origin(west, north, res, res), nodata=0, tiled=True, blockxsize=32,
                       blockysize=32) as dst:
        dst.write(data, 1)
    with zipfile.ZipFile(path_zip, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(tif, "TILE.tif")
    os.remove(tif)
    return data


@needs_raster
def test_clip_raster_window_from_a_zipped_tile(ls, tmp_path):
    zp = tmp_path / "t.zip"
    data = make_zip_tif(zp)
    ls.check_zip(str(zp))
    out = str(tmp_path / "clip.tif")
    charged = []
    info = ls.clip_raster(f"/vsizip/{zp}/TILE.tif", [45.5, 9.25, 45.6, 9.4], out, charge=charged.append)
    assert info["window"] == [30, 48, 18, 12] and info["shape"] == [12, 18]
    assert charged == [info["netBytesMax"]] and info["netBytesMax"] == 2 * 1 * 32 * 32 * 4   # rows 48-59, cols 30-47
    import rasterio
    with rasterio.open(out) as s:
        a = s.read(1)
        assert a[0, 0] == data[48, 30] and a[-1, -1] == data[59, 47] and s.crs.to_epsg() == 4326
        assert s.bounds.left == pytest.approx(9.25) and s.bounds.top == pytest.approx(45.6)
    assert ls.clip_raster(f"/vsizip/{zp}/TILE.tif", [10.0, 20.0, 10.5, 20.5], out) is None   # outside: nothing


@needs_raster
def test_ghsl_run_downloads_clips_records_and_drops_the_tile(ls, server, tmp_path, monkeypatch):
    zp = tmp_path / "srv.zip"
    make_zip_tif(zp)
    blob = zp.read_bytes()
    server.files["/tile_R1_C1.zip"] = blob
    monkeypatch.setattr(ls, "load_ghsl_tiles", lambda: {"R1_C1": [9.0, 45.0, 10.0, 46.0]})
    monkeypatch.setattr(ls, "ghsl_tile_url", lambda sid, tid: server.url + f"/tile_{tid}.zip")
    city = {"id": "testcity", "name": "Test", "bbox": [45.4, 9.3, 45.5, 9.4]}
    http = ls.Http(limits(ls))
    job = ls.Job([city], ["ghsl"], http.limits, http, refresh_days=90, margin_km=1)
    job.run()
    doc = json.load(open(os.path.join(ls.ROOT, "testcity", "sources.json")))
    for sid in ("ghsl_built_s_2020", "ghsl_built_s_1975", "ghsl_built_h"):
        e = doc["sources"][sid]
        assert e["status"] == "done" and e["licence"] == "CC-BY-4.0" and len(e["files"]) == 1
        assert e["inputs"][0]["sha256"] == hashlib.sha256(blob).hexdigest() and e["inputs"][0]["zipCrcChecked"]
        assert os.path.exists(os.path.join(ls.ROOT, "testcity", e["files"][0]["name"]))
    assert not os.path.exists(ls.TILE_DIR) or os.listdir(ls.TILE_DIR) == []      # no tile kept
    n = len(server.log)
    job2 = ls.Job([city], ["ghsl"], http.limits, http, refresh_days=90, margin_km=1)
    job2.run()                                                                     # idempotent: nothing fetched
    assert len(server.log) == n
    s = ls.write_reports(job2, ls.now_iso(), "ok")
    assert s["cities"]["testcity"]["ghsl_built_h"] == "done" and s["keptBytes"] > 0
    assert json.load(open(ls.CATALOGUE))["sources"]["osm"]["licence"] == "ODbL-1.0"


def test_plan_mode_writes_no_manifest(ls, tmp_path):
    city = {"id": "testcity", "name": "Test", "bbox": [45.4, 9.3, 45.5, 9.4]}
    lim = limits(ls)
    job = ls.Job([city], ["pelletier", "vs30"], lim, ls.Http(lim), refresh_days=90, margin_km=1, plan_only=True)
    job.run()
    assert not os.path.exists(os.path.join(ls.ROOT, "testcity", "sources.json"))
    assert job.plan["testcity"]["pelletier"] == {"status": "needs_owner"} and job.plan["testcity"]["vs30"]["tiles"] == ["v1"]


@needs_raster
def test_ghsl_city_across_two_tiles_keeps_the_first_clip_when_the_second_waits(ls, server, tmp_path, monkeypatch):
    a, b = tmp_path / "a.zip", tmp_path / "b.zip"
    make_zip_tif(a, west=9.0, north=46.0)
    make_zip_tif(b, west=10.0, north=46.0, size=360)
    blob_a, blob_b = a.read_bytes(), b.read_bytes()
    assert len(blob_b) > len(blob_a)
    server.files["/tile_A.zip"], server.files["/tile_B.zip"] = blob_a, blob_b
    monkeypatch.setattr(ls, "load_ghsl_tiles", lambda: {"A": [9.0, 45.0, 10.0, 46.0], "B": [10.0, 45.0, 13.0, 46.0]})
    monkeypatch.setattr(ls, "ghsl_tile_url", lambda sid, tid: server.url + f"/tile_{tid}.zip")
    city = {"id": "across", "name": "Across", "bbox": [45.4, 9.9, 45.5, 10.1]}
    lim = limits(ls, cap=len(blob_a))                     # tile B is above the cap in the first run
    ls.Job([city], ["ghsl"], lim, ls.Http(lim), refresh_days=90, margin_km=1).run()
    doc = json.load(open(os.path.join(ls.ROOT, "across", "sources.json")))
    assert doc["sources"]["ghsl_built_h"]["status"] == "waiting" and "cap" in doc["sources"]["ghsl_built_h"]["reason"]
    gets_a = sum(1 for m, p, _, _ in server.log if m == "GET" and p == "/tile_A.zip")
    assert gets_a == 3                                     # once per product
    lim = limits(ls, cap=len(blob_b))
    ls.Job([city], ["ghsl"], lim, ls.Http(lim), refresh_days=90, margin_km=1).run()
    doc = json.load(open(os.path.join(ls.ROOT, "across", "sources.json")))
    e = doc["sources"]["ghsl_built_h"]
    assert e["status"] == "done" and sorted(f["tile"] for f in e["files"]) == ["A", "B"]
    assert sum(1 for m, p, _, _ in server.log if m == "GET" and p == "/tile_A.zip") == gets_a   # A not fetched again
    assert not os.path.exists(os.path.join(ls.ROOT, "across", "_partial")) or \
        os.listdir(os.path.join(ls.ROOT, "across", "_partial")) == []


@needs_osmium
def test_osm_run_covers_a_city_with_two_extracts_merges_and_cleans_up(ls, server, tmp_path, monkeypatch):
    import osmium
    raw = tmp_path / "src.opl"
    raw.write_text(OPL)
    pbf = tmp_path / "src.osm.pbf"
    with osmium.SimpleWriter(str(pbf), overwrite=True) as w:
        for o in osmium.FileProcessor(str(raw)):
            w.add(o)
    data = pbf.read_bytes()
    feats = []
    for rid, geom in (("west", square(8.9, 44.9, 9.05, 45.2)), ("east", square(9.05, 44.9, 9.2, 45.2)),
                      ("parent", square(8, 44, 10, 46))):
        dated = f"/{rid}/{rid}-261201.osm.pbf"
        server.redirects[f"/{rid}/{rid}-latest.osm.pbf"] = server.url + dated
        server.files[dated] = data if rid != "parent" else b"\0" * (len(data) * 10)   # the parent is above the cap
        server.files[dated + ".md5"] = f"{hashlib.md5(server.files[dated]).hexdigest()}  {rid}-261201.osm.pbf\n".encode()
        feats.append({"type": "Feature", "properties": {"id": rid, "urls": {"pbf": f"{server.url}/{rid}/{rid}-latest.osm.pbf"}},
                      "geometry": geom})
    server.files["/index-v1.json"] = json.dumps({"type": "FeatureCollection", "features": feats}).encode()
    monkeypatch.setattr(ls, "GEOFABRIK", server.url + "/")
    monkeypatch.setattr(ls, "INDEX_URL", server.url + "/index-v1.json")
    city = {"id": "twohalves", "name": "Two halves", "bbox": [45.0, 9.0, 45.1, 9.1]}
    lim = limits(ls, cap=len(data) * 5)
    job = ls.Job([city], ["osm"], lim, ls.Http(lim), refresh_days=90, margin_km=0)
    job.run()
    e = json.load(open(os.path.join(ls.ROOT, "twohalves", "sources.json")))["sources"]["osm"]
    assert e["status"] == "done" and e["licence"] == "ODbL-1.0" and e["osmDates"] == ["2026-12-01"]
    assert sorted(i["extract"] for i in e["inputs"]) == ["east", "west"] and all(i["md5Verified"] for i in e["inputs"])
    got = ids(os.path.join(ls.ROOT, "twohalves", "osm.osm.pbf"))
    assert got["w"] == {1, 3, 4} and got["r"] == {1, 2} and got["n"] == {1, 2, 3, 4, 5, 7, 8, 9, 11}
    assert os.listdir(ls.DL_DIR) == [] and not os.path.exists(os.path.join(ls.ROOT, "twohalves", "_osm_pieces"))
    assert not any(p.endswith("parent-261201.osm.pbf") and m == "GET" for m, p, _, _ in server.log)
    n = len(server.log)
    ls.Job([city], ["osm"], lim, ls.Http(lim), refresh_days=90, margin_km=0).run()        # nothing due, nothing asked
    assert len(server.log) == n


# ---------------------------------------------------------------------------------------------- interruptions and failures
# These run without pyosmium and rasterio: the clip and the raster reader are stand-ins, the downloads are real (local).
CITY = {"id": "solocity", "name": "Solo", "bbox": [45.0, 9.0, 45.1, 9.1]}
GDAL_MISSING = ("'/vsicurl/{url}' does not exist in the file system, and is not recognized as a supported dataset "
                "name.")      # what GDAL says for ANY failed open over /vsicurl: 404, but also timeouts, 403, 5xx


def osm_server(ls, server, monkeypatch, extracts):
    """Geofabrik on 127.0.0.1: `extracts` = {id: (data, geometry)}; returns {id: (dated path, raw path in _dl)}."""
    feats, out = [], {}
    for rid, (data, geom) in extracts.items():
        dated = f"/{rid}/{rid}-261201.osm.pbf"
        server.redirects[f"/{rid}/{rid}-latest.osm.pbf"] = server.url + dated
        server.files[dated] = data
        server.files[dated + ".md5"] = f"{hashlib.md5(data).hexdigest()}  {rid}-261201.osm.pbf\n".encode()
        feats.append({"type": "Feature", "properties": {"id": rid, "urls": {"pbf": f"{server.url}/{rid}/{rid}-latest.osm.pbf"}},
                      "geometry": geom})
        out[rid] = (dated, os.path.join(ls.DL_DIR, f"{rid}--{rid}-261201.osm.pbf"))
    server.files["/index-v1.json"] = json.dumps({"type": "FeatureCollection", "features": feats}).encode()
    monkeypatch.setattr(ls, "GEOFABRIK", server.url + "/")
    monkeypatch.setattr(ls, "INDEX_URL", server.url + "/index-v1.json")
    monkeypatch.setattr(ls, "osm_libs", lambda: True)
    return out


def fake_clip(raw, targets, deadline=None):
    for t in targets:
        with open(t["out"], "wb") as f:
            f.write(b"clip of " + os.path.basename(raw).encode())
    return {t["id"]: {"nodes": 1, "ways": 0, "relations": 0} for t in targets}


def gets(server, path):
    return sum(1 for m, p, _, _ in server.log if m == "GET" and p == path)


def osm_entry(ls, cid=CITY["id"]):
    return json.load(open(os.path.join(ls.ROOT, cid, "sources.json")))["sources"]["osm"]


def run_osm_job(ls, cities, **kw):
    lim = limits(ls, **kw)
    job = ls.Job(cities, ["osm"], lim, ls.Http(lim), refresh_days=90, margin_km=0)
    job.run()
    return job


def test_osm_raw_survives_a_sigterm_during_the_clip(ls, server, monkeypatch):
    import signal
    data = payload(300_000)
    (dated, raw), = osm_server(ls, server, monkeypatch, {"solo": (data, square(8.5, 44.5, 9.5, 45.5))}).values()

    def killed(*a, **k):                          # the guard's sentinel (or a deploy restart) stops the clip
        ls._on_term(signal.SIGTERM, None)
    monkeypatch.setattr(ls, "clip_osm", killed)
    with pytest.raises(SystemExit):
        run_osm_job(ls, [CITY])
    assert os.path.getsize(raw) == len(data)       # the verified raw stays for the next run
    assert gets(server, dated) == 1
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    run_osm_job(ls, [CITY])
    assert osm_entry(ls)["status"] == "done" and gets(server, dated) == 1      # reused, not downloaded again
    assert os.listdir(ls.DL_DIR) == []                                         # deleted once clipped


def test_osm_kept_raw_survives_a_busy_md5_and_a_deadline(ls, server, monkeypatch):
    data = payload(300_000)
    (dated, raw), = osm_server(ls, server, monkeypatch, {"solo": (data, square(8.5, 44.5, 9.5, 45.5))}).values()
    os.makedirs(ls.DL_DIR)
    with open(raw, "wb") as f:                     # a raw kept by a clip cut at the deadline in an earlier run
        f.write(data)
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    server.busy_next[dated + ".md5"] = 5           # the .md5 answers 429 through every retry
    run_osm_job(ls, [CITY])
    assert osm_entry(ls)["status"] == "error" and os.path.getsize(raw) == len(data)
    monkeypatch.setattr(ls, "ERROR_RETRY_S", 0)    # retried at once from here on

    lim = limits(ls)
    job = ls.Job([CITY], ["osm"], lim, ls.Http(lim), refresh_days=90, margin_km=0)

    def late(what):                                # the deadline passes before the kept raw is reused
        raise ls.Deferred(f"{what}: deadline reached (resumes next run)")
    job.lim.check_time = late
    job.run()
    assert osm_entry(ls)["status"] == "waiting" and os.path.getsize(raw) == len(data)
    run_osm_job(ls, [CITY])
    assert osm_entry(ls)["status"] == "done" and gets(server, dated) == 0    # never downloaded
    assert os.listdir(ls.DL_DIR) == []


def test_osm_failed_clip_keeps_the_raw_and_backs_off(ls, server, monkeypatch):
    data, other = payload(300_000), payload(200_000)
    paths = osm_server(ls, server, monkeypatch, {"solo": (data, square(8.5, 44.5, 9.5, 45.5)),
                                                 "far": (other, square(10.5, 47.5, 11.5, 48.5))})
    dated, raw = paths["solo"]
    far_city = {"id": "farcity", "name": "Far", "bbox": [48.0, 11.0, 48.1, 11.1]}

    def oom(raw_path, targets, deadline=None):     # e.g. the clip runs out of memory on the shared host
        if "solo" in raw_path:
            raise MemoryError()
        return fake_clip(raw_path, targets)
    monkeypatch.setattr(ls, "clip_osm", oom)
    run_osm_job(ls, [CITY])
    e = osm_entry(ls)
    assert e["status"] == "error" and e["failures"] == 1 and "MemoryError" in e["error"]
    assert os.path.getsize(raw) == len(data)
    # another city's run, while this one waits for its retry: its raw is not cleaned up as an orphan
    run_osm_job(ls, [CITY, far_city])
    assert osm_entry(ls, "farcity")["status"] == "done" and osm_entry(ls)["status"] == "error"
    assert os.listdir(ls.DL_DIR) == [os.path.basename(raw)]
    assert json.load(open(ls.CLIP_FILE))["cuts"]["solo"]["cut"] == 1      # the failed pass is counted (by extract)
    assert gets(server, dated) == 1
    # the retry clips the kept raw: no second download
    monkeypatch.setattr(ls, "ERROR_RETRY_S", 0)
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    run_osm_job(ls, [CITY, far_city])
    e = osm_entry(ls)
    assert e["status"] == "done" and "failures" not in e and gets(server, dated) == 1
    assert os.listdir(ls.DL_DIR) == [] and "solo" not in json.load(open(ls.CLIP_FILE))["cuts"]


def test_osm_planning_failure_keeps_the_partial_download(ls, server, monkeypatch):
    data = payload(300_000)
    (dated, raw), = osm_server(ls, server, monkeypatch, {"solo": (data, square(8.5, 44.5, 9.5, 45.5))}).values()
    os.makedirs(ls.DL_DIR)
    with open(raw + ".part", "wb") as f:           # half of the extract, from an earlier run
        f.write(data[:150_000])
    ls.write_json_atomic(raw + ".part.json", {"url": server.url + dated, "size": len(data), "etag": None,
                                              "started": ls.now_iso()})
    orphan = os.path.join(ls.DL_DIR, "elsewhere--elsewhere-261201.osm.pbf.part")
    with open(orphan, "wb") as f:                  # an extract no city needs any more
        f.write(b"x")
    server.busy_next[dated] = 5                    # Geofabrik answers 429 to every planning HEAD of this run
    run_osm_job(ls, [CITY])
    assert osm_entry(ls)["status"] == "waiting" and gets(server, dated) == 0
    assert os.path.getsize(raw + ".part") == 150_000 and not os.path.exists(orphan)
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    run_osm_job(ls, [CITY])
    assert osm_entry(ls)["status"] == "done"
    assert [r for m, p, r, _ in server.log if m == "GET" and p == dated] == ["bytes=150000-"]   # resumed


def run_window_job(ls, server, cid, names, reader):
    city = {"id": cid, "name": cid, "bbox": [45.0, 9.0, 45.1, 9.1]}
    lim = limits(ls)
    job = ls.Job([city], ["gebco"], lim, ls.Http(lim), refresh_days=90, margin_km=0)
    job.run_windows("gebco", lambda clip: [(n, server.url + f"/{n}.tif") for n in names],
                    lambda name: f"gebco_{name}.tif", reader)
    return json.load(open(os.path.join(ls.ROOT, cid, "sources.json")))["sources"]["gebco"]


def test_window_tile_is_absent_only_on_a_confirmed_404(ls, server, monkeypatch):
    monkeypatch.setattr(ls, "raster_libs", lambda: True)
    server.files["/ok.tif"] = server.files["/flaky.tif"] = b"tile"      # /gone.tif is not there: 404
    server.busy_next["/flaky.tif"], server.busy_code["/flaky.tif"] = 5, 503
    calls = []

    def reader(url, clip, out, charge):
        calls.append(url.rsplit("/", 1)[1])
        if url.endswith("/ok.tif"):
            with open(out, "wb") as f:
                f.write(b"clip")
            return {"window": [0, 0, 1, 1], "shape": [1, 1], "netBytesMax": 10}
        raise RuntimeError(GDAL_MISSING.format(url=url))

    # an outage on one of the city's tiles (GDAL says "does not exist", the server answers 503): an error, retried
    e = run_window_job(ls, server, "outage", ["ok", "flaky"], reader)
    assert e["status"] == "error" and "does not exist" in e["error"] and e["failures"] == 1
    # a tile the server says is missing: absent, the city is done with the other tile
    e = run_window_job(ls, server, "coast", ["ok", "gone"], reader)
    assert e["status"] == "done" and [f["name"] for f in e["files"]] == ["gebco_ok.tif"]
    assert e["inputs"][1]["status"].startswith("absent")
    assert run_window_job(ls, server, "sea", ["gone"], reader)["status"] == "absent"
    # the reader failed but the file is there (HEAD 200): an error too, never "absent"
    assert server.busy_next["/flaky.tif"] == 0
    e = run_window_job(ls, server, "glitch", ["flaky"], reader)
    assert e["status"] == "error"
    # once the outage is over, the retry completes the city
    monkeypatch.setattr(ls, "ERROR_RETRY_S", 0)

    def recovered(url, clip, out, charge):
        return reader(url.replace("/flaky.tif", "/ok.tif"), clip, out, charge)
    e = run_window_job(ls, server, "outage", ["ok", "flaky"], recovered)
    assert e["status"] == "done" and [f["name"] for f in e["files"]] == ["gebco_ok.tif", "gebco_flaky.tif"]
    assert "failures" not in e and calls.count("gone.tif") == 2


# ---------------------------------------------------------------------------------------------- fleet (--fleet)
# Offline too: Geofabrik on 127.0.0.1, the OSM clip and the raster clip are stand-ins (no pyosmium, no rasterio).
def city(cid, i, rank=None, lat=45.0):
    """A small box, the i-th along a row of 0.2° steps (margin 0 in these tests: the clip is the box)."""
    lon = 9.0 + 0.2 * i
    out = {"id": cid, "name": cid.title(), "bbox": [lat, round(lon, 6), lat + 0.05, round(lon + 0.05, 6)]}
    if rank is not None:
        out["rank"] = rank
    return out


def fleet_files(tmp_path, pinned, priority, top):
    paths = []
    for name, doc in (("pinned", {"cities": pinned}),
                      ("priority", {"cities": [{"id": i, "reasons": ["cost validation"]} for i in priority]}),
                      ("top", {"cities": top})):
        p = tmp_path / f"{name}.json"
        p.write_text(json.dumps(doc))
        paths.append(str(p))
    return paths


def make_fleet(ls, tmp_path, pinned=(), priority=(), top=(), cap=10 ** 9, max_active=12, extract_cap=10 ** 8):
    queue, problems = ls.fleet_queue(*fleet_files(tmp_path, list(pinned), list(priority), list(top)))
    fleet = ls.Fleet(queue, 0, cap, max_active, 90, extract_cap)
    fleet.notes.extend(problems)
    return fleet


def complete_city(ls, fleet, cid, size=1000, fetched=None, extract="region"):
    """Every source the fleet needs, clipped and recorded (tiny files)."""
    m = fleet.manifests[cid]
    os.makedirs(m.dir, exist_ok=True)
    for sid in ls.COVERAGE_SOURCES:
        p = os.path.join(m.dir, "osm.osm.pbf" if sid == "osm" else f"{sid}.tif")
        with open(p, "wb") as f:
            f.write(bytes([len(sid)]) * size)
        m.set(sid, {"status": "done", "fetched": fetched or ls.now_iso(), "files": [ls.file_entry(p)],
                    "sourceVersion": "geofabrik 2026-12-01" if sid == "osm" else ls.SOURCES[sid]["version"],
                    "inputs": [{"extract": extract}] if sid == "osm" else [], "osmDates": ["2026-12-01"]})
    m.save()


def fleet_job(ls, fleet, groups=("osm",), **kw):
    lim = limits(ls, **kw)
    return ls.Job(fleet.active, list(groups), lim, ls.Http(lim), 90, 0, fleet=fleet)


def ids_of(cities):
    return [c["id"] for c in cities]


def test_fleet_queue_pinned_then_priority_then_rank(ls, tmp_path):
    top = [city("delta", 3, rank=1), city("alpha", 0, rank=3), city("bravo", 1, rank=2), city("pin", 5, rank=4)]
    pinned = [dict(city("pin", 6), bbox=[45.0, 10.0, 45.1, 10.1])]
    queue, problems = ls.fleet_queue(*fleet_files(tmp_path, pinned, ["alpha", "ghost", "pin"], top))
    assert ids_of(queue) == ["pin", "alpha", "delta", "bravo"]
    assert [c["tier"] for c in queue] == ["pinned", "priority", "rank", "rank"]
    assert queue[0]["bbox"] == [45.0, 10.0, 45.1, 10.1] and queue[0]["rank"] == 4      # the pinned keep their own box
    assert queue[1]["reasons"] == ["cost validation"]
    assert problems == ["priority city 'ghost' is not in top.json: skipped"]


def test_shipped_priority_list_and_queue():
    pr = json.load(open(os.path.join(ROOT, "fleet", "layer_priority.json")))
    top = {c["id"]: c for c in json.load(open(os.path.join(ROOT, "fleet", "cities_top1000.json")))["cities"]}
    pinned = [c["id"] for c in json.load(open(os.path.join(ROOT, "fleet", "cities.pinned.json")))["cities"]]
    ids = [c["id"] for c in pr["cities"]]
    assert len(ids) == len(set(ids)) >= 90 and all(i in top for i in ids) and not set(ids) & set(pinned)
    assert all(c["reasons"] and set(c["reasons"]) <= {"ridership validation", "cost validation"} for c in pr["cities"])
    for i in ("chicago", "taipei", "seoul", "warsaw", "naples"):        # ridership and cost validation cities
        assert i in ids
    text = json.dumps(pr)
    assert "/Users/" not in text and "@" not in text and "Caches" not in text     # public repo: ids and reasons only
    sys.path.insert(0, os.path.join(ROOT, "fleet"))
    import layer_sources
    queue, problems = layer_sources.fleet_queue(os.path.join(ROOT, "fleet", "cities.pinned.json"))
    assert problems == [] and len(queue) == len(top) == 1000 and len({c["id"] for c in queue}) == 1000
    assert ids_of(queue[:8]) == pinned and ids_of(queue[8:8 + len(ids)]) == ids
    rest = [c["rank"] for c in queue[8 + len(ids):]]
    assert rest == sorted(rest)


def test_covered_needs_every_source_and_a_sha256_check(ls, tmp_path):
    fleet = make_fleet(ls, tmp_path, top=[city("one", 0, rank=1), city("two", 1, rank=2)])
    complete_city(ls, fleet, "one")
    complete_city(ls, fleet, "two")
    m = fleet.manifests["two"]
    m.doc["sources"].pop("gebco")                 # one source not recorded (its file is there): not covered
    m.save()
    st = fleet.report()
    cov = json.load(open(ls.COVERAGE_FILE))
    assert st["counts"] == {"covered": 1, "pending": 1, "deferred": 0} and st["total"] == 2
    one = cov["cities"]["one"]
    manifest = os.path.getsize(fleet.manifests["one"].path)
    assert one["status"] == "covered" and one["bytes"] == 9 * 1000 + manifest and one["extracts"] == ["region"]
    assert one["verified"] == one["date"] and one["refresh"] == "none until the layers are baked"
    assert cov["cities"]["two"] == {"tier": "rank", "rank": 2, "queue": 2, "status": "pending", "reason": "in progress",
                                    "bytes": 9 * 1000 + os.path.getsize(fleet.manifests["two"].path)}
    # a clipped file changed behind the manifest (same size): the rotation finds it, removes it, the city is pending
    p = os.path.join(fleet.manifests["one"].dir, "worldcover.tif")
    with open(p, "wb") as f:
        f.write(b"\0" * 1000)
    again = make_fleet(ls, tmp_path, top=[city("one", 0, rank=1), city("two", 1, rank=2)])
    assert again.complete("one")                  # sizes alone still match
    st = again.report()
    assert st["counts"]["covered"] == 0 and not os.path.exists(p)
    assert json.load(open(ls.COVERAGE_FILE))["cities"]["one"]["status"] == "pending"


def per_city(ls, monkeypatch, nbytes):
    """The default density set so that every test box (0.05° x 0.05°, ≈ 22 km²) is expected to hold `nbytes`."""
    area = ls.box_area_km2(city("x", 0)["bbox"])
    monkeypatch.setattr(ls, "DEFAULT_BYTES_PER_KM2", nbytes / area)
    return area


def test_kept_cap_admits_the_queue_only_as_far_as_it_fits(ls, tmp_path, monkeypatch):
    per_city(ls, monkeypatch, 30_000)
    top = [city(c, i, rank=i + 1) for i, c in enumerate(("aa", "bb", "cc", "dd", "ee"))]
    fleet = make_fleet(ls, tmp_path, pinned=[city("pin", 7)], top=top + [city("pin", 7, rank=9)])
    complete_city(ls, fleet, "pin", size=3_000)
    pin = fleet.city_bytes("pin")                               # 27 kB of clips + its sources.json
    fleet.kept_cap = pin + 70_000
    fleet.select()
    e = fleet.expected("aa")                                    # ≈ 30 kB: the box area times the default density
    assert 29_990 <= e <= 30_000 and fleet.density_note.startswith("default")
    # kept + 30 kB expected for aa and bb = pin + 60 kB; cc would make it pin + 90 kB > the cap
    assert ids_of(fleet.horizon) == ["pin", "aa", "bb"] and ids_of(fleet.active) == ["pin", "aa", "bb"]
    assert fleet.cap_note.startswith("kept-cap ") and "for the 2 admitted cities not covered yet" in fleet.cap_note
    assert "no city is started from cc (queue position 4, about 0 MB) on" in fleet.cap_note and fleet.cap_by == "kept-cap"
    st = fleet.report()
    rows = json.load(open(ls.COVERAGE_FILE))["cities"]
    assert st["capReached"] and st["keptCapBytes"] == pin + 70_000 and st["admitted"] == 3 and st["capBy"] == "kept-cap"
    assert [rows[c]["reason"] for c in ("aa", "cc", "ee")] == ["queued", "beyond the kept-cap", "beyond the kept-cap"]
    # a city in progress counts with what it still needs
    os.makedirs(fleet.manifests["aa"].dir)
    with open(os.path.join(fleet.manifests["aa"].dir, "part.bin"), "wb") as f:
        f.write(b"x" * 20_000)
    fleet.select()
    assert ids_of(fleet.horizon) == ["pin", "aa", "bb"] and fleet.projected == pin + 2 * e
    # a city started beyond the cap line (a co-clip, a file the rotation removed) stays admitted: it is finished
    os.makedirs(fleet.manifests["ee"].dir)
    with open(os.path.join(fleet.manifests["ee"].dir, "part.bin"), "wb") as f:
        f.write(b"x" * 5_000)
    fleet.select()
    assert ids_of(fleet.horizon) == ["pin", "aa", "bb", "ee"] and "from cc (queue position 4" in fleet.cap_note
    assert ids_of(fleet.active) == ["pin", "aa", "bb", "ee"]
    # the pinned cities are admitted even beyond the cap
    tiny = make_fleet(ls, tmp_path, pinned=[city("pin", 7)], top=top, cap=1)
    tiny.select()
    assert ids_of(tiny.horizon) == ["pin", "aa", "ee"] and ids_of(tiny.active) == ["pin", "aa", "ee"]


def test_the_density_is_measured_beyond_the_pinned_cities(ls, tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "MEASURED_MIN_CITIES", 2)
    area = per_city(ls, monkeypatch, 30_000)
    top = [city(c, i, rank=i + 1) for i, c in enumerate(("aa", "bb", "cc", "dd"))]
    fleet = make_fleet(ls, tmp_path, pinned=[city("p1", 7), city("p2", 8)], top=top)
    sizes = {cid: 0 for cid in fleet.manifests}
    # two pinned cities measured below the default: the default stays (the queue's boxes are not the pinned ones)
    sizes.update(p1=10_000, p2=10_000)
    fleet.measure(sizes, {"p1", "p2"})
    assert fleet.density == ls.DEFAULT_BYTES_PER_KM2 and fleet.measured == 0
    # ... above it: theirs is used until enough queue cities are covered
    sizes.update(p1=90_000, p2=90_000)
    fleet.measure(sizes, {"p1", "p2"})
    assert fleet.density == pytest.approx(90_000 / area) and "pinned included" in fleet.density_note
    # two queue cities covered: their own measure, the pinned ones left out
    sizes.update(aa=10_000, bb=20_000)
    fleet.measure(sizes, {"p1", "p2", "aa", "bb"})
    assert fleet.density == pytest.approx(15_000 / area) and fleet.measured == 2
    assert fleet.expected("cc") == pytest.approx(15_000, abs=2)


def test_the_disk_room_stops_new_cities_before_the_kept_cap(ls, tmp_path, monkeypatch):
    per_city(ls, monkeypatch, 30_000)
    top = [city(c, i, rank=i + 1) for i, c in enumerate(("aa", "bb", "cc"))]
    queue, _ = ls.fleet_queue(*fleet_files(tmp_path, [], [], top))
    th, _ = ls.guard.thresholds()
    ceiling = 10 ** 8 + ls.TILE_CACHE_MAX_BYTES                    # one extract at the cap + the GHSL tile cache
    floor = int((th["disk_start_gb"] + ls.DISK_RESERVE_GB) * 1e9)
    free = [floor + ceiling + 65_000]                              # room for two cities of 30 kB, not three
    fleet = ls.Fleet(queue, 0, 10 ** 9, 12, 90, 10 ** 8, free_bytes=lambda: free[0], th=th)
    fleet.select()
    assert ids_of(fleet.horizon) == ["aa", "bb"] and fleet.cap_by == "disk"
    assert fleet.cap_note.startswith("disk: ") and "no city is started from cc (queue position 3" in fleet.cap_note
    fleet.report()
    assert json.load(open(ls.COVERAGE_FILE))["cities"]["cc"]["reason"] == "beyond the disk room"
    # a transient file on disk is counted at the ceiling, not twice
    os.makedirs(ls.DL_DIR)
    with open(os.path.join(ls.DL_DIR, "region--region-261201.osm.pbf.part"), "wb") as f:
        f.write(b"x" * 40_000)
    free[0] -= 40_000
    fleet.select()
    assert ids_of(fleet.horizon) == ["aa", "bb"]
    # free disk that cannot be measured starts no new city
    fleet.free_bytes = lambda: 1 / 0
    fleet.select()
    assert ids_of(fleet.horizon) == [] and fleet.cap_note.startswith("disk: free disk not measurable")


def test_a_run_works_on_max_active_cities_osm_clipped_first(ls, tmp_path):
    top = [city(c, i, rank=i + 1) for i, c in enumerate(("aa", "bb", "cc", "dd"))]
    fleet = make_fleet(ls, tmp_path, pinned=[city("pin", 7)], top=top, max_active=2)
    complete_city(ls, fleet, "pin")
    complete_city(ls, fleet, "dd")
    m = fleet.manifests["dd"]
    m.doc["sources"].pop("glo30_dem")             # dd: OpenStreetMap there, one raster missing
    m.save()
    assert ids_of(fleet.select()) == ["pin", "dd", "aa"]


def test_refresh_only_the_pinned_cities(ls, tmp_path):
    old = ls.datetime.fromtimestamp(ls.time.time() - 91 * 86400, ls.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fleet = make_fleet(ls, tmp_path, pinned=[city("pin", 7)], top=[city("aa", 0, rank=1)])
    complete_city(ls, fleet, "pin", fetched=old)
    complete_city(ls, fleet, "aa", fetched="2020-01-01T00:00:00Z")
    fleet.select()
    job = fleet_job(ls, fleet)
    assert job.due("pin", "osm") and not job.due("pin", "gebco")         # OpenStreetMap every 90 days
    assert not job.due("aa", "osm")                                      # the others: not until the bake exists
    rows = fleet.report()
    cov = json.load(open(ls.COVERAGE_FILE))["cities"]
    assert cov["pin"]["refresh"] == "OpenStreetMap every 90 days" and cov["pin"]["status"] == "covered"
    assert cov["aa"]["status"] == "covered" and rows["counts"]["covered"] == 2


def test_deferral_when_no_extract_under_the_cap_covers_a_city(ls, server, tmp_path, monkeypatch):
    osm_server(ls, server, monkeypatch, {"huge": (payload(300_000), square(8.5, 44.5, 9.5, 45.5)),
                                         "small": (payload(50_000), square(9.3, 44.5, 9.5, 45.5))})
    top = [city("lake", 0, rank=1), city("port", 1, rank=2), city("next", 2, rank=3)]    # 9.0-9.05, 9.2, 9.4
    fleet = make_fleet(ls, tmp_path, top=top, max_active=1, extract_cap=100_000)
    fleet.select()
    assert ids_of(fleet.active) == ["lake"]
    lim = limits(ls)
    ex = ls.Extracts(ls.Http(lim))
    ex.load()
    assert fleet.preplan(ex) == ["lake"]           # only "huge" (300 kB > 100 kB) covers it
    fleet.select()
    assert ids_of(fleet.active) == ["port"]         # its place goes to the next city
    assert fleet.preplan(ex) == ["port"]
    fleet.select()
    assert ids_of(fleet.active) == ["next"] and fleet.preplan(ex) == []
    st = fleet.report()
    cov = json.load(open(ls.COVERAGE_FILE))["cities"]
    assert st["counts"] == {"covered": 0, "pending": 1, "deferred": 2}
    assert cov["lake"]["status"] == "deferred" and "above the 0 MB cap" in cov["lake"]["reason"]
    assert cov["lake"]["capBytes"] == 100_000 and not os.path.exists(fleet.manifests["lake"].dir)   # nothing fetched
    # the next run remembers the deferral; a larger cap, or 30 days, plans the city again
    assert make_fleet(ls, tmp_path, top=top, extract_cap=100_000).is_deferred("lake")
    assert not make_fleet(ls, tmp_path, top=top, extract_cap=400_000).is_deferred("lake")
    later = make_fleet(ls, tmp_path, top=top, extract_cap=100_000)
    assert not later.is_deferred("lake", now=ls.time.time() + ls.DEFER_RECHECK_S + 60)
    # sizes of the extracts are cached: planning again asks Geofabrik nothing
    ex.save()
    n = len(server.log)
    ex2 = ls.Extracts(ls.Http(lim))
    ex2.load()
    assert ex2.plan(fleet.manifests["next"].clip, 100_000)["ids"] == ["small"] and len(server.log) == n


def test_one_download_of_an_extract_clips_every_admitted_city_it_covers(ls, server, tmp_path, monkeypatch):
    data = payload(300_000)
    paths = osm_server(ls, server, monkeypatch, {"region": (data, square(8.5, 44.5, 9.7, 45.5)),
                                                 "east": (payload(1000), square(9.7, 44.5, 10.5, 45.5))})
    dated, raw = paths["region"]
    calls = []

    def clip(raw_path, targets, deadline=None):
        calls.append([t["id"] for t in targets])
        return fake_clip(raw_path, targets)
    monkeypatch.setattr(ls, "clip_osm", clip)
    monkeypatch.setattr(ls, "CLIP_MAX_TARGETS", 2)
    top = [city("aa", 0, rank=1), city("bb", 1, rank=2), city("cc", 2, rank=3), city("dd", 3, rank=4),
           city("ee", 5, rank=5)]               # dd straddles 9.6-9.65 inside; ee (10.0) is only in "east"
    fleet = make_fleet(ls, tmp_path, top=top, max_active=1)
    fleet.select()
    assert ids_of(fleet.active) == ["aa"]
    fleet_job(ls, fleet).run()
    assert gets(server, dated) == 1 and calls == [["aa", "bb"], ["cc", "dd"]]      # one download, two passes
    for cid in ("aa", "bb", "cc", "dd"):
        e = osm_entry(ls, cid)
        assert e["status"] == "done" and [i["extract"] for i in e["inputs"]] == ["region"]
    assert not os.path.exists(os.path.join(ls.ROOT, "ee"))                       # not covered by that extract
    assert os.listdir(ls.DL_DIR) == []                                          # raw deleted once all are clipped
    # the next runs: the cities with OpenStreetMap come first; the extract is never asked again
    fleet = make_fleet(ls, tmp_path, top=top, max_active=2)
    assert ids_of(fleet.select()) == ["aa", "bb"]
    fleet_job(ls, fleet).run()
    assert gets(server, dated) == 1


def test_a_clip_pass_postpones_targets_beyond_the_memory_bound(ls, server, tmp_path, monkeypatch):
    data = payload(300_000)
    (dated, raw), = osm_server(ls, server, monkeypatch, {"region": (data, square(8.5, 44.5, 9.7, 45.5))}).values()
    calls = []

    def clip(raw_path, targets, deadline=None):       # the memory bound keeps only the first target of each pass
        calls.append([t["id"] for t in targets])
        return fake_clip(raw_path, targets[:1])
    monkeypatch.setattr(ls, "clip_osm", clip)
    top = [city("aa", 0, rank=1), city("bb", 1, rank=2), city("cc", 2, rank=3)]
    fleet = make_fleet(ls, tmp_path, top=top, max_active=3)
    fleet.select()
    fleet_job(ls, fleet).run()
    assert calls == [["aa", "bb", "cc"], ["bb", "cc"], ["cc"]] and gets(server, dated) == 1
    assert all(osm_entry(ls, c)["status"] == "done" for c in ("aa", "bb", "cc"))


def test_a_raw_waiting_for_its_clip_goes_first_and_holds_other_downloads(ls, server, tmp_path, monkeypatch):
    paths = osm_server(ls, server, monkeypatch, {"west": (payload(300_000), square(8.5, 44.5, 9.1, 45.5)),
                                                 "east": (payload(400_000), square(9.1, 44.5, 9.7, 45.5))})
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    top = [city("aa", 0, rank=1), city("bb", 2, rank=2)]          # aa in west (the smaller: first), bb in east
    monkeypatch.setattr(ls, "clip_reserve_s", lambda b: 1e13)     # this run has no time left for a clip
    fleet = make_fleet(ls, tmp_path, top=top)
    fleet.select()
    fleet_job(ls, fleet).run()
    w_dated, w_raw = paths["west"]
    e_dated, e_raw = paths["east"]
    assert gets(server, w_dated) == 1 and os.path.getsize(w_raw) == 300_000          # downloaded (fleet: no time gate)
    assert gets(server, e_dated) == 0 and "waits for its clip" in osm_entry(ls, "bb")["reason"]
    assert osm_entry(ls, "aa")["status"] == "waiting"
    # next run: the waiting raw is clipped first, then the other extract is downloaded and clipped
    monkeypatch.setattr(ls, "clip_reserve_s", lambda b: 0)
    order = []
    monkeypatch.setattr(ls, "clip_osm", lambda raw_path, targets, deadline=None:
                        order.append(os.path.basename(raw_path)) or fake_clip(raw_path, targets))
    fleet = make_fleet(ls, tmp_path, top=top)
    fleet.select()
    fleet_job(ls, fleet, groups=("pelletier", "osm")).run()     # pelletier: local only (no owner files here)
    assert order == [os.path.basename(w_raw), os.path.basename(e_raw)]
    assert gets(server, w_dated) == 1 and gets(server, e_dated) == 1 and os.listdir(ls.DL_DIR) == []
    assert osm_entry(ls, "aa")["status"] == osm_entry(ls, "bb")["status"] == "done"


def test_an_extract_download_advances_across_runs(ls, server, tmp_path, monkeypatch):
    data = payload(3 * (1 << 20) + 12345)
    (dated, raw), = osm_server(ls, server, monkeypatch, {"region": (data, square(8.5, 44.5, 9.7, 45.5))}).values()
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    monkeypatch.setattr(ls, "PARTIAL_MIN_BYTES", 1 << 20)
    top = [city("aa", 0, rank=1)]
    fleet = make_fleet(ls, tmp_path, top=top)
    fleet.select()
    fleet_job(ls, fleet, budget=int(2.5 * (1 << 20))).run()       # less than the file: it starts anyway
    assert os.path.getsize(raw + ".part") == 3 * (1 << 20) and osm_entry(ls, "aa")["status"] == "waiting"
    assert "resumes next run" in osm_entry(ls, "aa")["reason"]
    fleet = make_fleet(ls, tmp_path, top=top)
    fleet.select()
    fleet_job(ls, fleet).run()
    assert osm_entry(ls, "aa")["status"] == "done" and os.listdir(ls.DL_DIR) == []
    assert [r for m, p, r, _ in server.log if m == "GET" and p == dated] == [None, f"bytes={3 * (1 << 20)}-"]


def test_rolling_24_hour_network_cap(ls, server, tmp_path):
    now = 1_000_000.0
    path = str(tmp_path / "net.json")
    ls.write_json_atomic(path, {"entries": [{"t": now - 25 * 3600, "bytes": 5 * GB},      # older than 24 h: gone
                                            {"t": now - 23 * 3600, "bytes": int(7.9 * GB)},
                                            {"t": "bad", "bytes": 1}]})
    ledger = ls.NetLedger(path, 8 * GB, clock=lambda: now)
    assert ledger.before == int(7.9 * GB) and ledger.left() == int(0.1 * GB)
    th, _ = ls.guard.thresholds()
    lim = ls.Limits(2 * GB, 1e12, GB, th, free_bytes=lambda: 500 * GB, ledger=ledger)
    assert lim.left() == int(0.1 * GB) and lim.day_capped() and "24-hour network cap: 7.90 of 8 GB" in lim.budget_note()
    server.files["/big.bin"] = payload(1000)
    with pytest.raises(ls.Deferred, match="24-hour network cap"):
        ls.download(ls.Http(lim), server.url + "/big.bin", str(tmp_path / "big.bin"), int(0.2 * GB))
    assert server.log == []                                                       # refused before any request
    # charges reach the ledger in steps and at the end; the next run sees them
    lim.charge(70 * 10 ** 6)
    lim.charge(1000)
    ledger.flush()
    again = ls.NetLedger(path, 8 * GB, clock=lambda: now + 60)
    assert again.before == int(7.9 * GB) + 70 * 10 ** 6 + 1000
    assert ls.NetLedger(path, 8 * GB, clock=lambda: now + 23 * 3600).before == 70 * 10 ** 6 + 1000
    assert not ls.Limits(2 * GB, 1e12, GB, th, ledger=ls.NetLedger(str(tmp_path / "none.json"), 8 * GB)).day_capped()


def test_ghsl_tile_is_clipped_for_every_admitted_city_it_touches(ls, server, tmp_path, monkeypatch):
    zp = tmp_path / "tile.zip"
    with zipfile.ZipFile(zp, "w") as z:
        z.writestr("TILE.tif", b"not a real tif: the clip is a stand-in")
    server.files["/tile_T1.zip"] = zp.read_bytes()
    monkeypatch.setattr(ls, "load_ghsl_tiles", lambda: {"T1": [9.0, 45.0, 10.0, 46.0]})
    monkeypatch.setattr(ls, "ghsl_tile_url", lambda sid, tid: server.url + f"/tile_{tid}.zip")
    monkeypatch.setattr(ls, "raster_libs", lambda: True)

    def clip(src, clip_box, out, charge=None, tags=None):
        with open(out, "wb") as f:
            f.write(b"clip")
        return {"window": [0, 0, 1, 1], "shape": [1, 1], "netBytesMax": 4}
    monkeypatch.setattr(ls, "clip_raster", clip)
    per_city(ls, monkeypatch, 10_000)
    top = [city("aa", 0, rank=1), city("bb", 1, rank=2), city("cc", 2, rank=3), city("dd", 3, rank=4)]
    fleet = make_fleet(ls, tmp_path, top=top, max_active=1, cap=35_000)     # aa, bb, cc admitted, dd beyond the cap
    fleet.planned["bb"] = ls.now_iso()            # bb's OpenStreetMap cover is planned; cc's is not known yet
    fleet.select()
    assert ids_of(fleet.active) == ["aa"] and ids_of(fleet.horizon) == ["aa", "bb", "cc"]
    fleet_job(ls, fleet, groups=("ghsl",)).run()
    assert gets(server, "/tile_T1.zip") == 3                                      # once per product
    for cid in ("aa", "bb"):
        doc = json.load(open(os.path.join(ls.ROOT, cid, "sources.json")))
        assert all(doc["sources"][s]["status"] == "done"
                   for s in ("ghsl_built_s_2020", "ghsl_built_s_1975", "ghsl_built_h"))
    # cc might be deferred once planned (an extract above the cap): it gets no clip before; dd is beyond the cap
    assert not os.path.exists(os.path.join(ls.ROOT, "cc")) and not os.path.exists(os.path.join(ls.ROOT, "dd"))
    assert os.listdir(ls.TILE_DIR) == []


def run_fleet(ls, tmp_path, top, max_active=12, cap=10 ** 9, pinned=(), priority=(), groups=("osm",), **kw):
    """One --fleet run as main() does it (without the guard): select, the jobs, the reports."""
    fleet = make_fleet(ls, tmp_path, pinned=pinned, priority=priority, top=top, cap=cap, max_active=max_active)
    fleet.select()
    for c in fleet.active:                         # what start_fleet's preplan records
        fleet.planned.setdefault(c["id"], ls.now_iso())
    job = fleet_job(ls, fleet, groups=groups, run_s=45 * 60, **kw)
    job.run()
    fleet.report()
    return fleet, job


def test_fleet_failed_clip_keeps_the_raw_through_the_back_off(ls, server, tmp_path, monkeypatch):
    (dated, raw), = osm_server(ls, server, monkeypatch, {"region": (payload(300_000), square(8.5, 44.5, 9.7, 45.5))}).values()
    top = [city("aa", 0, rank=1)]

    def oom(raw_path, targets, deadline=None):     # e.g. the clip runs out of memory on the shared host
        raise MemoryError()
    monkeypatch.setattr(ls, "clip_osm", oom)
    run_fleet(ls, tmp_path, top)
    e = osm_entry(ls, "aa")
    assert e["status"] == "error" and e["extract"] == "region" and os.path.exists(raw)
    # the next run, inside the 6 h back-off: aa is not due, and its raw is not deleted as an unused one
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    run_fleet(ls, tmp_path, top)
    assert os.path.exists(raw) and osm_entry(ls, "aa")["status"] == "error"
    # the retry clips the kept raw: no second download
    monkeypatch.setattr(ls, "ERROR_RETRY_S", 0)
    run_fleet(ls, tmp_path, top)
    assert osm_entry(ls, "aa")["status"] == "done" and gets(server, dated) == 1 and os.listdir(ls.DL_DIR) == []


def test_a_clip_that_never_ends_is_given_up_not_downloaded_again(ls, server, tmp_path, monkeypatch):
    (dated, raw), = osm_server(ls, server, monkeypatch, {"region": (payload(300_000), square(8.5, 44.5, 11.5, 45.5))}).values()
    top = [city(c, i, rank=i + 1) for i, c in enumerate(("aa", "bb", "cc", "dd", "ee", "ff", "gg", "hh", "ii", "jj"))]
    passes = []

    def slow(raw_path, targets, deadline=None):    # slower than the clip reserve: always cut at the deadline
        passes.append(len(targets))
        raise ls.Deferred("deadline during the OSM clip (the raw extract stays for the next run)")
    monkeypatch.setattr(ls, "clip_osm", slow)
    monkeypatch.setattr(ls, "ERROR_RETRY_S", 0)
    for _ in range(14):
        run_fleet(ls, tmp_path, top, max_active=1)
    # five passes, each half the last (the cities clipped along included), then the extract is given up: one download
    assert passes == [8, 4, 2, 1, 1] and gets(server, dated) == 1 and not os.path.exists(raw)
    given = json.load(open(ls.CLIP_FILE))["givenUp"]["region"]
    assert "did not end 5 times" in given["reason"] and given["runS"] == 45 * 60
    cov = json.load(open(ls.COVERAGE_FILE))["cities"]
    assert all(cov[c]["status"] == "deferred" and "region left out" in cov[c]["reason"] for c in ids_of(top))
    # 30 days on, or a larger run budget, plans the extract again
    log = ls.ClipLog()
    assert set(log.given_up(45 * 60)) == {"region"} and log.given_up(60 * 60) == {}
    assert log.given_up(45 * 60, now=ls.time.time() + ls.GIVE_UP_S + 60) == {}


def test_a_raw_that_never_gets_time_for_its_clip_is_given_up_and_frees_the_queue(ls, server, tmp_path, monkeypatch):
    paths = osm_server(ls, server, monkeypatch, {"west": (payload(300_000), square(8.5, 44.5, 9.1, 45.5)),
                                                 "east": (payload(400_000), square(9.1, 44.5, 9.7, 45.5))})
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    monkeypatch.setattr(ls, "clip_reserve_s", lambda b: 1e13 if b == 300_000 else 0)   # west never fits a run
    top = [city("aa", 0, rank=1), city("bb", 2, rank=2)]          # aa only in west, bb only in east
    w_dated, w_raw = paths["west"]
    e_dated, _ = paths["east"]
    for i in range(8):
        run_fleet(ls, tmp_path, top)
        if i == 0:
            assert gets(server, e_dated) == 0 and "waits for its clip" in osm_entry(ls, "bb")["reason"]
        if os.path.exists(w_raw):                  # two days between runs: a raw in use is not aged out
            os.utime(w_raw, (os.path.getmtime(w_raw) - 2 * 86400,) * 2)
    # every run with no time for the waiting raw counted; the fifth gave it up: never downloaded again, east was
    assert gets(server, w_dated) == 1 and gets(server, e_dated) == 1 and osm_entry(ls, "bb")["status"] == "done"
    cov = json.load(open(ls.COVERAGE_FILE))["cities"]
    assert cov["aa"]["status"] == "deferred" and "west left out" in cov["aa"]["reason"]


def test_a_city_started_beyond_the_kept_cap_is_finished_and_co_clips_stop_at_the_cap(ls, server, tmp_path, monkeypatch):
    (dated, raw), = osm_server(ls, server, monkeypatch, {"region": (payload(300_000), square(8.5, 44.5, 10.5, 45.5))}).values()
    calls = []

    def clip(raw_path, targets, deadline=None):
        calls.append([t["id"] for t in targets])
        return fake_clip(raw_path, targets)
    monkeypatch.setattr(ls, "clip_osm", clip)
    per_city(ls, monkeypatch, 20_000)
    top = [city(f"c{i}", i, rank=i + 1) for i in range(6)]               # all inside "region"
    fleet = make_fleet(ls, tmp_path, top=top, cap=50_000, max_active=2)
    complete_city(ls, fleet, "c3", size=7_000)     # c3 was started (a co-clip of an earlier run): its rasters alone
    m = fleet.manifests["c3"]                      # are past what the cap admits
    m.doc["sources"].pop("osm")
    os.remove(os.path.join(m.dir, "osm.osm.pbf"))
    m.save()
    fleet.select()
    assert fleet.kept > fleet.kept_cap and ids_of(fleet.horizon) == ["c3"] and ids_of(fleet.active) == ["c3"]
    assert "no city is started from c0 (queue position 1" in fleet.cap_note
    fleet_job(ls, fleet).run()
    # c3 is finished; the extract that covers every city is clipped for none of the cities the cap does not admit
    assert calls == [["c3"]] and osm_entry(ls, "c3")["status"] == "done"
    assert not any(os.path.exists(fleet.manifests[c].dir) for c in ("c0", "c1", "c2", "c4", "c5"))
    st = fleet.report()
    assert st["counts"]["covered"] == 1 and json.load(open(ls.COVERAGE_FILE))["cities"]["c3"]["status"] == "covered"


def test_validation_cities_come_before_co_clipped_rank_cities(ls, tmp_path):
    top = [city(f"r{i:02d}", i, rank=i + 1) for i in range(20)] + [city("p1", 30, rank=500), city("p2", 31, rank=501)]
    fleet = make_fleet(ls, tmp_path, priority=["p1", "p2"], top=top, max_active=4)
    for cid in ["p1"] + [f"r{i:02d}" for i in range(12)]:         # p1's extract also covered r00..r11 (co-clips)
        complete_city(ls, fleet, cid)
        m = fleet.manifests[cid]
        for sid in ("glo30_dem", "worldcover"):
            m.doc["sources"].pop(sid)
        m.save()
    assert ids_of(fleet.select()) == ["p1", "p2", "r00", "r01"]


def test_a_run_skips_cities_whose_missing_sources_all_wait_for_a_retry(ls, tmp_path):
    top = [city(c, i, rank=i + 1) for i, c in enumerate(("aa", "bb", "cc"))]
    fleet = make_fleet(ls, tmp_path, top=top, max_active=1)
    complete_city(ls, fleet, "aa")
    m = fleet.manifests["aa"]
    m.set("worldcover", {"status": "error", "error": "outage", "lastAttempt": ls.now_iso(), "failures": 1})
    m.save()
    assert ids_of(fleet.select()) == ["bb"] and "aa" in ids_of(fleet.horizon)    # its slot goes to the next city
    old = ls.datetime.fromtimestamp(ls.time.time() - 7 * 3600, ls.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    m.set("worldcover", dict(m.entry("worldcover"), lastAttempt=old))
    m.save()
    assert ids_of(fleet.select()) == ["aa"]                     # the retry is due: back, OpenStreetMap-clipped first


def test_pelletier_clips_a_bounded_number_of_cities_and_hashes_each_owner_file_once(ls, tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "raster_libs", lambda: True)
    monkeypatch.setattr(ls, "PELLETIER_CO_CLIPS", 3)
    owner = os.path.join(ls.OWNER_DIR, "pelletier")
    os.makedirs(owner)
    for n in ("a.tif", "b.tif"):
        with open(os.path.join(owner, n), "wb") as f:
            f.write(n.encode() * 1000)

    def clip(src, box, out, charge=None, tags=None):
        with open(out, "wb") as f:
            f.write(b"clip")
        return {"window": [0, 0, 1, 1], "shape": [1, 1], "netBytesMax": 0}
    monkeypatch.setattr(ls, "clip_raster", clip)
    hashed, real = [], ls.file_digests

    def digests(path, algos=("sha256",)):
        if path.startswith(owner):
            hashed.append(os.path.basename(path))
        return real(path, algos)
    monkeypatch.setattr(ls, "file_digests", digests)
    top = [city(f"c{i}", i, rank=i + 1) for i in range(8)]
    fleet = make_fleet(ls, tmp_path, top=top, max_active=2)
    fleet.planned.update({c["id"]: ls.now_iso() for c in top[:6]})     # c6, c7: OpenStreetMap cover not known yet

    def with_pelletier():
        return [c for c in ids_of(top) if os.path.exists(fleet.manifests[c].path) and
                json.load(open(fleet.manifests[c].path))["sources"].get("pelletier", {}).get("status") == "done"]
    fleet.select()
    fleet_job(ls, fleet, groups=("pelletier",)).run()
    assert with_pelletier() == ["c0", "c1", "c2", "c3", "c4"]           # the run's two, then three co-clips
    assert sorted(hashed) == ["a.tif", "b.tif"]                        # each owner file hashed once in the run
    # past the deadline the step stops between cities
    fleet.select()
    job = fleet_job(ls, fleet, groups=("pelletier",), deadline=-1)
    job.run()
    assert with_pelletier() == ["c0", "c1", "c2", "c3", "c4"] and any("deadline" in n for n in job.notes)


def test_one_extract_on_disk_at_a_time(ls, server, tmp_path, monkeypatch):
    paths = osm_server(ls, server, monkeypatch, {"west": (payload(3 * (1 << 20) + 12345), square(8.5, 44.5, 9.1, 45.5)),
                                                 "east": (payload(4 * (1 << 20)), square(9.1, 44.5, 9.7, 45.5))})
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    monkeypatch.setattr(ls, "PARTIAL_MIN_BYTES", 1 << 20)
    top = [city("aa", 0, rank=1), city("bb", 2, rank=2)]
    run_fleet(ls, tmp_path, top, budget=int(2.5 * (1 << 20)))  # west (the smaller) starts, cut by the network budget
    w_dated, w_raw = paths["west"]
    e_dated, _ = paths["east"]
    assert os.path.exists(w_raw + ".part") and gets(server, e_dated) == 0
    assert "still being downloaded" in osm_entry(ls, "bb")["reason"]
    run_fleet(ls, tmp_path, top)                               # west resumes first, then east
    assert osm_entry(ls, "aa")["status"] == osm_entry(ls, "bb")["status"] == "done"
    assert gets(server, w_dated) == 2 and gets(server, e_dated) == 1 and os.listdir(ls.DL_DIR) == []


def test_the_measured_clip_speed_sets_the_largest_extract_planned(ls):
    assert ls.osm_cap_for_run(1200 * ls.MB, 45 * 60) == (1200 * ls.MB, ls.CLIP_S_PER_MB)   # 2 s/MB: 2400 s fit
    log = ls.ClipLog()
    log.record("big", 500 * ls.MB, 4, 1250.0, ended=True)      # 2.5 s/MB, with the margin 3.125
    log.record("tiny", 50 * ls.MB, 1, 500.0, ended=True)       # too small to measure the speed: not a sample
    cap, s_per_mb = ls.osm_cap_for_run(1200 * ls.MB, 45 * 60)
    assert s_per_mb == pytest.approx(3.125) and cap == int(2400 / 3.125 * ls.MB)
    assert ls.clip_reserve_s(1000 * ls.MB) == pytest.approx(3125)
    log.record("big", 600 * ls.MB, 8, 2400.0, ended=False)     # cut at the deadline after 2400 s: at least 4 s/MB
    assert ls.ClipLog().s_per_mb() == pytest.approx(5.0)


def test_fleet_main_writes_coverage_summary_and_ledger(ls, server, tmp_path, monkeypatch):
    (dated, raw), = osm_server(ls, server, monkeypatch, {"region": (payload(300_000), square(8.5, 44.5, 9.7, 45.5)),
                                                         }).values()
    monkeypatch.setattr(ls, "clip_osm", fake_clip)
    th, _ = ls.guard.thresholds({"disk_start_gb": 0.001, "disk_stop_gb": 0.0005})
    monkeypatch.setattr(ls, "guard_thresholds", lambda: th)
    monkeypatch.setattr(ls, "DISK_RESERVE_GB", 0.0)
    pinned, priority, top = fleet_files(tmp_path, [city("pin", 0)], ["cc"],
                                        [city("aa", 1, rank=1), city("cc", 2, rank=2), city("pin", 0, rank=3)])
    args = ["--fleet", "--sources", "osm", "--cities", pinned, "--priority", priority, "--top", top, "--margin-km", "0",
            "--max-active", "1", "--budget-minutes", "10"]
    assert ls.main(args) == 0
    assert gets(server, dated) == 1                                   # pin, then cc (priority) and aa: one extract
    s = json.load(open(ls.SUMMARY_FILE))
    assert s["fleet"]["counts"] == {"covered": 0, "pending": 3, "deferred": 0} and s["fleet"]["total"] == 3
    assert s["fleet"]["active"] == ["pin", "cc"] and set(s["cities"]) == {"pin", "cc", "aa"}
    assert s["network24hBytes"] == s["networkBytesThisRun"] > 300_000 and s["network24hCapBytes"] == 8000 * 10 ** 6
    # a 10-minute run plans extracts up to what a clip at 2 s/MB does in 10 - 5 minutes, not --max-download-mb
    assert s["osmExtractCapBytes"] == 150 * 10 ** 6 and s["clipSecondsPerMb"] == 2.0 and s["extractsGivenUp"] == {}
    assert any("extracts up to 150 MB" in n for n in s["notes"]) and s["fleet"]["extractCapBytes"] == 150 * 10 ** 6
    assert json.load(open(ls.COVERAGE_FILE))["cities"]["cc"]["osmPlanned"]
    cov = json.load(open(ls.COVERAGE_FILE))
    assert cov["queue"] == {"pinned": 1, "priority": 1, "rank": 1} and cov["cities"]["cc"]["reasons"] == ["cost validation"]
    assert all(osm_entry(ls, c)["status"] == "done" for c in ("pin", "cc", "aa"))
    assert json.load(open(ls.NET_LEDGER))["entries"][-1]["bytes"] == s["networkBytesThisRun"]
    # --plan only looks: no manifest, coverage or ledger written for the cities it would take
    before = open(ls.COVERAGE_FILE).read()
    assert ls.main(args + ["--plan"]) == 0
    assert open(ls.COVERAGE_FILE).read() == before
    with pytest.raises(SystemExit):
        ls.main(["--fleet", "--only", "aa"])
