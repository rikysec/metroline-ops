#!/usr/bin/env python3
"""
layer_sources.py — fetches and CLIPS, on the data host, the open data the next per-city layers need (terrain v2,
built_, infra_, rail_, ground_: data inventory of 2 December 2026, Part C). It only fetches and clips: nothing is
baked onto the game grid and nothing is written to the served folder. Everything lands in the PRIVATE state folder:

    <state>/layer_src/<city>/
      osm.osm.pbf                  OpenStreetMap, clipped to the city bbox + 3 km and reduced to the tags the infra_ and
                                   rail_ layers read: highways; railways (subway, light_rail, tram, ...) with their
                                   tunnel/bridge/layer tags; public-transport stations, stops and stop areas; rail
                                   route relations; waterways (culverts included) and water; historic/heritage; land
                                   use, parks, cemeteries, military, airports. No buildings. From the smallest
                                   Geofabrik extract(s) covering the box: md5 verified, raw file deleted after the clip.
      ghsl_<product>_<tile>.tif    windows of GHS-BUILT-S E2020, GHS-BUILT-S E1975 and GHS-BUILT-H ANBH (JRC tiles: the
                                   grid fleet's tile scheme and zip check; tiles in a small private cache, deleted as
                                   soon as no pending city needs them)
      glo30_dem_<tile>.tif, glo30_wbm_<tile>.tif, worldcover_<tile>.tif
                                   windows read over HTTPS from the public cloud-optimised GeoTIFFs (no tile download)
      vs30_global_v1.tif           USGS global Vs30 (30"), window of the official HDF5 grid read by HTTP range requests
      gebco_2026_<tile>.tif        GEBCO_2026 grid (15"), window of the official uncompressed GeoTIFF tiles
      sources.json                 the manifest: per source the URLs, licence, version/date, bytes downloaded,
                                   checksums and attribution; per file its name, size, sha256 and window
    <state>/layer_src/sources.json the catalogue: every source with its licence and the state of every city

Pelletier et al. soil/sediment thickness (ORNL DAAC, dataset 1304) sits behind a NASA Earthdata login: it is never
downloaded here (no account, no credential). If the owner places its GeoTIFFs in <state>/layer_src/_owner/pelletier/
they are clipped like the other rasters.

    python3 fleet/layer_sources.py [--only id,id] [--sources osm,ghsl,glo30,worldcover,vs30,gebco,pelletier]
                                   [--budget-minutes 45] [--budget-mb 2000] [--max-download-mb 1024]
                                   [--net-cap-24h-mb 8000] [--refresh-days 90] [--cities fleet/cities.pinned.json]
                                   [--fleet [--max-active 12] [--kept-cap-mb 8000]] [--plan]

FLEET (--fleet): the cities come from a queue instead of one list: the 8 pinned cities (--cities), then the validation
cities of the cost and ridership models (fleet/layer_priority.json), then fleet/cities_top1000.json by rank. A city is
COVERED when every source this job can fetch (all but Pelletier) is clipped, recorded in its sources.json and present
with its recorded size (sha256 checked when it becomes covered, and again in rotation). Each run works on the pinned
cities and on at most --max-active cities not covered yet that have a source due now (validation cities before the
others; within a tier those whose OpenStreetMap is already clipped first, then queue order). The kept clipped sources
(every <city>/ folder) stay under --kept-cap-mb: a city not started yet is admitted, in queue order, only while the
bytes kept plus what every admitted unfinished city still needs (its clip box area times the kept bytes per km² of the
covered cities) fit the cap, and while that growth leaves the disk 4 GB above the guard's start threshold with the
transient files at their ceiling; from the first city that does not fit no new city is started and the status says
why. A city already started is always admitted and finished. Batches: a Geofabrik extract is downloaded once and
clipped, a few cities per pass over the same file, for every admitted city it covers entirely (the raw file is
deleted when none is left; a raw waiting for its clip is clipped first in the next run, and one extract at most is on
disk at a time); a GHSL tile is clipped for every admitted city it touches whose OpenStreetMap cover is known. A city
whose cheapest cover needs an extract above the cap (or that no extract covers) is DEFERRED, with the reason, and
planned again after 30 days or when the cap grows. The cap is --max-download-mb, lowered so that a clip at the speed
measured here fits the run (ClipLog); an extract whose clip still does not end is given up for 30 days instead of
being downloaded again and again. Refresh: OpenStreetMap of the pinned cities every --refresh-days; the other covered
cities are not refreshed until the layers are baked (their dates are recorded).
The coverage manifest is <state>/layer_src/coverage.json (per city: covered / pending / deferred and why, bytes kept,
dates, extracts used); the run summary carries the counts, which the agent publishes (counts only).

Limits: a download starts only if the free disk stays above the guard's start threshold (jobs.json "guard", default
38 GB) plus twice the file size; no single download may exceed --max-download-mb; downloads stream to <name>.part and
resume with HTTP Range; network use stops at --budget-mb per run and at --net-cap-24h-mb over the last 24 hours
(<state>/layer_src/_net.json; remote window reads are charged with an upper bound: whole internal blocks,
uncompressed) and at the deadline; in --fleet an extract download may advance across runs (it resumes from its .part);
429/5xx answers back off (Retry-After honoured); the User-Agent names the project, nobody's address. SIGTERM (the
guard's sentinel) ends the run cleanly:
manifests are written, and .part files and verified raw extracts stay for the next run (a raw extract is deleted
once clipped, or when it fails its size/md5 check; one that waits is reused within a day). A source that fails is
retried after 6 h, then 24 h, then every 72 h while it keeps failing. A window tile is recorded as absent only when
the server answers 404 to a HEAD (GDAL says "does not exist" for any failed open, outages included). Idempotent: a
source already clipped at the current version is not fetched again; OpenStreetMap is refreshed after --refresh-days.
--plan only looks (index + HEAD requests) and prints what a run would fetch, with sizes.

Raster work needs numpy + rasterio, the OSM clip pyosmium (package `osmium`): all three are pinned in
fleet/requirements-fleet.txt, so the deployed environment has them. Without them the affected sources wait, nothing
fails. Paths: fleet/mtl_paths.py. Licences: see SOURCES below (the game is commercial: OSM layers are ODbL and stay in
their own files; GHSL and WorldCover CC BY 4.0; Copernicus DEM licence; USGS public domain; GEBCO public domain).
"""
from __future__ import annotations

import argparse
import bisect
import fcntl
import hashlib
import http.client as http_client
import json
import math
import os
import re
import shutil
import signal
import ssl
import sys
import time
import urllib.error
import urllib.request
import zipfile
from array import array
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(os.path.dirname(HERE), "agent"))

import ghsl_bake  # noqa: E402  (target_grid_for_bbox: the demand grid geometry)
import mtl_paths  # noqa: E402
import guard  # noqa: E402

_PATHS = mtl_paths.resolve()
REPO, STATE = _PATHS["repo"], _PATHS["state"]
ROOT = os.path.join(STATE, "layer_src")
DL_DIR = os.path.join(ROOT, "_dl")            # transient downloads (.part while running), emptied after each clip
TILE_DIR = os.path.join(ROOT, "_tiles")       # GHSL tile zips while a pending city needs them
INDEX_DIR = os.path.join(ROOT, "_index")      # Geofabrik index (a week)
OWNER_DIR = os.path.join(ROOT, "_owner")      # files only the owner can fetch (Pelletier)
CATALOGUE = os.path.join(ROOT, "sources.json")
COVERAGE_FILE = os.path.join(ROOT, "coverage.json")       # --fleet: the coverage manifest (private)
NET_LEDGER = os.path.join(ROOT, "_net.json")               # network bytes of the last 24 hours (rolling cap)
CLIP_FILE = os.path.join(ROOT, "_clip.json")               # OSM clip passes (speed), passes cut, extracts given up
SIZES_FILE = os.path.join(INDEX_DIR, "extract-sizes.json")  # extract sizes resolved by HEAD (a week)
SUMMARY_FILE = os.path.join(STATE, "layer_sources_summary.json")
LOCK_FILE = os.path.join(ROOT, ".lock")
FLEET_TOP = os.path.join(HERE, "cities_top1000.json")
FLEET_PRIORITY = os.path.join(HERE, "layer_priority.json")

SCHEMA = 1
UA = "MetrolineLayerSources/1.0 (+https://metroline.app)"
MB = 1_000_000
CLIP_MARGIN_KM = 3.0
POINT_STEP_KM = 1.0                  # coverage test of a Geofabrik polygon: one point per km over bbox + margin
GEOFABRIK = "https://download.geofabrik.de/"
INDEX_URL = GEOFABRIK + "index-v1.json"
INDEX_MAX_BYTES = 20 * MB
INDEX_MAX_AGE_S = 7 * 86400
SMALL_MAX_BYTES = 64 * 1024          # .md5 files
TILE_CACHE_MAX_BYTES = 512 * MB      # GHSL tiles (BUILT-S/H: ≤ 79 MB each) while a pending city needs them
RETRY_CODES = (429, 500, 502, 503, 504)
ERROR_RETRY_S = 6 * 3600             # a source that failed is tried again after this long ...
ERROR_BACKOFF = (1, 4, 12)           # ... times this, by consecutive failures: 6 h, 24 h, then every 72 h
DISK_RECHECK_BYTES = 256 * MB        # during a download, free disk is checked again every this many bytes
WINDOW_HEADER_BYTES = 64 * 1024      # charged per remote raster opened (headers, IFDs, chunk index)
CLIP_RESERVE_S = 8 * 60              # an OSM clip is not started with less than this left (it would be cut) ...
CLIP_S_PER_MB = 2.0                  # ... or than 2 s per MB of extract until passes here measured it (0.6 s/MB on
                                     # Apple silicon, Intel at background priority assumed 3x slower): ClipLog
CLIP_SPEED_SAMPLES = 8               # the speed is the slowest of the last passes over extracts of at least ...
CLIP_SPEED_MIN_BYTES = 100 * MB      # ... this size (a small file's fixed costs would inflate it) ...
CLIP_SPEED_MARGIN = 1.25             # ... with this margin; a pass cut by the deadline counts as a lower bound
CLIP_OVERHEAD_S = 5 * 60             # a run's time that is not the clip (planning, checks): an extract is planned only
                                     # if its clip at the measured speed fits the run budget less this
SIZES_MAX_AGE_S = 7 * 86400          # an extract size learnt by HEAD is reused this long for planning
NET_WINDOW_S = 86400                 # the rolling network cap counts this far back ...
NET_FLUSH_BYTES = 64 * MB            # ... from entries written every this many bytes (a killed run loses less)
PARTIAL_MIN_BYTES = 128 * MB         # --fleet: an extract download may advance by this much at least, then resume
DEFAULT_BYTES_PER_KM2 = 60_000       # --fleet: kept bytes expected per km² of clip box until covered cities measure it
                                     # (≈ 0.3 GB over the 5400 km² of the 8 pinned clip boxes: 55 kB/km²)
MEASURED_MIN_CITIES = 5
DISK_RESERVE_GB = 4.0                # --fleet: a new city starts only if the disk stays this far above the guard's start
                                     # threshold once the admitted cities are complete and the transient files at most
CLIP_MAX_TARGETS = 8                 # cities clipped in one pass over an extract ...
CLIP_MAX_NODE_IDS = 50_000_000       # ... holding at most this many node ids of their boxes (400 MB): the last ones
                                     # are postponed to another pass over the same file
CLIP_MAX_ATTEMPTS = 5                # clip passes over one extract that did not end (or runs that had no time left for
                                     # a raw waiting from an earlier run) before the extract is given up ...
GIVE_UP_S = 30 * 86400               # ... and not planned again for this long, or until the run budget grows
DEFER_RECHECK_S = 30 * 86400         # a deferred city is planned again after this long, or when the cap grows
VERIFY_BYTES_PER_RUN = 512 * MB      # --fleet: sha256 re-check of the covered cities verified longest ago
PELLETIER_CO_CLIPS = 48              # --fleet: admitted cities beyond the run's clipped from the owner's files per run
TIER_ORDER = {"pinned": 0, "priority": 1, "rank": 2}

JRC = "https://jeodpp.jrc.ec.europa.eu/ftp/jrc-opendata/GHSL"
DEM_URL = ("https://copernicus-dem-30m.s3.amazonaws.com/Copernicus_DSM_COG_10_{lat}_00_{lon}_00_DEM/"
           "Copernicus_DSM_COG_10_{lat}_00_{lon}_00_DEM.tif")
WBM_URL = ("https://copernicus-dem-30m.s3.amazonaws.com/Copernicus_DSM_COG_10_{lat}_00_{lon}_00_DEM/AUXFILES/"
           "Copernicus_DSM_COG_10_{lat}_00_{lon}_00_WBM.tif")
WORLDCOVER_URL = "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/ESA_WorldCover_10m_2021_v200_{tile}_Map.tif"
VS30_URL = "https://apps.usgs.gov/shakemap_geodata/vs30/global_vs30.grd"
VS30_SHAPE = (16801, 43201)          # rows from 56°S northwards, columns from 180°W eastwards, 30" grid nodes
VS30_STEP = 1.0 / 120.0
GEBCO_URL = "https://dap.ceda.ac.uk/bodc/gebco/global/gebco_2026/ice_surface_elevation/geotiff/{name}"
GDAL_ENV = {"GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR", "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.zip,.grd",
            "GDAL_HTTP_MAX_RETRY": "5", "GDAL_HTTP_RETRY_DELAY": "15", "GDAL_HTTP_USERAGENT": UA,
            "GDAL_SKIP": "netCDF", "VSI_CACHE": "TRUE"}

CC_BY = ("CC-BY-4.0", "https://creativecommons.org/licenses/by/4.0/")
GHSL_COPYRIGHT = "© European Union, 1995-2026 (GHSL, European Commission JRC), CC BY 4.0; clipped by Metroline"
COPDEM_ATTRIBUTION = ("produced using Copernicus WorldDEM-30 © DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH "
                      "2014-2018 provided under COPERNICUS by the European Union and ESA; all rights reserved")
COPDEM_LICENCE = ("Copernicus DEM licence: GLO-30 Public is free of charge for any use, commercial included, with the "
                  "attribution above and the Copernicus no-liability disclaimer")
COPDEM_LICENCE_URL = ("https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/"
                      "collections-description/COP-DEM")

# Every source: what it is, its exact licence and the attribution the credits must carry. `version` is the identity
# of the data fetched: a source already clipped at this version is not fetched again (bump it to refetch).
SOURCES = {
    "osm": {
        "title": "OpenStreetMap, regional extracts by Geofabrik", "group": "osm", "method": "extract",
        "version": "geofabrik-daily", "urlPattern": "https://download.geofabrik.de/<region path>/<region>-<YYMMDD>.osm.pbf (+ .md5)",
        "licence": "ODbL-1.0", "licenceUrl": "https://opendatacommons.org/licenses/odbl/1-0/",
        "attribution": "© OpenStreetMap contributors",
        "citation": "OpenStreetMap contributors (https://www.openstreetmap.org/copyright), extracts by Geofabrik GmbH "
                    "(https://download.geofabrik.de/)",
        "note": "a layer derived from it is a derivative database under ODbL: keep it in its own file with the ODbL notice",
    },
    "ghsl_built_s_2020": {
        "title": "GHS-BUILT-S R2023A, built-up surface, epoch 2020, 3 arc-seconds (WGS84)", "group": "ghsl",
        "method": "tile", "version": "R2023A V1-0",
        "product": ("GHS_BUILT_S_GLOBE_R2023A", "GHS_BUILT_S_E2020_GLOBE_R2023A_4326_3ss"),
        "urlPattern": JRC + "/GHS_BUILT_S_GLOBE_R2023A/GHS_BUILT_S_E2020_GLOBE_R2023A_4326_3ss/V1-0/tiles/"
                            "GHS_BUILT_S_E2020_GLOBE_R2023A_4326_3ss_V1_0_<R>_<C>.zip",
        "licence": CC_BY[0], "licenceUrl": CC_BY[1], "attribution": GHSL_COPYRIGHT,
        "citation": "Pesaresi, M. (2023). GHS-BUILT-S R2023A - GHS built-up surface grid, derived from Sentinel2 "
                    "composite and Landsat, multitemporal (1975-2030). European Commission, Joint Research Centre "
                    "(JRC). https://doi.org/10.2905/9F06F36F-4B11-47EC-ABB0-4F8B7B1D72EA",
    },
    "ghsl_built_s_1975": {
        "title": "GHS-BUILT-S R2023A, built-up surface, epoch 1975, 3 arc-seconds (WGS84)", "group": "ghsl",
        "method": "tile", "version": "R2023A V1-0",
        "product": ("GHS_BUILT_S_GLOBE_R2023A", "GHS_BUILT_S_E1975_GLOBE_R2023A_4326_3ss"),
        "urlPattern": JRC + "/GHS_BUILT_S_GLOBE_R2023A/GHS_BUILT_S_E1975_GLOBE_R2023A_4326_3ss/V1-0/tiles/"
                            "GHS_BUILT_S_E1975_GLOBE_R2023A_4326_3ss_V1_0_<R>_<C>.zip",
        "licence": CC_BY[0], "licenceUrl": CC_BY[1], "attribution": GHSL_COPYRIGHT,
        "citation": "Pesaresi, M. (2023). GHS-BUILT-S R2023A - GHS built-up surface grid, derived from Sentinel2 "
                    "composite and Landsat, multitemporal (1975-2030). European Commission, Joint Research Centre "
                    "(JRC). https://doi.org/10.2905/9F06F36F-4B11-47EC-ABB0-4F8B7B1D72EA",
    },
    "ghsl_built_h": {
        "title": "GHS-BUILT-H R2023A, average net building height (ANBH), 2018, 3 arc-seconds (WGS84)", "group": "ghsl",
        "method": "tile", "version": "R2023A V1-0",
        "product": ("GHS_BUILT_H_GLOBE_R2023A", "GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_4326_3ss"),
        "urlPattern": JRC + "/GHS_BUILT_H_GLOBE_R2023A/GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_4326_3ss/V1-0/tiles/"
                            "GHS_BUILT_H_ANBH_E2018_GLOBE_R2023A_4326_3ss_V1_0_<R>_<C>.zip",
        "licence": CC_BY[0], "licenceUrl": CC_BY[1], "attribution": GHSL_COPYRIGHT,
        "citation": "Pesaresi, M. (2023). GHS-BUILT-H R2023A - GHS building height, derived from AW3D30, SRTM30, and "
                    "Sentinel2 composite (2018). European Commission, Joint Research Centre (JRC). "
                    "https://doi.org/10.2905/85005901-3A49-48DD-9D19-6261354F56FE",
    },
    "glo30_dem": {
        "title": "Copernicus DEM GLO-30 Public (surface model, 1 arc-second)", "group": "glo30", "method": "cog-window",
        "version": "GLO-30 Public on AWS Open Data", "urlPattern": DEM_URL.replace("{lat}", "<N|S>lat").replace("{lon}", "<E|W>lon"),
        "licence": COPDEM_LICENCE, "licenceUrl": COPDEM_LICENCE_URL, "attribution": COPDEM_ATTRIBUTION,
        "citation": "Copernicus Digital Elevation Model GLO-30, accessed from https://registry.opendata.aws/copernicus-dem/",
    },
    "glo30_wbm": {
        "title": "Copernicus DEM GLO-30 water body mask", "group": "glo30", "method": "cog-window",
        "version": "GLO-30 Public on AWS Open Data", "urlPattern": WBM_URL.replace("{lat}", "<N|S>lat").replace("{lon}", "<E|W>lon"),
        "licence": COPDEM_LICENCE, "licenceUrl": COPDEM_LICENCE_URL, "attribution": COPDEM_ATTRIBUTION,
        "citation": "Copernicus Digital Elevation Model GLO-30 (auxiliary WBM layer), accessed from "
                    "https://registry.opendata.aws/copernicus-dem/",
    },
    "worldcover": {
        "title": "ESA WorldCover 10 m 2021 v200 (land cover map)", "group": "worldcover", "method": "cog-window",
        "version": "v200 (2021)", "urlPattern": WORLDCOVER_URL.replace("{tile}", "<N|S><lat><E|W><lon>"),
        "licence": CC_BY[0], "licenceUrl": CC_BY[1],
        "attribution": "© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) processed by "
                       "ESA WorldCover consortium",
        "citation": "Zanaga, D., Van De Kerchove, R., Daems, D., De Keersmaecker, W., Brockmann, C., Kirches, G., "
                    "Wevers, J., Cartus, O., Santoro, M., Fritz, S., Lesiv, M., Herold, M., Tsendbazar, N.-E., Xu, P., "
                    "Ramoino, F., Arino, O. (2022). ESA WorldCover 10 m 2021 v200. https://doi.org/10.5281/zenodo.7254221",
    },
    "vs30": {
        "title": "USGS global Vs30 mosaic (30 arc-seconds, m/s; 600 = water)", "group": "vs30", "method": "hdf5-window",
        "version": "global_vs30.grd of 2022-09-28 (Heath et al. 2020 mosaic, ver. 1.0)", "urlPattern": VS30_URL,
        "licence": "Public domain (U.S. Geological Survey); the ver. 1.1 data release is CC0-1.0",
        "licenceUrl": "https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits",
        "attribution": "Vs30: U.S. Geological Survey global Vs30 mosaic (Heath et al., 2020)",
        "citation": "Heath, D. C., Wald, D. J., Worden, C. B., Thompson, E. M., Smoczyk, G. M. (2020). A global hybrid "
                    "VS30 map with a topographic slope-based default and regional map insets. Earthquake Spectra "
                    "36(3), 1570-1584. https://doi.org/10.1177/8755293020911137 ; data release: "
                    "https://doi.org/10.5066/P1NV6UNM",
        "note": "ver. 1.1 (Nov 2026, adds the China model) is published as COGs on ScienceBase, which answers "
                "automated clients with a bot challenge: not fetched",
    },
    "gebco": {
        "title": "GEBCO_2026 Grid, ice-surface elevation incl. bathymetry (15 arc-seconds, m)", "group": "gebco",
        "method": "tiff-window", "version": "GEBCO_2026 (Version 8), files of 2026-04-22",
        "urlPattern": GEBCO_URL.replace("{name}", "gebco_2026_n<N>_s<S>_w<W>_e<E>_geotiff.tif"),
        "licence": "GEBCO Grid terms of use: public domain, free of charge, commercial use allowed, credit the "
                   "source, no implied endorsement, not for navigation (the CEDA archive record lists the Open "
                   "Government Licence v3.0)",
        "licenceUrl": "https://www.gebco.net/data-products/gridded-bathymetry/terms-of-use",
        "attribution": "GEBCO Compilation Group (2026) GEBCO 2026 Grid (doi:10.5285/4f68d5c7-45eb-f999-e063-7086abc036fa)",
        "citation": "GEBCO Bathymetric Compilation Group 2026 (2026). The GEBCO_2026 Grid - a continuous terrain model "
                    "for oceans and land at 15 arc-second intervals. NERC EDS British Oceanographic Data Centre NOC. "
                    "https://doi.org/10.5285/4f68d5c7-45eb-f999-e063-7086abc036fa",
    },
    "pelletier": {
        "title": "Global 1-km gridded thickness of soil, regolith and sedimentary deposit layers", "group": "pelletier",
        "method": "owner", "version": "Version 1",
        "datasetId": "ORNL DAAC ds_id 1304 (short name Global_Soil_Regolith_Sediment_1304, CMR concept "
                     "C2216864025-ORNL_CLOUD, 6 GeoTIFFs, 985 MB)",
        "urlPattern": "https://data.ornldaac.earthdata.nasa.gov/protected/global_soil/Global_Soil_Regolith_Sediment/data/<file>.tif",
        "licence": "NASA EOSDIS data use policy: openly shared, without restriction (cite the dataset)",
        "licenceUrl": "https://www.earthdata.nasa.gov/engage/open-data-services-software-policies/data-use-guidance",
        "attribution": "Soil/sediment thickness: Pelletier et al. (2016), ORNL DAAC",
        "citation": "Pelletier, J. D., Broxton, P. D., Hazenberg, P., Zeng, X., Troch, P. A., Niu, G., Williams, Z. C., "
                    "Brunke, M. A., Gochis, D. (2016). Global 1-km Gridded Thickness of Soil, Regolith, and "
                    "Sedimentary Deposit Layers (Version 1). ORNL DAAC. https://doi.org/10.3334/ORNLDAAC/1304",
        "note": "download needs a NASA Earthdata login: never fetched by this job; the owner may place the GeoTIFFs "
                "in <state>/layer_src/_owner/pelletier/",
    },
}
GROUPS = ("vs30", "gebco", "glo30", "worldcover", "pelletier", "ghsl", "osm")   # cheapest first
COVERAGE_SOURCES = tuple(sid for sid, s in SOURCES.items() if s["method"] != "owner")   # what "covered" needs
FILE_PREFIX = {"glo30_dem": "glo30_dem", "glo30_wbm": "glo30_wbm", "worldcover": "worldcover", "vs30": "vs30",
               "gebco": "gebco", "pelletier": "pelletier", "ghsl_built_s_2020": "ghsl_built_s_2020",
               "ghsl_built_s_1975": "ghsl_built_s_1975", "ghsl_built_h": "ghsl_built_h"}


class Deferred(Exception):
    """Not now (budget, deadline, disk, cap, missing library): the next run tries again. Not an error."""


class GivenUp(Deferred):
    """An extract whose clip never ends here (ClipLog): its cities wait (no error back-off, which would only lead to
    downloading it again) and the extract is left out of the plans for GIVE_UP_S."""


class SourceError(Exception):
    """The source answered with something wrong (checksum, size, format): recorded, retried after ERROR_RETRY_S."""


# ---------------------------------------------------------------------------------------------- small helpers
def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text):
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except Exception:  # noqa: BLE001
        return None


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def file_digests(path, algos=("sha256",)):
    hs = {a: hashlib.new(a) for a in algos}
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            for h in hs.values():
                h.update(chunk)
    return {a: h.hexdigest() for a, h in hs.items()}


def file_entry(path, **extra):
    entry = {"name": os.path.basename(path), "bytes": os.path.getsize(path), "sha256": file_digests(path)["sha256"]}
    entry.update(extra)
    return entry


def safe_name(text):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("_")


def remove_quietly(*paths):
    for p in paths:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------------------------- geometry
def expand_bbox(bbox, km):
    """[s, w, n, e] grown by `km` on every side (degrees of latitude 111.32 km; longitude scaled at the mid latitude)."""
    s, w, n, e = (float(x) for x in bbox)
    dlat = km / 111.32
    dlon = km / (111.32 * max(0.05, math.cos(math.radians((s + n) / 2))))
    return [round(max(-90.0, s - dlat), 6), round(max(-180.0, w - dlon), 6),
            round(min(90.0, n + dlat), 6), round(min(180.0, e + dlon), 6)]


def box_area_km2(bbox):
    """Area of a [s, w, n, e] box in km² (longitude scaled at the mid latitude, as expand_bbox)."""
    s, w, n, e = (float(x) for x in bbox)
    return max(0.0, (n - s) * 111.32) * max(0.0, (e - w) * 111.32 * max(0.05, math.cos(math.radians((s + n) / 2))))


def bbox_points(bbox, step_km=POINT_STEP_KM):
    """(lon, lat) points on a regular grid over the box, edges included, about one every `step_km`."""
    s, w, n, e = bbox
    km_lat = (n - s) * 111.32
    km_lon = (e - w) * 111.32 * max(0.05, math.cos(math.radians((s + n) / 2)))
    ny = max(2, int(math.ceil(km_lat / step_km)) + 1)
    nx = max(2, int(math.ceil(km_lon / step_km)) + 1)
    return [(w + (e - w) * i / (nx - 1), s + (n - s) * j / (ny - 1)) for i in range(nx) for j in range(ny)]


def ring_contains(ring, x, y):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def geometry_contains(geom, x, y):
    """GeoJSON Polygon / MultiPolygon (outer ring + holes) contains the point (lon x, lat y)."""
    if not isinstance(geom, dict):
        return False
    if geom.get("type") == "Polygon":
        polys = [geom.get("coordinates") or []]
    elif geom.get("type") == "MultiPolygon":
        polys = geom.get("coordinates") or []
    else:
        return False
    for poly in polys:
        if poly and ring_contains(poly[0], x, y) and not any(ring_contains(h, x, y) for h in poly[1:]):
            return True
    return False


def box_inside(geom, box, step_km=POINT_STEP_KM):
    """The polygon (GeoJSON Polygon / MultiPolygon) contains the whole box: no vertex of any of its rings (outer or
    hole) lies inside the box, and every planning point on the box's edges is inside the polygon. A border or an
    enclave crossing the box fails one of the two (as finely as the planning points see it)."""
    if not isinstance(geom, dict):
        return False
    s, w, n, e = box
    polys = [geom.get("coordinates") or []] if geom.get("type") == "Polygon" else (geom.get("coordinates") or [])
    for poly in polys:
        for ring in poly:
            for x, y in ring:
                if s < y < n and w < x < e:
                    return False
    pts = bbox_points(box, step_km)
    xs, ys = sorted({x for x, _ in pts}), sorted({y for _, y in pts})
    edge = [(x, y) for x, y in pts if x in (xs[0], xs[-1]) or y in (ys[0], ys[-1])]
    return all(geometry_contains(geom, x, y) for x, y in edge)


def plan_cover(candidates, points, sizes, cap_bytes, costs=None):
    """Cheapest set of extracts covering every point. `candidates`: [{'id', 'geometry', ...}], `sizes`: id -> bytes
    (None = unknown, never chosen). Either the smallest single extract that covers everything, or a greedy cover by
    bytes per newly covered point, whichever downloads less; no file above `cap_bytes`. `costs` (id -> bytes still to
    download) makes an extract already downloaded, or partly, cheaper than its size.
    Returns {'ids': [...], 'bytes': total size} or {'ids': None, 'reason': ...}."""
    if costs:
        eff = {cid: (max(1, min(sz, costs[cid])) if isinstance(sz, int) and 0 < sz <= cap_bytes
                     and isinstance(costs.get(cid), int) else sz) for cid, sz in sizes.items()}
        plan = plan_cover(candidates, points, eff, cap_bytes)
        if plan["ids"] is not None:
            plan["bytes"] = sum(sizes[c] for c in plan["ids"])
        return plan
    cover = {}
    for c in candidates:
        idx = frozenset(i for i, (x, y) in enumerate(points) if geometry_contains(c.get("geometry"), x, y))
        if idx:
            cover[c["id"]] = idx
    everything = frozenset(range(len(points)))
    usable = {cid: idx for cid, idx in cover.items() if isinstance(sizes.get(cid), int) and 0 < sizes[cid] <= cap_bytes}
    if not cover or frozenset().union(*cover.values()) != everything:
        return {"ids": None, "reason": "no Geofabrik extract (or set of extracts) covers the box"}
    if not usable or frozenset().union(*usable.values()) != everything:
        need = min((sizes.get(cid) or 0 for cid, idx in cover.items() if idx == everything), default=0)
        return {"ids": None, "reason": f"covering the box needs a file above the {cap_bytes // MB} MB cap"
                                      + (f" (smallest single extract {need // MB} MB)" if need else "")}
    best_single = min((cid for cid, idx in usable.items() if idx == everything), key=lambda c: (sizes[c], c), default=None)
    remaining, greedy = set(everything), []
    while remaining:
        cid = max((c for c in usable if c not in greedy and usable[c] & remaining),
                  key=lambda c: (len(usable[c] & remaining) / sizes[c], -sizes[c], c))
        greedy.append(cid)
        remaining -= usable[cid]
    greedy_bytes = sum(sizes[c] for c in greedy)
    # a greedy pick made redundant by later picks is dropped (largest first)
    for cid in sorted(greedy, key=lambda c: -sizes[c]):
        rest = [c for c in greedy if c != cid]
        if rest and frozenset().union(*(usable[c] for c in rest)) == everything:
            greedy = rest
    greedy_bytes = sum(sizes[c] for c in greedy)
    if best_single is not None and sizes[best_single] <= greedy_bytes:
        return {"ids": [best_single], "bytes": sizes[best_single]}
    return {"ids": sorted(greedy), "bytes": greedy_bytes}


# ---------------------------------------------------------------------------------------------- tile names
def _ns(lat):
    return f"N{lat:02d}" if lat >= 0 else f"S{-lat:02d}"


def _ew(lon):
    return f"E{lon:03d}" if lon >= 0 else f"W{-lon:03d}"


def glo30_tiles(bbox):
    """1°×1° Copernicus DEM tiles named by their south-west corner: [(name, dem url, wbm url)]."""
    s, w, n, e = bbox
    out = []
    for lat in range(int(math.floor(s)), int(math.floor(n)) + 1):
        for lon in range(int(math.floor(w)), int(math.floor(e)) + 1):
            la, lo = _ns(lat), _ew(lon)
            out.append((f"{la}{lo}", DEM_URL.format(lat=la, lon=lo), WBM_URL.format(lat=la, lon=lo)))
    return out


def worldcover_tiles(bbox):
    """3°×3° WorldCover tiles named by their south-west corner (N45E006 covers 6-9°E, 45-48°N): [(name, url)]."""
    s, w, n, e = bbox
    out = []
    lat = 3 * math.floor(s / 3)
    while lat <= n:
        lon = 3 * math.floor(w / 3)
        while lon <= e:
            name = f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}{'E' if lon >= 0 else 'W'}{abs(lon):03d}"
            out.append((name, WORLDCOVER_URL.format(tile=name)))
            lon += 3
        lat += 3
    return out


def gebco_tiles(bbox):
    """The 90°×90° GEBCO_2026 GeoTIFF tiles the box touches: [(name, url)]."""
    s, w, n, e = bbox
    out = []
    for south, north in ((-90, 0), (0, 90)):
        if not (s < north and n > south):
            continue
        for west in (-180, -90, 0, 90):
            east = west + 90
            if w < east and e > west:
                name = f"gebco_2026_n{north:.1f}_s{south:.1f}_w{west:.1f}_e{east:.1f}_geotiff.tif"
                out.append((f"n{north}_s{south}_w{west}_e{east}".replace("-", "m"), GEBCO_URL.format(name=name)))
    return out


def vs30_window(bbox):
    """Window of the Vs30 grid (rows south→north) covering the box, and the north-up geotransform of the clip:
    ((col, row, width, height), (west, north, step))."""
    s, w, n, e = bbox
    rows, cols = VS30_SHAPE
    c0 = max(0, int(math.floor((w + 180.0) / VS30_STEP)))
    c1 = min(cols, int(math.ceil((e + 180.0) / VS30_STEP)) + 1)
    r0 = max(0, int(math.floor((s + 56.0) / VS30_STEP)))
    r1 = min(rows, int(math.ceil((n + 56.0) / VS30_STEP)) + 1)
    if c1 <= c0 or r1 <= r0:
        return None, None
    west = -180.0 + c0 * VS30_STEP - VS30_STEP / 2
    north = -56.0 + (r1 - 1) * VS30_STEP + VS30_STEP / 2
    return (c0, r0, c1 - c0, r1 - r0), (west, north, VS30_STEP)


def ghsl_tile_url(source_id, tid):
    folder, name = SOURCES[source_id]["product"]
    return f"{JRC}/{folder}/{name}/V1-0/tiles/{name}_V1_0_{tid}.zip"


def load_ghsl_tiles():
    return read_json(os.path.join(HERE, "ghsl_tiles_4326.json"), {"tiles": {}})["tiles"]


def ghsl_tiles_for_bbox(tiles, bbox):
    """The grid fleet's rule (ghsl_fleet.tiles_for_bbox): tiles are [west, south, east, north]."""
    s, w, n, e = bbox
    return sorted(tid for tid, (tw, ts, te, tn) in tiles.items() if w < te and e > tw and s < tn and n > ts)


# ---------------------------------------------------------------------------------------------- run limits
class NetLedger:
    """Network bytes charged over the last 24 hours, across runs (<root>/_net.json): the rolling cap. Charges are
    written every NET_FLUSH_BYTES and at the end of the run, so a run killed outright loses at most that much."""

    def __init__(self, path, cap_bytes, clock=time.time):
        self.path, self.cap, self.clock = path, int(cap_bytes), clock
        doc = read_json(path, {})
        now = clock()
        rows = doc.get("entries") if isinstance(doc, dict) else None
        self.entries = [e for e in rows if isinstance(e, dict) and isinstance(e.get("t"), (int, float))
                        and isinstance(e.get("bytes"), int) and now - NET_WINDOW_S < e["t"] <= now + 60] \
            if isinstance(rows, list) else []
        self.before = sum(e["bytes"] for e in self.entries)     # used in the 24 hours before this run
        self.pending = 0

    def left(self):
        return self.cap - self.before

    def charge(self, n):
        self.pending += int(n)
        if self.pending >= NET_FLUSH_BYTES:
            self.flush()

    def flush(self):
        if self.pending <= 0:
            return
        self.entries.append({"t": round(self.clock(), 1), "bytes": self.pending})
        self.pending = 0
        try:
            write_json_atomic(self.path, {"capBytes": self.cap, "entries": self.entries})
        except OSError:
            pass


class Limits:
    """Network budget (bytes), deadline, single-download cap and the disk gate of one run; with a NetLedger, also the
    rolling 24-hour cap. `free_bytes`, `clock` and `sleep` are injectable for tests."""

    def __init__(self, budget_bytes, deadline, cap_bytes, th, free_bytes=None, clock=time.time, sleep=time.sleep,
                 disk_path=None, ledger=None, run_s=None):
        self.budget = int(budget_bytes)
        self.used = 0
        self.deadline = deadline
        self.run_s = run_s                 # the run's whole time budget (seconds), when known
        self.cap = int(cap_bytes)
        self.th = th
        path = disk_path or ROOT
        self.free_bytes = free_bytes or (lambda: shutil.disk_usage(guard.existing_ancestor(path)).free)
        self.clock = clock
        self.sleep = sleep
        self.ledger = ledger

    def left(self):
        left = self.budget - self.used
        if self.ledger is not None:
            left = min(left, self.ledger.left() - self.used)
        return left

    def day_capped(self):
        """True when the 24-hour cap, not this run's budget, is what limits the network now."""
        return self.ledger is not None and self.ledger.left() < self.budget

    def budget_note(self):
        if not self.day_capped():
            return ""
        return (f" (24-hour network cap: {(self.ledger.before + self.used) / 1e9:.2f} of {self.ledger.cap / 1e9:g} GB "
                "used in the last 24 hours)")

    def time_left(self):
        return self.deadline - self.clock()

    def charge(self, n):
        self.used += int(n)
        if self.ledger is not None:
            self.ledger.charge(n)

    def check_time(self, what):
        if self.time_left() <= 0:
            raise Deferred(f"{what}: deadline reached (resumes next run)")

    def disk_gate(self, size):
        """(ok, reason): free disk must stay above the guard's start threshold plus twice `size`."""
        need = self.th["disk_start_gb"] * 1e9 + 2 * max(0, int(size))
        try:
            free = self.free_bytes()
        except Exception:  # noqa: BLE001 — fail closed, like the guard
            return False, "free disk not measurable"
        if free < need:
            return False, (f"free disk {free / 1e9:.1f} GB < {need / 1e9:.1f} GB (guard start "
                           f"{self.th['disk_start_gb']:g} GB + 2 × {size / MB:.0f} MB)")
        return True, ""

    def disk_still_ok(self, remaining):
        """During a download: free disk must stay above the sentinel's stop threshold plus what is still to come."""
        try:
            return self.free_bytes() >= self.th["disk_stop_gb"] * 1e9 + max(0, int(remaining))
        except Exception:  # noqa: BLE001
            return True    # a running download is never stopped on a measurement alone (the sentinel watches too)


# ---------------------------------------------------------------------------------------------- HTTP
def _ssl_context():
    try:
        import certifi  # in the deployed environment (pinned with rasterio)
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class Http:
    """urllib with the project's User-Agent, back-off on 429/5xx and the run's network budget. `opener` and `sleep`
    are injectable for tests (an HTTP server on 127.0.0.1)."""

    def __init__(self, limits, opener=None, nofollow=None):
        ctx = _ssl_context()
        self.limits = limits
        self.opener = opener or urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
        self.nofollow = nofollow or urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _NoRedirect)
        self.requests = 0

    def open(self, url, headers=None, method="GET", timeout=120, follow=True):
        req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})}, method=method)
        self.requests += 1
        return (self.opener if follow else self.nofollow).open(req, timeout=timeout)

    def retrying(self, what, fn, attempts=5):
        """fn() with back-off on 429/5xx and network errors (Retry-After honoured, never past the deadline)."""
        for attempt in range(attempts):
            try:
                return fn()
            except urllib.error.HTTPError as ex:
                if ex.code not in RETRY_CODES or attempt == attempts - 1:
                    raise
                wait = _retry_after(ex.headers) or min(300, 15 * 2 ** attempt)
                why = f"HTTP {ex.code}"
            except (urllib.error.URLError, http_client.HTTPException, ConnectionError, TimeoutError, ssl.SSLError) as ex:
                if attempt == attempts - 1:
                    raise
                wait, why = min(300, 15 * 2 ** attempt), str(getattr(ex, "reason", ex))[:80]
            if self.limits.time_left() < wait + 30:
                raise Deferred(f"{what}: {why}, no time left to retry")
            print(f"  {what}: {why}, retry in {wait:.0f} s", flush=True)
            self.limits.sleep(wait)
        raise Deferred(f"{what}: gave up")   # not reached

    def head(self, url, follow=True):
        """{'status', 'length', 'lastModified', 'etag', 'location', 'url'} (4xx answers are returned, not raised)."""
        def go():
            try:
                with self.open(url, method="HEAD", timeout=60, follow=follow) as r:
                    return _head_info(r.status, r.headers, r.geturl())
            except urllib.error.HTTPError as ex:
                if ex.code in RETRY_CODES:
                    raise
                return _head_info(ex.code, ex.headers, url)
        return self.retrying("HEAD " + url.rsplit("/", 1)[-1][:60], go)

    def get_small(self, url, max_bytes):
        """The body of a small file (index, .md5), charged to the budget; larger than `max_bytes` = SourceError."""
        if self.limits.left() < min(max_bytes, 1 * MB):
            raise Deferred("network budget of this run spent" + self.limits.budget_note())

        def go():
            with self.open(url, timeout=120) as r:
                data = r.read(max_bytes + 1)
            return data
        data = self.retrying("GET " + url.rsplit("/", 1)[-1][:60], go)
        self.limits.charge(len(data))
        if len(data) > max_bytes:
            raise SourceError(f"{url}: larger than {max_bytes} bytes")
        return data


def _retry_after(headers):
    try:
        v = int(str(headers.get("Retry-After", "")).strip())
        return min(600, max(1, v))
    except Exception:  # noqa: BLE001
        return None


def _head_info(status, headers, url):
    length = headers.get("Content-Length") if headers else None
    return {"status": status, "length": int(length) if length and str(length).isdigit() else None,
            "lastModified": headers.get("Last-Modified") if headers else None,
            "etag": headers.get("ETag") if headers else None,
            "location": headers.get("Location") if headers else None, "url": url}


def download(http, url, dest, size, md5=None, validate=None, partial_ok=False):
    """Resumable download of `url` (announced `size` bytes) into `dest`: streamed to dest + '.part' (resumed with
    Range/If-Range), checked against `size`, `md5` (when given) and `validate(path)` (e.g. a zip test), then renamed.
    Returns {'url', 'bytes', 'sha256', 'md5', 'downloadedNow'}. Raises Deferred (cap, budget, disk, deadline: the part
    stays) or SourceError (wrong data: the part is removed). `partial_ok`: start even when the network left does not
    cover the whole file (at least PARTIAL_MIN_BYTES): the part grows now and resumes in a later run."""
    lim = http.limits
    part, meta = dest + ".part", dest + ".part.json"
    if not isinstance(size, int) or size <= 0:
        raise SourceError(f"{url}: size unknown")
    if os.path.exists(dest) and os.path.getsize(dest) == size:       # finished by an earlier run: check it again
        digests = file_digests(dest, ("sha256", "md5"))
        try:
            if md5 and digests["md5"] != md5.lower():
                raise SourceError(f"{url}: md5 {digests['md5']} differs from the published {md5}")
            if validate is not None:
                validate(dest)
        except Exception as ex:  # noqa: BLE001
            remove_quietly(dest)
            raise SourceError(f"{url}: {ex}")
        return {"url": url, "bytes": size, "sha256": digests["sha256"], "md5": digests["md5"],
                "md5Verified": bool(md5), "downloadedNow": 0}
    if size > lim.cap:
        raise Deferred(f"{os.path.basename(dest)}: {size / MB:.0f} MB above the {lim.cap / MB:.0f} MB cap of a single download")
    pm = read_json(meta, {})
    have = os.path.getsize(part) if os.path.exists(part) else 0
    if have and (pm.get("url") != url or pm.get("size") != size or have > size):
        remove_quietly(part)
        have = 0
    if size - have > lim.left() and not (partial_ok and lim.left() >= PARTIAL_MIN_BYTES):
        raise Deferred(f"{os.path.basename(dest)}: {(size - have) / MB:.0f} MB to go, {max(0, lim.left()) / MB:.0f} MB "
                       "of network budget left in this run" + lim.budget_note())
    ok, why = lim.disk_gate(size)
    if not ok:
        raise Deferred(f"{os.path.basename(dest)}: {why}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    write_json_atomic(meta, {"url": url, "size": size, "etag": pm.get("etag") if pm.get("url") == url else None,
                             "started": pm.get("started") or now_iso()})
    got_now = 0

    def stream():
        nonlocal have, got_now
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if have >= size:
            return
        headers = {}
        etag = read_json(meta, {}).get("etag")
        if have:
            headers["Range"] = f"bytes={have}-"
            if etag:
                headers["If-Range"] = etag
        try:
            r = http.open(url, headers=headers, timeout=120)
        except urllib.error.HTTPError as ex:
            if ex.code == 416 and have:          # the server refuses the range: the part is not of this file
                remove_quietly(part)
                raise ConnectionError("range not satisfiable: starting over")
            raise
        with r:
            if have and r.status != 206:         # the file changed or ranges are not served: start over
                have = 0
            elif have:
                m = re.match(r"bytes (\d+)-", r.headers.get("Content-Range", ""))
                if not m or int(m.group(1)) != have:
                    have = 0
                    raise SourceError(f"{url}: unexpected Content-Range {r.headers.get('Content-Range')!r}")
            if r.headers.get("ETag"):
                d = read_json(meta, {})
                d["etag"] = r.headers.get("ETag")
                write_json_atomic(meta, d)
            next_check = DISK_RECHECK_BYTES
            with open(part, "ab" if have else "wb") as f:
                written = have
                while True:
                    if lim.time_left() <= 0:
                        raise Deferred(f"{os.path.basename(dest)}: deadline after {written / MB:.0f} of {size / MB:.0f} MB "
                                       "(resumes next run)")
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    written += len(chunk)
                    got_now += len(chunk)
                    lim.charge(len(chunk))
                    if lim.left() < 0:
                        raise Deferred(f"{os.path.basename(dest)}: network budget of this run spent after "
                                       f"{written / MB:.0f} of {size / MB:.0f} MB (resumes next run)" + lim.budget_note())
                    if written > size:
                        raise SourceError(f"{url}: more than the {size} bytes announced")
                    if written - have >= next_check:
                        next_check += DISK_RECHECK_BYTES
                        if not lim.disk_still_ok(size - written):
                            raise Deferred(f"{os.path.basename(dest)}: free disk getting low, stopped at "
                                           f"{written / MB:.0f} MB (resumes next run)")
            if written < size:                    # the server closed early: resume now (with back-off)
                raise ConnectionError(f"connection closed at {written} of {size} bytes")

    try:
        http.retrying("download " + os.path.basename(dest), stream)
    except SourceError:
        remove_quietly(part, meta)
        raise
    have = os.path.getsize(part) if os.path.exists(part) else 0
    if have != size:
        if have > size:
            remove_quietly(part, meta)
            raise SourceError(f"{url}: {have} bytes instead of {size}")
        raise Deferred(f"{os.path.basename(dest)}: {have} of {size} bytes (resumes next run)")
    digests = file_digests(part, ("sha256", "md5"))
    if md5 and digests["md5"] != md5.lower():
        remove_quietly(part, meta)
        raise SourceError(f"{url}: md5 {digests['md5']} differs from the published {md5}")
    if validate is not None:
        try:
            validate(part)
        except Exception as ex:  # noqa: BLE001
            remove_quietly(part, meta)
            raise SourceError(f"{url}: {ex}")
    os.replace(part, dest)
    remove_quietly(meta)
    return {"url": url, "bytes": size, "sha256": digests["sha256"], "md5": digests["md5"],
            "md5Verified": bool(md5), "downloadedNow": got_now}


def check_zip(path):
    """The grid fleet's zip check (ghsl_fleet.download): every member's CRC must match."""
    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        if bad is not None:
            raise ValueError(f"corrupt zip member {bad}")
        if not any(n.lower().endswith(".tif") for n in z.namelist()):
            raise ValueError("no GeoTIFF in the zip")


# ---------------------------------------------------------------------------------------------- manifests
class Manifest:
    """<root>/<city>/sources.json: the city, its boxes, and one entry per source."""

    def __init__(self, city, root=None, margin_km=CLIP_MARGIN_KM):
        self.city = city
        self.dir = os.path.join(root or ROOT, city["id"])
        self.path = os.path.join(self.dir, "sources.json")
        doc = read_json(self.path, None)
        if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("sources"), dict):
            doc = {"schema": SCHEMA, "sources": {}}
        clip = expand_bbox(city["bbox"], margin_km)
        doc.update({"cityId": city["id"], "name": city.get("name"), "bbox": list(city["bbox"]), "clipBbox": clip,
                    "marginKm": margin_km, "grid": grid_geometry(city["bbox"])})
        self.doc = doc

    @property
    def clip(self):
        return self.doc["clipBbox"]

    def entry(self, sid):
        return self.doc["sources"].get(sid, {})

    def set(self, sid, entry):
        base = {k: SOURCES[sid][k] for k in ("title", "method", "licence", "licenceUrl", "attribution", "citation")}
        base.update(entry)
        self.doc["sources"][sid] = base

    def save(self):
        self.doc["updated"] = now_iso()
        write_json_atomic(self.path, self.doc)

    def files_intact(self, sid, deep=False):
        """Every file of a finished entry exists with its recorded size (and sha256 when `deep`)."""
        e = self.entry(sid)
        for f in e.get("files", []):
            p = os.path.join(self.dir, f["name"])
            if not os.path.isfile(p) or os.path.getsize(p) != f.get("bytes"):
                return False
            if deep and file_digests(p)["sha256"] != f.get("sha256"):
                return False
        return True


def grid_geometry(bbox):
    """The geometry of the city's demand grid (100 m cells, as the grid fleet bakes it): the later bake resamples
    every clip onto it."""
    return ghsl_bake.target_grid_for_bbox(list(bbox), 100.0 / ghsl_bake.METERS_PER_DEG_LAT)


def needs_run(entry, version, refresh_days, now, intact):
    """(True, why) when the source must be fetched for this city now."""
    st = entry.get("status")
    if st in ("done", "absent"):
        if entry.get("sourceVersion") != version:
            return True, "new source version"
        if not intact:
            return True, "clipped file missing or changed"
        fetched = parse_iso(entry.get("fetched", "")) or 0
        if refresh_days and now - fetched > refresh_days * 86400:
            return True, f"older than {refresh_days} days"
        return False, "up to date"
    if st == "error":
        last = parse_iso(entry.get("lastAttempt", "")) or 0
        n = entry.get("failures")
        n = n if isinstance(n, int) and n > 0 else 1
        if now - last < ERROR_RETRY_S * ERROR_BACKOFF[min(n, len(ERROR_BACKOFF)) - 1]:
            return False, "failed recently: retried later"
    return True, st or "never fetched"


# ---------------------------------------------------------------------------------------------- raster clips
def raster_libs():
    try:
        import numpy  # noqa: F401
        import rasterio  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _out_profile(dtype, width, height, crs, transform, nodata):
    float_type = str(dtype).startswith("float")
    p = {"driver": "GTiff", "width": width, "height": height, "count": 1, "dtype": dtype, "crs": crs,
         "transform": transform, "nodata": nodata, "compress": "deflate", "zlevel": 6,
         "predictor": 3 if float_type else 2}
    if width >= 256 and height >= 256:
        p.update(tiled=True, blockxsize=256, blockysize=256)
    return p


def _write_tif(path, data, profile, tags=None):
    import rasterio
    tmp = path + ".tmp.tif"
    with rasterio.open(tmp, "w", **profile) as dst:
        dst.write(data, 1)
        if tags:
            dst.update_tags(**tags)
    os.replace(tmp, path)


def clip_raster(src_path, bbox, out_path, charge=None, tags=None):
    """Window of band 1 of `src_path` (local, /vsizip/ or /vsicurl/) covering `bbox` ([s, w, n, e], EPSG:4326),
    written as a deflate GeoTIFF in the source's own grid (no resampling). `charge(bytes)` is called with an upper
    bound of the bytes the read will fetch (whole internal blocks, uncompressed) before reading; it may raise
    Deferred. Returns {'window', 'shape', 'netBytesMax'} or None when the raster does not cover the box."""
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import Window, from_bounds
    s, w, n, e = bbox
    with rasterio.open(src_path) as src:
        l, b, r, t = (w, s, e, n)
        if src.crs and src.crs.to_epsg() != 4326:
            l, b, r, t = transform_bounds("EPSG:4326", src.crs, w, s, e, n, densify_pts=21)
        win = from_bounds(l, b, r, t, transform=src.transform)
        c0, r0 = max(0, int(math.floor(win.col_off))), max(0, int(math.floor(win.row_off)))
        c1 = min(src.width, int(math.ceil(win.col_off + win.width)))
        r1 = min(src.height, int(math.ceil(win.row_off + win.height)))
        if c1 <= c0 or r1 <= r0:
            return None
        bh, bw = src.block_shapes[0]
        blocks = (((r1 - 1) // bh) - (r0 // bh) + 1) * (((c1 - 1) // bw) - (c0 // bw) + 1)
        est = blocks * bh * bw * _itemsize(src.dtypes[0])
        if charge is not None:
            charge(est)
        window = Window(c0, r0, c1 - c0, r1 - r0)
        data = src.read(1, window=window)
        profile = _out_profile(src.dtypes[0], c1 - c0, r1 - r0, src.crs, src.window_transform(window), src.nodata)
    _write_tif(out_path, data, profile, tags)
    return {"window": [c0, r0, c1 - c0, r1 - r0], "shape": [r1 - r0, c1 - c0], "netBytesMax": est}


def _itemsize(dtype):
    import numpy as np
    return np.dtype(dtype).itemsize


def clip_vs30(bbox, out_path, url=VS30_URL, charge=None):
    """Window of the USGS Vs30 grid. The file is a GMT netCDF-4 (HDF5, 129×129 chunks, no geotransform GDAL can read
    remotely): rows go from 56°S northwards on 30" nodes, so the window is computed here and flipped north-up."""
    import rasterio
    from rasterio.transform import from_origin
    from rasterio.windows import Window
    win, geo = vs30_window(bbox)
    if win is None:
        return None
    c0, r0, width, height = win
    import warnings
    path = url if url.startswith("/") or url.startswith("HDF5:") else f'HDF5:"/vsicurl/{url}"://z'
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")          # NotGeoreferencedWarning: the grid is georeferenced here
        src = rasterio.open(path)
    with src:
        if (src.height, src.width) != VS30_SHAPE:
            raise SourceError(f"Vs30 grid is {src.height}×{src.width}, expected {VS30_SHAPE[0]}×{VS30_SHAPE[1]}")
        bh, bw = src.block_shapes[0]
        blocks = (((r0 + height - 1) // bh) - (r0 // bh) + 1) * (((c0 + width - 1) // bw) - (c0 // bw) + 1)
        est = blocks * bh * bw * 4
        if charge is not None:
            charge(est)
        data = src.read(1, window=Window(c0, r0, width, height))[::-1].copy()
    west, north, step = geo
    profile = _out_profile("float32", width, height, "EPSG:4326", from_origin(west, north, step, step), float("nan"))
    _write_tif(out_path, data.astype("float32"), profile, {"units": "m/s", "water_value": "600"})
    return {"window": [c0, r0, width, height], "shape": [height, width], "netBytesMax": est}


# ---------------------------------------------------------------------------------------------- OSM reduction
NODE_KEYS = ("public_transport", "railway", "historic", "heritage")
NODE_VALUES = {"highway": {"bus_stop"}, "amenity": {"bus_station", "ferry_terminal"},
               "place": {"city", "town", "suburb", "quarter"}, "aeroway": {"aerodrome"}}
WAY_KEYS = ("highway", "railway", "public_transport", "waterway", "water", "landuse", "historic", "heritage",
            "military", "aeroway", "area:highway")
WAY_VALUES = {"natural": {"water", "wetland", "coastline", "bay", "strait", "beach"},
              "leisure": {"park", "garden", "nature_reserve", "golf_course", "stadium"},
              "amenity": {"grave_yard", "parking"}, "man_made": {"bridge", "tunnel", "pier", "dyke", "embankment",
                                                                  "breakwater", "pipeline"},
              "tunnel": {"culvert"}, "bridge": {"yes", "viaduct", "aqueduct"}}
AREA_REL_KEYS = ("landuse", "water", "historic", "heritage", "military", "aeroway")
AREA_REL_VALUES = {"natural": {"water", "wetland", "bay", "strait", "beach"},
                   "leisure": {"park", "garden", "nature_reserve", "golf_course"}, "amenity": {"grave_yard"},
                   "waterway": {"riverbank", "dock", "canal"}, "man_made": {"bridge", "pier"}}
RAIL_ROUTES = {"subway", "light_rail", "tram", "train", "railway", "monorail", "funicular"}


def _tagged(tags, keys, values):
    for k in keys:
        if k in tags:
            return True
    for k, vs in values.items():
        v = tags.get(k)
        if v is not None and v in vs:
            return True
    return False


def want_node(tags):
    """Tagged nodes kept inside the box: stations, stops and entrances, historic/heritage points, place centres."""
    return _tagged(tags, NODE_KEYS, NODE_VALUES)


def want_way(tags):
    """Ways kept where they touch the box. Buildings are dropped unless they carry one of the kept keys."""
    return _tagged(tags, WAY_KEYS, WAY_VALUES)


def relation_kind(tags):
    """'area' for multipolygons of kept areas (completed with all their member ways), 'keep' for rail route relations
    and stop areas (kept with their members inside the box only), None otherwise."""
    t = tags.get("type")
    if t == "multipolygon" and _tagged(tags, AREA_REL_KEYS, AREA_REL_VALUES):
        return "area"
    if t in ("route", "route_master") and tags.get("route" if t == "route" else "route_master") in RAIL_ROUTES:
        return "keep"
    if tags.get("public_transport") == "stop_area" or t == "public_transport":
        return "keep"
    if t == "bridge" or t == "tunnel":
        return "keep"
    return None


def _sorted_unique(a):
    import numpy as np
    return np.unique(np.frombuffer(a, dtype=np.int64)) if len(a) else np.zeros(0, dtype=np.int64)


def _contains_any(sorted_np, refs_np):
    import numpy as np
    if not len(sorted_np) or not len(refs_np):
        return False
    idx = np.searchsorted(sorted_np, refs_np)
    idx[idx >= len(sorted_np)] = 0
    return bool(np.any(sorted_np[idx] == refs_np))


def _as_array(np_arr):
    out = array("q")
    out.frombytes(np_arr.astype("<i8").tobytes())
    return out


def _in_sorted(arr, x):
    i = bisect.bisect_left(arr, x)
    return i < len(arr) and arr[i] == x


def clip_osm(raw, targets, deadline=None, max_ids=CLIP_MAX_NODE_IDS):
    """Clip one OSM extract (PBF sorted by type then id, as Geofabrik publishes them) to several boxes in five
    streaming passes, without node-location indexes: memory is a few sorted int64 arrays per box (no dense id
    bitmaps, which would need ~1.7 GB for the node id space). `targets`: [{'id', 'bbox' [s, w, n, e], 'out'}], the
    most wanted first. Kept: tagged nodes inside the box (want_node); ways with kept tags touching the box (want_way)
    with ALL their nodes; multipolygons of kept areas touching the box, completed with all member ways and nodes; rail
    route relations, stop areas, bridges and tunnels touching the box, with their members inside the box only.
    The node ids inside the boxes are what costs memory: when the targets of this pass hold more than `max_ids`, the
    last ones are dropped from the pass (postponed: the caller clips them in another pass over the same file); the
    first target always stays. Returns {target id: counts} for the targets clipped (a postponed one is absent)."""
    import numpy as np
    import osmium

    def tick():
        if deadline is not None and time.time() > deadline:
            raise Deferred("deadline during the OSM clip (the raw extract stays for the next run)")

    boxes = [tuple(float(v) for v in t["bbox"]) for t in targets]
    T = list(range(len(targets)))              # the targets still in this pass, most wanted first
    us, uw = min(b[0] for b in boxes), min(b[1] for b in boxes)
    un, ue = max(b[2] for b in boxes), max(b[3] for b in boxes)
    inbox = [array("q") for _ in boxes]
    tagged = [array("q") for _ in boxes]
    last, k = -1, 0
    # pass 1 — nodes: ids inside each box, kept tagged nodes
    for nd in osmium.FileProcessor(raw, osmium.osm.NODE):
        if nd.id <= last:
            raise SourceError("the extract is not sorted by id: cannot be clipped in streaming passes")
        last = nd.id
        k += 1
        if not k & 0xFFFFF:
            tick()
            while len(T) > 1 and sum(len(inbox[i]) for i in T) > max_ids:
                i = T.pop()                    # postponed: another pass over the same file
                inbox[i], tagged[i] = array("q"), array("q")
        loc = nd.location
        if not loc.valid():
            continue
        lat, lon = loc.lat, loc.lon
        if lat < us or lat > un or lon < uw or lon > ue:
            continue
        for i in T:
            s, w, n, e = boxes[i]
            if s <= lat <= n and w <= lon <= e:
                inbox[i].append(nd.id)
                if len(nd.tags) and want_node(nd.tags):
                    tagged[i].append(nd.id)
    while len(T) > 1 and sum(len(inbox[i]) for i in T) > max_ids:
        i = T.pop()
        inbox[i], tagged[i] = array("q"), array("q")
    inbox_np = {i: np.frombuffer(inbox[i], dtype=np.int64) for i in T}     # already sorted (checked above)
    # pass 2 — relations: candidates and their members
    rels = []                      # (id, kind, way members, node members)
    for rel in osmium.FileProcessor(raw, osmium.osm.RELATION):
        if not len(rel.tags):
            continue
        kind = relation_kind(rel.tags)
        if kind is None:
            continue
        ways = array("q", (m.ref for m in rel.members if m.type == "w"))
        nodes = array("q", (m.ref for m in rel.members if m.type == "n"))
        rels.append((rel.id, kind, ways, nodes))
    tick()
    member_ways = _as_array(_sorted_unique(array("q", (w for _, kind, ws, _ in rels if kind == "area" for w in ws))))
    # pass 3 — ways: kept-tag ways touching a box (with all their nodes), area members touching a box
    keep_ways = {i: array("q") for i in T}
    needed = {i: array("q") for i in T}
    touching_members = {i: array("q") for i in T}
    k = 0
    for way in osmium.FileProcessor(raw, osmium.osm.WAY):
        k += 1
        if not k & 0x3FFFF:
            tick()
        wanted = len(way.tags) and want_way(way.tags)
        member = _in_sorted(member_ways, way.id)
        if not wanted and not member:
            continue
        refs = array("q", (r.ref for r in way.nodes))
        refs_np = np.frombuffer(refs, dtype=np.int64)
        for i in T:
            if _contains_any(inbox_np[i], refs_np):
                if wanted:
                    keep_ways[i].append(way.id)
                    needed[i].extend(refs)
                if member:
                    touching_members[i].append(way.id)
    # relations per box
    keep_rels = {i: array("q") for i in T}
    complete = {i: array("q") for i in T}
    for i in T:
        kw = _as_array(_sorted_unique(keep_ways[i]))
        tm = _as_array(_sorted_unique(touching_members[i]))
        for rid, kind, ways, nodes in rels:
            if kind == "area":
                if any(_in_sorted(tm, w) for w in ways):
                    keep_rels[i].append(rid)
                    complete[i].extend(ways)
            elif any(_in_sorted(kw, w) for w in ways) or any(_in_sorted(inbox[i], nd) for nd in nodes):
                keep_rels[i].append(rid)
    del inbox_np, rels, touching_members
    for i in T:                    # the box node sets are not needed any more: free the largest arrays first
        inbox[i] = array("q")
    # pass 4 — the member ways of the kept areas, with their nodes
    complete_sorted = {i: _as_array(_sorted_unique(complete[i])) for i in T}
    complete_any = _as_array(_sorted_unique(array("q", (w for i in T for w in complete_sorted[i]))))
    if len(complete_any):
        k = 0
        for way in osmium.FileProcessor(raw, osmium.osm.WAY):
            k += 1
            if not k & 0x3FFFF:
                tick()
            if not _in_sorted(complete_any, way.id):
                continue
            for i in T:
                if _in_sorted(complete_sorted[i], way.id):
                    keep_ways[i].append(way.id)
                    needed[i].extend(r.ref for r in way.nodes)
    # pass 5 — write: one cursor over the union of the kept ids, then the targets that keep the object
    want = {}
    for i in T:
        nodes = np.union1d(_sorted_unique(needed[i]), _sorted_unique(tagged[i]))
        needed[i] = tagged[i] = None
        want[i] = {"n": _as_array(nodes), "w": _as_array(_sorted_unique(keep_ways[i])),
                   "r": _as_array(_sorted_unique(keep_rels[i]))}
    if len(T) == 1:
        union = want[T[0]]
    else:
        union = {typ: _as_array(np.unique(np.concatenate([np.frombuffer(want[i][typ], dtype=np.int64) for i in T])))
                 for typ in ("n", "w", "r")}
    cursor = {"n": 0, "w": 0, "r": 0}
    counts = {i: {"n": 0, "w": 0, "r": 0} for i in T}
    tmps = {i: targets[i]["out"] + ".tmp.osm.pbf" for i in T}
    for p in tmps.values():
        remove_quietly(p)
    writers = {i: osmium.SimpleWriter(tmps[i], overwrite=True) for i in T}
    try:
        k = 0
        for obj in osmium.FileProcessor(raw):
            k += 1
            if not k & 0xFFFFF:
                tick()
            typ, oid = obj.type_str(), obj.id
            arr = union[typ]
            j, n_arr = cursor[typ], len(arr)
            while j < n_arr and arr[j] < oid:
                j += 1
            cursor[typ] = j
            if j < n_arr and arr[j] == oid:
                for i in T:
                    if _in_sorted(want[i][typ], oid):
                        writers[i].add(obj)
                        counts[i][typ] += 1
    finally:
        for wr in writers.values():
            wr.close()
    out = {}
    for i in T:
        os.replace(tmps[i], targets[i]["out"])
        out[targets[i]["id"]] = {"nodes": counts[i]["n"], "ways": counts[i]["w"], "relations": counts[i]["r"]}
    return out


class ClipLog:
    """<root>/_clip.json: the OSM clip passes of the last runs (the speed of a clip here, in seconds per MB of
    extract), the passes over each extract that did not end, and the extracts given up. Counted by extract id, not by
    raw file, so a count survives a new download of the same extract. A pass that does not end (the deadline, the
    guard's SIGTERM, out of memory), or a run that has no time left for a raw waiting from an earlier run, counts one;
    a pass that ends resets it. After CLIP_MAX_ATTEMPTS the extract is given up: left out of every plan for GIVE_UP_S
    or until the run budget grows (its cities wait or are deferred, never downloaded again in a loop)."""

    def __init__(self):
        doc = read_json(CLIP_FILE, {})
        doc = doc if isinstance(doc, dict) else {}
        rows = doc.get("passes")
        self.passes = [p for p in rows if isinstance(p, dict) and isinstance(p.get("sPerMb"), (int, float))
                       and p["sPerMb"] > 0] if isinstance(rows, list) else []
        cuts, given = doc.get("cuts"), doc.get("givenUp")
        self.cuts = {k: v for k, v in cuts.items() if isinstance(v, dict) and isinstance(v.get("cut"), int)} \
            if isinstance(cuts, dict) else {}
        self.given = {k: v for k, v in given.items() if isinstance(v, dict)} if isinstance(given, dict) else {}

    def save(self):
        now = time.time()
        self.given = {k: v for k, v in self.given.items() if now - (parse_iso(v.get("at") or "") or 0) <= GIVE_UP_S}
        try:
            write_json_atomic(CLIP_FILE, {"passes": self.passes[-4 * CLIP_SPEED_SAMPLES:], "cuts": self.cuts,
                                          "givenUp": self.given})
        except OSError:
            pass

    def s_per_mb(self):
        """Seconds per MB of extract a clip pass takes here: the slowest of the last CLIP_SPEED_SAMPLES passes (a pass
        cut by the deadline counts with the time it had, a lower bound) times CLIP_SPEED_MARGIN; CLIP_S_PER_MB until
        a pass over an extract of at least CLIP_SPEED_MIN_BYTES is recorded."""
        rows = self.passes[-CLIP_SPEED_SAMPLES:]
        return max(r["sPerMb"] for r in rows) * CLIP_SPEED_MARGIN if rows else CLIP_S_PER_MB

    def record(self, fid, size, targets, seconds, ended):
        if size < CLIP_SPEED_MIN_BYTES or seconds <= 0:
            return
        self.passes.append({"at": now_iso(), "extract": fid, "mb": round(size / MB, 1), "targets": targets,
                            "s": round(seconds, 1), "sPerMb": round(seconds / (size / MB), 4), "ended": bool(ended)})
        self.save()

    def cut(self, fid):
        e = self.cuts.get(fid) or {}
        if time.time() - (parse_iso(e.get("at") or "") or 0) > GIVE_UP_S:
            return 0
        return e.get("cut", 0)

    def set_cut(self, fid, n, why=None):
        if n <= 0:
            self.cuts.pop(fid, None)
        else:
            self.cuts[fid] = {"cut": n, "at": now_iso(), **({"why": why} if why else {})}
        self.save()

    def give_up(self, fid, size, run_s, reason):
        self.cuts.pop(fid, None)
        self.given[fid] = {"at": now_iso(), "bytes": size, "runS": run_s, "reason": reason}
        self.save()
        return self.given[fid]

    def given_up(self, run_s=None, now=None):
        """{extract id: entry} of the extracts given up and still left out: younger than GIVE_UP_S, and the run budget
        (when known) not larger than when they were given up."""
        now = time.time() if now is None else now
        out = {}
        for fid, e in self.given.items():
            if now - (parse_iso(e.get("at") or "") or 0) > GIVE_UP_S:
                continue
            if isinstance(run_s, (int, float)) and isinstance(e.get("runS"), (int, float)) and run_s > e["runS"]:
                continue
            out[fid] = e
        return out


def clip_reserve_s(extract_bytes):
    """Time an OSM clip of an extract of this size needs at most here (measured speed, with margin)."""
    return max(CLIP_RESERVE_S, ClipLog().s_per_mb() * extract_bytes / MB)


def osm_cap_for_run(max_download_bytes, run_s):
    """The largest extract a run plans: --max-download-mb, and no larger than what a clip at the measured speed does
    in the run budget less CLIP_OVERHEAD_S (an extract whose clip cannot fit a run would be downloaded for nothing).
    Returns (cap bytes, seconds per MB)."""
    s_per_mb = ClipLog().s_per_mb()
    clip_cap = int(max(0.0, run_s - CLIP_OVERHEAD_S) / s_per_mb * MB) if run_s else int(max_download_bytes)
    return min(int(max_download_bytes), clip_cap), s_per_mb


def fresh_piece(path, max_age_s=14 * 86400):
    """A clip of one extract for one city, made recently enough to be merged with the clips of its other extracts."""
    meta = read_json(path + ".json", None)
    if not os.path.exists(path) or not isinstance(meta, dict):
        return False
    clipped = parse_iso(meta.get("clipped", "")) or 0
    return time.time() - clipped < max_age_s


def merge_osm(pieces, out):
    """One file from several clips (objects present in more than one extract are written once)."""
    import osmium
    tmp = out + ".tmp.osm.pbf"
    remove_quietly(tmp)
    reader = osmium.MergeInputReader()
    for p in pieces:
        reader.add_file(p)
    writer = osmium.SimpleWriter(tmp, overwrite=True)
    try:
        reader.apply(writer, simplify=True)
    finally:
        writer.close()
    os.replace(tmp, out)


def osm_libs():
    try:
        import numpy  # noqa: F401
        import osmium  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------------------------- Geofabrik
def geofabrik_index(http, now=None):
    """Features of the Geofabrik index ({'id', 'parent', 'pbf', 'geometry'}), cached a week in the state folder."""
    path = os.path.join(INDEX_DIR, "geofabrik-index-v1.json")
    now = now or time.time()
    doc = None
    if os.path.exists(path) and now - os.path.getmtime(path) < INDEX_MAX_AGE_S:
        doc = read_json(path, None)
    if not isinstance(doc, dict):
        data = http.get_small(INDEX_URL, INDEX_MAX_BYTES)
        doc = json.loads(data)
        if not isinstance(doc, dict) or not isinstance(doc.get("features"), list):
            raise SourceError("Geofabrik index: unexpected format")
        os.makedirs(INDEX_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    return index_features(doc)


def index_features(doc):
    out = []
    for f in doc.get("features", []):
        p = f.get("properties") or {}
        pbf = (p.get("urls") or {}).get("pbf")
        if p.get("id") and pbf and pbf.startswith(GEOFABRIK) and f.get("geometry"):
            out.append({"id": p["id"], "parent": p.get("parent"), "pbf": pbf, "geometry": f["geometry"],
                        "bbox": geometry_bbox(f["geometry"])})
    return out


def geometry_bbox(geom):
    """[s, w, n, e] of a GeoJSON Polygon / MultiPolygon (None if empty)."""
    polys = [geom.get("coordinates") or []] if geom.get("type") == "Polygon" else (geom.get("coordinates") or [])
    xs, ys = [], []
    for poly in polys:
        for x, y in (poly[0] if poly else []):
            xs.append(x)
            ys.append(y)
    return [min(ys), min(xs), max(ys), max(xs)] if xs else None


def candidate_extracts(feats, clip, points):
    """Index features whose polygon contains at least one of the points (bbox pre-filter first)."""
    s, w, n, e = clip
    out = []
    for f in feats:
        b = f.get("bbox") or geometry_bbox(f["geometry"])
        if not b or b[0] > n or b[2] < s or b[1] > e or b[3] < w:
            continue
        if any(geometry_contains(f["geometry"], x, y) for x, y in points):
            out.append(f)
    return out


DATED_PBF = re.compile(r"-(\d{2})(\d{2})(\d{2})\.osm\.pbf$")


def resolve_extract(http, pbf_url):
    """The dated file behind <region>-latest.osm.pbf (Geofabrik answers 307 to <region>-YYMMDD.osm.pbf): returns
    {'url', 'bytes', 'date'}; the dated file does not change, so a download can resume across days."""
    h = http.head(pbf_url, follow=False)
    url = pbf_url
    if h["status"] in (301, 302, 303, 307, 308) and h.get("location"):
        url = urllib.request.urljoin(pbf_url, h["location"])
        h = http.head(url, follow=True)
        url = h.get("url") or url
    if h["status"] != 200 or not h.get("length"):
        raise SourceError(f"{pbf_url}: HTTP {h['status']}")
    m = DATED_PBF.search(url)
    date = f"20{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None
    return {"url": url, "bytes": h["length"], "date": date, "lastModified": h.get("lastModified")}


def parse_md5(text, filename):
    """'<32 hex>  <name>' (the Geofabrik .md5 format)."""
    m = re.match(r"\s*([0-9a-fA-F]{32})\s+\*?(\S+)", text or "")
    if not m:
        raise SourceError("md5 file: unexpected format")
    if m.group(2) != filename:
        raise SourceError(f"md5 file names {m.group(2)!r}, expected {filename!r}")
    return m.group(1).lower()


def raw_prefix(fid):
    return safe_name(fid) + "--"


def osm_files_on_disk():
    """Names of the extracts in _dl: finished raw files and .part downloads."""
    try:
        names = os.listdir(DL_DIR)
    except FileNotFoundError:
        return []
    return sorted(n for n in names if n.endswith(".osm.pbf") or n.endswith(".osm.pbf.part"))


def transient_bytes():
    """Bytes of the transient files now (_dl and _tiles)."""
    total = 0
    for d in (DL_DIR, TILE_DIR):
        try:
            names = os.listdir(d)
        except FileNotFoundError:
            continue
        for n in names:
            try:
                total += os.path.getsize(os.path.join(d, n))
            except OSError:
                pass
    return total


def downloaded_bytes(fid):
    """Bytes of the extract `fid` already in _dl (a finished raw or a .part): what a plan need not download again."""
    try:
        names = os.listdir(DL_DIR)
    except FileNotFoundError:
        return 0
    have = 0
    for n in names:
        if n.startswith(raw_prefix(fid)) and (n.endswith(".osm.pbf") or n.endswith(".osm.pbf.part")):
            try:
                have = max(have, os.path.getsize(os.path.join(DL_DIR, n)))
            except OSError:
                pass
    return have


class Extracts:
    """The Geofabrik index (a week in cache) and the size of every extract a plan looks at (HEAD of its dated file,
    reused for a week from _index/extract-sizes.json): planning many cities costs no request once the sizes are
    known. Right before a download the extract is resolved again (the dated file and its exact size)."""

    def __init__(self, http):
        self.http = http
        self.feats = None
        self.by_id = {}
        self.fresh = {}                # fid -> resolve_extract() of this run
        doc = read_json(SIZES_FILE, {})
        self.cache = doc.get("extracts", {}) if isinstance(doc, dict) and isinstance(doc.get("extracts"), dict) else {}
        self.dirty = False
        self.given_up = ClipLog().given_up(getattr(http.limits, "run_s", None))   # left out of every plan

    def load(self):
        if self.feats is None:
            self.feats = geofabrik_index(self.http)
            self.by_id = {f["id"]: f for f in self.feats}
        return self.feats

    def resolve(self, fid):
        if fid not in self.fresh:
            info = resolve_extract(self.http, self.by_id[fid]["pbf"])
            self.fresh[fid] = info
            self.cache[fid] = {"bytes": info["bytes"], "url": info["url"], "date": info["date"], "at": round(time.time())}
            self.dirty = True
        return self.fresh[fid]

    def info(self, fid):
        """What is known of `fid` without asking: this run's resolution, else the cached one."""
        return self.fresh.get(fid) or self.cache.get(fid) or {}

    def size(self, fid):
        c = self.cache.get(fid)
        if fid not in self.fresh and isinstance(c, dict) and isinstance(c.get("bytes"), int) and \
                time.time() - (c.get("at") or 0) < SIZES_MAX_AGE_S:
            return c["bytes"]
        try:
            return self.resolve(fid)["bytes"]
        except Deferred:
            raise
        except Exception as ex:  # noqa: BLE001 — an extract that cannot be resolved is not chosen (not cached)
            print(f"  Geofabrik {fid}: {ex}", flush=True)
            return None

    def plan(self, clip, cap, cands=None):
        """plan_cover() for a box: the candidates (computed unless given), their sizes, an extract already (partly)
        downloaded counted for what is left of it; an extract given up (ClipLog) is left out. Returns the plan with
        'candidates' {id: bytes}."""
        pts = bbox_points(clip)
        cands = candidate_extracts(self.feats, clip, pts) if cands is None else cands
        gone = sorted(f["id"] for f in cands if f["id"] in self.given_up)
        cands = [f for f in cands if f["id"] not in self.given_up]
        sizes = {f["id"]: self.size(f["id"]) for f in cands}
        costs = {fid: sz - downloaded_bytes(fid) for fid, sz in sizes.items() if isinstance(sz, int)}
        plan = plan_cover(cands, pts, sizes, cap, costs)
        if plan["ids"] is None and gone:
            plan["reason"] += f" ({', '.join(gone)} left out: its clip did not end within a run here)"
        plan["candidates"] = sizes
        return plan

    def covers(self, fid, clip):
        """The extract's polygon contains the whole box (box_inside)."""
        f = self.by_id.get(fid)
        b = f and f.get("bbox")
        if not b or clip[0] < b[0] or clip[1] < b[1] or clip[2] > b[2] or clip[3] > b[3]:
            return False
        return box_inside(f["geometry"], clip)

    def kept_raws(self):
        """{fid: raw path} of the finished raw extracts waiting in _dl (downloaded and verified, not clipped yet)."""
        by_prefix = {raw_prefix(fid): fid for fid in self.by_id}
        out = {}
        try:
            names = sorted(os.listdir(DL_DIR))
        except FileNotFoundError:
            return out
        for n in names:
            if not n.endswith(".osm.pbf"):
                continue
            fid = by_prefix.get(n.split("--", 1)[0] + "--") if "--" in n else None
            if fid:
                out[fid] = os.path.join(DL_DIR, n)
        return out

    def save(self):
        if self.dirty:
            try:
                write_json_atomic(SIZES_FILE, {"extracts": self.cache})
            except OSError:
                pass
            self.dirty = False


# ---------------------------------------------------------------------------------------------- the run
def version_of(sid, m):
    """The version a source must have: OpenStreetMap's is the extract date it was clipped from (any)."""
    if sid == "osm":
        return m.entry("osm").get("sourceVersion") or SOURCES["osm"]["version"]
    return SOURCES[sid]["version"]


def source_due(m, sid, refresh_days, now=None):
    return needs_run(m.entry(sid), version_of(sid, m), refresh_days, time.time() if now is None else now,
                     m.files_intact(sid))[0]


def source_complete(m, sid):
    """Clipped (or absent: open sea), at the current version, every file there with its recorded size."""
    e = m.entry(sid)
    return e.get("status") in ("done", "absent") and e.get("sourceVersion") == version_of(sid, m) and \
        m.files_intact(sid)


class Job:
    def __init__(self, cities, groups, limits, http, refresh_days, margin_km, plan_only=False, fleet=None,
                 osm_cap=None):
        self.cities = cities
        self.groups = groups
        self.lim = limits
        self.http = http
        self.refresh_days = refresh_days
        self.margin_km = margin_km
        self.plan_only = plan_only
        self.fleet = fleet
        self.osm_cap = int(osm_cap) if osm_cap else limits.cap   # the largest extract a plan may use (osm_cap_for_run)
        self.manifests = fleet.manifests if fleet is not None else \
            {c["id"]: Manifest(c, margin_km=margin_km) for c in cities}
        self.extracts = None
        self.clips = ClipLog()
        self.raws_before = None        # raw extracts in _dl when this run first looked (waiting from an earlier run)
        self.time_gated = set()        # extracts whose raw had no time left for its clip in this run (counted once)
        self.owner_sha = {}            # (path, size, mtime) -> sha256 of an owner file, hashed once per run
        self.notes = []
        self.waiting = {}
        self.plan = {}
        self.fetched_files = 0
        self.touched = set()           # cities whose manifest this run wrote

    # bookkeeping ---------------------------------------------------------------------------------------------
    def due(self, cid, sid):
        refresh = self.refresh_days if sid == "osm" and (self.fleet is None or self.fleet.refreshes(cid)) else 0
        return source_due(self.manifests[cid], sid, refresh)

    @staticmethod
    def version_of(sid, m):
        return version_of(sid, m)

    def co_clip_candidates(self, sid, exclude):
        """--fleet: the admitted cities beyond this run's set that are due for `sid` (a downloaded extract or tile is
        clipped for them too); nothing otherwise. The admission is measured again first (the clips written so far in
        this run count), so a co-clip never starts a city the kept-cap or the disk no longer admits. For every source
        but OpenStreetMap only cities whose OpenStreetMap cover is known (clipped, or planned under the cap) qualify:
        a city deferred later must not hold clips (an OpenStreetMap co-clip needs no plan: the extract covers the
        box)."""
        if self.fleet is None or self.plan_only:
            return []
        self.fleet.readmit()
        return [c for c in self.fleet.horizon if c["id"] not in exclude and self.due(c["id"], sid)
                and (sid == "osm" or self.fleet.osm_known(c["id"]))]

    def expected_bytes(self, cid):
        """Kept bytes expected for a city's clips (--fleet: the measured density; otherwise the default)."""
        if self.fleet is not None:
            return self.fleet.expected(cid)
        return int(DEFAULT_BYTES_PER_KM2 * box_area_km2(self.manifests[cid].clip))

    def fit_disk(self, fid, chunk, raw_bytes):
        """The first targets of a clip pass whose clips pass the disk gate (the guard's start threshold plus twice what
        the pass may write: each city's expected size, at most the extract's): fewer targets on a tight disk, none
        (Deferred, the raw stays) when even the first does not fit."""
        while True:
            est = sum(min(raw_bytes, self.expected_bytes(t["id"])) for t in chunk)
            ok, why = self.lim.disk_gate(est)
            if ok:
                return chunk
            if len(chunk) == 1:
                raise Deferred(f"osm {fid}: no room for the clip: {why}")
            chunk = chunk[:len(chunk) // 2]

    def osm_retry_holds(self):
        """Extracts whose raw stays for a city whose clip failed and that waits for its retry (the back-off of
        needs_run): not deleted as unused before the retry. The clean-up's one-day rule still bounds it."""
        out = set()
        for cid, m in self.manifests.items():
            e = m.entry("osm")
            if e.get("status") == "error" and isinstance(e.get("extract"), str) and not self.due(cid, "osm"):
                out.add(e["extract"])
        return out

    def owner_sha256(self, path):
        st = os.stat(path)
        key = (path, st.st_size, st.st_mtime)
        if key not in self.owner_sha:
            self.owner_sha[key] = file_digests(path)["sha256"]
        return self.owner_sha[key]

    def wait(self, cid, sid, reason):
        self.waiting.setdefault(reason[:160], []).append(f"{cid}/{sid}")
        if self.plan_only:
            return
        m = self.manifests[cid]
        e = dict(m.entry(sid))
        if e.get("status") not in ("done", "absent"):
            e.update({"status": "waiting", "reason": reason, "lastAttempt": now_iso()})
            m.set(sid, e)
            m.save()
            self.touched.add(cid)

    def fail(self, cid, sid, ex, **extra):
        """Recorded as an error and retried later, with a longer wait after each consecutive failure (needs_run): a
        failure that repeats (a clip out of memory, a file that cannot be read) costs a retry every 72 h, not every run.
        A success (done) starts the count again. `extra`: e.g. the extract whose clip failed (its raw is kept for the
        retry: osm_retry_holds)."""
        m = self.manifests[cid]
        e = dict(m.entry(sid))
        n = e.get("failures")
        e.update({"status": "error", "error": f"{type(ex).__name__}: {ex}"[:400], "lastAttempt": now_iso(),
                  "failures": (n if isinstance(n, int) and n > 0 else 0) + 1, **extra})
        m.set(sid, e)
        m.save()
        self.touched.add(cid)
        print(f"  ERROR {cid}/{sid}: {e['error']}", flush=True)

    def done(self, cid, sid, files, inputs, extra=None, status="done"):
        m = self.manifests[cid]
        e = {"status": status, "sourceVersion": (extra or {}).pop("sourceVersion", None) or SOURCES[sid]["version"],
             "fetched": now_iso(), "files": files, "inputs": inputs,
             "urlPattern": SOURCES[sid]["urlPattern"]}
        e.update(extra or {})
        m.set(sid, e)
        m.save()
        self.touched.add(cid)
        self.fetched_files += len(files)

    def charge_window(self, what):
        def charge(est):
            est += WINDOW_HEADER_BYTES
            if est > self.lim.left():
                raise Deferred(f"{what}: window of up to {est / MB:.1f} MB, {max(0, self.lim.left()) / MB:.1f} MB of "
                               "network budget left" + self.lim.budget_note())
            ok, why = self.lim.disk_gate(est)
            if not ok:
                raise Deferred(f"{what}: {why}")
            self.lim.check_time(what)
            self.lim.charge(est)
        return charge

    # windows over HTTP ---------------------------------------------------------------------------------------
    def confirmed_absent(self, url):
        """True only when the server itself says the file does not exist (HEAD 404 or 410; S3 answers 404 for a
        missing GLO-30 ocean tile). GDAL reports every failed open over /vsicurl the same way ("does not exist in the
        file system"): a timeout, a reset, a 403 or a 5xx after its own retries. An absence is recorded for good (it
        is never fetched again), so anything short of a 404 stays an error and is retried. A local path: missing."""
        if not re.match(r"https?://", url):
            return not os.path.exists(url)
        try:
            h = self.http.head(url)
        except Deferred:
            raise
        except Exception:  # noqa: BLE001 — the server could not say: not confirmed
            return False
        return h["status"] in (404, 410)

    def run_windows(self, sid, tiles_of, file_of, reader):
        """A window source: per city, every tile the box touches is read by window and written as one clip."""
        for c in self.cities:
            cid = c["id"]
            if not self.due(cid, sid):
                continue
            m = self.manifests[cid]
            if self.plan_only:
                self.plan.setdefault(cid, {})[sid] = {"tiles": [t[0] for t in tiles_of(m.clip)], "method": SOURCES[sid]["method"]}
                continue
            if not raster_libs():
                self.wait(cid, sid, "numpy/rasterio not installed in this interpreter")
                continue
            try:
                files, inputs, est = [], [], 0
                for name, url in tiles_of(m.clip):
                    out = os.path.join(m.dir, file_of(name))
                    os.makedirs(m.dir, exist_ok=True)
                    try:
                        info = reader(url, m.clip, out, self.charge_window(f"{cid}/{sid} {name}"))
                    except Deferred:
                        raise
                    except Exception as ex:  # noqa: BLE001
                        if _is_not_found(ex) and self.confirmed_absent(url):
                            inputs.append({"url": url, "status": "absent (no tile: open sea or outside coverage)"})
                            continue
                        raise          # an outage is an error (retried), never an absence (kept for good)
                    if info is None:
                        inputs.append({"url": url, "status": "does not cover the box"})
                        continue
                    est += info["netBytesMax"]
                    inputs.append({"url": url, "window": info["window"], "netBytesMax": info["netBytesMax"]})
                    files.append(file_entry(out, tile=name, shape=info["shape"]))
                self.done(cid, sid, files, inputs, {"netBytesMax": est}, status="done" if files else "absent")
                print(f"  {cid}/{sid}: {len(files)} clip(s), {sum(f['bytes'] for f in files) / 1e6:.2f} MB kept, "
                      f"≤ {est / MB:.1f} MB read", flush=True)
            except Deferred as ex:
                self.wait(cid, sid, str(ex))
                if "deadline" in str(ex):
                    return
            except Exception as ex:  # noqa: BLE001
                self.fail(cid, sid, ex)

    def run_vs30(self):
        def tiles_of(clip):
            return [("v1", VS30_URL)]
        self.run_windows("vs30", tiles_of, lambda name: "vs30_global_v1.tif",
                         lambda url, clip, out, charge: clip_vs30(clip, out, url, charge))

    def run_gebco(self):
        self.run_windows("gebco", gebco_tiles, lambda name: f"gebco_2026_{name}.tif",
                         lambda url, clip, out, charge: clip_raster("/vsicurl/" + url, clip, out, charge))

    def run_glo30(self):
        self.run_windows("glo30_dem", lambda clip: [(n, d) for n, d, _ in glo30_tiles(clip)],
                         lambda name: f"glo30_dem_{name}.tif",
                         lambda url, clip, out, charge: clip_raster("/vsicurl/" + url, clip, out, charge))
        self.run_windows("glo30_wbm", lambda clip: [(n, w) for n, _, w in glo30_tiles(clip)],
                         lambda name: f"glo30_wbm_{name}.tif",
                         lambda url, clip, out, charge: clip_raster("/vsicurl/" + url, clip, out, charge))

    def run_worldcover(self):
        self.run_windows("worldcover", worldcover_tiles, lambda name: f"worldcover_{name}.tif",
                         lambda url, clip, out, charge: clip_raster("/vsicurl/" + url, clip, out, charge))

    def run_pelletier(self):
        folder = os.path.join(OWNER_DIR, "pelletier")
        files = sorted(f for f in os.listdir(folder) if f.lower().endswith(".tif")) if os.path.isdir(folder) else []
        # --fleet: once the owner's files are there they are clipped (locally) for the run's cities and, a bounded
        # number per run, for the admitted cities beyond them; each owner file is hashed once per run
        targets = list(self.cities)
        if self.fleet is not None and files and not self.plan_only:
            targets += self.co_clip_candidates("pelletier", {c["id"] for c in self.cities})[:PELLETIER_CO_CLIPS]
        for c in targets:
            cid = c["id"]
            if not self.due(cid, "pelletier"):
                continue
            m = self.manifests[cid]
            if not files:
                if self.plan_only:
                    self.plan.setdefault(cid, {})["pelletier"] = {"status": "needs_owner"}
                    continue
                e = {"status": "needs_owner", "reason": SOURCES["pelletier"]["note"],
                     "datasetId": SOURCES["pelletier"]["datasetId"], "lastAttempt": now_iso()}
                m.set("pelletier", e)
                m.save()
                continue
            if self.plan_only or not raster_libs():
                continue
            try:
                self.lim.check_time(f"{cid}/pelletier")
            except Deferred as ex:
                self.notes.append(str(ex))
                return
            try:
                out_files, inputs = [], []
                for f in files:
                    src = os.path.join(folder, f)
                    out = os.path.join(m.dir, "pelletier_" + safe_name(f))
                    os.makedirs(m.dir, exist_ok=True)
                    info = clip_raster(src, m.clip, out)
                    if info:
                        out_files.append(file_entry(out, shape=info["shape"]))
                        inputs.append({"file": f, "sha256": self.owner_sha256(src), "window": info["window"]})
                self.done(cid, "pelletier", out_files, inputs)
            except Exception as ex:  # noqa: BLE001
                self.fail(cid, "pelletier", ex)

    # GHSL tiles ----------------------------------------------------------------------------------------------
    def _partial(self, cid, sid, tid):
        """Record of one tile's clip for a city whose other tile(s) are still to come (a city across two tiles)."""
        return os.path.join(self.manifests[cid].dir, "_partial", f"{FILE_PREFIX[sid]}_{tid}.json")

    def run_ghsl(self):
        tiles = load_ghsl_tiles()
        for sid in ("ghsl_built_s_2020", "ghsl_built_s_1975", "ghsl_built_h"):
            pending = [c for c in self.cities if self.due(c["id"], sid)]
            by_tile = {}
            for c in pending:
                for tid in ghsl_tiles_for_bbox(tiles, self.manifests[c["id"]].clip):
                    by_tile.setdefault(tid, []).append(c["id"])
            if self.plan_only:
                for tid, cids in sorted(by_tile.items()):
                    url = ghsl_tile_url(sid, tid)
                    h = self.http.head(url)
                    for cid in cids:
                        self.plan.setdefault(cid, {}).setdefault(sid, {"tiles": []})
                        self.plan[cid][sid]["tiles"].append(tid)
                    self.plan.setdefault("_downloads", []).append({"source": sid, "tile": tid, "url": url,
                                                                    "bytes": h.get("length"), "cities": cids})
                continue
            if not raster_libs():
                for c in pending:
                    self.wait(c["id"], sid, "numpy/rasterio not installed in this interpreter")
                continue
            # --fleet: a tile downloaded for this run's cities is clipped for every admitted city it touches as well
            # (their other tiles wait for their own turn: a partial clip is kept)
            co = set()
            for c in self.co_clip_candidates(sid, {c["id"] for c in pending}):
                tids = [t for t in ghsl_tiles_for_bbox(tiles, self.manifests[c["id"]].clip) if t in by_tile]
                if tids:
                    co.add(c["id"])
                    pending.append(c)
                    for t in tids:
                        by_tile[t].append(c["id"])
            clips = {c["id"]: {} for c in pending}          # cid -> tid -> (file entry, input) or None
            stop = False
            for tid in sorted(by_tile, key=lambda t: (-len(by_tile[t]), t)):
                if stop:
                    break
                url = ghsl_tile_url(sid, tid)
                zpath = os.path.join(TILE_DIR, f"{SOURCES[sid]['product'][1]}_V1_0_{tid}.zip")
                for cid in by_tile[tid]:                     # clips made by an earlier, interrupted run
                    done_before = read_json(self._partial(cid, sid, tid), None)
                    out = os.path.join(self.manifests[cid].dir, f"{FILE_PREFIX[sid]}_{tid}.tif")
                    if isinstance(done_before, dict) and os.path.exists(out) and \
                            file_digests(out)["sha256"] == done_before.get("file", {}).get("sha256"):
                        clips[cid][tid] = (done_before["file"], done_before["input"])
                todo = [cid for cid in by_tile[tid] if tid not in clips[cid]]
                if not todo:
                    continue
                try:
                    if os.path.exists(zpath):
                        os.utime(zpath, None)
                        got = read_json(zpath + ".json", None) or {"url": url, "bytes": os.path.getsize(zpath),
                                                                  "sha256": file_digests(zpath)["sha256"]}
                    else:
                        h = self.http.head(url)
                        if h["status"] == 404:
                            for cid in by_tile[tid]:
                                clips[cid][tid] = None
                            continue
                        if h["status"] != 200:
                            raise SourceError(f"{url}: HTTP {h['status']}")
                        prune_tile_cache(keep=set(), limit=max(0, TILE_CACHE_MAX_BYTES - (h["length"] or 0)))
                        got = download(self.http, url, zpath, h["length"], validate=check_zip)
                        got["lastModified"] = h.get("lastModified")
                        write_json_atomic(zpath + ".json", {k: v for k, v in got.items() if k != "downloadedNow"})
                        print(f"  {sid} {tid}: {got['bytes'] / 1e6:.0f} MB downloaded and checked", flush=True)
                    member = _zip_member(zpath)
                    for cid in todo:
                        m = self.manifests[cid]
                        out = os.path.join(m.dir, f"{FILE_PREFIX[sid]}_{tid}.tif")
                        os.makedirs(m.dir, exist_ok=True)
                        info = clip_raster(member, m.clip, out)
                        if info is None:
                            clips[cid][tid] = None
                            continue
                        clips[cid][tid] = (file_entry(out, tile=tid, shape=info["shape"]),
                                           {"url": url, "bytes": got["bytes"], "sha256": got["sha256"],
                                            "zipCrcChecked": True, "lastModified": got.get("lastModified"),
                                            "window": info["window"]})
                        write_json_atomic(self._partial(cid, sid, tid), {"file": clips[cid][tid][0],
                                                                        "input": clips[cid][tid][1]})
                    remove_quietly(zpath, zpath + ".json")      # every city of this tile is clipped: keep nothing
                except Deferred as ex:
                    for cid in todo:
                        if cid not in co:                    # a city clipped along waits for its own turn
                            self.wait(cid, sid, str(ex))
                    if "deadline" in str(ex):
                        stop = True
                except Exception as ex:  # noqa: BLE001
                    for cid in todo:
                        if cid not in co:
                            self.fail(cid, sid, ex)
                        clips[cid]["_error"] = True
            for c in pending:
                cid = c["id"]
                need = ghsl_tiles_for_bbox(tiles, self.manifests[cid].clip)
                have = clips[cid]
                if have.get("_error") or any(t not in have for t in need):
                    continue
                files = [have[t][0] for t in need if have[t]]
                inputs = [have[t][1] if have[t] else {"url": ghsl_tile_url(sid, t), "status": "absent (ocean tile)"}
                          for t in need]
                self.done(cid, sid, files, inputs, status="done" if files else "absent")
                for t in need:
                    remove_quietly(self._partial(cid, sid, t))
                print(f"  {cid}/{sid}: {len(files)} clip(s), {sum(f['bytes'] for f in files) / 1e6:.2f} MB kept", flush=True)
        if not self.plan_only:
            keep = set()
            for sid in ("ghsl_built_s_2020", "ghsl_built_s_1975", "ghsl_built_h"):
                for c in (self.fleet.horizon if self.fleet is not None else self.cities):
                    if self.due(c["id"], sid):
                        for tid in ghsl_tiles_for_bbox(tiles, self.manifests[c["id"]].clip):
                            keep.add(f"{SOURCES[sid]['product'][1]}_V1_0_{tid}.zip")
            prune_tile_cache(keep=keep, limit=0)

    # OpenStreetMap -------------------------------------------------------------------------------------------
    def run_osm(self, kept_only=False):
        """OpenStreetMap: the cheapest Geofabrik cover of every due city; each extract downloaded once and clipped for
        every city it serves, CLIP_MAX_TARGETS at most per pass over the file (--fleet: also every admitted city it
        covers entirely, and a download may advance across runs); the pieces of a city covered by several extracts
        merged. `kept_only` (--fleet, first thing in a run): only the raw extracts already downloaded and waiting for
        their clip."""
        pending = [c for c in self.cities if self.due(c["id"], "osm")]
        on_disk = osm_files_on_disk()
        if self.raws_before is None:
            self.raws_before = {n for n in on_disk if n.endswith(".osm.pbf")}
        has_raw = self.fleet is not None and not self.plan_only and any(n.endswith(".osm.pbf") for n in on_disk)
        if (kept_only and not has_raw) or (not pending and not has_raw):
            return
        if not self.plan_only and not osm_libs():
            for c in pending:
                self.wait(c["id"], "osm", "pyosmium (osmium) or numpy not installed in this interpreter")
            return
        ex = self.extracts = self.extracts or Extracts(self.http)
        try:
            feats = ex.load()
        except Deferred as e:
            for c in pending:
                self.wait(c["id"], "osm", str(e))
            return
        except Exception as e:  # noqa: BLE001
            for c in pending:
                self.fail(c["id"], "osm", e)
            return
        kept = ex.kept_raws() if has_raw else {}
        plans, cand_ids, sizes = {}, {}, {}
        for c in pending:
            cid = c["id"]
            m = self.manifests[cid]
            cands = candidate_extracts(feats, m.clip, bbox_points(m.clip))
            cand_ids[cid] = [f["id"] for f in cands]
            try:
                plan = ex.plan(m.clip, self.osm_cap, cands)
            except Deferred as e:
                self.wait(cid, "osm", str(e))
                continue
            sizes.update({k: v for k, v in plan["candidates"].items() if isinstance(v, int)})
            if plan["ids"] is None:
                unknown = [k for k, v in plan["candidates"].items() if v is None]
                if self.fleet is not None and not self.plan_only and not unknown:
                    self.fleet.defer(cid, "OpenStreetMap: " + plan["reason"])
                self.wait(cid, "osm", plan["reason"] + (f" (size unknown: {', '.join(unknown)})" if unknown else ""))
                if self.plan_only:
                    self.plan.setdefault(cid, {})["osm"] = {"extracts": None, "reason": plan["reason"]}
                continue
            plans[cid] = plan["ids"]
            if self.plan_only:
                self.plan.setdefault(cid, {})["osm"] = {
                    "extracts": [{"id": i, "url": ex.info(i).get("url"), "bytes": sizes.get(i),
                                  "date": ex.info(i).get("date")} for i in plan["ids"]],
                    "bytes": plan["bytes"], "candidates": plan["candidates"]}
        ex.save()
        if self.plan_only:
            return
        by_extract = {}
        for c in pending:
            for fid in plans.get(c["id"], []):
                by_extract.setdefault(fid, []).append(c["id"])
        for fid in kept:
            by_extract.setdefault(fid, [])
        holds = self.osm_retry_holds() if kept else set()
        # a raw waiting for its clip first, then a download under way (its .part), then the extracts serving most cities
        order = sorted(by_extract, key=lambda f: (f not in kept, downloaded_bytes(f) == 0, -len(by_extract[f]),
                                                  sizes.get(f) or ex.info(f).get("bytes") or 0, f))
        if kept_only:
            order = [f for f in order if f in kept]
        pieces_dir = lambda cid: os.path.join(self.manifests[cid].dir, "_osm_pieces")  # noqa: E731
        piece = lambda cid, fid: os.path.join(pieces_dir(cid), safe_name(fid) + ".osm.pbf")  # noqa: E731
        active = {c["id"] for c in self.cities}
        current = set()
        clips = self.clips
        for fid in order:
            cids = [cid for cid in by_extract[fid] if not fresh_piece(piece(cid, fid))]
            extra = []
            for c in self.co_clip_candidates("osm", active | set(plans)):
                if ex.covers(fid, self.manifests[c["id"]].clip):
                    plans[c["id"]] = [fid]               # merged below once its piece is there
                    if not fresh_piece(piece(c["id"], fid)):
                        extra.append(c["id"])
            targets = cids + extra
            if not targets:
                # a raw nobody needs any more; one whose clip failed stays for the retry of its cities (back-off)
                if fid in kept and fid not in holds:
                    remove_quietly(kept.pop(fid))
                continue
            if extra:
                print(f"  osm {fid}: also clipped for {len(extra)} admitted cit{'y' if len(extra) == 1 else 'ies'} it "
                      f"covers: {', '.join(extra)}", flush=True)
            remaining = list(targets)
            # The raw extract is deleted once it is clipped for every target, and by download() when it fails its own
            # checks (size, md5). Anything else keeps the verified file for the next run, which reuses it instead of
            # downloading it again: the deadline, SIGTERM (the guard's sentinel, a deploy restart: SystemExit, which no
            # handler here catches), a 429 on the .md5, a clip that fails (out of memory). The clean-up below bounds
            # how long; ClipLog gives the extract up when its clip never ends. The cities clipped along (`extra`) get
            # no waiting or error entry: they wait for the next pass over the file, or for their own turn.
            try:
                self.lim.check_time(f"osm {fid}")
                latest = ex.resolve(fid)
                info = self.unfinished_download(fid, latest["url"]) or latest
                fname = info["url"].rsplit("/", 1)[-1]
                raw = os.path.join(DL_DIR, raw_prefix(fid) + fname)
                current.add(os.path.basename(raw))
                if not os.path.exists(raw):
                    if self.fleet is not None:
                        # one extract on disk at a time (the transient ceiling of the kept-cap's disk check)
                        other = next((n for n in osm_files_on_disk() if not n.startswith(raw_prefix(fid))), None)
                        if other and other.endswith(".part"):
                            raise Deferred(f"osm {fid}: {other[:-len('.part')]} is still being downloaded: one "
                                           "extract on disk at a time")
                        if other:
                            raise Deferred(f"osm {fid}: {other} waits for its clip: no other extract is downloaded "
                                           "meanwhile")
                    elif self.lim.time_left() < clip_reserve_s(info["bytes"]):
                        raise Deferred(f"osm {fid}: too little time left in this run to download and clip "
                                       f"{info['bytes'] / MB:.0f} MB (next run)")
                md5 = parse_md5(self.http.get_small(info["url"] + ".md5", SMALL_MAX_BYTES).decode("ascii", "replace"), fname)
                got = download(self.http, info["url"], raw, info["bytes"], md5=md5, partial_ok=self.fleet is not None)
                try:
                    os.utime(raw, None)                  # in use: the clean-up's age rules count from now
                except OSError:
                    pass
                if self.fleet is not None:
                    kept[fid] = raw
                print(f"  osm {fid}: {got['bytes'] / 1e6:.0f} MB downloaded ({got['downloadedNow'] / 1e6:.0f} MB now), "
                      f"md5 verified; clipping for {', '.join(targets)}", flush=True)
                while remaining:
                    # a pass that did not end (deadline, the guard's SIGTERM, out of memory) counts, and so does a run
                    # with no time left for a raw that waited from an earlier one: the next pass takes half the
                    # cities, and after CLIP_MAX_ATTEMPTS the extract is given up (ClipLog: no new download loop)
                    cut = clips.cut(fid)
                    if cut >= CLIP_MAX_ATTEMPTS:
                        remove_quietly(raw)
                        kept.pop(fid, None)
                        why = (f"its clip did not end {cut} times ({info['bytes'] / MB:.0f} MB at about "
                               f"{clips.s_per_mb():.1f} s/MB: cut at the end of a run, stopped by the guard, out of "
                               "memory, or no time left for it)")
                        ex.given_up[fid] = clips.give_up(fid, info["bytes"], self.lim.run_s, why)
                        raise GivenUp(f"osm {fid}: given up, {why}; the raw extract is removed and {fid} is left out of "
                                      f"the plans for {GIVE_UP_S // 86400} days or until the run budget grows")
                    if self.lim.time_left() < clip_reserve_s(info["bytes"]):
                        if os.path.basename(raw) in self.raws_before and fid not in self.time_gated:
                            self.time_gated.add(fid)
                            clips.set_cut(fid, cut + 1, "too little time left for the clip in a run")
                            continue
                        raise Deferred(f"osm {fid}: downloaded; too little time left to clip it in this run (next run)")
                    chunk = []
                    for cid in remaining[:max(1, CLIP_MAX_TARGETS >> cut)]:
                        os.makedirs(pieces_dir(cid), exist_ok=True)
                        chunk.append({"id": cid, "bbox": self.manifests[cid].clip, "out": piece(cid, fid)})
                    chunk = self.fit_disk(fid, chunk, info["bytes"])
                    clips.set_cut(fid, cut + 1, "a pass did not end")
                    t0 = time.time()
                    try:
                        counts = clip_osm(raw, chunk, deadline=self.lim.deadline)
                    except Deferred:
                        clips.record(fid, info["bytes"], len(chunk), time.time() - t0, ended=False)
                        raise
                    clips.record(fid, info["bytes"], len(chunk), time.time() - t0, ended=True)
                    clips.set_cut(fid, 0)
                    print(f"  osm {fid}: clipped in {time.time() - t0:.0f} s: {counts}", flush=True)
                    for t in chunk:
                        if t["id"] in counts:
                            write_json_atomic(t["out"] + ".json", {
                                "extract": fid, "url": info["url"], "bytes": got["bytes"], "md5": got["md5"],
                                "md5Verified": True, "sha256": got["sha256"], "date": info["date"],
                                "lastModified": info.get("lastModified"), "counts": counts[t["id"]],
                                "clipped": now_iso()})
                    postponed = [t["id"] for t in chunk if t["id"] not in counts]
                    if postponed:
                        print(f"  osm {fid}: postponed to another pass (memory): {', '.join(postponed)}", flush=True)
                    remaining = [cid for cid in remaining if cid not in counts]
                remove_quietly(raw)                     # clipped for every target: the raw extract is not kept
                kept.pop(fid, None)
            except Deferred as e:
                for cid in remaining:
                    if cid not in extra:
                        self.wait(cid, "osm", str(e))
                if "deadline" in str(e):
                    break
            except Exception as e:  # noqa: BLE001
                for cid in remaining:
                    if cid not in extra:
                        self.fail(cid, "osm", e, extract=fid)
        # transient files no unfinished city needs any more: extracts of no such city, parts idle for a week, raw
        # extracts not used for a day. An unfinished city is a pending one (every candidate extract, even when its
        # planning failed in this run: a 429 on a HEAD must not cost a half-downloaded extract) or one whose last
        # attempt failed (waiting for its retry, its raw extract kept); --fleet: also a raw extract still waiting for
        # its clip, or kept for the retry of a failed clip (a day at most: then it is downloaded again).
        if os.path.isdir(DL_DIR) and not kept_only:
            protect = set(by_extract) | set(kept)
            for c in self.cities:
                cid = c["id"]
                if cid in cand_ids:
                    protect.update(cand_ids[cid])
                elif self.manifests[cid].entry("osm").get("status") not in ("done", "absent"):
                    clip = self.manifests[cid].clip
                    protect.update(f["id"] for f in candidate_extracts(feats, clip, bbox_points(clip)))
            active_prefixes = tuple(raw_prefix(f) for f in protect)
            for name in os.listdir(DL_DIR):
                path = os.path.join(DL_DIR, name)
                if name.endswith(".clip.json"):           # pass counts of an earlier version: ClipLog keeps them now
                    remove_quietly(path)
                    continue
                age = time.time() - os.path.getmtime(path)
                raw_done = name.endswith(".osm.pbf")
                if not name.startswith(active_prefixes) or age > 7 * 86400 or \
                        (raw_done and age > 86400 and name not in current):
                    remove_quietly(path)
        # cities whose pieces are all there: merge, record, drop the pieces
        for cid, ids in plans.items():
            pd = pieces_dir(cid)
            pieces = [piece(cid, fid) for fid in ids]
            if not all(os.path.exists(p) for p in pieces):
                continue
            m = self.manifests[cid]
            out = os.path.join(m.dir, "osm.osm.pbf")
            try:
                metas = [read_json(p + ".json", {}) for p in pieces]
                if len(pieces) == 1:
                    os.replace(pieces[0], out)
                else:
                    merge_osm(pieces, out)
                dates = sorted({x.get("date") or "?" for x in metas})
                inputs = [{"extract": x.get("extract"), "url": x.get("url"), "bytes": x.get("bytes"), "md5": x.get("md5"),
                           "md5Verified": x.get("md5Verified"), "sha256": x.get("sha256"), "date": x.get("date"),
                           "counts": x.get("counts")} for x in metas]
                self.done(cid, "osm", [file_entry(out, osmDate=dates[-1])], inputs,
                          {"sourceVersion": "geofabrik " + "+".join(dates), "osmDates": dates,
                           "tagsKept": {"nodes": [NODE_KEYS, {k: sorted(v) for k, v in NODE_VALUES.items()}],
                                        "ways": [WAY_KEYS, {k: sorted(v) for k, v in WAY_VALUES.items()}],
                                        "areaRelations": [AREA_REL_KEYS, {k: sorted(v) for k, v in AREA_REL_VALUES.items()}],
                                        "railRoutes": sorted(RAIL_ROUTES)}})
                shutil.rmtree(pd, ignore_errors=True)
                print(f"  {cid}/osm: {os.path.getsize(out) / 1e6:.1f} MB kept ({len(pieces)} extract(s))", flush=True)
            except Exception as e:  # noqa: BLE001
                self.fail(cid, "osm", e)

    def unfinished_download(self, fid, latest_url):
        """An extract download of an earlier run (a finished raw file kept because its clip was cut, or a .part) that
        the server still serves unchanged: Geofabrik keeps its dated files for days, so the work goes on across a
        date change instead of starting over. Returns {'url', 'bytes', 'date'} or None."""
        if not os.path.isdir(DL_DIR):
            return None
        prefix = safe_name(fid) + "--"
        folder = latest_url.rsplit("/", 1)[0]
        for name in sorted(os.listdir(DL_DIR), reverse=True):
            if not name.startswith(prefix):
                continue
            fname = name[len(prefix):]
            if fname.endswith(".part"):
                fname = fname[:-len(".part")]
            if not DATED_PBF.search(fname) or folder + "/" + fname == latest_url:
                continue
            have = os.path.getsize(os.path.join(DL_DIR, name))
            try:
                h = self.http.head(folder + "/" + fname)
            except Exception:  # noqa: BLE001
                return None
            if h["status"] == 200 and isinstance(h.get("length"), int) and h["length"] >= have:
                m = DATED_PBF.search(fname)
                return {"url": folder + "/" + fname, "bytes": h["length"],
                        "date": f"20{m.group(1)}-{m.group(2)}-{m.group(3)}", "lastModified": h.get("lastModified")}
        return None

    # all -----------------------------------------------------------------------------------------------------
    def run(self):
        steps = {"vs30": self.run_vs30, "gebco": self.run_gebco, "glo30": self.run_glo30,
                 "worldcover": self.run_worldcover, "pelletier": self.run_pelletier, "ghsl": self.run_ghsl,
                 "osm": self.run_osm}
        import contextlib
        env = contextlib.nullcontext()
        try:
            import rasterio
            env = rasterio.Env(**GDAL_ENV)
        except Exception:  # noqa: BLE001 — without rasterio the raster sources wait (raster_libs)
            pass
        with env:
            if self.fleet is not None and "osm" in self.groups and not self.plan_only:
                # a raw extract downloaded by an earlier run and not clipped yet goes first: the whole run is there
                # for its clip, and no other extract is downloaded while it waits
                self.run_osm(kept_only=True)
                self.cities = [c for c in self.cities if not self.fleet.is_deferred(c["id"])]
            for g in GROUPS:
                if g not in self.groups:
                    continue
                if self.lim.time_left() <= 0 and not self.plan_only:
                    self.notes.append(f"deadline before {g}")
                    break
                print(f"== {g}", file=sys.stderr if self.plan_only else sys.stdout, flush=True)
                steps[g]()


# ---------------------------------------------------------------------------------------------- the fleet
def fleet_queue(pinned_path, priority_path=None, top_path=None):
    """The cities of --fleet, in order: the pinned ones (their own boxes), the validation cities of the priority
    list, then cities_top1000.json by rank, each once. Returns (queue, problems); every entry is {'id', 'name',
    'bbox', 'rank', 'tier': 'pinned' | 'priority' | 'rank'} (+ 'reasons' for the priority ones)."""
    priority_path, top_path = priority_path or FLEET_PRIORITY, top_path or FLEET_TOP
    top = read_json(top_path, None)
    rows = top.get("cities") if isinstance(top, dict) else None
    if not isinstance(rows, list):
        raise SystemExit(f"{top_path}: no 'cities' list")
    by_id = {c["id"]: {"id": c["id"], "name": c.get("name", c["id"]), "bbox": c["bbox"], "rank": c.get("rank")}
             for c in rows if isinstance(c, dict) and c.get("id") and isinstance(c.get("bbox"), list)
             and len(c["bbox"]) == 4}
    queue, seen, problems = [], set(), []

    def add(c, tier, **extra):
        if c["id"] not in seen:
            seen.add(c["id"])
            queue.append(dict(c, tier=tier, **extra))

    for c in load_cities(pinned_path, None):
        add(dict(c, rank=by_id.get(c["id"], {}).get("rank")), "pinned")
    pri = read_json(priority_path, None)
    prows = pri.get("cities") if isinstance(pri, dict) else None
    if not isinstance(prows, list):
        problems.append(f"{os.path.basename(priority_path)}: no 'cities' list, no priority")
        prows = []
    for row in prows:
        cid = row.get("id") if isinstance(row, dict) else row
        if cid not in by_id:
            problems.append(f"priority city {cid!r} is not in {os.path.basename(top_path)}: skipped")
            continue
        reasons = row.get("reasons") if isinstance(row, dict) and isinstance(row.get("reasons"), list) else None
        add(by_id[cid], "priority", **({"reasons": reasons} if reasons else {}))
    for c in sorted(by_id.values(), key=lambda c: (c["rank"] if isinstance(c["rank"], int) else 10 ** 9, c["id"])):
        add(c, "rank")
    return queue, problems


class Fleet:
    """--fleet: the queue, how far the kept-cap and the disk admit it, the deferred cities and the coverage manifest.

    Admission: every city covered, every pinned city and every city already started (it holds clips or a manifest:
    finishing it is cheaper than leaving its files behind) is admitted; the cities not started yet are admitted in
    queue order while the bytes kept now plus what every admitted city not covered yet still needs fit the kept-cap,
    and while that growth leaves the disk DISK_RESERVE_GB above the guard's start threshold with the transient files
    at their ceiling (one extract at the cap + the GHSL tile cache). From the first city that does not fit, no new
    city is started (`cap_note` says why). What a city needs is its clip box area times the kept bytes per km² of the
    covered cities (DEFAULT_BYTES_PER_KM2 until MEASURED_MIN_CITIES beyond the pinned ones are covered): the queue's
    boxes are 2-3 times the pinned ones, so a flat average of those would admit far too many. The admission is measured
    again before every co-clip (Job.co_clip_candidates). A downloaded extract or tile is clipped for every admitted
    city it serves; a run works on the pinned cities and on --max-active admitted cities not covered yet that have a
    source due now: the validation cities before the others, and within a tier those whose OpenStreetMap is clipped
    first (they need only the cheap sources)."""

    def __init__(self, queue, margin_km, kept_cap, max_active, refresh_days, extract_cap, free_bytes=None, th=None):
        self.queue = queue
        self.tier = {c["id"]: c["tier"] for c in queue}
        self.manifests = {c["id"]: Manifest(c, margin_km=margin_km) for c in queue}
        self.area = {cid: box_area_km2(m.clip) for cid, m in self.manifests.items()}
        self.kept_cap = int(kept_cap)
        self.max_active = int(max_active)
        self.refresh_days = refresh_days
        self.extract_cap = int(extract_cap)
        self.free_bytes = free_bytes       # None: the disk is not watched (tests)
        self.th = th
        prev = read_json(COVERAGE_FILE, {})
        rows = prev.get("cities") if isinstance(prev, dict) else None
        self.prev = rows if isinstance(rows, dict) else {}
        self.deferred = {cid: {k: e.get(k) for k in ("reason", "at", "capBytes")} for cid, e in self.prev.items()
                         if isinstance(e, dict) and e.get("status") == "deferred" and cid in self.manifests}
        self.planned = {cid: e["osmPlanned"] for cid, e in self.prev.items()          # OpenStreetMap cover found
                        if isinstance(e, dict) and isinstance(e.get("osmPlanned"), str) and cid in self.manifests}
        self.horizon, self.active = [], []
        self.density, self.density_note, self.measured = DEFAULT_BYTES_PER_KM2, "default", 0
        self.kept, self.projected, self.disk_room = 0, 0, None
        self.cap_note, self.cap_by = None, None
        self.notes = []
        self.status = None
        self.out = sys.stdout              # --plan: stderr (stdout carries the plan)

    def refreshes(self, cid):
        """Only the pinned cities are refreshed (OpenStreetMap, every --refresh-days); the others wait for the bake."""
        return self.tier.get(cid) == "pinned"

    def city_bytes(self, cid):
        total = 0
        for root, _, files in os.walk(self.manifests[cid].dir):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total

    def complete(self, cid):
        m = self.manifests[cid]
        return all(source_complete(m, sid) for sid in COVERAGE_SOURCES)

    def started(self, cid, size):
        return size > 0 or bool(self.manifests[cid].doc["sources"])

    def expected(self, cid):
        """Kept bytes a city's clips are expected to reach: its clip box area times the density."""
        return int(self.density * self.area.get(cid, 0.0))

    def is_deferred(self, cid, now=None):
        d = self.deferred.get(cid)
        if not d:
            return False
        now = time.time() if now is None else now
        if now - (parse_iso(d.get("at") or "") or 0) > DEFER_RECHECK_S:
            return False                       # planned again
        cap = d.get("capBytes")
        return not (isinstance(cap, int) and self.extract_cap > cap)

    def defer(self, cid, reason):
        if cid not in self.manifests or self.tier.get(cid) == "pinned":
            return                             # a pinned city is never deferred: it waits, and says why
        self.deferred[cid] = {"reason": reason, "at": now_iso(), "capBytes": self.extract_cap}
        self.planned.pop(cid, None)
        print(f"  {cid}: deferred ({reason})", file=self.out, flush=True)

    def osm_known(self, cid):
        """The city's OpenStreetMap cover is known: clipped, or planned under the cap (preplan), and not deferred.
        Only such cities get clips of other sources, so a city deferred later holds none."""
        if self.is_deferred(cid):
            return False
        if self.tier.get(cid) == "pinned" or cid in self.planned:
            return True
        return self.manifests[cid].entry("osm").get("status") in ("done", "absent")

    def measure(self, sizes, done):
        """The kept bytes per km² of clip box: measured on the covered cities beyond the pinned ones once
        MEASURED_MIN_CITIES are; until then DEFAULT_BYTES_PER_KM2, or the pinned cities' own measure when it is
        higher."""
        def rate(cids):
            area = sum(self.area[c] for c in cids)
            return sum(sizes[c] for c in cids) / area if area > 0 else 0.0
        measured = [c for c in done if sizes[c] > 0 and self.area.get(c, 0) > 0]
        queue_done = [c for c in measured if self.tier.get(c) != "pinned"]
        if len(queue_done) >= MEASURED_MIN_CITIES:
            self.density, self.measured = rate(queue_done), len(queue_done)
            self.density_note = f"measured on {len(queue_done)} covered cities"
        elif len(measured) >= MEASURED_MIN_CITIES and rate(measured) > DEFAULT_BYTES_PER_KM2:
            self.density, self.measured = rate(measured), len(measured)
            self.density_note = f"measured on {len(measured)} covered cities, pinned included"
        else:
            self.density, self.measured = DEFAULT_BYTES_PER_KM2, 0
            self.density_note = (f"default until {MEASURED_MIN_CITIES} cities beyond the pinned ones are covered "
                                 f"({len(queue_done)} so far)")

    def disk_headroom(self):
        """(bytes the kept clips may still grow by, free bytes): the free disk, plus the transient files now (counted at
        their ceiling instead), minus that ceiling (one extract at the cap + the GHSL tile cache: the fleet holds one
        extract on disk at a time) and the guard's start threshold plus DISK_RESERVE_GB. (None, None) when the disk is
        not watched; (-1, None) when it cannot be measured (fail closed: no new city)."""
        if self.free_bytes is None or not self.th:
            return None, None
        try:
            free = int(self.free_bytes())
        except Exception:  # noqa: BLE001
            return -1, None
        floor = int((self.th["disk_start_gb"] + DISK_RESERVE_GB) * 1e9)
        return free + transient_bytes() - (self.extract_cap + TILE_CACHE_MAX_BYTES) - floor, free

    def admit(self, sizes, done):
        self.measure(sizes, done)
        self.kept = projected = sum(sizes.values())
        room, free = self.disk_headroom()
        self.disk_room = room
        self.horizon, self.cap_note, self.cap_by = [], None, None
        for i, c in enumerate(self.queue):
            cid = c["id"]
            if self.is_deferred(cid):
                continue
            if cid in done:
                self.horizon.append(c)
                continue
            extra = max(0, self.expected(cid) - sizes[cid])
            if c["tier"] != "pinned" and not self.started(cid, sizes[cid]):
                if self.cap_note is not None:
                    continue
                where = f"no city is started from {cid} (queue position {i + 1}, about {extra / MB:.0f} MB) on"
                if projected + extra > self.kept_cap:
                    open_ = sum(1 for x in self.horizon if x["id"] not in done)
                    self.cap_by = "kept-cap"
                    self.cap_note = (f"kept-cap {self.kept_cap / 1e9:g} GB: {self.kept / 1e9:.2f} GB kept + "
                                     f"{(projected - self.kept) / 1e9:.2f} GB expected for the {open_} admitted cities "
                                     f"not covered yet ({self.density / 1e3:.0f} kB per km² of clip box): {where}")
                    continue
                if room is not None and projected - self.kept + extra > room:
                    self.cap_by = "disk"
                    self.cap_note = ("disk: free disk not measurable: " + where if free is None else
                                     f"disk: {free / 1e9:.1f} GB free; {(projected - self.kept + extra) / 1e9:.2f} GB "
                                     f"more kept would leave less than the guard's start "
                                     f"{self.th['disk_start_gb']:g} GB + {DISK_RESERVE_GB:g} GB of reserve + "
                                     f"{(self.extract_cap + TILE_CACHE_MAX_BYTES) / 1e9:.1f} GB of transient files: "
                                     + where)
                    continue
            projected += extra
            self.horizon.append(c)
        self.projected = projected

    def readmit(self):
        """The admission measured again (sizes on disk, covered cities); returns the covered cities."""
        sizes = {cid: self.city_bytes(cid) for cid in self.manifests}
        done = {cid for cid in self.manifests if self.complete(cid)}
        self.admit(sizes, done)
        return done

    def anything_due(self, cid):
        """A source the city still lacks may be fetched now (not every one waits for an error back-off)."""
        m = self.manifests[cid]
        return any(source_due(m, sid, 0) for sid in COVERAGE_SOURCES)

    def select(self):
        """The cities of this run: every pinned one (refresh), then --max-active admitted cities not covered yet with a
        source due now: by tier (validation cities first), then those whose OpenStreetMap is clipped, then queue order."""
        done = self.readmit()
        todo = [c for c in self.horizon if c["tier"] != "pinned" and c["id"] not in done and self.anything_due(c["id"])]
        todo.sort(key=lambda c: (TIER_ORDER.get(c["tier"], len(TIER_ORDER)),
                                 0 if source_complete(self.manifests[c["id"]], "osm") else 1))   # stable: queue order
        self.active = [c for c in self.horizon if c["tier"] == "pinned"] + todo[:max(0, self.max_active)]
        return self.active

    def preplan(self, extracts):
        """The OpenStreetMap cover of every active city that still needs one, before anything is fetched for it: a
        city no extract under the cap can cover is deferred now; one that has a cover is recorded as planned. Returns
        the cities deferred."""
        newly = []
        for c in self.active:
            cid = c["id"]
            m = self.manifests[cid]
            if c["tier"] == "pinned" or not source_due(m, "osm", 0):
                continue
            plan = extracts.plan(m.clip, self.extract_cap)
            if plan["ids"] is not None:
                self.deferred.pop(cid, None)
                self.planned[cid] = now_iso()
            elif not any(v is None for v in plan["candidates"].values()):    # sizes known: a real answer
                self.defer(cid, "OpenStreetMap: " + plan["reason"])
                newly.append(cid)
        return newly

    def verify(self, cid):
        """sha256 of every clipped file against its manifest; a file that differs is removed, so the source is
        fetched again. Returns (all fine, bytes read)."""
        m = self.manifests[cid]
        ok, read = True, 0
        for sid in COVERAGE_SOURCES:
            for f in m.entry(sid).get("files", []):
                p = os.path.join(m.dir, f["name"])
                read += f.get("bytes") or 0
                if not os.path.isfile(p) or file_digests(p)["sha256"] != f.get("sha256"):
                    print(f"  {cid}/{sid}: {f['name']} differs from its manifest: removed, fetched again", flush=True)
                    remove_quietly(p)
                    ok = False
        return ok, read

    def report(self, write=True, rotate=True):
        """The coverage manifest (<root>/coverage.json, private) and the counts for the run summary. Every city that
        became covered is checked by sha256, then (`rotate`: not after an interruption, when the guard's SIGKILL may
        follow) the covered cities verified longest ago, VERIFY_BYTES_PER_RUN."""
        now = now_iso()
        sizes = {cid: self.city_bytes(cid) for cid in self.manifests}
        done = {cid for cid in self.manifests if self.complete(cid)}
        verified = {cid: (self.prev.get(cid) or {}).get("verified") for cid in done}
        newly = [c["id"] for c in self.queue if c["id"] in done and (self.prev.get(c["id"]) or {}).get("status") != "covered"]
        older = sorted((cid for cid in done if cid not in newly), key=lambda cid: verified.get(cid) or "")
        budget = VERIFY_BYTES_PER_RUN if rotate else 0
        for cid in (newly + older) if write else []:
            if cid not in newly and budget <= 0:
                break
            ok, read = self.verify(cid)
            budget -= read
            if ok:
                verified[cid] = now
            else:
                done.discard(cid)
                sizes[cid] = self.city_bytes(cid)
        self.admit(sizes, done)
        admitted = {c["id"] for c in self.horizon}
        cities, counts = {}, {"covered": 0, "pending": 0, "deferred": 0}
        for i, c in enumerate(self.queue):
            cid = c["id"]
            m, prev = self.manifests[cid], self.prev.get(cid) or {}
            row = {"tier": c["tier"], "rank": c.get("rank"), "queue": i + 1}
            if c.get("reasons"):
                row["reasons"] = c["reasons"]
            if cid in done:
                osm = m.entry("osm")
                row.update({"status": "covered", "bytes": sizes[cid],
                            "date": prev.get("date") if prev.get("status") == "covered" and prev.get("date") else now,
                            "verified": verified.get(cid),
                            "extracts": sorted({x.get("extract") for x in osm.get("inputs", []) if x.get("extract")}),
                            "osmDate": (osm.get("osmDates") or [None])[-1],
                            "refresh": (f"OpenStreetMap every {self.refresh_days:g} days" if c["tier"] == "pinned"
                                        else "none until the layers are baked")})
            elif self.is_deferred(cid):
                d = self.deferred[cid]
                row.update({"status": "deferred", "reason": d.get("reason"), "at": d.get("at"),
                            "capBytes": d.get("capBytes")})
                if sizes[cid]:
                    row["bytes"] = sizes[cid]
            else:
                row["status"] = "pending"
                if self.started(cid, sizes[cid]):
                    row.update({"reason": "in progress", "bytes": sizes[cid]})
                else:
                    row["reason"] = "queued" if cid in admitted else \
                        ("beyond the disk room" if self.cap_by == "disk" else "beyond the kept-cap")
                if cid in self.planned:
                    row["osmPlanned"] = self.planned[cid]
            counts[row["status"]] += 1
            cities[cid] = row
        doc = {"schema": SCHEMA, "updated": now,
               "doc": "Coverage of the layer sources fleet (fleet/layer_sources.py --fleet, metroline-ops): per city "
                      "covered (every source but Pelletier clipped and verified) / pending (in progress, queued, beyond "
                      "the kept-cap or the disk room) / deferred (no OpenStreetMap extract under the cap covers it), "
                      "bytes kept, dates, extracts used. Private: never served.",
               "queue": {t: sum(1 for c in self.queue if c["tier"] == t) for t in ("pinned", "priority", "rank")},
               "counts": counts, "total": len(self.queue), "keptBytes": sum(sizes.values()),
               "keptCapBytes": self.kept_cap, "projectedBytes": self.projected, "bytesPerKm2": round(self.density),
               "density": self.density_note, "measuredCities": self.measured, "diskRoomBytes": self.disk_room,
               "admitted": len(self.horizon), "capReached": self.cap_note is not None, "capBy": self.cap_by,
               "capNote": self.cap_note,
               "extractCapBytes": self.extract_cap, "active": [c["id"] for c in self.active], "notes": self.notes,
               "cities": cities}
        if write:
            write_json_atomic(COVERAGE_FILE, doc)
        self.status = {k: v for k, v in doc.items() if k not in ("cities", "doc")}
        return self.status


def _is_not_found(ex):
    """The reader's error looks like a missing file (to be confirmed with Job.confirmed_absent: GDAL says the same
    for an outage)."""
    text = str(ex)
    return "404" in text or "does not exist in the file system" in text or "No such file" in text


def _zip_member(zpath):
    with zipfile.ZipFile(zpath) as z:
        tifs = [n for n in z.namelist() if n.lower().endswith(".tif")]
    if not tifs:
        raise SourceError(f"no GeoTIFF in {zpath}")
    return f"/vsizip/{zpath}/{tifs[0]}"


def prune_tile_cache(keep, limit):
    """Remove tile zips not in `keep` (oldest access first) until the cache is at most `limit` bytes; `limit=0`
    removes every tile not in `keep`."""
    try:
        names = [n for n in os.listdir(TILE_DIR) if n.endswith(".zip")]
    except FileNotFoundError:
        return
    files = sorted((os.path.getatime(os.path.join(TILE_DIR, n)), n) for n in names)
    total = sum(os.path.getsize(os.path.join(TILE_DIR, n)) for n in names)
    for _, n in files:
        if total <= limit and limit > 0:
            break
        if n in keep:
            continue
        p = os.path.join(TILE_DIR, n)
        total -= os.path.getsize(p)
        remove_quietly(p, p + ".json")


# ---------------------------------------------------------------------------------------------- reports
def summarise(job, started, note):
    """The run summary (copied by the agent into the private status) and the state of every city with a manifest.
    --fleet: the summary lists only the cities of this run (the catalogue and coverage.json have them all) and carries
    the fleet counts, which the agent publishes."""
    cities = {}
    kept = 0
    for cid, m in job.manifests.items():
        row = {}
        for sid in SOURCES:
            e = m.entry(sid)
            if not e:
                continue
            row[sid] = e.get("status")
            kept += sum(f.get("bytes", 0) for f in e.get("files", []))
        if job.fleet is None or row:
            cities[cid] = row
    transient = transient_bytes()
    clips = ClipLog()
    s = {"updated": now_iso(), "started": started, "note": note, "cities": cities, "keptBytes": kept,
         "transientBytesNow": transient, "networkBytesThisRun": job.lim.used, "budgetBytes": job.lim.budget,
         "requestsThisRun": job.http.requests, "waiting": job.waiting, "notes": job.notes,
         "osmExtractCapBytes": job.osm_cap, "clipSecondsPerMb": round(clips.s_per_mb(), 3),
         "extractsGivenUp": {fid: e.get("reason") for fid, e in clips.given_up(job.lim.run_s).items()}}
    if job.lim.ledger is not None:
        s["network24hBytes"] = job.lim.ledger.before + job.lim.used
        s["network24hCapBytes"] = job.lim.ledger.cap
    if job.fleet is not None:
        mine = {c["id"] for c in job.cities} | job.touched
        s["cities"] = {cid: row for cid, row in cities.items() if cid in mine}
        s["fleet"] = job.fleet.status
    return s, cities


def write_reports(job, started, note):
    if job.fleet is not None:
        job.fleet.report(rotate=note != "interrupted")
    s, cities = summarise(job, started, note)
    write_json_atomic(SUMMARY_FILE, s)
    catalogue = {"schema": SCHEMA, "updated": s["updated"],
                 "doc": "Open-data sources fetched and clipped by fleet/layer_sources.py (metroline-ops) for the "
                        "per-city layers; one manifest per city in <city>/sources.json. Private: never served.",
                 "sources": {sid: {k: v for k, v in meta.items() if k not in ("product", "group")}
                             for sid, meta in SOURCES.items()},
                 "cities": cities, "keptBytes": s["keptBytes"]}
    write_json_atomic(CATALOGUE, catalogue)
    return s


# ---------------------------------------------------------------------------------------------- main
def plan_totals(plan):
    """The plan with '_totals': every extract and tile counted once (a shared extract serves several cities)."""
    extracts = {}
    for cid, v in plan.items():
        for e in ((v.get("osm") or {}).get("extracts") or []) if isinstance(v, dict) and not cid.startswith("_") else []:
            extracts[e["id"]] = e["bytes"]
    tiles = sum(d.get("bytes") or 0 for d in plan.get("_downloads", []))
    out = dict(plan)
    out["_totals"] = {"osmExtracts": len(extracts), "osmBytes": sum(extracts.values()),
                      "largestOsmExtract": max(extracts.values(), default=0),
                      "ghslTiles": len(plan.get("_downloads", [])), "ghslBytes": tiles,
                      "largestGhslTile": max((d.get("bytes") or 0 for d in plan.get("_downloads", [])), default=0)}
    return out


def load_cities(path, only):
    doc = read_json(path, None)
    cities = doc.get("cities") if isinstance(doc, dict) else None
    if not isinstance(cities, list):
        raise SystemExit(f"{path}: no 'cities' list")
    out = [{"id": c["id"], "name": c.get("name", c["id"]), "bbox": c["bbox"]} for c in cities
           if isinstance(c, dict) and c.get("id") and isinstance(c.get("bbox"), list) and len(c["bbox"]) == 4]
    if only:
        want = [x.strip() for x in only.split(",") if x.strip()]
        known = {c["id"]: c for c in out}
        unknown = [w for w in want if w not in known]
        if unknown:
            raise SystemExit(f"--only: unknown ids {unknown}")
        out = [known[w] for w in want]
    return out


def guard_thresholds():
    cfg = read_json(os.path.join(REPO, "jobs.json"), {})
    th, _ = guard.thresholds(cfg.get("guard") if isinstance(cfg, dict) else None)
    return th


def _on_term(signum, frame):
    raise SystemExit(128 + signum)


def start_fleet(fleet, groups, http):
    """--fleet: the cities of this run, after deferring the active cities no extract under the cap can cover. Nothing
    is fetched for a city before its OpenStreetMap cover is known: an active city that could not be planned (Geofabrik
    busy) sits this run out."""
    fleet.select()
    extracts = None
    if "osm" in groups:
        extracts = Extracts(http)
        try:
            extracts.load()
            for _ in range(10):                # a deferred city frees its place for the next one
                if not fleet.preplan(extracts):
                    break
                fleet.select()
        except Exception as ex:  # noqa: BLE001 — Geofabrik busy, budget: the run plans OpenStreetMap later
            fleet.notes.append(f"OpenStreetMap not planned before the run: {ex}"[:300])
        extracts.save()
        unknown = [c["id"] for c in fleet.active if not fleet.osm_known(c["id"])]
        if unknown:
            fleet.active = [c for c in fleet.active if c["id"] not in unknown]
            fleet.notes.append(f"not worked on in this run, their OpenStreetMap cover is not planned yet: "
                               f"{', '.join(unknown)}"[:300])
    print(f"fleet: {len(fleet.horizon)} of {len(fleet.queue)} cities admitted (kept {fleet.kept / 1e9:.2f} GB, "
          f"{fleet.projected / 1e9:.2f} GB once the admitted ones are covered, cap {fleet.kept_cap / 1e9:g} GB, "
          f"{fleet.density / 1e3:.0f} kB per km² of clip box: {fleet.density_note}); this run: "
          f"{', '.join(c['id'] for c in fleet.active)}" + (f"; {fleet.cap_note}" if fleet.cap_note else ""),
          file=fleet.out, flush=True)
    return extracts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cities", default=os.path.join(HERE, "cities.pinned.json"))
    ap.add_argument("--only", default=None)
    ap.add_argument("--sources", default=",".join(GROUPS), help="any of " + ",".join(GROUPS))
    ap.add_argument("--budget-minutes", type=float, default=45)
    ap.add_argument("--budget-mb", type=float, default=2000)
    ap.add_argument("--net-cap-24h-mb", type=float, default=8000, help="network over any 24 hours, across runs")
    ap.add_argument("--max-download-mb", type=float, default=1024)
    ap.add_argument("--refresh-days", type=float, default=90)
    ap.add_argument("--margin-km", type=float, default=CLIP_MARGIN_KM)
    ap.add_argument("--fleet", action="store_true", help="the queue: pinned, fleet/layer_priority.json, top-1000 by rank")
    ap.add_argument("--priority", default=FLEET_PRIORITY)
    ap.add_argument("--top", default=FLEET_TOP)
    ap.add_argument("--max-active", type=int, default=12, help="--fleet: cities not covered yet worked on per run")
    ap.add_argument("--kept-cap-mb", type=float, default=8000, help="--fleet: cap on the clipped sources kept")
    ap.add_argument("--plan", action="store_true", help="only look (index, HEAD requests): print what a run would fetch")
    a = ap.parse_args(argv)
    groups = [g.strip() for g in a.sources.split(",") if g.strip()]
    bad = [g for g in groups if g not in GROUPS]
    if bad:
        raise SystemExit(f"--sources: unknown {bad}")
    if a.max_download_mb > a.budget_mb:
        raise SystemExit("--max-download-mb must not exceed --budget-mb (a capped file must fit one run)")
    if a.fleet and a.only:
        raise SystemExit("--only and --fleet do not mix")
    cities = load_cities(a.cities, a.only)
    signal.signal(signal.SIGTERM, _on_term)
    os.makedirs(ROOT, exist_ok=True)
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another layer_sources run holds the lock: nothing to do", flush=True)
        return 0
    started = now_iso()
    run_s = a.budget_minutes * 60
    deadline = time.time() + run_s
    ledger = NetLedger(NET_LEDGER, a.net_cap_24h_mb * MB)
    lim = Limits(a.budget_mb * MB, deadline, a.max_download_mb * MB, guard_thresholds(), ledger=ledger, run_s=run_s)
    http = Http(lim)
    # an extract whose clip at the measured speed cannot fit a run is not planned (it would be downloaded for nothing)
    osm_cap, s_per_mb = osm_cap_for_run(a.max_download_mb * MB, run_s)
    cap_note = None
    if osm_cap < int(a.max_download_mb * MB):
        cap_note = (f"OpenStreetMap extracts up to {osm_cap / MB:.0f} MB, not {a.max_download_mb:g}: a clip at "
                    f"{s_per_mb:.2f} s/MB must fit the {a.budget_minutes:g}-minute run less {CLIP_OVERHEAD_S // 60} min")
    fleet = None
    if a.fleet:
        queue, problems = fleet_queue(a.cities, a.priority, a.top)
        fleet = Fleet(queue, a.margin_km, a.kept_cap_mb * MB, a.max_active, a.refresh_days, osm_cap,
                      free_bytes=lim.free_bytes, th=lim.th)
        fleet.notes.extend(problems + ([cap_note] if cap_note else []))
        fleet.out = sys.stderr if a.plan else sys.stdout
        cities = []                    # chosen by start_fleet() once the run may start
    job = Job(cities, groups, lim, http, a.refresh_days, a.margin_km, plan_only=a.plan, fleet=fleet, osm_cap=osm_cap)
    if cap_note:
        job.notes.append(cap_note)
    note = "interrupted"
    try:
        if not a.plan:
            ok, why = lim.disk_gate(0)
            if not ok:
                note = "not started: " + why
                print(note, flush=True)
                return 0
        if fleet is not None:
            job.extracts = start_fleet(fleet, groups, http)
            job.cities = fleet.active
        job.run()
        note = "plan only" if a.plan else ("ok" if not job.waiting else "partial: some sources wait for the next run")
        if job.fleet is not None and job.fleet.cap_note and not a.plan:
            note += "; " + job.fleet.cap_note
        return 0
    finally:
        ledger.flush()
        if a.plan:
            out = plan_totals(job.plan)
            if job.fleet is not None:
                out["_fleet"] = {"active": [c["id"] for c in job.fleet.active], "admitted": len(job.fleet.horizon),
                                 "deferred": {cid: d["reason"] for cid, d in job.fleet.deferred.items()},
                                 "capNote": job.fleet.cap_note, "notes": job.fleet.notes}
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            s = write_reports(job, started, note)
            fl = s.get("fleet") or {}
            print(f"run: {note}; network {s['networkBytesThisRun'] / 1e6:.0f} MB of {s['budgetBytes'] / 1e6:.0f} "
                  f"({s['network24hBytes'] / 1e9:.2f} of {s['network24hCapBytes'] / 1e9:g} GB in 24 h); kept "
                  f"{s['keptBytes'] / 1e6:.1f} MB; transient now {s['transientBytesNow'] / 1e6:.0f} MB; "
                  f"waiting {sum(len(v) for v in s['waiting'].values())}"
                  + (f"; covered {fl['counts']['covered']} of {fl['total']}, deferred {fl['counts']['deferred']}"
                     if fl else ""), flush=True)
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
