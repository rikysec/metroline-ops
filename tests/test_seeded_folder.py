"""A served folder seeded from another host (files present, no job state): the fleets adopt the files instead of
re-baking them, keep their bake stamps, never shrink a catalogue, and an older bake version never triggers a mass
re-bake on its own. Plus agent/health.py against a Caddy with the kit's headers and one with the October 2026 ones.
Offline, tiny fixtures, no raster libraries."""
import gzip
import importlib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GEOM = {"cellSizeM": 100, "originLat": 1.0, "originLon": 2.0, "dLat": -0.001, "dLon": 0.001, "nRows": 2, "nCols": 3}
PINNED = {"id": "pinz", "name": "Pinz", "country": "IT", "center": [45.0, 7.0], "bbox": [44.9, 6.9, 45.1, 7.1],
          "population": 1000, "areaKm2": 10.0, "densityPerKm2": 100.0}


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def write_gz(path, obj):
    with open(path, "wb") as f:
        f.write(gzip.compress(json.dumps(obj, separators=(",", ":")).encode(), mtime=0))


def compact(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


@pytest.fixture
def host(tmp_path):
    """A seeded data host: served folder, empty state, tiny city lists."""
    home = tmp_path / "mtld"
    data, state = home / "data" / "demand", home / "state"
    data.mkdir(parents=True)
    state.mkdir()
    cities = [{"id": cid, "name": cid.title(), "country": "XX", "rank": i + 1, "lat": 1.0, "lon": 2.0,
               "radiusKm": 5, "population": 100 + i, "bbox": [0.9, 1.9, 1.1, 2.1]}
              for i, cid in enumerate(["alpha", "beta", "gamma", "delta"])]
    (tmp_path / "cities.json").write_text(json.dumps({"cities": cities}))
    (tmp_path / "pinned.json").write_text(json.dumps({"cities": [dict(PINNED, employmentTotal=500)]}))
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "METROLINE_HOME": str(home),
           "METROLINE_OPS_STATE": str(state), "METROLINE_DATA": str(data)}

    def run(script, *args):
        extra = ["--cities", str(tmp_path / "cities.json")]
        if script == "ghsl_fleet.py":
            extra += ["--pinned", str(tmp_path / "pinned.json")]
        return subprocess.run([sys.executable, "-B", os.path.join(ROOT, "fleet", script), *extra, *args], cwd=ROOT,
                              env=env, capture_output=True, text=True, timeout=120)

    run.data, run.state, run.env, run.cities = data, state, env, cities
    return run


def bake_files(data, cid, water=(0, 1, 0, 0, 0, 0), terrain_geom=None):
    write_gz(data / f"grid_{cid}.json.gz", {"cityId": cid, "epoch": 2025, "source": "t", **GEOM,
                                            "residents": [1, 2, 3, 4, 5, 6], "jobs": [0, 2, 0, 2, 0, 2]})
    write_gz(data / f"terrain_{cid}.json.gz", {"cityId": cid, "source": "t", **(terrain_geom or GEOM),
                                               "elevation": [5] * 6, "water": list(water)})


def entry(cid, **extra):
    return dict({"id": cid, "name": cid.title(), "country": "XX", "center": [1.0, 2.0], "bbox": [0.9, 1.9, 1.1, 2.1],
                 "population": 21, "areaKm2": 2.0, "densityPerKm2": 10}, **extra)


def load_module(name, env, monkeypatch):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.syspath_prepend(os.path.join(ROOT, "fleet"))
    for mod in (name, "mtl_paths"):
        sys.modules.pop(mod, None)
    return importlib.import_module(name)


# ------------------------------------------------------------------------------------------------ GHSL fleet
def test_ghsl_adoption_rebuilds_the_state_and_leaves_the_catalogue_alone(host):
    bake_files(host.data, "alpha")
    bake_files(host.data, "beta")
    old = datetime(2026, 10, 5, 12, 51, 10, tzinfo=timezone.utc)
    os.utime(host.data / "grid_beta.json.gz", (old.timestamp(), old.timestamp()))
    served = [PINNED, entry("alpha", generated="2026-10-04T09:00:00Z", bakeVersion=1), entry("beta")]
    (host.data / "cities.json").write_bytes(compact(served))
    before = os.stat(host.data / "cities.json")
    r = host("ghsl_fleet.py", "--adopt-only")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "adopted 2 served cities" in r.stdout and "outdated adopted 0" in r.stdout
    st = json.loads((host.state / "ghsl_fleet.json").read_text())["cities"]
    assert sorted(st) == ["alpha", "beta"]                                  # gamma/delta: nothing served; pinz: pinned
    assert st["alpha"]["generated"] == "2026-10-04T09:00:00Z"               # the served stamp
    assert st["beta"]["generated"] == "2026-10-05T12:51:10Z"                # the file's modification time
    a = st["alpha"]
    assert a["bakeVersion"] == 1 and a["adopted"] and a["jobsSource"] == "adopted"
    assert (a["residents"], a["jobs"], a["cells"], a["waterCells"]) == (21, 6, 6, 1)
    assert a["catalogue"] == served[1] and st["beta"]["catalogue"] == served[2]
    summary = json.loads((host.state / "ghsl_fleet_summary.json").read_text())
    assert summary["adopted"] == 2 and summary["baked"] == 2
    # The catalogue rebuilt from the adopted state is the served one, byte for byte: not even rewritten.
    r = host("ghsl_fleet.py", "--catalogue-only")
    assert r.returncode == 0 and "catalogue: 3 cities" in r.stdout
    after = os.stat(host.data / "cities.json")
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    # A second adoption does nothing (the state already knows them).
    r = host("ghsl_fleet.py", "--adopt-only")
    assert r.returncode == 0 and r.stdout.startswith("adoption: 0 adopted, 0 not adoptable; baked 2/4")


def test_ghsl_served_files_that_do_not_check_out_are_not_adopted(host):
    bake_files(host.data, "alpha")
    bake_files(host.data, "gamma", terrain_geom=dict(GEOM, originLat=9.0))   # terrain on another geometry
    (host.data / "cities.json").write_bytes(compact([PINNED, entry("alpha"), entry("gamma")]))
    r = host("ghsl_fleet.py", "--adopt-only")
    assert r.returncode == 1 and "1 not adoptable" in r.stdout
    st = json.loads((host.state / "ghsl_fleet.json").read_text())["cities"]
    assert st["alpha"]["generated"] and "generated" not in st["gamma"]
    assert st["gamma"]["error"].startswith("adoption:") and "geometry" in st["gamma"]["error"]


def test_bake_version_rule(host, monkeypatch):
    g = load_module("ghsl_fleet", host.env, monkeypatch)
    city, pinned = {"id": "alpha"}, {"pinz"}
    old = g.BAKE_VERSION - 1
    assert g.due_for_bake(city, {}, pinned) is True                                          # never baked
    assert g.due_for_bake({"id": "pinz"}, {}, pinned) is False                               # pinned: never
    assert g.due_for_bake(city, {"generated": "x", "bakeVersion": g.BAKE_VERSION}, pinned) is False
    assert g.due_for_bake(city, {"generated": "x", "bakeVersion": old}, pinned) is True      # baked here, older
    adopted = {"generated": "x", "bakeVersion": old, "adopted": "2026-12-02T10:00:00Z"}
    assert g.due_for_bake(city, adopted, pinned) is False                                    # the move re-bakes nothing
    assert g.due_for_bake(city, adopted, pinned, rebake_outdated=True) is True               # only on request
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert g.due_for_bake(city, {"error": "boom", "last_attempt": today}, pinned) is False   # failed today
    assert g.LEGACY_BAKE_VERSION <= g.BAKE_VERSION


def test_ghsl_catalogue_never_shrinks(host):
    (host.data / "cities.json").write_bytes(compact([PINNED, entry("alpha"), entry("beta")]))   # no files, no state
    before = (host.data / "cities.json").read_bytes()
    r = host("ghsl_fleet.py", "--catalogue-only")
    assert r.returncode == 3 and "NOT rewritten: it would drop 2 served cities (alpha, beta)" in r.stdout
    assert (host.data / "cities.json").read_bytes() == before
    summary = json.loads((host.state / "ghsl_fleet_summary.json").read_text())
    assert "NOT rewritten" in summary["last_note"]
    r = host("ghsl_fleet.py", "--catalogue-only", "--allow-catalogue-shrink")
    assert r.returncode == 0 and json.loads((host.data / "cities.json").read_text()) == [PINNED]
    # Growing is always fine.
    bake_files(host.data, "gamma")
    r = host("ghsl_fleet.py", "--catalogue-only")
    assert r.returncode == 0 and [e["id"] for e in json.loads((host.data / "cities.json").read_text())] == ["pinz", "gamma"]


def test_write_catalogue_guard_in_process(host, monkeypatch):
    g = load_module("ghsl_fleet", host.env, monkeypatch)
    (host.data / "cities.json").write_bytes(compact([PINNED, entry("alpha")]))
    with pytest.raises(g.CatalogueShrink):
        g.write_catalogue([PINNED], host.cities, {"cities": {}})
    state = {"cities": {"alpha": {"generated": "x", "catalogue": entry("alpha")}}}
    assert g.write_catalogue([PINNED], host.cities, state) == 2


# ------------------------------------------------------------------------------------------------ POI fleet
def poi_file(data, cid, generated=None, n=2):
    doc = {"cityId": cid, "schemaVersion": 1, "pois": [{"name": f"p{i}", "visitorsPerDay": 10} for i in range(n)]}
    if generated:
        doc["generated"] = generated
    write_gz(data / f"poi_{cid}.json.gz", doc)


def test_poi_adoption_keeps_the_served_stamps_and_spends_no_overpass(host, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    exact = iso(now - timedelta(days=10, hours=3))
    poi_file(host.data, "alpha", generated=exact[:10])          # the file only has the day…
    poi_file(host.data, "beta", generated=(now - timedelta(days=20)).strftime("%Y-%m-%d"))
    poi_file(host.data, "gamma")                                 # no stamp at all: the file's modification time
    old = (now - timedelta(days=30)).timestamp()
    os.utime(host.data / "poi_gamma.json.gz", (old, old))
    cat = {"schemaVersion": 1, "updated": iso(now), "baked": 1, "total": 4,
           "cities": [{"id": "alpha", "generated": exact, "count": 2}, {"id": "beta", "generated": None},
                      {"id": "gamma", "generated": None}, {"id": "delta", "generated": None}]}
    (host.data / "poi_cities.json").write_bytes(compact(cat))
    before = (host.data / "poi_cities.json").read_bytes()
    r = host("poi_fleet.py", "--adopt-only")
    assert r.returncode == 0 and "adoption: 3 adopted" in r.stdout, r.stdout + r.stderr
    assert (host.data / "poi_cities.json").read_bytes() == before                 # adopt-only: no served change
    st = json.loads((host.state / "poi_fleet.json").read_text())["cities"]
    assert st["alpha"]["generated"] == exact                                      # …the catalogue has the second
    assert st["beta"]["generated"] == (now - timedelta(days=20)).strftime("%Y-%m-%d") + "T00:00:00Z"
    assert st["gamma"]["generated"] == iso(datetime.fromtimestamp(old, timezone.utc))
    assert st["alpha"]["count"] == 2 and st["alpha"]["visitorsPerDay"] == 20 and st["alpha"]["adopted"] is True
    # The queue: the never-baked city first. An adopted file records no Overpass query version (the adoption asked
    # Overpass nothing), so the adopted cities follow by rank, rebaked once with the current query within the same cap…
    assert all("query" not in st[cid] for cid in ("alpha", "beta", "gamma"))
    p = load_module("poi_fleet", host.env, monkeypatch)
    state = json.loads((host.state / "poi_fleet.json").read_text())
    assert [c["id"] for c in p.build_queue(host.cities, state, None, 90, 35)] == ["delta", "alpha", "beta", "gamma"]
    # …and once they have an answer of the current query, they wait for their own 90 days.
    for cid in ("alpha", "beta", "gamma"):
        state["cities"][cid]["query"] = p.poi_bake.QUERY_VERSION
    queue = p.build_queue(host.cities, state, None, 90, 35)
    assert [c["id"] for c in queue] == ["delta"]
    assert [c["id"] for c in p.build_queue(host.cities, state, None, 15, 35)] == ["delta", "gamma", "beta"]


def test_poi_catalogue_never_loses_a_baked_city(host, monkeypatch):
    cat = {"schemaVersion": 1, "updated": "2026-11-25T14:13:58Z", "baked": 1, "total": 4,
           "cities": [{"id": c["id"], "generated": "2026-11-01T00:00:00Z" if c["id"] == "alpha" else None}
                      for c in host.cities]}
    (host.data / "poi_cities.json").write_bytes(compact(cat))          # alpha baked, but no file and no state
    before = (host.data / "poi_cities.json").read_bytes()
    r = host("poi_fleet.py", "--catalogue-only")
    assert r.returncode == 3 and "would drop 1 served (or baked) cities (alpha)" in r.stdout
    assert (host.data / "poi_cities.json").read_bytes() == before
    r = host("poi_fleet.py", "--catalogue-only", "--allow-catalogue-shrink")
    assert r.returncode == 0
    poi_file(host.data, "alpha", generated="2026-11-01")
    r = host("poi_fleet.py", "--catalogue-only")
    assert r.returncode == 0 and "catalogue: 1/4 baked" in r.stdout


# ------------------------------------------------------------------------------------------------ health
class _Caddy(BaseHTTPRequestHandler):
    style = "kit"

    def do_GET(self):
        sec = {"X-Content-Type-Options": "nosniff"} if self.style != "october" else {}
        served = ["/demand/cities.json"] + ([] if self.style == "no_app_config" else ["/demand/app_config.json"])
        if self.path in served:
            code, cache = 200, "public, max-age=86400, stale-if-error=604800"
            if self.path == "/demand/app_config.json" and self.style in ("kit", "no_app_config"):
                cache = "public, max-age=300, stale-if-error=86400"       # its own, short one (kit of 7 December 2026)
            sec["Content-Type"] = "application/json; charset=utf-8"
        else:
            code, cache = 404, "public, max-age=86400" if self.style == "october" else "no-store"
        self.send_response(code)
        self.send_header("Cache-Control", cache)
        for k, v in sec.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b"[]" if code == 200 else b"404")

    def log_message(self, *a):
        pass


@pytest.mark.parametrize("style", ["kit", "october", "no_app_config", "day_long_app_config"])
def test_health_against_the_kit_caddy_and_the_october_one(tmp_path, style):
    """The kit's Caddyfile passes; the October 2026 one (public max-age on every answer, no nosniff) fails five
    header checks: that is why the job is ko on a host still running it. A host that does not serve the app config
    file (the job app_config publishes it before this one runs) fails one, and so does one that serves it with the
    one-day header of the other files (the kit's Caddyfile before 7 December 2026): an emergency switch could then
    reach some players a day late. A system proxy is never used for loopback."""
    handler = type("H", (_Caddy,), {"style": style})
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        home = tmp_path / "mtld"
        (home / "data" / "demand").mkdir(parents=True)
        env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "METROLINE_HOME": str(home),
               "METROLINE_CADDY_URL": f"http://127.0.0.1:{srv.server_port}",
               "http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9", "no_proxy": ""}
        r = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "agent", "health.py")], cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=60)
        out = json.loads((home / "state" / "health.json").read_text())
        assert out["caddy_local"] == 200
        assert out["files"]["app_config"] is False                          # nothing in the served folder here
        if style == "kit":
            assert r.returncode == 0 and out["caddy_headers"] == [], r.stdout
        elif style == "no_app_config":
            assert r.returncode == 1 and out["caddy_headers"] == [
                "app_config.json answered 404 instead of 200 (the job app_config publishes it)"]
        elif style == "day_long_app_config":
            assert r.returncode == 1 and out["caddy_headers"] == [
                "app_config.json 200 without 'public, max-age=300, stale-if-error=86400' (Cache-Control: public, "
                "max-age=86400, stale-if-error=604800): the file server still has a Caddyfile from before the 5-minute "
                "header"]
        else:
            assert r.returncode == 1 and len(out["caddy_headers"]) == 5
            joined = " ".join(out["caddy_headers"])
            assert "app_config.json 200 without 'public, max-age=300, stale-if-error=86400'" in joined
            assert "cities.json without X-Content-Type-Options: nosniff" in joined and "404 without no-store" in joined
            assert "_ops/status.json without no-store" in joined
            assert "app_config.json without X-Content-Type-Options: nosniff" in joined
    finally:
        srv.shutdown()
