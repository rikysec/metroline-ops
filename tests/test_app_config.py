"""The app config file (docs/APP_CONFIG.md): the shipped app_config.json, the strict validator and the canonical served
form (fleet/app_config.py), the guard against a minimum build nobody can install (`_released`), the client rules
against the shared vectors (docs/app_config_vectors.json), the publishing job (fleet/publish_app_config.py) and its
place in jobs.json. Offline, standard library only."""
import copy
import json
import os
import re
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "fleet"))
import app_config as A  # noqa: E402

SOURCE = os.path.join(ROOT, "app_config.json")
VECTORS = os.path.join(ROOT, "docs", "app_config_vectors.json")
IOS_URL = "https://apps.apple.com/app/id0000000000"
ANDROID_URL = "https://play.google.com/store/apps/details?id=app.example"


def shipped():
    doc, problems = A.load(SOURCE)
    assert problems == []
    return doc


def good(**top):
    """A valid document that uses every part of the contract."""
    doc = {"_released": {"ios": 14, "android": 9, "web": 7},
           "schema": 1, "updated": "2027-01-15T08:30:00Z",
           "platforms": {"ios": {"min_build": 12, "min_version": "1.2", "store_url": IOS_URL,
                                 "flags": {"rewarded_ads": False}, "message": {"en": "Only on iPhone."}},
                         "android": {"min_build": 0, "min_version": "", "store_url": ANDROID_URL},
                         "web": {"min_build": 0, "min_version": "", "store_url": None, "flags": {}}},
           "flags": {"cost_engine": False},
           "message": {"it": "Aggiorna Metroline.", "en": "Please update Metroline."}}
    doc.update(top)
    return doc


def with_platform(name="ios", **changes):
    doc = good()
    doc["platforms"][name].update(changes)
    return doc


def without(doc, *path):
    doc = copy.deepcopy(doc)
    node = doc
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    return doc


# ------------------------------------------------------------------------------------------------ the shipped file
def test_the_shipped_file_is_valid_and_asks_for_nothing():
    """Initial content: no minimum build, every switch at its (safe) default, no message."""
    doc = shipped()
    assert A.validate(doc) == []
    assert doc["schema"] == 1 and set(doc["platforms"]) == set(A.PLATFORMS) == {"ios", "android", "web"}
    for name in A.PLATFORMS:
        p = doc["platforms"][name]
        assert p["min_build"] == 0 and p["min_version"] == "" and p["store_url"] is None and p["flags"] == {}
    assert doc["flags"] == A.FLAG_DEFAULTS and doc["message"] is None
    assert A.summary_of(doc) == {"schema": 1, "updated": doc["updated"], "min_build": {"ios": 0, "android": 0, "web": 0},
                                 "flags_off": [], "message": []}
    # it says which builds are released, and no minimum is above them
    assert set(doc[A.RELEASED_KEY]) == set(A.PLATFORMS)
    assert all(doc["platforms"][name]["min_build"] <= doc[A.RELEASED_KEY][name] for name in A.PLATFORMS)
    # a client that reads it behaves exactly as one that could not read anything
    body, problems = A.build_source(doc)
    assert problems == [] and body == A.build(doc)[0]
    for name in A.PLATFORMS:
        nothing, served = A.resolve(None, name, 1, ["it"]), A.resolve(body, name, 1, ["it"])
        assert dict(served, updated=None) == nothing


def test_the_shipped_date_is_real_and_not_in_the_future():
    updated = shipped()["updated"]
    assert A.valid_updated(updated)
    day = datetime.strptime(updated[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    assert day <= datetime.now(timezone.utc) + timedelta(days=2), "updated is in the future"


def test_safe_defaults_every_switch_is_on_when_absent():
    assert A.FLAG_DEFAULTS == {"pro_engines": True, "ridership_model": True, "cost_engine": True,
                               "rewarded_ads": True, "store": True}
    assert set(A.FLAG_MASTERS) <= set(A.FLAG_DEFAULTS) and set(A.FLAG_MASTERS.values()) <= set(A.FLAG_DEFAULTS)
    out = A.resolve(None, "ios", 1)
    assert out == {"update_required": False, "min_build": 0, "min_version": "", "store_url": None,
                   "flags": A.FLAG_DEFAULTS, "message": None, "updated": None}
    assert set(A.STORE_URL_PREFIXES) == set(A.PLATFORMS)
    assert all(p.startswith("https://") for prefixes in A.STORE_URL_PREFIXES.values() for p in prefixes)


# ------------------------------------------------------------------------------------------------ strict validation
def test_a_document_that_uses_everything_is_valid():
    assert A.validate(good()) == []
    assert A.validate(good(updated="2027-01-15")) == []
    assert A.validate(without(good(), "flags")) == [] and A.validate(without(good(), "message")) == []
    assert A.validate(good(message=None, _doc="a comment", _why="another")) == []
    assert A.validate(with_platform("web", min_build=7, min_version="2027.03", store_url="https://metroline.app/play")) == []


@pytest.mark.parametrize("bad, needle", [
    ([], "must be a JSON object"),
    (good(schema=2), "schema: must be 1"), (good(schema="1"), "schema"), (good(schema=True), "schema"),
    (good(schema=1.0), "schema"), (without(good(), "schema"), "schema"),
    (good(updated="2026-13-01"), "updated"), (good(updated="07/12/2026"), "updated"), (good(updated=20261207), "updated"),
    (good(updated="2026-12-07T25:00:00Z"), "updated"), (good(updated="2026-12-07 10:00"), "updated"),
    (without(good(), "updated"), "updated"),
    (good(min_build=3), "unknown key 'min_build'"), (good(flag={}), "unknown key 'flag'"),
    (good(_doc=["x"]), "_doc"),
    (good(_released=[14, 9, 7]), "_released: must be an object"), (good(_released="14"), "_released: must be an object"),
    (good(_released={"ios": 14, "android": 9}), "_released: web is missing"),
    (good(_released={"ios": 14, "android": 9, "web": 7, "tvos": 1}), "_released: unknown platform 'tvos'"),
    (good(_released={"ios": "14", "android": 9, "web": 7}), "_released.ios"),
    (good(_released={"ios": 14.0, "android": 9, "web": 7}), "_released.ios"),
    (good(_released={"ios": True, "android": 9, "web": 7}), "_released.ios"),
    (good(_released={"ios": -1, "android": 9, "web": 7}), "_released.ios"),
    (good(_released={"ios": 14, "android": 9, "web": 2_000_000_001}), "_released.web"),
    (good(platforms=[]), "platforms: must be an object"), (without(good(), "platforms"), "platforms"),
    (without(good(), "platforms", "web"), "platforms: web is missing"),
    (dict(good(), platforms=dict(good()["platforms"], visionos={"min_build": 0, "min_version": "", "store_url": None})),
     "unknown platform 'visionos'"),
    (dict(good(), platforms=dict(good()["platforms"], iOS=good()["platforms"]["ios"])), "unknown platform 'iOS'"),
    (with_platform(min_buid=3), "unknown key 'min_buid'"),
    (without(good(), "platforms", "ios", "min_build"), "min_build is missing"),
    (without(good(), "platforms", "ios", "min_version"), "min_version is missing"),
    (without(good(), "platforms", "android", "store_url"), "store_url is missing"),
    (with_platform(min_build=-1), "min_build"), (with_platform(min_build=1.5), "min_build"),
    (with_platform(min_build=12.0), "min_build"), (with_platform(min_build="12"), "min_build"),
    (with_platform(min_build=True), "min_build"), (with_platform(min_build=None), "min_build"),
    (with_platform(min_build=2_000_000_001), "min_build"),
    (with_platform(min_version=1.2), "min_version"), (with_platform(min_version=None), "min_version"),
    (with_platform(min_version="x" * 40), "min_version"), (with_platform(min_version="<b>1.2</b>"), "min_version"),
    (with_platform(store_url="http://apps.apple.com/app/id1"), "store_url"),
    (with_platform(store_url="https://example.com/app"), "store_url"),
    (with_platform(store_url=ANDROID_URL), "store_url"),
    (with_platform(store_url="https://apps.apple.com/app/id1 "), "store_url"),
    (with_platform(store_url="https://apps.apple.com/" + "a" * 300), "store_url"),
    (with_platform(store_url=5), "store_url"),
    (with_platform(store_url=None), "needed when min_build is above 0"),
    (with_platform("web", min_build=1), "needed when min_build is above 0"),
    (with_platform(flags=[]), "platforms.ios.flags"), (with_platform(flags={"pro_engine": False}), "unknown switch 'pro_engine'"),
    (with_platform(flags={"store": "false"}), "platforms.ios.flags.store"),
    (good(flags={"pro_engines": 0}), "flags.pro_engines"), (good(flags={"ads": False}), "unknown switch 'ads'"),
    (good(flags=None), "flags: must be an object"), (good(flags="pro_engines"), "flags: must be an object"),
    (good(message={}), "message: must be null or an object"), (good(message="Update."), "message: must be null"),
    (good(message={"it": "Ciao."}), "fallback language 'en'"),
    (good(message={"en": "Hi.", "IT": "Ciao."}), "'IT' is not a language code"),
    (good(message={"en": "Hi.", "english": "Hi."}), "not a language code"),
    (good(message={"en": "Hi.", "pt-BR": "Oi.", "pt-br": "Oi."}), "differ only by case"),
    (good(message={"en": ""}), "non-empty"), (good(message={"en": "   "}), "non-empty"),
    (good(message={"en": 5}), "non-empty"), (good(message={"en": " Hi."}), "no leading or trailing space"),
    (good(message={"en": "x" * 501}), "at most 500"), (good(message={"en": "a\tb"}), "control characters"),
    (good(message=dict({"en": "Hi."}, **{f"x{chr(97 + i // 26)}{chr(97 + i % 26)}": "Hi." for i in range(40)})), "more than 40"),
    (with_platform(message={"it": "Ciao."}), "platforms.ios.message: the fallback language"),
    (with_platform(message={}), "platforms.ios.message"),
])
def test_validate_refuses(bad, needle):
    problems = A.validate(bad)
    assert problems and any(needle in p for p in problems), problems


# ------------------------------------------------------------------------------------------------ released builds
def test_a_minimum_build_above_the_newest_released_one_is_refused():
    """The one mistake in this file that locks players out: 1200 typed for 12 would tell every iPhone to update to a
    build that does not exist, behind a screen that cannot be dismissed (and for up to 7 days on a phone that is
    offline). The repository's document says which build is really in the store, so the number has to be wrong twice."""
    assert A.RELEASED_KEY == "_released" and A.RELEASED_KEY not in A.TOP_KEYS
    assert A.validate(with_platform(min_build=14)) == []                       # the newest released build itself: fine
    for name, build, newest in (("ios", 15, 14), ("ios", 1200, 14), ("android", 10, 9), ("web", 8, 7)):
        doc = with_platform(name, min_build=build, min_version="9.9", store_url=A.STORE_URL_PREFIXES[name][0] + "x")
        problems = A.validate(doc)
        assert problems == [f"platforms.{name}.min_build: {build} is above the newest released build "
                            f"(_released.{name} = {newest}): every player on {name} would be told to update to a build "
                            f"that does not exist. If build {build} really is in the store, raise _released.{name} as well"]
        assert A.build_source(doc) == (None, problems) and A.build(doc) == (None, problems)
        doc["_released"][name] = build                                         # typed twice: accepted
        assert A.validate(doc) == [] and A.build_source(doc)[1] == []
    # a malformed min_build is reported once, as what it is
    assert len(A.validate(with_platform(min_build=2_000_000_001))) == 1
    assert len(A.validate(with_platform(min_build="1200"))) == 1


def test_the_repository_document_must_say_which_builds_are_released():
    """build_source is what the job, its --check and the deploy check use. The served file and the vectors never
    carry `_released` (comment keys are not served), so build() and validate() do not ask for it."""
    doc = without(good(), "_released")
    assert A.validate(doc) == [] and A.build(doc)[1] == []
    body, problems = A.build_source(doc)
    assert body is None and len(problems) == 1 and problems[0].startswith("_released is missing")
    assert '{"ios": 0, "android": 0, "web": 0}' in problems[0]
    assert A.build_source(good()) == A.build(good()) and A.build_source(good())[1] == []
    assert b"_released" not in A.build_source(good())[0] and "_released" not in A.served_doc(good())
    assert A.build_source([]) == (None, ["must be a JSON object"])


def test_effects_say_in_plain_words_who_is_blocked_and_what_is_off():
    assert A.effects(shipped()) == [
        "ios: no minimum build, nobody is asked to update (newest released build: 0)",
        "android: no minimum build, nobody is asked to update (newest released build: 0)",
        "web: no minimum build, nobody is asked to update (newest released build: 0)",
        "switches: every one at its default (nothing is off)",
        "message: none"]
    assert A.effects(good()) == [
        f'ios: builds below 12 are BLOCKED until they update, shown to the player as "1.2" (newest released build: 14; '
        f"update link: {IOS_URL})",
        "ios: switched OFF: cost_engine, rewarded_ads",
        "android: no minimum build, nobody is asked to update (newest released build: 9)",
        "android: switched OFF: cost_engine",
        "web: no minimum build, nobody is asked to update (newest released build: 7)",
        "web: switched OFF: cost_engine",
        "message: shown in en, it (own message on ios)"]
    # the master switch takes the two finer ones with it, and a platform's own value wins
    doc = good(flags={"pro_engines": False})
    doc["platforms"]["web"]["flags"] = {"pro_engines": True, "store": False}
    lines = A.effects(doc)
    assert "ios: switched OFF: pro_engines, ridership_model, cost_engine, rewarded_ads" in lines
    assert "web: switched OFF: store" in lines
    assert A.effects(without(good(), "_released"))[0].endswith("(newest released build: not stated; update link: " + IOS_URL + ")")


def test_a_message_may_hold_a_line_break_and_other_scripts():
    assert A.validate(good(message={"en": "Line one.\nLine two.", "zh-Hant": "今晚維護。", "sr-Latn-RS": "Zdravo."})) == []


def test_duplicate_keys_and_broken_json_are_refused():
    doc, problems = A.parse('{"schema": 1, "flags": {"store": false}, "flags": {}}')
    assert doc is None and problems == ["duplicate key 'flags'"]
    doc, problems = A.parse('{"schema": 1, "platforms": {"ios": {"min_build": 1, "min_build": 0}}}')
    assert doc is None and problems == ["duplicate key 'min_build'"]
    assert A.parse(b"{not json")[0] is None and "not valid UTF-8 JSON" in A.parse(b"{not json")[1][0]
    assert A.parse(b"\xff\xfe")[0] is None
    doc, problems = A.parse(json.dumps(good()).encode())
    assert doc == good() and problems == []
    assert A.load(os.path.join(ROOT, "no_such_file.json"))[1][0].startswith("not readable")


# ------------------------------------------------------------------------------------------------ served form
def test_served_form_is_canonical_explicit_and_carries_no_comment():
    src = good(_doc="never served")
    body, problems = A.build(src)
    assert problems == [] and body.endswith(b"}\n") and b"never served" not in body and b"_doc" not in body
    served = json.loads(body)
    assert list(served) == ["schema", "updated", "platforms", "flags", "message"]
    assert list(served["platforms"]) == ["ios", "android", "web"]
    assert served["flags"] == dict(A.FLAG_DEFAULTS, cost_engine=False)          # every switch spelt out
    assert list(served["flags"]) == list(A.FLAG_DEFAULTS)
    assert served["platforms"]["ios"] == {"min_build": 12, "min_version": "1.2", "store_url": IOS_URL,
                                          "flags": {"rewarded_ads": False}, "message": {"en": "Only on iPhone."}}
    assert served["platforms"]["android"] == {"min_build": 0, "min_version": "", "store_url": ANDROID_URL, "flags": {}}
    assert list(served["message"]) == ["en", "it"]
    assert "_released" not in served                                             # only in the repository
    # the served file is itself a valid document and publishing it again changes nothing
    assert A.validate(served) == [] and A.build(served)[0] == body
    # the same source always gives the same bytes, whatever the order it was typed in
    shuffled = {k: src[k] for k in reversed(list(src))}
    assert A.build(shuffled)[0] == body
    assert "aggiorna metroline" in body.decode("utf-8").lower()                  # UTF-8, not \\u escapes


def test_build_publishes_nothing_invalid_or_too_large():
    assert A.build(good(schema=3)) == (None, A.validate(good(schema=3)))
    big = good(message={"en": "x" * 500, **{f"x{chr(97 + i // 26)}{chr(97 + i % 26)}": "y" * 500 for i in range(39)}})
    assert A.validate(big) == []
    body, problems = A.build(big)
    assert body is None and "clients refuse more than 16384" in problems[0]
    assert len(A.build(shipped())[0]) < 1024


def test_summary_lists_what_is_switched_off():
    s = A.summary_of(good())
    assert s["min_build"] == {"ios": 12, "android": 0, "web": 0}
    assert s["flags_off"] == ["cost_engine", "ios.rewarded_ads"] and s["message"] == ["en", "it"]


# ------------------------------------------------------------------------------------------------ client rules
def vectors():
    with open(VECTORS, encoding="utf-8") as f:
        return json.load(f)


def body_of(src, docs):
    """The bytes a vector stands for (see the file's _doc)."""
    if src is None:
        return None
    keys = [k for k in ("use", "doc", "body") if k in src]
    assert len(keys) == 1, src
    if keys[0] == "body":
        assert "pad_bytes" not in src
        return None if src["body"] is None else src["body"].encode("utf-8")
    value = docs[src["use"]] if keys[0] == "use" else src["doc"]
    return json.dumps(value, ensure_ascii=False).encode("utf-8") + b" " * src.get("pad_bytes", 0)


def test_client_rules_follow_the_shared_vectors():
    v = vectors()
    assert v["defaults"] == A.resolve(None, "ios", 1)
    names = [case["name"] for case in v["resolve"] + v["choose"]]
    assert len(names) == len(set(names)) and len(v["resolve"]) >= 50 and len(v["choose"]) >= 10
    for case in v["resolve"]:
        got = A.resolve(body_of(case, v["docs"]), case["platform"], case["build"], case["languages"])
        assert set(case["expect"]) <= set(v["defaults"]), case["name"]
        assert got == dict(v["defaults"], **case["expect"]), case["name"]
    for case in v["choose"]:
        fetched, cached = body_of(case["fetched"], v["docs"]), body_of(case["cached"], v["docs"])
        got = A.choose(fetched, cached, case["cached_age_s"])
        assert case["expect"] in ("fetched", "cached", "none")
        assert got is {"fetched": fetched, "cached": cached, "none": None}[case["expect"]], case["name"]
    for case in v["url"]:
        assert A.url(case["now_s"]) == case["expect"]


def test_the_vectors_cover_every_switch_platform_and_named_document():
    v = vectors()
    text = json.dumps(v)
    for name in list(A.FLAG_DEFAULTS) + list(A.PLATFORMS):
        assert f'"{name}"' in text
    used = {c.get("use") for c in v["resolve"]} | {(c[k] or {}).get("use") for c in v["choose"] for k in ("fetched", "cached")}
    assert set(v["docs"]) <= used
    # the named documents are the kind of file the server would publish (the malformed ones are spelt inline)
    for name, doc in v["docs"].items():
        if name != "unknown_keys":
            assert A.validate(doc) == [], name
    assert v["docs"]["initial"] == A.served_doc(shipped())


def test_fail_open_whatever_the_bytes():
    """Nothing a server (or anything in between) can send blocks a client or makes it stricter by accident."""
    defaults = A.resolve(None, "ios", 1)
    for junk in (b"", b"null", b"0", b"[]", b"\xff\xfe\x00", b"{", b'{"schema": 3, "flags": {"store": false}}',
                 b'{"schema": null}', b"<!DOCTYPE html><title>Just a moment...</title>", "{}", b" " * 20000,
                 json.dumps({"schema": 1, "flags": {"store": False}}).encode() + b" " * A.MAX_BYTES):
        assert A.resolve(junk, "ios", 1, ["it"]) == defaults and not A.usable(junk)
    # with a usable file, each part still falls back on its own
    odd = {"schema": 1, "platforms": {"ios": {"min_build": "soon", "flags": 7, "message": 3}}, "flags": [], "message": 9}
    assert A.resolve(json.dumps(odd), "ios", 1, ["it"]) == defaults
    # the two finer switches never stay on under a master that is off
    off = A.resolve(json.dumps({"schema": 1, "flags": {"pro_engines": False, "cost_engine": True}}), "web", None)
    assert off["flags"] == dict(A.FLAG_DEFAULTS, pro_engines=False, ridership_model=False, cost_engine=False)
    assert A.choose(None, json.dumps(odd), 12.5) is not None and A.choose(None, json.dumps(odd), True) is None


def test_the_address_carries_a_five_minute_bucket_and_nothing_else():
    assert A.PUBLIC_URL == "https://data.metroline.app/demand/app_config.json" and A.BUCKET_S == 300
    a, b = A.url(1_800_000_000), A.url(1_800_000_299.9)
    assert a == b == "https://data.metroline.app/demand/app_config.json?t=6000000" and A.url(1_800_000_300) != a
    assert re.fullmatch(r"https://data\.metroline\.app/demand/app_config\.json\?t=\d+", a)
    # the name is one Caddy serves without a change to its configuration: /demand/<lowercase name>.json
    assert re.fullmatch(r"[a-z0-9][a-z0-9_-]*\.json", A.SERVED_NAME)


# ------------------------------------------------------------------------------------------------ the job
@pytest.fixture
def host(tmp_path):
    home = tmp_path / "mtld"
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "METROLINE_HOME": str(home)}

    def run(*args):
        return subprocess.run([sys.executable, "-B", os.path.join(ROOT, "fleet", "publish_app_config.py"), *args],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)

    run.served = home / "data" / "demand" / "app_config.json"
    run.summary = home / "state" / "app_config_summary.json"
    run.tmp = tmp_path
    return run


def test_job_publishes_once_and_then_leaves_the_file_alone(host):
    r = host()
    assert r.returncode == 0 and "app_config.json published" in r.stdout and "switches off: none" in r.stdout, r.stdout + r.stderr
    body = host.served.read_bytes()
    assert body == A.build(shipped())[0]
    assert stat.S_IMODE(host.served.stat().st_mode) == 0o644
    assert os.listdir(host.served.parent) == ["app_config.json"]                 # no temporary file left behind
    summary = json.loads(host.summary.read_text())
    assert summary["action"] == "published" and summary["bytes"] == len(body) and summary["schema"] == 1
    assert re.fullmatch(r"[0-9a-f]{12}", summary["sha12"]) and summary["flags_off"] == []
    assert stat.S_IMODE(host.summary.stat().st_mode) == 0o600
    # `since`: when these bytes were published (the probe allows the apps the previous file for a few minutes after it)
    assert summary["since"] == summary["checked"] and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", summary["since"])
    before = host.served.stat().st_mtime_ns
    aged = dict(summary, since="2026-12-07T00:53:50Z")
    host.summary.write_text(json.dumps(aged))
    r = host()
    assert r.returncode == 0 and "app_config.json unchanged" in r.stdout
    again = json.loads(host.summary.read_text())
    assert host.served.stat().st_mtime_ns == before and again["action"] == "unchanged"
    assert again["since"] == "2026-12-07T00:53:50Z" and again["checked"] > again["since"]      # unchanged bytes keep their time
    # a summary from before the field existed, one for other bytes, a time that is not one or is in the future: now
    for odd in (without(aged, "since"), dict(aged, sha12="0123456789ab"), dict(aged, since="yesterday"),
                dict(aged, since="2999-01-01T00:00:00Z"), [], "x"):
        host.summary.write_text(json.dumps(odd))
        assert host().returncode == 0
        again = json.loads(host.summary.read_text())
        assert again["since"] == again["checked"], odd


def test_job_replaces_the_file_when_the_source_changes(host):
    assert host().returncode == 0
    src = host.tmp / "new.json"
    src.write_text(json.dumps(good(_doc="x")))
    r = host("--source", str(src))
    assert r.returncode == 0 and "app_config.json replaced" in r.stdout
    assert "min_build: ios 12 android 0 web 0" in r.stdout and "switches off: cost_engine, ios.rewarded_ads" in r.stdout
    assert host.served.read_bytes() == A.build(good())[0]
    summary = json.loads(host.summary.read_text())
    assert summary["action"] == "replaced" and summary["min_build"]["ios"] == 12 and summary["message"] == ["en", "it"]
    assert summary["since"] == summary["checked"]                                # new bytes: published now


@pytest.mark.parametrize("text", ['{"schema": 1', json.dumps(good(schema=2)), json.dumps(with_platform(min_buid=1)),
                                  '{"schema": 1, "schema": 1}',
                                  json.dumps(with_platform(min_build=1200)),          # a build nobody can install
                                  json.dumps(without(good(), "_released"))])          # …or no word on what is released
def test_job_publishes_nothing_from_an_invalid_source(host, text):
    assert host().returncode == 0
    served = host.served.read_bytes()
    src = host.tmp / "bad.json"
    src.write_text(text)
    r = host("--source", str(src))
    assert r.returncode == 1 and "INVALID" in r.stdout and "nothing published" in r.stdout
    assert host.served.read_bytes() == served                                    # the file already served stays
    summary = json.loads(host.summary.read_text())
    assert summary["action"] == "error" and summary["problems"] and "sha12" not in summary
    # and on a host that never had the file, nothing appears
    os.remove(host.served)
    assert host("--source", str(src)).returncode == 1 and not host.served.exists()
    assert host("--source", str(host.tmp / "missing.json")).returncode == 1


def test_check_mode_writes_nothing(host):
    r = host("--check")
    assert r.returncode == 0 and r.stdout.encode() == A.build(shipped())[0]
    assert not host.served.exists() and not host.summary.exists()
    # in plain words, apart from the file itself: who must update and what is off
    assert r.stderr.splitlines()[1:] == ["What this file does to the players once it is deployed:"] + [
        f"  {line}" for line in A.effects(shipped())]
    src = host.tmp / "forced.json"
    src.write_text(json.dumps(good()))
    r = host("--check", "--source", str(src))
    assert r.returncode == 0 and "  ios: builds below 12 are BLOCKED until they update" in r.stderr
    assert "BLOCKED" not in r.stdout and not host.served.exists()
    src.write_text(json.dumps(with_platform(min_build=1200)))
    r = host("--check", "--source", str(src))
    assert r.returncode == 1 and "1200 is above the newest released build (_released.ios = 14)" in r.stdout
    src = host.tmp / "bad.json"
    src.write_text("[]")
    assert host("--check", "--source", str(src)).returncode == 1 and not host.summary.exists()


# ------------------------------------------------------------------------------------------------ jobs.json, docs
def test_the_job_runs_first_at_every_tick_and_is_light():
    with open(os.path.join(ROOT, "jobs.json")) as f:
        jobs = json.load(f)["jobs"]
    ids = [j["id"] for j in jobs]
    job = jobs[0]
    assert job["id"] == "app_config" and ids.index("app_config") < ids.index("health")     # health checks the served file
    assert job["enabled"] is True and not job.get("heavy") and job["cmd"] == ["python3", "fleet/publish_app_config.py"]
    assert job["every_minutes"] == 1 and job["timeout_minutes"] <= 2                        # due at every 10-minute tick


def test_the_contract_document_names_everything_the_code_knows():
    with open(os.path.join(ROOT, "docs", "APP_CONFIG.md"), encoding="utf-8") as f:
        text = f.read()
    for name in list(A.FLAG_DEFAULTS) + list(A.PLATFORMS) + list(A.PLATFORM_KEYS) + list(A.TOP_KEYS):
        assert f"`{name}`" in text, name
    for needle in (A.PUBLIC_URL, '"schema": 1', "fail-open", "?t=", str(A.MAX_BYTES), "7 days", "app_config_vectors.json",
                   A.SERVE_CACHE_CONTROL, f"`{A.RELEASED_KEY}`",
                   *(p for prefixes in A.STORE_URL_PREFIXES.values() for p in prefixes)):
        assert needle in text, needle
    # the freshness is promised by the header the file is served with, never by "whatever the CDN does"
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
        readme = f.read()
    for doc in (text, readme):
        flat = " ".join(doc.split())
        assert "whatever TTL the CDN applies" not in flat and "whatever the CDN caches" not in flat
        assert A.SERVE_CACHE_CONTROL in flat
    assert A.SERVE_MAX_AGE_S == A.BUCKET_S == 300 and f"max-age={A.SERVE_MAX_AGE_S}" in A.SERVE_CACHE_CONTROL
    # the example in the document is the file as shipped
    block = re.search(r"```json\n(\{.*?\n\})\n```", text, re.S)
    assert block and json.loads(block.group(1)) == A.served_doc(shipped())


def test_the_new_public_files_carry_no_address_and_no_private_host():
    """This repository is public: only the public domain, no IP address, no e-mail address."""
    paths = [SOURCE, VECTORS, os.path.join(ROOT, "docs", "APP_CONFIG.md"), os.path.join(ROOT, "fleet", "app_config.py"),
             os.path.join(ROOT, "fleet", "publish_app_config.py")]
    for path in paths:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text), path
        assert not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text), path
        hosts = set(re.findall(r"https?://([A-Za-z0-9.-]+)", text))
        assert hosts <= {"data.metroline.app", "metroline.app", "apps.apple.com", "play.google.com", "example.com"}, (path, hosts)
