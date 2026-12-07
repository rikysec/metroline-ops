#!/usr/bin/env python3
"""publish_app_config.py — publishes the app config file (job `app_config`, every tick).

Source of truth: app_config.json at the root of this repository (contract: docs/APP_CONFIG.md, rules in code:
fleet/app_config.py). The job validates it, builds the canonical served form (known keys only, every switch spelt
out) and publishes it atomically as <served folder>/app_config.json, i.e.
https://data.metroline.app/demand/app_config.json, when the served file is missing or different. Idempotent and
standard library only: it runs at every tick, so a deploy of this repository is all it takes to change the file.

An invalid source publishes nothing: the file already served stays, the job exits 1 (`ko` in the public status)
and the summary says why. The deploy refuses such a commit before it goes live (tests, then ops_agent.py --controllo),
so this is the last line of defence, not the first. "Invalid" includes a minimum build above the newest released one
(`_released` in the source, fleet/app_config.py build_source): the one mistake that would lock every player out.

Writes <state>/app_config_summary.json (the agent copies schema, updated, the first 12 hex digits of the served
file's SHA-256 and `since`, the time those bytes were published, into the public status: the probe compares them
with what the CDN serves, and after `since` plus a few minutes also with what the apps are served).

    python3 fleet/publish_app_config.py            publish when missing or different
    python3 fleet/publish_app_config.py --check    validate; print what would be served (standard output) and, in
                                                   plain words, what it does to the players (standard error: who is
                                                   BLOCKED until they update, what is switched off); writes nothing

Paths: fleet/mtl_paths.py.
"""
import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import app_config  # noqa: E402
import mtl_paths  # noqa: E402

SOURCE = os.path.join(os.path.dirname(HERE), "app_config.json")
SUMMARY_NAME = "app_config_summary.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_atomic(path: str, raw: bytes, mode: int) -> None:
    """Temporary file beside the target + rename: never half-written (Caddy does not serve *.tmp)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def published_since(previous, sha12: str, action: str, now: str) -> str:
    """When the bytes being served were published: now if this run wrote them, else the time the previous summary
    gives for the same bytes, else now (a summary written before this field existed)."""
    if action == "unchanged" and isinstance(previous, dict) and previous.get("sha12") == sha12:
        since = previous.get("since")
        if isinstance(since, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", since) and since <= now:
            return since
    return now


def read_summary(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--source", default=SOURCE, help="the document to publish (default: the repository's app_config.json)")
    ap.add_argument("--check", action="store_true", help="validate and print the served form; write nothing")
    args = ap.parse_args(argv)
    paths = mtl_paths.resolve()
    dest = os.path.join(paths["data"], app_config.SERVED_NAME)
    summary_path = os.path.join(paths["state"], SUMMARY_NAME)
    summary = {"checked": now_iso()}

    doc, problems = app_config.load(args.source)
    body = None
    if not problems:
        body, problems = app_config.build_source(doc)
    if problems:
        for p in problems:
            print(f"app_config.json INVALID: {p}")
        print("nothing published: the file already served stays as it is")
        summary.update({"action": "error", "problems": problems[:20]})
        if not args.check:
            write_atomic(summary_path, (json.dumps(summary, indent=2, ensure_ascii=False) + "\n").encode(), 0o600)
        return 1

    if args.check:
        sys.stdout.write(body.decode("utf-8"))
        sys.stdout.flush()
        print("\nWhat this file does to the players once it is deployed:", file=sys.stderr)
        for line in app_config.effects(doc):
            print(f"  {line}", file=sys.stderr)
        return 0
    try:
        with open(dest, "rb") as f:
            current = f.read()
    except OSError:
        current = None
    if current == body:
        action = "unchanged"
    else:
        write_atomic(dest, body, 0o644)
        action = "published" if current is None else "replaced"
    sha12 = hashlib.sha256(body).hexdigest()[:12]
    summary.update({"action": action, "bytes": len(body), "sha12": sha12,
                    "since": published_since(read_summary(summary_path), sha12, action, summary["checked"])})
    summary.update(app_config.summary_of(doc))
    write_atomic(summary_path, (json.dumps(summary, indent=2, ensure_ascii=False) + "\n").encode(), 0o600)
    builds = " ".join(f"{name} {n}" for name, n in summary["min_build"].items())
    print(f"{app_config.SERVED_NAME} {action} {len(body)} B sha {summary['sha12']} updated {summary['updated']} | "
          f"min_build: {builds} | switches off: {', '.join(summary['flags_off']) or 'none'} | "
          f"message: {', '.join(summary['message']) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
