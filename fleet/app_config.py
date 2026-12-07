#!/usr/bin/env python3
"""app_config.py — the contract of the app config file, in code (docs/APP_CONFIG.md is the prose).

https://data.metroline.app/demand/app_config.json is the one file the Metroline apps (iOS, Android, Web) read at
launch to learn (1) the oldest build that may still run and (2) the emergency switches. Its source of truth is
app_config.json at the root of this repository; fleet/publish_app_config.py (job `app_config`) publishes it.

Three things live here. Standard library only (Python >= 3.9), no I/O besides load():

  STRICT, for what we publish
    parse(text)         JSON with duplicate keys refused -> (document or None, problems)
    validate(doc)       the problems of a document (empty list = fine)
    build(doc)          -> (the bytes to serve, problems): validate, canonical form, size, round trip
    build_source(doc)   build() for the repository's own document: it must also say which builds are released
                        (`_released`), and a minimum build above the newest released one is refused
    served_doc(doc)     the canonical document that is served: known keys only, every flag spelt out
    effects(doc)        in plain words, what a valid document does to the players (who must update, what is off)
  Strict on purpose: in an emergency a misspelt key must stop the deploy, not be silently ignored. The same check
  runs in the tests, in the deploy check (agent/ops_agent.py --controllo), in the publisher and, from outside, in the
  probe (probe/check.py) on the served file.

  LENIENT, the reference of what a client does (FAIL-OPEN)
    url(now)            the address a client asks for: a 5-minute bucket in the query string (the freshness itself
                        comes from SERVE_CACHE_CONTROL, the header the file is served with)
    choose(...)         which bytes a client uses at launch: the fresh download, else its cached copy (7 days)
    resolve(...)        what those bytes mean for one platform, build and language; anything missing, malformed or
                        unknown falls back to "no minimum, every switch at its default, no message"
  The three ports implement exactly these rules; docs/app_config_vectors.json pins them (tests/test_app_config.py
  runs the vectors against this file).
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime

SCHEMA = 1
PLATFORMS = ("ios", "android", "web")
# Emergency switches and their SAFE defaults: what a client assumes when the key, the object or the whole file is
# missing. true = normal operation. A new switch is added here, in docs/APP_CONFIG.md and in the vectors.
FLAG_DEFAULTS = {"pro_engines": True, "ridership_model": True, "cost_engine": True, "rewarded_ads": True, "store": True}
# The finer switches that the master switch turns off with it (resolve() reports them false when the master is false).
FLAG_MASTERS = {"ridership_model": "pro_engines", "cost_engine": "pro_engines"}
# A store link is only ever one of these: a client never opens anything else from this file.
STORE_URL_PREFIXES = {"ios": ("https://apps.apple.com/",),
                      "android": ("https://play.google.com/store/apps/details?id=",),
                      "web": ("https://metroline.app/",)}
PUBLIC_URL = "https://data.metroline.app/demand/app_config.json"
SERVED_NAME = "app_config.json"
BUCKET_S = 300                  # clients ask for ?t=<unix time // 300>: a new CDN cache entry every 5 minutes
# What the file server sends with this file (the server kit's Caddyfile; agent/health.py checks it at every run).
# The 5 minutes are what bounds how old a copy can be: a bucket can be asked early (a device whose clock runs ahead, or
# anyone on purpose) or late (a clock that runs behind), and such an entry lives as long as the CDN keeps it.
SERVE_MAX_AGE_S = 300
SERVE_CACHE_CONTROL = f"public, max-age={SERVE_MAX_AGE_S}, stale-if-error=86400"
CACHE_TTL_S = 7 * 86400         # a client honours its cached copy this long without a successful download
MAX_BYTES = 16 * 1024           # a client refuses a larger body
MAX_BUILD = 2_000_000_000       # fits a signed 32-bit integer (Android versionCode tops at 2 100 000 000)
MESSAGE_MAX_CHARS = 500
MESSAGE_MAX_LANGUAGES = 40
FALLBACK_LANGUAGE = "en"

TOP_KEYS = ("schema", "updated", "platforms", "flags", "message")
# Only in the repository's document, never served: the newest build of each platform that players can install today
# (live in the store, deployed on the Web; 0 = no released build reads this file yet). The one mistake this file can
# make that locks players out is a minimum build that does not exist (1200 typed for 12): with this key it has to be
# typed twice.
RELEASED_KEY = "_released"
PLATFORM_KEYS = ("min_build", "min_version", "store_url", "flags", "message")
_UPDATED = re.compile(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?")
_LANG = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2}")
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z .+()-]{0,31}")
_URL = re.compile(r"[\x21-\x7e]{1,300}")


# ----------------------------------------------------------------------------------------------- strict side
def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse(text):
    """(document, problems) of a JSON text (str or bytes). Duplicate keys are a problem: a hand-edited file with two
    "flags" objects would otherwise silently keep only the last one."""
    dupes = []

    def pairs(items):
        seen = {}
        for k, v in items:
            if k in seen:
                dupes.append(k)
            seen[k] = v
        return seen

    try:
        if isinstance(text, (bytes, bytearray)):
            text = bytes(text).decode("utf-8")
        doc = json.loads(text, object_pairs_hook=pairs)
    except Exception as e:  # noqa: BLE001
        return None, [f"not valid UTF-8 JSON: {e}"]
    if dupes:
        return None, [f"duplicate key {k!r}" for k in sorted(set(dupes))]
    return doc, []


def load(path):
    """(document, problems) of a file."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        return None, [f"not readable: {e}"]
    return parse(raw)


def valid_updated(v) -> bool:
    """YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ, a real date."""
    if not isinstance(v, str) or not _UPDATED.fullmatch(v):
        return False
    try:
        datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ" if "T" in v else "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _flag_problems(flags, where) -> list:
    if not isinstance(flags, dict):
        return [f"{where}: must be an object of switches"]
    out = []
    for k, v in flags.items():
        if k not in FLAG_DEFAULTS:
            out.append(f"{where}: unknown switch {k!r} (known: {', '.join(FLAG_DEFAULTS)})")
        elif not isinstance(v, bool):
            out.append(f"{where}.{k}: must be true or false")
    return out


def _message_problems(msg, where) -> list:
    if msg is None:
        return []
    if not isinstance(msg, dict) or not msg:
        return [f"{where}: must be null or an object of texts by language code"]
    out = []
    if len(msg) > MESSAGE_MAX_LANGUAGES:
        out.append(f"{where}: more than {MESSAGE_MAX_LANGUAGES} languages")
    if FALLBACK_LANGUAGE not in msg:
        out.append(f"{where}: the fallback language {FALLBACK_LANGUAGE!r} is missing")
    lowered = [k.lower() for k in msg if isinstance(k, str)]
    if len(set(lowered)) != len(lowered):
        out.append(f"{where}: two language codes differ only by case")
    for k, v in msg.items():
        if not isinstance(k, str) or not _LANG.fullmatch(k):
            out.append(f"{where}: {k!r} is not a language code (it, en, pt-BR)")
        elif not isinstance(v, str) or not v.strip():
            out.append(f"{where}.{k}: must be a non-empty text")
        elif v != v.strip() or len(v) > MESSAGE_MAX_CHARS:
            out.append(f"{where}.{k}: at most {MESSAGE_MAX_CHARS} characters, no leading or trailing space")
        elif any(ord(c) < 32 and c != "\n" for c in v) or "\x7f" in v:
            out.append(f"{where}.{k}: control characters (only a line break is allowed)")
    return out


def _platform_problems(name, p) -> list:
    where = f"platforms.{name}"
    if not isinstance(p, dict):
        return [f"{where}: must be an object"]
    out = [f"{where}: unknown key {k!r}" for k in p if k not in PLATFORM_KEYS]
    out += [f"{where}: {k} is missing" for k in ("min_build", "min_version", "store_url") if k not in p]
    build = p.get("min_build")
    if "min_build" in p and (not _is_int(build) or not 0 <= build <= MAX_BUILD):
        out.append(f"{where}.min_build: must be a whole number from 0 (no minimum) to {MAX_BUILD}")
    version = p.get("min_version")
    if "min_version" in p and not (isinstance(version, str) and (version == "" or _VERSION.fullmatch(version))):
        out.append(f"{where}.min_version: must be a short text like \"1.2\" (or \"\")")
    url = p.get("store_url")
    if url is not None:
        if not isinstance(url, str) or not _URL.fullmatch(url) or not url.startswith(STORE_URL_PREFIXES[name]):
            out.append(f"{where}.store_url: must be null or start with {' or '.join(STORE_URL_PREFIXES[name])}")
    elif _is_int(build) and build > 0:
        out.append(f"{where}.store_url: needed when min_build is above 0 (where does the player get the update?)")
    if "flags" in p:
        out += _flag_problems(p["flags"], f"{where}.flags")
    out += _message_problems(p.get("message"), f"{where}.message")
    return out


def validate(doc) -> list:
    """Problems of an app config document (the repository's or the served one). Empty list = fine."""
    if not isinstance(doc, dict):
        return ["must be a JSON object"]
    out = []
    for k, v in doc.items():
        if k == RELEASED_KEY:
            out += _released_problems(v)
        elif isinstance(k, str) and k.startswith("_"):
            if not isinstance(v, str):
                out.append(f"{k}: a comment key must hold a text")
        elif k not in TOP_KEYS:
            out.append(f"unknown key {k!r} (known: {', '.join(TOP_KEYS)})")
    if not _is_int(doc.get("schema")) or doc.get("schema") != SCHEMA:
        out.append(f"schema: must be {SCHEMA} (a client ignores a file with any other schema, the forced update "
                   f"included: a new schema needs a new file name)")
    if not valid_updated(doc.get("updated")):
        out.append("updated: must be a date, YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ")
    platforms = doc.get("platforms")
    if not isinstance(platforms, dict):
        out.append("platforms: must be an object with ios, android and web")
    else:
        out += [f"platforms: unknown platform {k!r}" for k in platforms if k not in PLATFORMS]
        for name in PLATFORMS:
            if name not in platforms:
                out.append(f"platforms: {name} is missing")
            else:
                out += _platform_problems(name, platforms[name])
    if "flags" in doc:
        out += _flag_problems(doc["flags"], "flags")
    out += _message_problems(doc.get("message"), "message")
    if RELEASED_KEY in doc and not _released_problems(doc[RELEASED_KEY]) and isinstance(platforms, dict):
        for name in PLATFORMS:
            p = platforms.get(name)
            build = p.get("min_build") if isinstance(p, dict) else None
            newest = doc[RELEASED_KEY][name]
            if _is_int(build) and 0 <= build <= MAX_BUILD and build > newest:
                out.append(f"platforms.{name}.min_build: {build} is above the newest released build "
                           f"({RELEASED_KEY}.{name} = {newest}): every player on {name} would be told to update to a "
                           f"build that does not exist. If build {build} really is in the store, raise "
                           f"{RELEASED_KEY}.{name} as well")
    return out


def _released_problems(v) -> list:
    where = RELEASED_KEY
    if not isinstance(v, dict):
        return [f"{where}: must be an object with the newest released build of {', '.join(PLATFORMS)}"]
    out = [f"{where}: unknown platform {k!r}" for k in v if k not in PLATFORMS]
    for name in PLATFORMS:
        if name not in v:
            out.append(f"{where}: {name} is missing")
        elif not _is_int(v[name]) or not 0 <= v[name] <= MAX_BUILD:
            out.append(f"{where}.{name}: must be a whole number from 0 (nothing released yet) to {MAX_BUILD}")
    return out


def served_doc(doc) -> dict:
    """The canonical served document of a VALID source: known keys only (comments dropped), fixed key order, every
    top-level switch spelt out, per-platform overrides as written."""
    out = {"schema": SCHEMA, "updated": doc["updated"], "platforms": {}}
    for name in PLATFORMS:
        src = doc["platforms"][name]
        overrides = src.get("flags") or {}
        entry = {"min_build": src["min_build"], "min_version": src["min_version"], "store_url": src["store_url"],
                 "flags": {k: overrides[k] for k in FLAG_DEFAULTS if k in overrides}}
        if src.get("message"):
            entry["message"] = dict(sorted(src["message"].items()))
        out["platforms"][name] = entry
    flags = doc.get("flags") or {}
    out["flags"] = {k: flags.get(k, default) for k, default in FLAG_DEFAULTS.items()}
    out["message"] = dict(sorted(doc["message"].items())) if doc.get("message") else None
    return out


def serialise(doc) -> bytes:
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build(doc):
    """(bytes to serve, problems). The bytes are None when there is any problem: nothing invalid is ever published."""
    problems = validate(doc)
    if problems:
        return None, problems
    served = served_doc(doc)
    body = serialise(served)
    if len(body) > MAX_BYTES:
        return None, [f"the served file would be {len(body)} bytes: clients refuse more than {MAX_BYTES}"]
    again, problems = parse(body)
    problems = problems or validate(again)
    if not problems and served_doc(again) != served:
        problems = ["the served form does not survive a round trip"]
    return (None, problems) if problems else (body, [])


def build_source(doc):
    """build() for the repository's own document (the job, its --check, the deploy check): it must also carry
    RELEASED_KEY, so that a minimum build nobody can install is refused before it is published. The served file and
    the test vectors never carry that key, which is why build() itself does not ask for it."""
    if isinstance(doc, dict) and RELEASED_KEY not in doc:
        example = "{" + ", ".join(f'"{name}": 0' for name in PLATFORMS) + "}"
        return None, [f"{RELEASED_KEY} is missing: the newest build of each platform that players can install today, "
                      f"for example {example} (a minimum build above it is refused)"]
    return build(doc)


def effects(doc) -> list:
    """What a VALID document does to the players, one plain line each: read them before a deploy."""
    out = []
    released = doc.get(RELEASED_KEY) if isinstance(doc.get(RELEASED_KEY), dict) else {}
    top = doc.get("flags") or {}
    for name in PLATFORMS:
        p = doc["platforms"][name]
        newest = f"newest released build: {released[name]}" if name in released else "newest released build: not stated"
        if p["min_build"] > 0:
            version = f', shown to the player as "{p["min_version"]}"' if p["min_version"] else ""
            out.append(f"{name}: builds below {p['min_build']} are BLOCKED until they update{version} ({newest}; "
                       f"update link: {p['store_url']})")
        else:
            out.append(f"{name}: no minimum build, nobody is asked to update ({newest})")
        own = p.get("flags") or {}
        on = {k: own[k] if k in own else top.get(k, default) for k, default in FLAG_DEFAULTS.items()}
        for k, master in FLAG_MASTERS.items():
            on[k] = on[k] and on[master]
        if not all(on.values()):
            out.append(f"{name}: switched OFF: {', '.join(k for k in FLAG_DEFAULTS if not on[k])}")
    if not any("switched OFF" in line for line in out):
        out.append("switches: every one at its default (nothing is off)")
    languages = sorted(doc["message"]) if doc.get("message") else []
    own_messages = [name for name in PLATFORMS if doc["platforms"][name].get("message")]
    out.append("message: " + (f"shown in {', '.join(languages)}" if languages else "none")
               + (f" (own message on {', '.join(own_messages)})" if own_messages else ""))
    return out


def summary_of(doc) -> dict:
    """Facts of a VALID document for the job summary: minimum builds, the switches that are off, message languages."""
    off = sorted(k for k, default in FLAG_DEFAULTS.items() if (doc.get("flags") or {}).get(k, default) is False)
    for name in PLATFORMS:
        off += sorted(f"{name}.{k}" for k, v in (doc["platforms"][name].get("flags") or {}).items() if v is False)
    return {"schema": doc["schema"], "updated": doc["updated"],
            "min_build": {name: doc["platforms"][name]["min_build"] for name in PLATFORMS},
            "flags_off": off, "message": sorted(doc["message"]) if doc.get("message") else []}


# ----------------------------------------------------------------------------------------------- client reference
def url(now_s) -> str:
    """The address a client asks for at `now_s` (unix seconds). The bucket makes every 5 minutes a new CDN cache
    entry, so clients leave an old copy (or a cached "not found") behind on their own and the home server sees one
    request per bucket and CDN location. It is not what keeps the file fresh: a bucket can be asked before it begins
    or after it ended, so the freshness comes from SERVE_CACHE_CONTROL. Nothing else ever goes into the query string."""
    return f"{PUBLIC_URL}?t={int(now_s) // BUCKET_S}"


def _integral(v):
    """A JSON number with a whole value (12 and 12.0 alike: JavaScript cannot tell them apart), else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and math.isfinite(v) and v.is_integer():
        return int(v)
    return None


def _usable_doc(body):
    """The document a client can use, or None: at most MAX_BYTES of UTF-8 JSON, an object, schema exactly 1."""
    if body is None:
        return None
    try:
        raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        if len(raw) > MAX_BYTES:
            return None
        doc = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(doc, dict) or _integral(doc.get("schema")) != SCHEMA:
        return None
    return doc


def usable(body) -> bool:
    return _usable_doc(body) is not None


def choose(fetched, cached, cached_age_s):
    """Which bytes a client resolves at launch. `fetched`: the body of a 200 answer received within the timeout, else
    None. `cached`: the last usable body it stored, else None, fetched `cached_age_s` seconds ago. A usable download
    wins (and becomes the cached copy); otherwise the cached copy while it is at most CACHE_TTL_S old; otherwise
    nothing, which resolve() reads as "no minimum, defaults". A failed download therefore never makes a client
    stricter than it already was, and a restriction never outlives a week without a live server confirming it."""
    if usable(fetched):
        return fetched
    known_age = isinstance(cached_age_s, (int, float)) and not isinstance(cached_age_s, bool)
    if usable(cached) and known_age and cached_age_s <= CACHE_TTL_S:
        return cached
    return None


def _pick_message(msg, languages):
    if not isinstance(msg, dict):
        return None
    table = {k.lower(): v.strip() for k, v in msg.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}
    for lang in [x for x in languages if isinstance(x, str)] + [FALLBACK_LANGUAGE]:
        tag = lang.replace("_", "-").lower()
        while tag:                                  # zh-hant-tw, then zh-hant, then zh
            if tag in table:
                return table[tag]
            tag = tag.rpartition("-")[0]
    return None


def resolve(body, platform, build_number, languages=()) -> dict:
    """What the bytes chosen by choose() mean for one client. `build_number`: the client's own build as an integer
    (None when it has none); `languages`: its preferred language tags, best first.

    Returns {"update_required", "min_build", "min_version", "store_url", "flags", "message", "updated"}. Every part
    falls back on its own: a malformed min_build is 0, a malformed switch is its default, a store link that is not
    the platform's store is None (the client then uses its built-in link)."""
    out = {"update_required": False, "min_build": 0, "min_version": "", "store_url": None,
           "flags": dict(FLAG_DEFAULTS), "message": None, "updated": None}
    doc = _usable_doc(body)
    if doc is None:
        return out
    platforms = doc.get("platforms")
    plat = platforms.get(platform) if isinstance(platforms, dict) else None
    if not isinstance(plat, dict):
        plat = {}
    min_build = _integral(plat.get("min_build"))
    if min_build is not None and 0 <= min_build <= MAX_BUILD:
        out["min_build"] = min_build
    if isinstance(plat.get("min_version"), str):
        out["min_version"] = plat["min_version"]
    store = plat.get("store_url")
    if isinstance(store, str) and store.startswith(STORE_URL_PREFIXES.get(platform, ())):
        out["store_url"] = store
    mine = _integral(build_number)
    out["update_required"] = mine is not None and mine < out["min_build"]
    top = doc.get("flags") if isinstance(doc.get("flags"), dict) else {}
    own = plat.get("flags") if isinstance(plat.get("flags"), dict) else {}
    for k, default in FLAG_DEFAULTS.items():
        out["flags"][k] = own[k] if isinstance(own.get(k), bool) else top[k] if isinstance(top.get(k), bool) else default
    for k, master in FLAG_MASTERS.items():
        out["flags"][k] = out["flags"][k] and out["flags"][master]
    out["message"] = _pick_message(plat["message"] if isinstance(plat.get("message"), dict) else doc.get("message"),
                                   languages)
    if isinstance(doc.get("updated"), str):
        out["updated"] = doc["updated"]
    return out
