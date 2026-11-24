#!/usr/bin/env python3
"""
mtl_paths.py — where the data jobs live on the data host: one rule for the agent and every fleet script.

Layout on the host (an unprivileged user that holds no secrets):

    ~/mtld/app -> releases/<release>   this repository, deployed as an immutable copy (nothing is pulled from GitHub)
    ~/mtld/venv -> venvs/<lock hash>   Python 3.11 with the pinned wheels of fleet/requirements-fleet.txt
    ~/mtld/state/                      PRIVATE: job state, logs, Overpass cache, GHSL tiles, worldbank.json,
                                       private_status.json (never served)
    ~/mtld/data/demand/                PUBLIC: the folder Caddy serves as https://data.metroline.app/demand/

Environment (set by the launchd wrapper on the host; every variable is optional, an empty value counts as unset):

    METROLINE_HOME       the tree root                     default ~/mtld
    METROLINE_OPS_REPO   the code                          default: the repository this file belongs to
    METROLINE_OPS_STATE  the private state folder          default $METROLINE_HOME/state
    METROLINE_DATA_ROOT  the folder Caddy serves           default $METROLINE_HOME/data
    METROLINE_DATA       the demand folder itself          default $METROLINE_DATA_ROOT/demand

No Homebrew path and no folder of the previous data host. Standard library only, Python >= 3.9.
"""
from __future__ import annotations

import os

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_DEFAULT = os.path.dirname(HERE)


def _get(env, name):
    value = env.get(name)
    return value if value else None


def resolve(env=None) -> dict:
    """{'home', 'repo', 'state', 'data_root', 'data'} as absolute paths."""
    env = os.environ if env is None else env
    user_home = _get(env, "HOME") or os.path.expanduser("~")
    home = _get(env, "METROLINE_HOME") or os.path.join(user_home, "mtld")
    repo = _get(env, "METROLINE_OPS_REPO") or REPO_DEFAULT
    state = _get(env, "METROLINE_OPS_STATE") or os.path.join(home, "state")
    data_root = _get(env, "METROLINE_DATA_ROOT") or os.path.join(home, "data")
    data = _get(env, "METROLINE_DATA") or os.path.join(data_root, "demand")
    return {k: os.path.abspath(os.path.expanduser(v)) for k, v in
            (("home", home), ("repo", repo), ("state", state), ("data_root", data_root), ("data", data))}


def export(paths: dict, env: dict) -> dict:
    """Write the resolved paths back into an environment for a child process (every script then agrees)."""
    env["METROLINE_HOME"] = paths["home"]
    env["METROLINE_OPS_REPO"] = paths["repo"]
    env["METROLINE_OPS_STATE"] = paths["state"]
    env["METROLINE_DATA_ROOT"] = paths["data_root"]
    env["METROLINE_DATA"] = paths["data"]
    return env


if __name__ == "__main__":
    import json
    print(json.dumps(resolve(), indent=2))
