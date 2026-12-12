"""The workflow that runs the external probe (.github/workflows/probe.yml): every 30 minutes and by hand, within the
minutes a private repository gets for free, with one read-only permission, no secret and no third-party action, and
within the time the script may take. Nothing in it can keep a failed check from failing the run. The run's own token
reaches the fetch step only, and is never printed nor stored; the fetch script is also run here with stand-ins for
git, curl and base64 to see where the token goes, and a real git reads back what it was given. Offline. Read as text:
no YAML library is needed for a file this small."""
import base64
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "probe"))
import check as P  # noqa: E402

with open(os.path.join(ROOT, ".github", "workflows", "probe.yml"), encoding="utf-8") as _f:
    TEXT = _f.read()
CODE = "\n".join(line.split(" #")[0] for line in TEXT.splitlines() if not line.lstrip().startswith("#"))


def as_github_reads_it(text):
    """The workflow without its YAML comments, but with every `run: |` script whole. A `#` line of a script is a shell
    comment, not a YAML one: GitHub fills in any `${{ }}` there too, into the script file it writes on the runner,
    before the shell ever sees it."""
    out, block = [], None
    for line in text.splitlines():
        indent = len(line) - len(line.lstrip())
        if block is not None and (not line.strip() or indent > block):
            out.append(line)                                    # a line of a block scalar, as it is
            continue
        block = None
        if line.lstrip().startswith("#"):
            continue                                            # a YAML comment: GitHub never reads it
        code = line.split(" #")[0]
        out.append(code)
        if re.search(r": [|>][-+]?$", code.rstrip()):
            block = indent
    return "\n".join(out)


EVALUATED = as_github_reads_it(TEXT)
# GitHub Free includes $12 of compute a month for private repositories: 2,000 minutes at $0.006 on a Linux 2-core
# runner (ubuntu-latest), each job rounded up to whole minutes (README, "Limits")
FREE_MINUTES = 2000


def steps():
    """[(name, text)] of the job's steps, in order (comments dropped)."""
    return [(part.splitlines()[0], part) for part in re.split(r"^      - name: ", CODE, flags=re.M)[1:]]


def script_lines(step_text):
    """The shell lines of a step's `run: |` block, stripped, comments and blank lines dropped."""
    block = step_text.split("run: |\n", 1)[1]
    return [ln.strip() for ln in block.splitlines() if ln.strip()]


def step_env(step_text):
    """{name: value as written} of a step's `env:` block."""
    found = re.search(r"^        env:\n((?:          .*\n)*)", step_text + "\n", re.M)
    pairs = {}
    for line in found.group(1).splitlines() if found else []:
        m = re.fullmatch(r"          ([A-Za-z_][A-Za-z0-9_]*): (.+)", line)
        assert m, line
        pairs[m.group(1)] = m.group(2)
    return pairs


def test_it_runs_every_30_minutes_and_by_hand():
    crons = re.findall(r'^\s+- cron: "([^"]+)"', CODE, re.M)
    assert len(crons) == 1
    minute, hour, day, month, weekday = crons[0].split()
    minutes = sorted(int(m) for m in minute.split(","))
    assert (hour, day, month, weekday) == ("*", "*", "*", "*") and len(minutes) == 2
    assert all((b - a) % 60 == 30 for a, b in zip(minutes, minutes[1:] + minutes[:1]))
    assert not {0, 30} & set(minutes)                          # scheduled runs are delayed most at the top of the hour
    # the reminders (a quiet repository, a daily job that is ko) fail every run that starts within one hour: two when
    # GitHub starts them on time
    assert len(minutes) == P.ALERT_FIRST_S // (30 * 60) == 2
    # a private repository pays for its minutes, one at least per run: a 31-day month of runs of a healthy host stays
    # within GitHub Free with 500 minutes to spare (a host that is down costs about 5 a run)
    assert 24 * len(minutes) * 31 <= FREE_MINUTES - 500
    assert re.search(r"^  workflow_dispatch:", CODE, re.M) and "test_alert:" in CODE
    assert "pull_request" not in CODE and re.search(r"^  push:", CODE, re.M) is None


def test_it_holds_one_read_only_permission_no_secret_and_uses_no_action():
    block = re.search(r"^permissions:\n((?:  .*\n)*)", CODE + "\n", re.M)
    assert block and block.group(1).splitlines() == ["  contents: read"]
    assert len(re.findall(r"permissions:", CODE)) == 1         # no job widens it
    # read as GitHub fills it in: the shell comments of the scripts count, the YAML comments do not
    assert "secrets." not in EVALUATED and "GITHUB_TOKEN" not in EVALUATED
    assert re.search(r"^\s*-?\s*uses:", CODE, re.M) is None     # plain git instead of an action
    hosts = set(re.findall(r"https?://([A-Za-z0-9.-]+)", TEXT))
    assert hosts == set()                                      # the addresses live in probe/check.py
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", TEXT) and not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", TEXT)
    # the only expressions: the run's own token (for the fetch step) and the boolean input of the manual run, both
    # passed through the environment of one step; none in a script, not even in a shell comment
    assert sorted(re.findall(r"\$\{\{(.*?)\}\}", EVALUATED)) == [" github.token ", " inputs.test_alert "]
    assert sorted(re.findall(r"\$\{\{(.*?)\}\}", CODE)) == [" github.token ", " inputs.test_alert "]
    assert as_github_reads_it("a: 1 # ${{ x }}\n# ${{ y }}\nb: |\n  # ${{ z }}\n  c # ${{ w }}\nd: 2\n") == \
        "a: 1\nb: |\n  # ${{ z }}\n  c # ${{ w }}\nd: 2"


def test_the_token_reaches_the_fetch_step_only_and_is_never_printed_or_stored():
    (fetch_name, fetch), (check_name, check) = steps()
    assert fetch_name.startswith("Fetch this repository") and check_name == "Check the data host"
    # given as an environment variable of the fetch step, not of the workflow or the job (it would reach every step)
    assert re.findall(r"^ +([A-Z_]+): \$\{\{ github\.token \}\}$", CODE, re.M) == ["TOKEN"]
    assert re.search(r"^        env:\n          TOKEN: \$\{\{ github\.token \}\}$", fetch, re.M)
    assert re.search(r"^(?:    )?env:", CODE, re.M) is None
    # and nothing next to it: no variable that makes git or curl print what they send (GIT_CURL_VERBOSE,
    # GIT_TRACE_CURL, GIT_TRACE_REDACT=0…)
    assert step_env(fetch) == {"TOKEN": "${{ github.token }}"}
    assert step_env(check) == {"PROBE_TEST_ALERT": "${{ inputs.test_alert }}"}
    # the step that runs check.py has none, under any name
    assert "token" not in check.lower() and "secret" not in check.lower() and "github." not in check
    lines = script_lines(fetch)
    uses = [ln for ln in lines if "TOKEN" in ln]
    # two uses, each a printf straight into a pipe: base64 for git's header, curl's standard input for the API
    assert len(uses) == 2 and all(re.search(r"""printf '[^']*%s[^']*' "\$TOKEN" (\||\\$)""", ln) for ln in uses)
    i, j = lines.index(uses[0]), lines.index(uses[1])
    assert "TOKEN" not in lines[j + 1] and lines[j + 1].startswith("| curl ")
    assert lines[i - 1] == 'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="http.$GITHUB_SERVER_URL/.extraheader" \\'
    assert uses[0] == ("""GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$TOKEN" """
                       """| base64 -w0)" \\""")
    assert lines[i + 1] == 'git -C src fetch --quiet --depth 1 origin "$GITHUB_SHA"'    # the header: this command only
    assert uses[1] == """private=$(printf 'Authorization: Bearer %s\\n' "$TOKEN" \\"""
    assert lines[j + 1] == '| curl -fsS --max-time 20 -H @- "$GITHUB_API_URL/repos/$GITHUB_REPOSITORY" \\'
    # never stored: nothing writes git's configuration and the remote's address carries no credentials
    assert re.search(r"\bgit\b[^\n]*\bconfig\b", CODE) is None
    assert 'git -C src remote add origin "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY.git"' in lines
    assert "@" not in CODE.replace(" -H @- ", " ")                # no user:password@ in any address
    # never printed: no shell trace, no dump of the environment; whatever is echoed or written to a file carries no
    # header, and GITHUB_ENV gets the two plain values only
    assert "set -x" not in CODE and "xtrace" not in CODE and "printenv" not in CODE
    assert re.search(r"\benv\b *$", CODE, re.M) is None
    for ln in lines:
        if re.search(r"\becho\b|>|\btee\b|GITHUB_ENV|GITHUB_OUTPUT|GITHUB_STEP_SUMMARY", ln):
            assert "TOKEN" not in ln and "AUTHORIZATION" not in ln.upper(), ln
        for target in re.findall(r">>?\s*(\"[^\"]*\"|[^\s)]+)", ln):
            assert target in ('"$GITHUB_ENV"', "/dev/null"), ln
    assert [ln for ln in lines if "GITHUB_ENV" in ln] == [
        'echo "PROBE_LAST_COMMIT_EPOCH=$(git -C src log -1 --format=%ct)" >> "$GITHUB_ENV"',
        'echo "PROBE_REPO_PRIVATE=$private" >> "$GITHUB_ENV"']


def test_it_runs_the_script_of_the_commit_within_its_time():
    assert "python3 -B src/probe/check.py" in CODE
    assert 'fetch --quiet --depth 1 origin "$GITHUB_SHA"' in CODE and "checkout --quiet FETCH_HEAD" in CODE
    assert 'PROBE_LAST_COMMIT_EPOCH=$(git -C src log -1 --format=%ct)" >> "$GITHUB_ENV"' in CODE
    assert "PROBE_TEST_ALERT: ${{ inputs.test_alert }}" in CODE
    timeout = int(re.search(r"timeout-minutes: (\d+)", CODE).group(1))
    worst = P.ATTEMPTS * P.REQUESTS_PER_LOOK * P.TIMEOUT_S + (P.ATTEMPTS - 1) * P.WAIT_S
    # the script's worst case plus the fetch fits; a run that hangs is cut off, and billed, at 12 minutes at most
    assert worst < (timeout - 2) * 60 and timeout <= 12
    assert re.search(r"^    name: data\.metroline\.app$", CODE, re.M) and re.search(r"^name: probe$", CODE, re.M)
    assert "runs-on: ubuntu-latest" in CODE


def test_nothing_can_keep_a_failed_check_from_failing_the_run():
    """The alert is GitHub's own e-mail for a failed run: no `continue-on-error`, no `if:` that skips a step or the
    job, no `|| true` after check.py, and no key that nobody looked at, at any level."""
    assert re.findall(r"^([A-Za-z_-]+):", CODE, re.M) == ["name", "on", "permissions", "jobs"]
    jobs = CODE.split("\njobs:\n", 1)[1]
    assert re.findall(r"^  ([A-Za-z_-]+):", jobs, re.M) == ["probe"]
    assert re.findall(r"^    ([A-Za-z_-]+):", jobs, re.M) == ["name", "runs-on", "timeout-minutes", "steps"]
    (_, fetch), (_, check) = steps()
    for text in (fetch, check):
        assert re.findall(r"^        ([A-Za-z_-]+):", text, re.M) == ["env", "run"]
    assert check.split("\n        run: ", 1)[1].strip() == "python3 -B src/probe/check.py"
    assert "continue-on-error" not in EVALUATED and re.search(r"^\s*-?\s*if:", EVALUATED, re.M) is None
    assert "|| true" not in EVALUATED and "|| :" not in EVALUATED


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


# ------------------------------------------------------------------------------------------------ the fetch, run
FAKE_TOKEN = "fake-run-token-for-the-test-0123456789"
_STAND_IN = """#!{python}
import json, os, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
seen = {{"tool": name, "argv": args, "stdin": sys.stdin.read() if name in ("curl", "base64") else "",
        "env": dict(os.environ)}}
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(seen) + "\\n")
if name == "base64":
    import base64
    assert args == ["-w0"], args
    sys.stdout.write(base64.b64encode(seen["stdin"].encode()).decode())
elif name == "git" and args[-2:] == ["-1", "--format=%ct"]:
    print(1800000000)
elif name == "curl":
    answer = os.environ["FAKE_ANSWER"]
    if answer == "fail":
        sys.stderr.write("curl: (22) The requested URL returned error: 403\\n")
        sys.exit(22)
    sys.stdout.write(answer)
"""


FROM_THE_SHELL = {"PWD", "OLDPWD", "SHLVL", "_", "LC_CTYPE"}      # set by bash, or by Python itself (PEP 538)


def run_fetch(tmp_path, answer):
    """Run the fetch step's script as GitHub does (bash -e, with the step's own `env:`) with stand-ins for git, curl
    and base64 that record what they were given. (stdout + stderr, the GITHUB_ENV file, [records]); each record's
    "extra" is what its tool found in its environment beyond the runner's variables and the step's TOKEN."""
    fetch = next(text for name, text in steps() if name.startswith("Fetch"))
    script = TEXT.split("run: |\n", 1)[1].split("\n      - name: ", 1)[0]          # with its comments, as GitHub has it
    assert script_lines(fetch) == [ln.strip() for ln in script.splitlines()
                                   if ln.strip() and not ln.lstrip().startswith("#")]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("git", "curl", "base64"):
        (bin_dir / tool).write_text(_STAND_IN.format(python=sys.executable))
        (bin_dir / tool).chmod(0o755)
    (bin_dir / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (bin_dir / "python3").chmod(0o755)
    (tmp_path / "step.sh").write_text(script)
    runner = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin", "FAKE_ANSWER": answer,
              "FAKE_LOG": str(tmp_path / "log.jsonl"), "GITHUB_ENV": str(tmp_path / "github_env"),
              "GITHUB_SERVER_URL": "https://git.example.com", "GITHUB_API_URL": "https://api.example.com",
              "GITHUB_REPOSITORY": "someone/metroline-ops", "GITHUB_SHA": "0123456789abcdef" * 2 + "01234567"}
    own = {k: FAKE_TOKEN if v == "${{ github.token }}" else v.strip('"') for k, v in step_env(fetch).items()}
    done = subprocess.run(["bash", "-e", str(tmp_path / "step.sh")], cwd=tmp_path, env={**runner, **own},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    records = [json.loads(ln) for ln in (tmp_path / "log.jsonl").read_text().splitlines()]
    for r in records:
        assert r["env"].get("TOKEN") == FAKE_TOKEN        # a variable of the step reaches each of its processes
        r["extra"] = {k: v for k, v in r["env"].items()
                      if k not in runner and k != "TOKEN" and k not in FROM_THE_SHELL and not k.startswith("__")}
    return done.stdout + done.stderr, (tmp_path / "github_env").read_text(), records


@pytest.mark.parametrize("answer, private", [
    ('{"id": 1, "private": true, "visibility": "private"}', "true"),
    ('{"id": 1, "private": false, "visibility": "public"}', "false"),
    ('{"id": 1, "private": "yes"}', "false"),                 # only a real true counts
    ('{"message": "Resource not accessible by integration"}', "unknown"),
    ("<html>", "unknown"),
    ("fail", "unknown"),                                     # GitHub did not answer: the step goes on
])
def test_the_fetch_step_gives_the_token_to_git_and_curl_only_and_says_whether_the_repository_is_private(
        tmp_path, answer, private):
    log, github_env, records = run_fetch(tmp_path, answer)
    assert github_env == f"PROBE_LAST_COMMIT_EPOCH=1800000000\nPROBE_REPO_PRIVATE={private}\n"
    assert f"Repository private: {private}" in log
    header = "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{FAKE_TOKEN}".encode()).decode()
    gits = [r for r in records if r["tool"] == "git"]
    assert [r["argv"][:3] for r in gits] == [["-c", "init.defaultBranch=main", "init"], ["-C", "src", "remote"],
                                             ["-C", "src", "fetch"], ["-C", "src", "checkout"], ["-C", "src", "log"]]
    # git gets the header in the environment of the fetch alone, for this server alone, and nothing else there (no
    # trace or verbose switch, from the step's env or from the script)
    assert gits[2]["extra"] == {"GIT_CONFIG_COUNT": "1",
                                "GIT_CONFIG_KEY_0": "http.https://git.example.com/.extraheader",
                                "GIT_CONFIG_VALUE_0": header}
    assert all(r["extra"] == {} for r in records if r is not gits[2]), [r["extra"] for r in records]
    assert gits[1]["argv"][3:] == ["add", "origin", "https://git.example.com/someone/metroline-ops.git"]
    # curl gets it on its standard input, base64 only the pair it encodes
    (curl,) = [r for r in records if r["tool"] == "curl"]
    assert curl["stdin"] == f"Authorization: Bearer {FAKE_TOKEN}\n"
    assert curl["argv"] == ["-fsS", "--max-time", "20", "-H", "@-",
                            "https://api.example.com/repos/someone/metroline-ops"]
    (b64,) = [r for r in records if r["tool"] == "base64"]
    assert b64["stdin"] == f"x-access-token:{FAKE_TOKEN}"
    # nowhere else: no command line, no output of the step, nothing for the later steps
    encoded = header.split()[-1]
    for secret in (FAKE_TOKEN, encoded):
        assert not any(secret in arg for r in records for arg in r["argv"])
        assert secret not in log and secret not in github_env


def test_a_real_git_sends_the_header_to_this_server_only(tmp_path):
    """The configuration the fetch step hands to git, read back by a real git (offline: it only reads configuration):
    it applies to the repository's address and to no other host."""
    git = shutil.which("git")
    if not git:
        pytest.skip("no git")
    _, _, records = run_fetch(tmp_path, "fail")
    given = [r for r in records if r["tool"] == "git"][2]["extra"]
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, **given}

    def header_for(url):
        return subprocess.run([git, "config", "--get-urlmatch", "http.extraheader", url], cwd=tmp_path, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    found = header_for("https://git.example.com/someone/metroline-ops.git")
    assert found.returncode == 0 and found.stdout.strip() == given["GIT_CONFIG_VALUE_0"], found.stderr
    for elsewhere in ("https://elsewhere.example.com/someone/metroline-ops.git", "http://git.example.com/x.git"):
        assert header_for(elsewhere).returncode == 1 and header_for(elsewhere).stdout == "", elsewhere
