#!/usr/bin/env python3
"""health.py — cheap local checks of the data host, run by the agent every 10 minutes (job `health`).

Checks Caddy on 127.0.0.1:8095 the way the CDN sees it: a served file answers 200 with the one-day Cache-Control,
a missing file 404 with no-store, the status file no-store, the app config file (job `app_config`, which runs before
this one) 200 as JSON with nosniff and with its own 5-minute Cache-Control (fleet/app_config.py SERVE_CACHE_CONTROL:
that header, not the query string the apps add, is what bounds how late a change can reach them); then counts the
served files. Writes <state>/health.json
(PRIVATE: it also holds the free disk; the public status only takes the file counts from it) and prints it.
Exit 1 when Caddy does not answer or answers with the wrong cache headers. Paths: fleet/mtl_paths.py.

The header checks match the Caddyfile of the server kit (OT-38). A host still running the October 2026 Caddyfile
(`Cache-Control: public, max-age=86400` on every answer, 404s and `_ops/status.json` included, no nosniff) fails
three of them, so this job reports ko there until that host serves the kit's Caddyfile: a configuration finding,
not a fault of this script. Likewise a host whose Caddyfile still sends the app config file with the one-day header
of the other files (the kit's Caddyfile before 7 December 2026). Before the data is seeded, cities.json answers 404
and the job is ko as well.
"""
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "fleet"))
import app_config  # noqa: E402
import mtl_paths  # noqa: E402

PATHS = mtl_paths.resolve()
DATA, STATE = PATHS["data"], PATHS["state"]
CADDY = os.environ.get("METROLINE_CADDY_URL", "http://127.0.0.1:8095").rstrip("/")
CACHE_200 = "max-age=86400"
CACHE_APP_CONFIG = app_config.SERVE_CACHE_CONTROL


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a redirect is an answer to look at, not to follow
        return None


# No proxy: the probe talks to the loopback Caddy directly. urllib would otherwise apply the macOS system proxy
# settings, whose default bypass list does not include 127.0.0.1.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def fetch(path):
    """(status, headers) for a GET on the local Caddy; (None, error text) when it does not answer."""
    try:
        with _OPENER.open(urllib.request.Request(CADDY + path, headers={"User-Agent": "metroline-health"}), timeout=5) as r:
            r.read(1 << 16)
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers
    except Exception as e:  # noqa: BLE001
        return None, f"error: {e}"


def check_headers():
    """Problems with the cache headers (OT-38: errors and the status file must never be cached by the CDN)."""
    problems = []
    st, h = fetch("/demand/cities.json")
    if st == 200:
        if CACHE_200 not in (h.get("Cache-Control") or ""):
            problems.append(f"cities.json 200 without '{CACHE_200}' (Cache-Control: {h.get('Cache-Control')})")
        if (h.get("X-Content-Type-Options") or "").lower() != "nosniff":
            problems.append("cities.json without X-Content-Type-Options: nosniff")
        if h.get("Set-Cookie"):
            problems.append("cities.json sets a cookie")
    st, h = fetch("/demand/_health_probe_missing.json")
    if st != 404:
        problems.append(f"missing file answered {st} instead of 404")
    elif "no-store" not in (h.get("Cache-Control") or ""):
        problems.append(f"404 without no-store (Cache-Control: {h.get('Cache-Control')})")
    st, h = fetch("/demand/_ops/status.json")
    if st is not None and not isinstance(h, str) and "no-store" not in (h.get("Cache-Control") or ""):
        problems.append(f"_ops/status.json without no-store (Cache-Control: {h.get('Cache-Control')})")
    # The file the apps read at launch (docs/APP_CONFIG.md). Its Cache-Control is pinned: the 5 minutes are what
    # bounds how old a copy of it the CDN may serve (the bucket in the query string alone does not: a bucket can be
    # asked before it begins). With the one-day header of the other files an emergency switch could arrive a day late.
    st, h = fetch("/demand/app_config.json")
    if st != 200:
        problems.append(f"app_config.json answered {st} instead of 200 (the job app_config publishes it)")
    else:
        sent = [part.strip().lower() for part in re.split(r",", h.get("Cache-Control") or "") if part.strip()]
        if sorted(sent) != sorted(part.strip() for part in CACHE_APP_CONFIG.split(",")):
            problems.append(f"app_config.json 200 without '{CACHE_APP_CONFIG}' (Cache-Control: {h.get('Cache-Control')}): "
                            f"the file server still has a Caddyfile from before the 5-minute header")
        if "json" not in (h.get("Content-Type") or "").lower():
            problems.append(f"app_config.json is not served as JSON (Content-Type: {h.get('Content-Type')})")
        if (h.get("X-Content-Type-Options") or "").lower() != "nosniff":
            problems.append("app_config.json without X-Content-Type-Options: nosniff")
        if h.get("Set-Cookie"):
            problems.append("app_config.json sets a cookie")
    return problems


def main():
    out = {"checked": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    st, h = fetch("/demand/cities.json")
    out["caddy_local"] = st if st is not None else h
    out["caddy_headers"] = check_headers() if st is not None else ["caddy does not answer"]
    try:
        names = os.listdir(DATA)
        out["files"] = {"grid": sum(n.startswith("grid_") and n.endswith(".json.gz") for n in names),
                        "terrain": sum(n.startswith("terrain_") and n.endswith(".json.gz") for n in names),
                        "poi": sum(n.startswith("poi_") and n.endswith(".json.gz") for n in names),
                        "heritage": sum(n.startswith("heritage_") and n.endswith(".json.gz") for n in names),
                        "catalogue": "poi_cities.json" in names, "heritage_catalogue": "heritage_cities.json" in names, "cities_json": "cities.json" in names,
                        "app_config": "app_config.json" in names}
        out["served_mb"] = round(sum(os.path.getsize(os.path.join(DATA, n)) for n in names
                                     if os.path.isfile(os.path.join(DATA, n))) / 1e6, 1)
    except Exception as e:  # noqa: BLE001
        out["files"] = f"error: {e}"
    try:
        out["disk_free_gb"] = round(shutil.disk_usage(DATA if os.path.isdir(DATA) else STATE).free / 1e9, 1)
    except Exception:  # noqa: BLE001
        pass
    os.makedirs(STATE, exist_ok=True)
    tmp = os.path.join(STATE, "health.json.tmp")
    with open(tmp, "w") as f:
        json.dump(out, f, indent=2)
    os.replace(tmp, os.path.join(STATE, "health.json"))
    print(json.dumps(out, indent=2))
    return 0 if out["caddy_local"] == 200 and not out["caddy_headers"] else 1


if __name__ == "__main__":
    sys.exit(main())
