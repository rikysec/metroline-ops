"""The workflow that runs the external probe (.github/workflows/probe.yml): every 15 minutes and by hand, with no
permission, no secret and no third-party action, and within the time the script may take. Read as text: no YAML
library is needed for a file this small."""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "probe"))
import check as P  # noqa: E402

with open(os.path.join(ROOT, ".github", "workflows", "probe.yml"), encoding="utf-8") as _f:
    TEXT = _f.read()
CODE = "\n".join(line.split(" #")[0] for line in TEXT.splitlines() if not line.lstrip().startswith("#"))


def test_it_runs_every_15_minutes_and_by_hand():
    crons = re.findall(r'^\s+- cron: "([^"]+)"', CODE, re.M)
    assert len(crons) == 1
    minute, hour, day, month, weekday = crons[0].split()
    minutes = sorted(int(m) for m in minute.split(","))
    assert (hour, day, month, weekday) == ("*", "*", "*", "*") and len(minutes) == 4
    assert all((b - a) % 60 == 15 for a, b in zip(minutes, minutes[1:] + minutes[:1]))
    assert 0 not in minutes                                    # scheduled runs are delayed most at the top of the hour
    # the reminders (a quiet repository, a daily job that is ko) fail every run that starts within one hour: four at
    # most, however late GitHub starts them
    assert len(minutes) == P.ALERT_FIRST_S // (15 * 60) == 4
    assert re.search(r"^  workflow_dispatch:", CODE, re.M) and "test_alert:" in CODE
    assert "pull_request" not in CODE and re.search(r"^  push:", CODE, re.M) is None


def test_it_holds_no_permission_no_secret_and_uses_no_action():
    assert re.search(r"^permissions: \{\}$", CODE, re.M)
    assert len(re.findall(r"permissions:", CODE)) == 1         # no job widens it
    assert "secrets." not in CODE and "github.token" not in CODE and "GITHUB_TOKEN" not in CODE
    assert re.search(r"^\s*-?\s*uses:", CODE, re.M) is None     # plain git instead of an action
    hosts = set(re.findall(r"https?://([A-Za-z0-9.-]+)", TEXT))
    assert hosts == set()                                      # the addresses live in probe/check.py
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", TEXT) and not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", TEXT)
    # the only expression is the boolean input of the manual run, passed through the environment
    assert re.findall(r"\$\{\{(.*?)\}\}", CODE) == [" inputs.test_alert "]


def test_it_runs_the_script_of_the_commit_within_its_time():
    assert "python3 -B src/probe/check.py" in CODE
    assert 'fetch --quiet --depth 1 origin "$GITHUB_SHA"' in CODE and "checkout --quiet FETCH_HEAD" in CODE
    assert 'PROBE_LAST_COMMIT_EPOCH=$(git -C src log -1 --format=%ct)" >> "$GITHUB_ENV"' in CODE
    assert "PROBE_TEST_ALERT: ${{ inputs.test_alert }}" in CODE
    timeout = int(re.search(r"timeout-minutes: (\d+)", CODE).group(1))
    worst = P.ATTEMPTS * P.REQUESTS_PER_LOOK * P.TIMEOUT_S + (P.ATTEMPTS - 1) * P.WAIT_S
    assert worst < (timeout - 2) * 60 and timeout <= 14       # ends before the next run starts
    assert re.search(r"^    name: data\.metroline\.app$", CODE, re.M) and re.search(r"^name: probe$", CODE, re.M)
    assert "runs-on: ubuntu-latest" in CODE


def test_plain_values_cannot_be_misread_as_yaml():
    """An unquoted value with ': ' inside is a YAML error, and GitHub then runs nothing at all."""
    in_block = None
    for line in CODE.splitlines():
        indent = len(line) - len(line.lstrip())
        if in_block is not None and (indent > in_block or not line.strip()):
            continue                                            # the lines of a `run: |` script
        in_block = None
        m = re.match(r"\s*(?:- )?[A-Za-z_-]+:(?: (.*))?$", line)
        assert m or not line.strip(), line
        value = (m.group(1) or "") if m else ""
        if value == "|":
            in_block = indent
        elif value and value[0] not in "\"'{[":
            assert ": " not in value and not value.endswith(":"), line
    assert "\t" not in TEXT
