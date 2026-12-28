# metroline-ops — the data jobs behind data.metroline.app

The Metroline app downloads its demand data (GHSL grids, terrain, points of interest) from
`https://data.metroline.app/demand/…`: static files served by Caddy on a home server, behind a Cloudflare Tunnel.
This repository holds the scripts that bake those files and the small agent that schedules them on the server.
It also holds the one file the apps read at launch, with the minimum build and the emergency switches
([The app config file](#the-app-config-file)).
Only scripts, city lists and job tables live here — no secrets, no server names, no logs — so it can stay public.

## Operating model (since November 2026)

**Nothing is pulled from GitHub any more.** The previous host ran a launcher that fetched this repository every
10 minutes and executed whatever it found: push access was code execution on the server. That launcher is retired
(`agent/launcher.py` and `agent/app.metroline.ops.plist` are deleted). Now:

1. The dev side commits here as usual. A push runs nothing on the server. (The only GitHub Actions workflow of
   this repository, [the external probe](#the-external-probe), runs on GitHub's side and only reads two public
   addresses.)
2. It deploys a commit with `deploy-dati.sh` (part of the server kit in the app repository): tests first, then a
   `git archive` of that commit unpacked over ssh into a new, read-only release on the server
   (`~/mtld/releases/<date>-<time>-<sha7>`), a Python 3.11 environment built for the hash of
   `fleet/requirements-fleet.txt` (reused when the file did not change), a `DEPLOYED` file with the commit,
   `agent/ops_agent.py --controllo` run on the new release **before** it goes live, then an atomic switch of the
   `app` and `venv` links. If the first tick of the new release does not report the new commit, the links go back
   to the previous release (the last five are kept).
3. launchd starts the agent on the live release every 10 minutes, as an unprivileged user that holds no secrets and
   runs nothing but these jobs and the static file server.

`bootstrap.sh` and the `commands/` folder belong to the old model: the agent no longer reads `commands/`, and
`bootstrap.sh` can no longer install anything (it stops when it does not find the launcher). Both are kept only
until they are deleted from the repository; do not use them.

## What runs on the server

| Piece | Where on the server | What |
|---|---|---|
| `agent/ops_agent.py` | `~/mtld/app` (the live release), every 600 s | lock, due jobs one at a time (heartbeat every 5 minutes while one runs), one-shot commands, the two status files |
| `agent/guard.py` | imported by the agent | start gate and sentinel of the heavy jobs (below) |
| `agent/health.py` | job `health` | local Caddy answers with the right cache headers; served file counts |
| `jobs.json` | release | the job table (cadence, timeout, heavy, guard thresholds) |
| `app_config.json`, `fleet/publish_app_config.py` | release, job `app_config` | the file the apps read at launch (minimum build, emergency switches) and the job that publishes it (below) |
| `fleet/mtl_paths.py` | imported by everything | the one place where paths are decided (environment variables below) |
| `fleet/*.py` | jobs | the bakes (POI, GHSL grids and terrain, pinned terrain) and the layer sources (fetch and clip only) |
| `~/mtld/state/` | private | job state, logs, Overpass cache (kept 200 days), GHSL tile cache (≤ 3 GB), `worldbank.json`, `private_status.json`, command inbox, `layer_src/` (clipped open data, below) |
| `~/mtld/data/demand/` | served | the files, plus `_ops/status.json` |

Paths come from `fleet/mtl_paths.py`: `METROLINE_HOME` (default `~/mtld`), `METROLINE_OPS_REPO` (default: this
checkout), `METROLINE_OPS_STATE` (default `$METROLINE_HOME/state`), `METROLINE_DATA_ROOT` (default
`$METROLINE_HOME/data`, the folder Caddy serves) and `METROLINE_DATA` (default `$METROLINE_DATA_ROOT/demand`).
The launchd wrapper on the server sets all of them explicitly.

The agent writes only under `~/mtld/state` and `~/mtld/data/demand/_ops`; the fleets write their files into
`~/mtld/data/demand` atomically (temporary file + rename on the same volume). Nothing here uses `sudo`, touches
Caddy, the tunnel or launchd, or reads a secret.

## Jobs

| Job | Every | Heavy | What |
|---|---|---|---|
| `app_config` | every tick | no | validates the repository's `app_config.json` and publishes its canonical form as `app_config.json` when the served file is missing or different; first in the list, so a deploy changes the file before anything else runs ([below](#the-app-config-file)) |
| `health` | 10 min | no | Caddy answers 200 with `max-age=86400` on a served file, 404 with `no-store` on a missing one, `no-store` on `_ops/status.json`, 200 as JSON with `nosniff` and its own `public, max-age=300, stale-if-error=86400` on `app_config.json`; file counts |
| `pinned_terrain` | 1 day | no | terrain of the 8 hand-baked launch cities, published when missing or different |
| `heritage_fleet` | 1 day | no | `--budget-minutes 20 --max-cities 12 --max-queries 20 --refresh-days 180`: the heritage layer of the 1000 cities for the Pro cost engine (below): the shipped seed published without network when a file is missing, then a slow Wikidata refresh (≤ 20 SPARQL requests a run) |
| `poi_fleet` | 12 h | yes | `--budget-minutes 50 --max-cities 35 --refresh-days 90`: about 70 Overpass queries a day, under the ~100/day fair use; the cities whose file comes from an older Overpass query (`poi_bake.QUERY_VERSION`) are rebaked first, biggest first, within the same cap and so at the same rate (the 1000 cities to query 2: at least 15 days, at 70 a day when every run reaches its 35th city); a city whose bake fails 3 times in a row waits for its refresh clock instead, and the rule ends by itself ([below](#the-overpass-query-version)) |
| `grid_fleet` | 3 h (weekly once the initial bake is done) | yes | `--budget-minutes 45 --max-cities 60`; after a guard stop it may retry after 60 minutes |
| `layer_sources` | 3 h | yes | `--fleet --budget-minutes 45 --budget-mb 2000 --net-cap-24h-mb 8000 --max-download-mb 1200 --max-active 12 --kept-cap-mb 8000`: open data for the next layers, fetched and clipped for the 8 launch cities, then the validation cities, then the top-1000 by rank, as far as the kept-cap and the disk admit (below); after a guard stop it may retry after 60 minutes |

Every job (and every one-shot command) runs under `taskpolicy -b` (background CPU, I/O and network) at nice 15.
To change a cadence or a budget: edit `jobs.json`, commit, deploy.

## The guard (heavy jobs)

The server also runs another production service. The heavy jobs (and any one-shot command that runs a fleet) must
never be the reason it slows down or runs out of disk, so `agent/guard.py` decides:

* **start gate**, right before a heavy job: free disk ≥ 38 GB, system-wide free memory ≥ 25 % (`memory_pressure`),
  pageouts slower than 1 MiB/min (`pageout_start_mib_per_min`) over the last 5–30 minutes (`vm_stat`, against the
  newest sample of an earlier tick at least 5 and at most 30 minutes old; without one the job waits), 1-minute
  load < 8, and the job's whole window (now + timeout) outside 03:15–06:30 local time, the other service's night.
  A job that does not pass waits for the next tick; the reasons (and the measured rate) go to the private status.
  The pageout rule is a rate, not "none at all": on 3 December 2026 every heavy job waited on 14 pageouts (56 KB)
  in 10 minutes with 72 % of the memory free, which on a shared Mac in daily use is the normal background.
  Swap *used* is deliberately not a gate: on macOS it does not shrink after a peak, and an absolute threshold would
  park the bake until the next reboot.
* **sentinel**, every 30 s while a heavy job runs: swap grown by more than 256 MB since the start, pageouts faster
  than 16 MiB/min, free memory under 15 %, or free disk under 36 GB → SIGTERM to the job's process group, SIGKILL
  30 s later. The fleets resume per city, so a stop loses at most the city in progress.

The disk thresholds are ordered: background jobs stop at 36 GB, before the Metroline API refuses player writes
(33 GB) and well before the other service's own guard (30 GB). Below the start threshold no heavy job runs, so the
layer sources job could never delete its own transient files (a raw extract waiting for its clip, a `.part`, GHSL
tiles: up to ≈ 1.7 GB): at the start of a tick with less than 38 GB free the agent deletes `layer_src/_dl` and
`layer_src/_tiles` (unless a layer sources run holds its lock) and nothing else; they are fetched again when needed. Thresholds can be overridden in `jobs.json`
(`"guard": {...}`, keys of `guard.DEFAULTS`) and ship with the next deploy.

## Status

* **Public**, `https://data.metroline.app/demand/_ops/status.json` (served with `no-store`): `schema`, `tick`,
  `heartbeat` (refreshed every 5 minutes even during a long job: older than 30 minutes means the server or the
  agent is down), `cities` (baked/total per fleet, served file counts, and for the layer sources
  `{"covered", "pending", "deferred", "total"}`; for the POI fleet also `outdated_query`, the baked cities still on an
  older Overpass query, [below](#the-overpass-query-version)), `jobs` (the last run of each job: `ok`, `ko`, or `paused` when
  the guard's sentinel stopped it, which is by design and ends at the job's next run), `jobs_since` (only for the
  jobs that are not `ok`: the time of the run that put them in that state) and `app_config` (`schema`, `updated`,
  `sha12`, the first 12 hex digits of the SHA-256 of the app config file being served, and `since`, when those
  bytes were published; absent while its job has not left a valid file in place). Nothing about the
  machine: no host name, OS version, architecture, disk, memory or swap; no byte counts.
  `curl -s "https://data.metroline.app/demand/_ops/status.json?t=$(date +%s)" | python3 -m json.tool`
* **Private**, `~/mtld/state/private_status.json` on the server, read over ssh (`deploy-dati.sh --controllo`):
  deployed commit and release, launch, machine facts, guard thresholds and decisions, full job states with output
  tails, command history, errors, fleet summaries, health. Logs: `~/mtld/state/agent.log`, `job_<id>.log`.

## One-shot commands

`deploy-dati.sh --comando '{"id": "rebake-two", "nonce": "2026-11-24a", "cmd": ["python3", "fleet/poi_fleet.py",
"--only", "madrid,roma", "--budget-minutes", "20"], "timeout_minutes": 30}'` drops the command into
`~/mtld/state/commands/inbox/` and starts a tick. It runs once (keyed by file name, `id` and `nonce`; moved to
`commands/done/` before it starts), through the guard when it runs a fleet, and its result appears under `commands`
in the private status. To run it again, change the `nonce`.

## The app config file

`https://data.metroline.app/demand/app_config.json` is what the apps (iOS, Android, Web) read at launch: per
platform the minimum build that may still run, and a few emergency switches. The contract — keys, switches, what a
client must do, test vectors for the three ports — is in [`docs/APP_CONFIG.md`](docs/APP_CONFIG.md); the same rules
in code are `fleet/app_config.py`.

* **Source of truth:** `app_config.json` at the root of this repository. As shipped: no minimum build, every switch
  at its default, no message.
* **Publication:** the job `app_config` (`fleet/publish_app_config.py`) runs first at every tick. It validates the
  source, builds the canonical served form (known keys only, every switch spelt out, comment keys dropped) and
  replaces the served file atomically when it is missing or different. A deploy of this repository is all it takes.
* **Fail-open:** an app that cannot download the file, or receives anything it does not understand, behaves as if
  there were no minimum and every switch were at its default. So nothing here can lock players out by accident —
  and an invalid file must never be published, because it would silently lift every restriction. Hence the strict
  validation (unknown or misspelt keys, duplicate keys, wrong types, a forced update without a store link are all
  refused) in the tests, in the deploy check (`ops_agent.py --controllo`, before the release goes live) and in the
  job itself, which then publishes nothing and leaves the served file as it was.
* **A build nobody can install:** the one mistake here that would lock players out is a valid file with a wrong
  number (`min_build` 1200 typed for 12: every player behind an update screen for a build that does not exist). So
  the source also says which builds are really released: `_released`, per platform, never served. A `min_build`
  above it is refused like any invalid file. **After every release goes live, raise `_released` for that platform**
  (commit; no deploy is needed for that alone, the served file does not change).
* **Freshness:** the file server sends this file with `Cache-Control: public, max-age=300, stale-if-error=86400`
  (the other files get one day), so a CDN that follows the server's headers never gives out a copy older than 5
  minutes: a change reaches the players within 5 minutes of its publication. The apps also ask for
  `app_config.json?t=<unix time // 300>`, a new address for the CDN every 5 minutes: that leaves old copies and a
  cached "not found" behind and spares the home server, but it is not the guarantee, because a bucket can be asked
  before it begins (a device whose clock runs ahead, or anyone on purpose) and the entry then lives as long as the
  CDN keeps it. **The guarantee needs the CDN's cache rule for `/demand/` to follow the server's headers** (Edge
  TTL "use cache-control header if present", not a fixed time; browser TTL "respect origin"). On 7 December 2026
  the rule in place did not: seen from outside, the file came with `max-age=14400` in place of the server's 300,
  and a copy first asked for after the server's header had changed was still given out, as a `HIT`, almost 9
  minutes later. Until that rule is changed, a change can reach some players as late as the time the CDN has fixed.
  How to tell, from anywhere:
  ```
  u="https://data.metroline.app/demand/app_config.json?t=$(date +%s)"   # an address never asked before
  curl -s -o /dev/null -A "Mozilla/5.0" "$u"; sleep 660                 # 11 minutes
  curl -sI -A "Mozilla/5.0" "$u" | grep -i -e '^age' -e '^cf-cache-status' -e '^cache-control'
  ```
  A CDN that follows the header answers `max-age=300` and `EXPIRED`, `REVALIDATED` or `MISS`, never `HIT` with an
  `age` above 300.
  (A new address each time: a copy made before the CDN rule was changed keeps the lifetime it was given then.)
  The external probe looks at the same thing at every run (below) and, once `CDN_MUST_HONOUR_MAX_AGE` in
  `probe/check.py` is switched to `True`, fails when the CDN keeps a copy too long. By hand always add
  `?t=$(date +%s)`: that address was never asked before, so the answer comes from the server.
* **Status:** the public status carries `jobs.app_config` and `app_config: {schema, updated, sha12, since}`; the
  external probe compares that hash with the file the CDN serves, past the cache and at the address the apps ask for.

### How to force an update / flip a switch

1. **Edit `app_config.json`.**
   * Force an update on one platform: under `platforms`, set that platform's `min_build` to the first build that is
     fine (every lower build must update), `min_version` to its version name and `store_url` to its store page
     (`https://apps.apple.com/…` for `ios`, `https://play.google.com/store/apps/details?id=…` for `android`,
     `https://metroline.app/…` for `web`). **Before you type the number, read it where the builds are**: App Store
     Connect (the build number of the version that is "Ready for Distribution"), Play Console (the version code in
     production), the build number of the deployed site. A `min_build` that no released build reaches locks every
     player of that platform out until the file is corrected. `_released` at the top of the file must say the same:
     the newest build players can install today. A `min_build` above it is refused; if the fixed build went live a
     minute ago, raise `_released` for that platform in the same commit.
   * Flip a switch for everybody: under `flags`, set it to `false` (`pro_engines`: the apps fall back to the base
     plan's engines; `ridership_model`, `cost_engine`: one Pro engine only; `rewarded_ads`; `store`). For one
     platform only: the same key under that platform's own `flags`.
   * Optional `message` for the players: `{"en": "…", "it": "…"}` (`en` is required), or `null`.
   * Set `updated` to today's date. Leave `schema` alone.
2. **Check it:** `python3 fleet/publish_app_config.py --check` prints the file that would be served, or what is
   wrong, and then says in plain words what it does to the players, for example
   `ios: builds below 12 are BLOCKED until they update, shown to the player as "1.2" (newest released build: 14; …)`
   and `web: switched OFF: store`. Read those lines: they are the change you are about to make.
   `python3 -m pytest -q tests/test_app_config.py` runs the same checks the deploy runs.
3. **Commit and push:** `git add app_config.json && git commit -m "app config: <what and why>" && git push`.
4. **Deploy:** `server/server-mac/deploy-dati.sh` from the app repository. The job publishes the file in the first
   tick of the new release, normally within the minute the deploy waits for. If a long job is running the deploy
   does not interrupt it and the new release starts at the next tick, which can be more than an hour away: in an
   emergency run `METROLINE_DEPLOY_RIAVVIA=1 server/server-mac/deploy-dati.sh`, which restarts the tick at once (the
   fleets resume per city).
5. **Verify from outside:**
   ```
   curl -s -A "Mozilla/5.0" "https://data.metroline.app/demand/app_config.json?t=$(date +%s)"
   curl -s -A "Mozilla/5.0" "https://data.metroline.app/demand/_ops/status.json?t=$(date +%s)"
   ```
   The first prints the new file; in the second `jobs.app_config` is `ok` and `app_config.updated` is the new date.
   (`-A`: the CDN refuses the default User-Agent of some HTTP libraries.) If the first still shows the old file,
   the job has not run yet: look again after the next tick (at most 10 minutes), or see `deploy-dati.sh --controllo`.

Players get the change at their next launch or return to the foreground, at most 5 minutes after the file is
published (as long as the CDN follows the server's headers: "Freshness" above). An app that is open keeps what it
read until then. To undo: `git revert` the commit, push, deploy, verify. A phone that stays offline keeps the last
file it read for up to 7 days, a forced update included: one more reason to read the number twice.

## The external probe

The data host is one home server: when it goes down, nothing on it can tell anyone. So
`.github/workflows/probe.yml` runs `probe/check.py` on a GitHub-hosted runner every 15 minutes (and on demand:
Actions › probe › Run workflow, or `gh workflow run probe.yml`). It reads two public addresses and **fails** when,
at every one of 5 looks a minute apart:

* the status page (`/demand/_ops/status.json`) does not answer `200` with JSON: unreachable, a CDN error such as
  `530`, a challenge page;
* its `heartbeat` is older than 30 minutes (the agent refreshes it every 5: the server or the agent is down);
* `app_config` or `health`, the jobs that run at every tick, are `ko` or not listed;
* the app config file (`/demand/app_config.json`) is missing, larger than the apps accept, not valid under
  `fleet/app_config.py`, or not the file whose hash the status page publishes;
* the address the apps themselves ask for (the same file with their 5-minute bucket, read as the CDN's cache gives
  it) does not give a file an app can use, or still gives an older file more than 10 minutes after the new one was
  published. Either way the apps would be running without the minimum build and the switches that were set.

A single hiccup never alerts: the first clean look ends the run green. The status page and the file are asked with
a fresh query string, so that the answer comes from the server and not from the CDN's cache.

**Findings that alert only now and then.** Two findings do not touch the players and would otherwise repeat for
hours: a job that runs once or twice a day stays `ko` until its next good run (12 hours for the POI fleet, a day
for the daily jobs), and a heavy job that the guard has kept `paused` for more than 48 hours has not finished a run
in two days. Neither is worth an e-mail every 15 minutes (one failed run of a daily job would be 96 of them). They
fail the runs that start within **one hour** of the moment they began (`jobs_since` in the status), and then within
one hour every further day they last: at most four e-mails each time. Every other run stays green, is titled "ok,
with something to look at (no alert at this run)" and lists them in its summary. `paused` for less than 48 hours is
by design (the guard stopped the job to protect the other service) and is only noted.

**The CDN and the five minutes.** At every run the probe also looks at what the CDN does with the 5 minutes the
server asks for, in two ways:

* the header: asked past the cache, the file arrives with the server's own `Cache-Control` unless the CDN rewrote
  it. A `max-age` above 300 means that the CDN's rule for this file sets a time of its own;
* the age: the probe asks for the file at one fixed address that nobody else asks for (`?t=0`), so only the CDN's
  own time-to-live renews that copy and its `Age` shows how long the CDN keeps this file. More than 10 minutes means
  the CDN's cache rule ignores the 5 minutes ("The app config file", Freshness). The CDN caches per location and the
  runners move around, so this looks at one location at a time: over a day it sees several.

Today either one is a warning in the run summary. Set `CDN_MUST_HONOUR_MAX_AGE = True` in `probe/check.py` once the
CDN rule follows the server's headers **and** the copies made under the old rule are gone (a day later, or after
purging that address at the CDN): from then on they fail the run.

No secret and no third-party service are involved. The workflow has no permissions (`permissions: {}`), uses no
action (it fetches this public repository with plain `git`), and the script reads nothing but those two addresses.

**What the alert looks like.** It is GitHub's own e-mail for a failed workflow run: subject
`[<owner>/metroline-ops] Run failed: probe - main (<commit>)`, the job `data.metroline.app` marked as failed and a
link to the run. GitHub sends it to the account that last pushed a change to the workflow's schedule, as set in
that account's notification settings (Settings › Notifications › System › Actions: e-mail on, "Only notify for
failed workflows"). The run page opens with a summary of what was found, for example
`the status page answered 530 (the CDN cannot reach the server)` or `the heartbeat is 47 minutes old (limit 30)`.
While the host stays down every run fails: one e-mail every 15 minutes until it is back, or silenced. Nothing is
sent when it recovers: the runs simply turn green again (Actions › probe).

**What to do.** Open the run and read the summary; then, from the dev side, `deploy-dati.sh --controllo` (read-only)
says whether the server answers at all and shows the private status. "Unreachable" or a `5xx`: the machine is off,
asleep or offline, or the tunnel or the file server is down. A stale heartbeat with the page still answering: the
agent is not running. A job `ko`: its last output is in the private status. The app config file: `python3
fleet/publish_app_config.py --check`, then the private status. The apps served an older file: the CDN is holding a
copy; purge that address at the CDN and look at its cache rule. A `403` or "not a JSON object" while the site opens
in a browser: the CDN is challenging automated clients, which is what the apps would get as well.

**Test the alert.** `gh workflow run probe.yml -f test_alert=true` (or tick "test_alert" in Run workflow): the run
looks once and then fails on purpose. The e-mail should arrive within a few minutes; if it does not, check the
notification settings above.

**Silence it during planned maintenance.** Add a window to `probe/maintenance.json`, for example
`{"from": "2027-01-20T07:00:00Z", "until": "2027-01-20T11:00:00Z", "note": "system update"}` inside `windows`,
commit and push (no deploy: the next run reads it; the file can be edited from a phone on github.com). Times are UTC
and a window lasts at most 7 days. During a window the probe keeps looking and prints what it finds as a warning,
but the run stays green. The window ends on its own, so the alert cannot stay off by oversight.
`python3 -m pytest -q tests/test_probe.py` checks the file. Use a window also when the e-mails of a fault you
already know about are in the way.

**Do not disable the workflow to make it quiet** (Actions › probe › ⋯ › Disable workflow): nothing switches it back
on and nothing says that it is off, so the watch would be gone for good without anyone noticing. If it was
disabled: `gh workflow enable probe.yml`.

**Limits.**

* GitHub runs schedules on a best-effort basis: a run may start minutes late or be skipped when GitHub is busy.
  Expect to hear of an outage within 15 to 60 minutes, not within seconds.
* GitHub may also not start a schedule at all, and says so nowhere: the workflow is listed as active, a run by hand
  works, and no scheduled run appears. This is what happened when this workflow was first pushed (7 December 2026:
  no scheduled run in the first ten hours; switching the workflow off and on, and then a commit that changed the
  `cron` line, did not bring one). **Until a scheduled run appears, this probe watches nothing on its own.** The
  probe is only as good as GitHub's timer, so check that it is alive:
  `gh run list --workflow probe.yml --event schedule --limit 3` (or Actions › probe, filter `event:schedule`) must
  show a run less than an hour old. If it does not, write to GitHub Support (repository, workflow path, `cron`
  line, the missed times) or start the workflow from another timer: `workflow_dispatch` is there for that, and a
  run started on the repository owner's behalf alerts the owner in the same way. A watch that does not depend on
  GitHub at all is the CDN's own alert on the health of the tunnel to the home server.
* GitHub turns off the scheduled workflows of a public repository after 60 days without a commit. The probe
  watches this itself: from the 50th quiet day the runs that start between 08:00 and 09:00 UTC (at most four a
  day) fail with "this repository has had no commit for N days".
  `git commit --allow-empty -m "Keep the probe scheduled" && git push` resets the clock. If the schedule was turned
  off anyway: Actions › probe › Enable workflow.
* A heavy job that the guard never lets start keeps the state of its last run: `ok` if that run was good, however
  long ago. The probe does not see that; the fleet counts in the status page (`cities`) do.
* It watches the data host only, and says that something is wrong, not why.

## The POI fleet

`fleet/cities_top1000.json` (GeoNames cities15000, CC BY 4.0: the 1000 most populous places after merging entries
within 20 km; the 8 GHSL cities keep their ids and bboxes) is baked in rank order, ≤35 cities per run, two runs a day,
every city refreshed every 90 days (≈ 11 cities/day at steady state). One Overpass query per city (`out tags bb qt`,
status-poll before each query, 60 s between cities, back-off on 429/504 — the public instances' fair use is ~100
queries/day for an application), then Wikidata SPARQL by POST in batches of 200. Output: `poi_<id>.json.gz` (3–15 KB)
and `poi_cities.json` with a `generated` stamp per city; the app requests `poi_<id>.json.gz?v=<generated>`, so every
new bake is a new CDN cache entry and nothing has to be purged. `fleet/poi_bake.py` is a mirror of
`tools/ghsl-bake/poi_bake.py` in the app repository: keep the two identical.

Known calibration caveat: footprints come from OSM bounds (0.55 × box for ways, 0.40 for multipolygon relations,
measured on the 8 reference cities), capped per type; in East-Asian megacities hundreds of large "plaza" malls hit
the 40 000/day cap each (Shenzhen: 211 malls ≈ 3.1 M visitors/day), a share of the city's PT trips that is still small
but worth a per-category sanity pass. Relations spanning more than 1.5 km (multi-site campuses, hospital trusts)
never anchor a POI on their own.

### POI rules 2 (after the POI audit of 28 December 2026)

Every file says `"rules": 2` and `"osmDate"` (the day of its Overpass answer). What changed, in `fleet/poi_bake.py`:

* **One POI per place.** Elements sharing a Wikidata item within 3 km, the same institution name nearby or the same
  name within 400 m are merged, and the group sits at its largest member (never the mean of distant members). A
  multi-site relation joins a group only inside its own box, and only for universities and hospitals.
* **Wikidata figures by date.** Statements are read with their rank and qualifiers: the latest year by P585 (never
  the maximum over the years; a lockdown year 2020-2021 gives way to a larger count of the last year from 2014 to
  2019), a monthly series summed and scaled to 12 months, ended and deprecated statements out.
  Ceilings (logged as flags): a station above 1.5 M a day (4 M for the listed mega-hubs), an airport or attraction
  above 400 000, a university above 60 000 students (clamped), 160 000 seats, 12 000 beds. An item closed by P576,
  P3999, P5817 or a "former …" class lends no figure (the POI stays on OSM evidence) unless a later figure or an
  "in use" state says otherwise; airports read closure strictly (P582 too) and are dropped.
* **Stations** at the 3 000 default take the sum of their parts' P1373 (P527/P361: Shinjuku 2.1 M) when no part is a
  POI of its own; freight yards and signal posts are dropped; a default station within 300 m of a counted one whose
  name contains its name, or the reverse, is the same station (both names of at least 4 characters: 新大久保 is not
  大久保).
* **Airports** come from relations too, over the catalogue radius (not just the box), and sit at their largest
  terminal. An IATA code is not proof: air bases, heliports, seaplane bases, general aviation, runway stands and
  closed fields are dropped (OSM tags, Wikidata class, name) unless a recent passenger count says otherwise. Each
  aerodrome element is judged on its own before it is merged with the civil airport sharing its IATA code (an air
  base on the same runway no longer takes the civil airport with it). Without a count: 8 000 a day with evidence of
  international traffic, else 2 000; also when the only count is a smaller one of 2020 or 2021.
* **Universities**: 0.7 × students, shared across the sites of the item (in the city, or across the fleet for a
  network), at most 40 000 a day per POI and 4 000 per site of a network (its item in places more than 50 km apart).
  Open and distance universities get no student scoring; farms, observatories, research institutes and academies of
  sciences are not campuses; military, police, arts and sports academies, and academies under 100 000 m², are capped
  at 4 000 without a count (a big academy such as RANEPA is a campus).
* **Stadiums** ≥ 10 000 seats at 0.09 × capacity (about 41 events a year at 80 % of capacity over 365 days).
  Conference centres only with a capacity or a yearly visitor count. Malls ≥ 10 000 m², the same mall mapped twice
  (same name once generic words are gone, within 250 m, or two malls within 30 m) counted once, airport terminals,
  concourses and wholesale markets out, the 40 000 cap kept.
* **Lifecycle**: OSM lifecycle prefixes and status tags, opening and end dates, and names marking a place as closed,
  former, planned or under construction in several languages.
* **Numbers**: `60,000`, `60.000`, `60 000` and `60'000` are all 60 000.
* **Overrides** (`fleet/poi_overrides.json`, curated hub figures): an entry applies in its own city's file, and in
  another city's file only inside its own city's box (the same station in two overlapping files), to its `type`
  (default: a station, or a stadium by name). It matches by Wikidata item, then by `osmId` (any member of the place),
  at any distance, then by name or alias; `matchBy` (`wikidata`, `osmId` or `name`) allows only that key. With
  `lat`/`lon` a name must be within 1.5 km, and the entry is added as a POI (`override/<city>-<slug>`) when nothing
  matches, unless a POI of its type with its item is already there. `ifNoWikidata` keeps a measured figure. Entries
  matching nothing are listed in the run summary. 143 entries come from the hub curation of 28 December 2026, each
  with `action`, `basis`, `arithmetic`, `source`, `sourceName`, `year`/`period`, `confidence` and a `note`:
  `visitorsPerDay` is boardings plus alightings (the basis of the owner entries and of most P1373 values; the Indian
  entries are the published one-way footfall), `entriesPerDay` the one-way count. Stadium overrides follow the
  0.09 rule. `validate_overrides()` (keys, a fleet city, a figure in range, a point within the city's reach, no
  repeated key) runs on the shipped file in the tests.
* **`names`**: optional `{language: name}` for the app's languages, from OSM `name:<lang>`, else the Wikidata label,
  only where it differs from `name`. Schema stays 1.
* **Robustness**: an Overpass `remark` (a timeout inside a 200 answer) is asked once more, then that city publishes
  nothing, stays due and the run goes on; 429/503/504 and timeouts on every attempt (3 × 2 mirrors) stop the run; an
  incomplete Wikidata answer publishes nothing and stops the run. A city that failed in the last day goes after the
  others of its group.

Caches (`~/mtld/state/poi_work`): the Overpass answer of each city (`poi_<id>.osm.json.gz`, kept 200 days, reused by
a bake for 14 when it comes from the current query) and the Wikidata rows per item (`poi_wd_rows.json.gz`, asked
again after 30 days). The refresh clock is the date of the Overpass answer (`osmAt` in the state), so a rebuild
without Overpass never postpones a refresh.

#### The Overpass query version

The rules above can be applied again to any answer; what the Overpass query selects cannot. `poi_bake.QUERY_VERSION`
(2: aerodromes and terminals over the catalogue radius, airports mapped as relations) is written into every cached
answer (`"query"`), and each city's state entry records the version of the answer its file was built from (`query`):
`QUERY_VERSION` after a live answer, the cache's own `query` after a reused one (missing = 1). No record counts as
older: every file baked before the record existed, and every adopted one.

* **Queue**: never-baked cities by rank, then the baked cities on an older query by rank (the biggest first), then
  the stale ones by the clock; a city that failed in the last day goes after the others of its group, and a city
  appears once. `--max-cities 35` caps the whole run, so the Overpass rate does not change (about 70 queries a day);
  `--only` is unchanged.
* **No old answer reused**: a cached answer of an older query is never taken instead of asking Overpass, whatever its
  age (it lacks the relation airports); the 200-day keep still serves `--rescore`.
* **Never raised without Overpass**: `--rescore` (it keeps the lower of the record and its cached answer's version,
  and a city without a record stays without), the adoption of newer served stamps written by `fleet/poi_rescore.py`,
  `--adopt-only` and `--catalogue-only` leave the record as it was.
* **A city that keeps failing**: an outdated city whose bake failed 3 times in a row (`CATCHUP_MAX_FAILS`; the
  state's `fails`, counting a remark twice, a busy Overpass, an error or an empty bake, not a Wikidata failure, which
  leaves an answer of the current query in the cache, nor a rescore) leaves the catch-up and waits for its refresh
  clock as before, still with the current query; it still counts as outdated. Without it, a city whose current query
  always fails would take a place before the refresh in every run, and a busy one would stop every run. A good bake
  clears the count.
* **Ends by itself**: once every city has an answer of the current query, the queue is exactly the one of before
  (never-baked by rank, then stale by clock). A later `QUERY_VERSION` starts the same catch-up again with no other
  change.
* **The catch-up to query 2**: every file served when the record was added had been baked with query 1, and no
  state entry has a record, so all 1000 cities are behind: at least 15 days (70 cities a day when every run reaches
  its 35th city; with the 60 s between cities, the slot waits and the 12-minute reserve, 20 to 30 a run, so 17 to 25
  days, is likelier). Each rebake also restarts its city's 90-day clock, so the next refresh comes back as
  a wave of the same length.
  `outdated_query` (with `query_version`) in `poi_fleet_summary.json` and in the public status
  (`cities.poi_fleet.outdated_query`) counts the baked cities still behind, `outdated_query_waiting` (summary only)
  those of them back on the refresh clock after 3 failed bakes, and `last_note` says both while they are above 0.

**Rebuilding without Overpass.** `fleet/poi_fleet.py --rescore` rebakes every city that has a cached Overpass answer
(or the `--only` ids) with the current rules: no Overpass, Wikidata only for missing items, no cache deleted, no
pruning. `fleet/poi_rescore.py` does the same for the served files themselves, from what a served POI carries (type,
name, position, item, the figure its `source` names) plus Wikidata; what needs OSM again (relation airports, the
radius box, terminals, `name:<lang>`, lifecycle tags, footprints of places an override used to size) comes with the
next bake. It works only on the files or folder named, backs up every file it rewrites
(`~/mtld/state/poi_rescore/<stamp>/backup/`), writes atomically, skips files already at rules 2 (`--force` rescores
them; same content, no write), leaves a city untouched when one of its items could not be fetched, and updates
`count`, `visitorsPerDay` and `generated` in `poi_cities.json` (a new `generated` makes the app download the file
again). The next fleet run adopts those stamps and keeps the refresh clock. Dry run first (it changes nothing served;
it fills the Wikidata row cache, about 18 000 items in 91 batches, so the real run asks nothing again), then the
real run:

```
deploy-dati.sh --comando '{"id": "poi-rescore-dry", "nonce": "2026-12-28a", "cmd": ["python3",
  "fleet/poi_rescore.py", "--served", "--dry-run", "--budget-minutes", "50"], "timeout_minutes": 60}'
deploy-dati.sh --comando '{"id": "poi-rescore", "nonce": "2026-12-28a", "cmd": ["python3",
  "fleet/poi_rescore.py", "--served", "--budget-minutes", "50"], "timeout_minutes": 60}'
```

The report (per city: count and visitors before and after, the biggest changes, dropped and added POIs, flags,
overrides matching nothing) is `report.txt` / `report.json` in the run's folder under `~/mtld/state/poi_rescore/`.
Undo: `["python3", "fleet/poi_rescore.py", "--served", "--restore", "~/mtld/state/poi_rescore/<stamp>/backup"]` puts the
files back and gives their catalogue entries a new stamp (so the apps download them again and the next fleet run
adopts them; copying the files back by hand would leave the rescored copy in every client's cache).

Fair-use note: the OSM wiki asks heavy or commercial users to self-host Overpass. The fleet stays well inside the
"does not disturb" envelope; if the daily volume ever has to grow, the plan is a self-hosted Overpass with regional
extracts rather than more load on the public mirrors.

## The GHSL fleet (demand grids + terrain for the same 1000 cities)

`fleet/ghsl_fleet.py` bakes for every city of `cities_top1000.json` the two files the Pro simulation reads:
`grid_<id>.json.gz` (residents from GHS-POP E2025 R2023A, jobs from GHS-BUILT-V NRES, 100 m cells on the city bbox)
and `terrain_<id>.json.gz` (Copernicus GLO-30 elevation averaged to 100 m with a 3×3 minimum; water = ESA WorldCover
2021 class 80 ≥ 20 % of the cell OR the GLO-30 water body mask ≥ 10 %, plus sea where the DEM is ≤ 0). It is
tile-first: the 348 GHSL WGS84 tiles (`ghsl_tiles_4326.json`) are downloaded once each from the JRC (POP up to
~340 MB, NRES ≤ 15 MB, resumable, 3 GB LRU cache in `~/mtld/state/ghsl_tiles`) and every queued city of a tile is
baked from local windows, so a whole tile of cities costs one download. Terrain reads GLO-30/WorldCover windows over
HTTPS (AWS Open Data, no keys, no Overpass). The 8 hand-baked cities (`cities.pinned.json`) are never touched and
keep their calibrated job totals; every other city's job total is
`Σresidents × (1 − share 0–14) × employment-to-population ratio × 1.4` from two World Bank series cached for a year
(`worldbank.json`). `cities.json` is rebuilt after every city: the 8 pinned entries verbatim first, then the baked
ones in the same `CityInfo` shape, so the app's catalogue simply grows.

Raster I/O needs numpy + rasterio. On the server the agent's interpreter is the deployed environment
(`fleet/requirements-fleet.txt`: CPython 3.11, numpy 2.0.2, rasterio 1.4.3 with GDAL 3.9.3, every wheel pinned by
hash), so the fleet uses it directly. Run anywhere else, the script still creates its own venv in the state folder
from `fleet/requirements-bake.txt` and re-executes itself there.

**Terrain of the 8 pinned cities** (job `pinned_terrain`, daily): their terrain — hand-baked on the same geometry as
their grids and identical to the app's test fixtures — lives in `fleet/pinned_terrain/`.
`fleet/publish_pinned_terrain.py` checks each file (gunzip, own `cityId`, layers sized rows × cols, geometry equal to
the served `grid_<id>.json.gz`) and publishes it atomically when missing or different.

## Layer sources (fetch and clip only)

`fleet/layer_sources.py` prepares the inputs of the next per-city layers (terrain v2, `built_`, `infra_`, `rail_`,
`ground_`): with `--fleet` (the job) for a queue of cities (below), otherwise for the cities of `--cities` (default the
8 launch cities of `fleet/cities.pinned.json`). It
only downloads and clips: nothing is baked onto the game grid and nothing goes to the served folder. Everything lands
in `~/mtld/state/layer_src/<city>/`, cut to the city bbox + 3 km, in each source's own grid (no resampling), with a
`sources.json` manifest per city (URL, exact licence, version or date, bytes downloaded, checksums, attribution, and
name, size, sha256 and window of every file) and a catalogue in `layer_src/sources.json`. The agent copies the run
summary (`layer_sources_summary.json`) into the private status.

| Source | How | Licence | 8 cities |
|---|---|---|---|
| OpenStreetMap, Geofabrik extracts | the smallest extract, or set of extracts, whose polygons cover the box (Geofabrik index, a week in cache); the dated file behind `-latest` (resumable across days), md5 checked, clipped with pyosmium in five streaming passes (no location index, no dense id bitmap), raw file deleted after the clip | ODbL 1.0, © OpenStreetMap contributors | 11 extracts, 2.6 GB downloaded once (largest 597 MB, shared by milano and torino); London 4 counties, New York 2 states |
| GHS-BUILT-S E2020 and E1975, GHS-BUILT-H ANBH (R2023A, 3″) | the grid fleet's tile scheme and zip check; each tile clipped for every city that needs it and deleted at once (`layer_src/_tiles`, never the grid fleet's cache) | CC BY 4.0, © European Union | 18 tiles, 818 MB (largest 79 MB) |
| Copernicus GLO-30 DEM + water body mask, ESA WorldCover 2021 v200 | windows of the public COGs over HTTPS | Copernicus DEM licence; CC BY 4.0 | ≤ 330 MB of 1024² blocks read (upper bound, uncompressed) |
| USGS global Vs30 (30″, Heath et al. 2020) | window of the official HDF5 grid (`global_vs30.grd`) by range requests | public domain | a few chunks per city |
| GEBCO_2026 (15″) | window of the official uncompressed GeoTIFF tiles on CEDA | GEBCO terms: public domain, credit, not for navigation | ≤ 6 MB per city |
| Pelletier et al. sediment thickness (ORNL DAAC 1304) | **not fetched**: NASA Earthdata login. GeoTIFFs placed in `layer_src/_owner/pelletier/` are clipped | NASA EOSDIS open data, cite the DOI | — |

Limits: a download starts only if the free disk stays above the guard's start threshold plus twice the file
(40.4 GB for a 1.2 GB extract), and an OSM clip pass only if it does with twice what the pass may write (fewer cities
per pass on a tight disk); 1.2 GB per file, 2 GB of network per run and 8 GB over any 24 hours across runs
(`layer_src/_net.json`; remote windows charged as whole uncompressed blocks, an upper bound); `.part` files resume
with Range; 429/5xx back off; the User-Agent names the project only. A verified raw
extract is deleted once clipped (or when it fails its size/md5 check): an interruption (deadline, guard stop, deploy
restart) keeps it for the next run, and a failed clip keeps it for the retry of its cities (6 h, then 24 h), a day
after its last use at most; the `.part` files of every unfinished city stay even when a run cannot plan it
(Geofabrik busy). A source that fails is retried after 6 h, then 24 h, then every 72 h while it keeps failing. A
window tile counts as absent (open sea) only when its server answers 404: GDAL reports an outage as "does not exist"
too, and that stays an error, retried. Transient disk: one extract (raw or `.part`, ≤ 1.2 GB) plus the GHSL tile cache
(≤ 512 MB, emptied as soon as the cities of a tile are clipped); kept ≈ 0.3 GB for the 8 cities.

**Clip time.** `layer_src/_clip.json` records every OSM clip pass over an extract of at least 100 MB: the speed used
for the time a clip is given is the slowest of the last 8 passes in seconds per MB (a pass cut by the deadline counts
as a lower bound) plus 25 %, 2 s/MB until one is measured. The largest extract a run plans is `--max-download-mb`,
lowered so that its clip at that speed fits the run budget less 5 minutes (at 2 s/MB a 45-minute run takes the
1200 MB; at 2.5 s/MB measured, 3.125 with the margin, 768 MB, and the cities that need more are deferred with that
reason): an extract whose clip cannot fit a run is never downloaded for nothing. A pass that does not end (the
deadline, a guard stop, out of memory), or a run with no time left for a raw that waited from an earlier run,
counts; a pass that ends resets the count; five give the extract up: its raw is removed and it is left out of every
plan for 30 days or until the run budget grows, so its cities wait or are deferred instead of downloading it again
every few days. `--plan` only looks (index and HEAD requests) and prints what a run would fetch. The OSM clip needs
`osmium` (pyosmium 4.3.2, pinned with its dependencies in `fleet/requirements-fleet.txt`); without it, or without
rasterio, the sources wait and the run says so.

### The fleet (`--fleet`)

**Queue.** The 8 pinned cities (their own boxes), then the 97 validation cities of `fleet/layer_priority.json` (ids of
`cities_top1000.json` with a station-ridership or a real line-cost record in the calibration sets of 3 December 2026:
20 with both, 16 ridership only, 61 cost only; the pinned ones are not repeated), then `cities_top1000.json` by rank.
A city is **covered** when every source but Pelletier is clipped, recorded in its `sources.json` and present with its
recorded size; its files are checked by sha256 when it becomes covered and again in rotation (512 MB a run; a file that
differs is removed and fetched again).

**A run** works on the pinned cities (their 90-day OpenStreetMap refresh) and on 12 admitted cities not covered yet
that have a source due now (a city whose missing sources all wait for an error back-off gives its slot to the next
one): the validation cities before the others, and within a tier those whose OpenStreetMap is already clipped first
(they need only the cheap sources), then queue order. Before anything is fetched for a city its OpenStreetMap cover
is planned (index and extract sizes cached a week, HEAD only; a city that cannot be planned in this run, Geofabrik
busy, sits the run out): a city that no extract under the cap covers is **deferred** with the reason and its place
goes to the next one; it is planned again after 30 days or when the cap grows. Measured on 3 December 2026 against the Geofabrik index (310
extracts asked by HEAD): at 1.2 GB 3 of the 1000 cities are deferred (Chicago, Xiamen, Lomé: their boxes reach open
water that only `us-midwest` 2.5 GB, `asia` or `africa` cover); at 1 GB it would be 9 (Montreal, Stockholm,
Copenhagen, Ottawa, Gothenburg, Quebec added: `quebec` 1170 MB, `sweden` 1057 MB).

**Batches.** An extract is downloaded once and clipped for every admitted city it covers entirely, not only the 12 of
the run, at most 8 cities per pass over the file and at most 50 M node ids held for their boxes (≈ 400 MB; the last
ones are postponed to another pass over the same file). It is deleted when no admitted city needs it. One extract at
most is on disk at a time: a raw waiting for its clip (the run ended, the guard stopped it) is clipped first in the
next run, with the whole budget, and a `.part` is finished before another download starts; a pass that does not end
halves the next one, and five give the extract up (clip time, above). In `--fleet` an extract download may start with
less network left than its size (at least 128 MB) and resumes from its `.part` in the next run. A GHSL tile is
clipped for every admitted city it touches whose OpenStreetMap cover is known (clipped or planned: a city deferred
later holds no clips), and the owner's Pelletier files for the run's cities plus 48 more a run. The admission is
measured again before every such co-clip, so the clips of a run never start a city the kept-cap or the disk no
longer admits.

**Kept-cap and disk.** A city not started yet is admitted, in queue order, while (1) the bytes kept plus what every
admitted city not covered yet still needs fit the 8 GB kept-cap, and (2) that growth leaves the disk 4 GB above the
guard's 38 GB start threshold with the transient files at their ceiling (1.2 + 0.5 GB). What a city needs is its clip
box area times the kept bytes per km² of clip box of the covered cities: 60 kB/km² (the 0.3 GB of the pinned cities
over their 5400 km² is ≈ 55) until 5 cities beyond the pinned ones are covered, then their own measure (the pinned
ones' when it is higher, until then). A flat average of the pinned cities would not do: the queue's boxes are 2–3
times theirs. From the first city that does not fit no new city is started; the run summary and the coverage manifest
say which rule stopped it (`capReached`, `capBy`, `capNote`, `projectedBytes`, `bytesPerKm2`, `diskRoomBytes`). A city
already started (it holds clips or a manifest: a co-clip, a file the sha256 rotation removed) is always admitted and
finished, never frozen with its files. With 51 GB free the disk rule binds before the kept-cap: 51 − 38 − 4 − 1.7 ≈
7.3 GB of growth.

**Refresh.** OpenStreetMap of the pinned cities every 90 days; the other covered cities are not refreshed until the
layers are baked (the coverage manifest records their dates and the extract each one came from).

**Status.** `layer_src/coverage.json` (private): per city covered / pending (in progress, queued, beyond the
kept-cap or the disk room) / deferred and why, bytes kept, date covered and verified, extracts used, refresh rule,
when its OpenStreetMap cover was planned. The run summary carries the counts, the kept bytes, the cap note, the network
of the last 24 hours, the extract cap of the run, the clip speed and the extracts given up; the public status only
`covered`, `pending`, `deferred` and `total`.

**Expected pace** (3 December 2026, extract sizes by HEAD, 8 GB of network a day, ≥ 4 runs a day let through by the
guard). Network as charged, windows counted as whole uncompressed blocks: the priority list ≈ 51 GB (windows 13.5,
GHSL 54 tile locations 7.4, OpenStreetMap 87 extracts 29.8, largest 1170 MB) and ≈ 17 h of clipping at 2 s/MB:
about a week; positions 9–200 ≈ 78 GB (10 days), 9–300 ≈ 95 GB (12 days). Fewer runs a day stretch it in proportion
(3 a day: 6 GB/day). The disk binds first: the priority list's clip boxes average 2300 km² (the pinned 680), and the
≈ 7.3 GB of growth the disk allows at 51 GB free holds, along the queue, 39 cities beyond the pinned ones at the
default 60 kB/km², 63 at 40, 112 at 25 and 187 at 15 (OpenStreetMap density varies a lot). The measured density
(`bytesPerKm2`) settles it once 5 queue cities are covered; the admission follows it on its own. A larger catalogue
needs free disk: every GB freed on the host is about 7–40 more cities.

## The heritage layer (Pro construction costs)

`fleet/heritage_fleet.py` serves, for every city of `cities_top1000.json`, the file the Pro cost engine reads to flag
stations, shafts and running tunnel inside a heritage core: `heritage_<id>.json.gz` (gzip JSON, **median 0.3 KB, largest
3.3 KB, 0.5 MB for the 1000 cities**) and the catalogue `heritage_cities.json`. Light job (no raster work): not `heavy`.

```
heritage_<id>.json.gz   {"format": "metroline-heritage/1", "schemaVersion": 1, "layer": "heritage-v2", "cityId",
                         "generated": "2026-12-03T00:00:00Z" (the bake stamp), "bbox", "grid" (when shareBasis is grid),
                         "coverage": "register" | "whs_only" | "none", "share_c3_A", "shareBasis": "grid" | "lattice100",
                         "entries": [[lat, lon, radiusM, class], ...], "evidence", "source", "licence"}
heritage_cities.json    {"schemaVersion", "layer", "stamp", "updated", "baked", "total", "source", "licence",
                         "cities": [{"id", "generated" (null = no file yet), "coverage", "entries", "share_c3_A"}]}
```

* **Rule** (frozen with the layer, round-3 SPEC v2): a map cell is in the heritage core when its centre is within
  `radiusM` of any entry. Tier A (`whs_core`, `whs_site`, `whs_part`, `dense_hi`, `wall`) is the heritage core, Tier B
  (`dense`, `hdist`, `arch`) the broader fabric (the engine weights it by a parameter, 0 today, so every entry is kept).
  `coverage` `none` means no register data in Wikidata (652 of the 1000 cities), NOT "no heritage": the engine then falls
  back to its density prior (a `none` city can still carry a few entries).
* **`share_c3_A`**: share of the central 3 km disc around the city centre inside a Tier-A entry, counted on the cell
  centres of the city's `grid_<id>.json.gz` (`shareBasis` `grid`; `grid` repeats its geometry so the app can check the
  file belongs to the grid it loaded), else on a 100 m lattice (`lattice100`, what the engine was calibrated with). The two
  differ by at most 0.004 over the 1000 cities. The engine reads it only to scale the effect in cities whose register
  lists every building (parameter `her_sat_ref`, 0 = off in v2.3.0).
* **Seed.** `fleet/heritage_seed/heritage_seed.json.gz` (115 KB, committed; `LICENCE.txt` beside it) holds the 1000 cities
  of the round-3 layer (Wikidata snapshot of 3 December 2026), converted by `fleet/heritage_convert.py` (a development
  tool: `--round3 <heritage folder> --grids <folder with grid_<id>.json.gz>`; `--check-raw` replays the raw SPARQL answers
  through `heritage_bake.py`: 998 of 1000 cities identical entry for entry, the other two differ by one float rounding in
  a centroid). The job publishes the seed with no network: a city whose served file is missing is written from it with
  the seed's bake stamp; a served file the state does not know is adopted with the stamp it carries and never
  overwritten; a seed that is absent or unreadable publishes nothing.
* **Refresh** (Wikidata only, CC0). Cities whose stamp is older than `--refresh-days` (180: the first ones are due in
  June 2027), oldest first, at most `--max-cities` (12) per run, are rebuilt by `fleet/heritage_bake.py` (a standard-library
  port of the round-3 builder): one `wikibase:box` union query per batch of cities (batches of about 3000 expected items,
  a heavy city alone; no label service, optimizer hint first, the shape that took 25 dense cities in 58 s), the English labels
  of the designation items not seen yet (cached 180 days), the World Heritage list and its areas (cached 60 days). **At most
  `--max-queries` (20) SPARQL requests per run, retries included**; serial, 5 s apart, a generic project User-Agent
  (`MetrolineHeritageBot/1.0 (+https://metroline.app)`), 429/5xx back off with Retry-After, **403 stops the run**, a failed
  batch is halved, three failures in a row stop it. Steady state is about 2-3 requests a day. A rebuild that looks like an
  outage is not published: an empty answer, a World Heritage list under 500 items, a `register` city that loses its register or
  more than half of its weighted items; the old file stays and the city waits 30 days (`last_note` and the private
  status say why).
* **Catalogue and cache.** The app reads `heritage_cities.json` first. `layer` (the rule version: bumping it makes every client
  refetch) and `stamp` (a hash of every city's `generated`; it changes exactly when any file changes) version the client's
  cache; a city file is requested as `heritage_<id>.json.gz?v=<generated>` (same scheme as `poi_cities.json`), so a new bake
  is a new CDN cache entry and nothing is purged. The catalogue is rewritten only when its content changes, and never
  with fewer cities or fewer baked cities than the served one (exit 3, `--allow-catalogue-shrink` forces it).
* **Licence.** Wikidata structured data is CC0 1.0; the files say so. UNESCO World Heritage Centre boundary / buffer data
  (their own terms) and OpenStreetMap (ODbL) are not used: the World Heritage list reaches the layer only through
  Wikidata's CC0 statements. See `fleet/heritage_seed/LICENCE.txt`.
* **Status.** `heritage_fleet_summary.json` in the state folder (baked, sources seed/wikidata/adopted, queries of the last
  run, failures); the public status carries `cities.heritage_fleet` `{baked, total}` and `cities.served.heritage` (file count).

One-shot commands: `--only id,id` rebuilds those cities from Wikidata now (still capped at `--max-queries`),
`--seed-only` publishes the seed and the catalogue without network, `--catalogue-only` rewrites the catalogue.

## Files the server publishes

```
demand/poi_cities.json                 catalogue (compact JSON, ~200 KB): id, name, names, country, lat, lon, radiusKm,
                                       population, rank, generated (null = not baked yet), count, visitorsPerDay
demand/poi_<id>.json.gz                one per baked city (schemaVersion 1, rules 2, osmDate; POIs may carry `names`)
demand/heritage_cities.json            heritage catalogue (layer, stamp, per-city generated/coverage/share_c3_A), compact JSON, ~110 KB
demand/heritage_<id>.json.gz           heritage layer of a city, 0.1-3.3 KB (schemaVersion 1, "The heritage layer" above)
demand/cities.json                     GHSL catalogue (CityInfo): the 8 hand-baked cities + every city baked by the GHSL fleet
demand/grid_<id>.json.gz, terrain_<id>.json.gz   one pair per baked city
demand/app_config.json                 what the apps read at launch: minimum build per platform, emergency switches,
                                       optional message (schema 1, ~0.6 KB, docs/APP_CONFIG.md)
demand/_ops/status.json                public status: tick, heartbeat, counts, ok/ko/paused per job, the app config
                                       file being served
```

Caddy serves only `.json` and `.json.gz` names under `/demand/` (plus `_ops/status.json`), with fixed content types,
`nosniff`, a sandboxing CSP, a one-day `Cache-Control` on 200 and 304 answers only (five minutes for
`app_config.json`) and `no-store` on everything else.

## A seeded folder (moving the data host)

When the served folder is copied in from another host (the deploy tool seeds a verified snapshot, then the data jobs
are deployed), the job state is empty but the files are there. The fleets never treat that as "nothing baked". They
adopt at the start of their first run that the guard lets start: on a freshly deployed host that is normally the
second tick, at least 10 minutes after the deploy, because the start gate needs a pageout sample 5-30 minutes old (it
also waits for free disk, memory and the night window). Until then both heavy jobs show `waiting (guard)`, the status
has no fleet counts and no catalogue is written. The seeding itself never adopts: that would be work outside the
guard.

* **Adoption.** `ghsl_fleet.py` and `poi_fleet.py` first adopt every served file the state does not know (both also
  have `--adopt-only`, which touches only the private state). A GHSL city is adopted when its grid and terrain
  gunzip, decode, carry their own `cityId` and share the same geometry; its state is rebuilt from the files and its
  catalogue entry is the served `cities.json` entry, verbatim, so the rebuilt `cities.json` is byte-identical (and an
  unchanged catalogue is not rewritten). A POI city keeps the stamp it was served with (`generated` from the served
  `poi_cities.json`, else the file's own date, else its modification time, never "today"): the 90-day refresh keeps
  its schedule and the adoption asks Overpass nothing. An adopted POI file records no Overpass query version, so the
  fleet rebakes the adopted cities once with the current query, by rank, within its usual `--max-cities` cap (the
  same Overpass rate as the refresh: at least 15 days for 1000 cities; [the query version](#the-overpass-query-version)).
  Files that do not check out are not adopted and get baked again.
* **Bake version.** A city baked here with an older `BAKE_VERSION` is due again, as before. An adopted city keeps the
  version its files carry (none so far: `LEGACY_BAKE_VERSION`, 1) and is re-baked for an older version only with
  `--rebake-outdated`, so a move never starts a mass re-bake on its own; the summary counts `outdated_adopted`.
* **Catalogue guard.** `cities.json` is never rewritten if it would drop a city the served one lists, and
  `poi_cities.json` never if it would drop a city or a baked city, unless `--allow-catalogue-shrink`. The run reports
  the refusal and exits with 3 (`ko` in the status); every baked file stays served.

`publish_pinned_terrain.py` already only writes a pinned terrain that is missing or different from
`fleet/pinned_terrain/`, after checking it against the served grid; `publish_app_config.py` only writes an
`app_config.json` that is missing or different from the repository's; `health.py` writes only the private
`health.json`; the agent writes only `_ops/status.json`. A seeded folder needs nothing else.

`health.py` checks the cache headers of the server kit's Caddyfile: a host still running the October 2026
Caddyfile (`public, max-age=86400` on every answer, 404s included, no `nosniff`) reports `health` as `ko`, and so
does one whose Caddyfile sends `app_config.json` with the one-day header of the other files (the kit's Caddyfile
before 7 December 2026: `deploy-dati.sh --caddyfile` installs the current one).

## Tests

`python3 -m pytest tests` (pytest, standard library otherwise): the guard (parsers of the macOS tools, gate, pageout
rate on both sides of the threshold, night window, pageout history, sentinel), the agent on a throw-away copy
(public/private split, `DEPLOYED`, heavy jobs stopped by the sentinel and shown as `paused`, since when a job is
not ok, command inbox, the app config entry and the POI catch-up count of the public status, a copy with an invalid `app_config.json` or a
minimum build above the released one refused by `--controllo`), the shipped `jobs.json`, the paths of every script
and the pinned lock; a seeded folder (adoption, bake-version rule, catalogue guard, POI stamps) and `health.py`
against both Caddyfiles, a host without the app config file and one that serves it with the one-day header.

`tests/test_app_config.py`: the shipped `app_config.json` (valid, no minimum, every switch at its default, no
message), everything the validator refuses, a minimum build above the newest released one (`_released`) and a
source that does not say what is released, the plain-words effects, the canonical served form, the client rules
against `docs/app_config_vectors.json` (fail-open on any bytes, minimum build, switches and overrides, message
languages, cached copy, the address), the job as a subprocess (publishes once and keeps the time of publication,
replaces on change, publishes nothing from an invalid source), its place in `jobs.json`, and that
`docs/APP_CONFIG.md` names every key and switch the code knows and promises freshness by the served header only.

`tests/test_probe.py`: the external probe with a scripted host: a healthy host, one hiccup (no alert), a host that
stays down (five looks, then the failure), every condition that fails a run and the ones that do not (`paused`, a
heavy job not listed yet), the findings that alert only in their first hour and then one hour a day (a daily job
that is `ko`, a job paused for more than 48 hours; without a time in the status, the first hour of every six), the
address the apps ask for (nothing usable, an older file after the 10 minutes it is allowed), a CDN that
rewrites the five-minute header or keeps a copy longer (a warning, a failure once switched on), the 30-minute
heartbeat limit,
maintenance windows (open, over, not yet, longer than 7 days, malformed: only an open valid one silences), the
reminder about a quiet repository (every run of its hour), the test alert, the run summary, the HTTP client against
a local server (fresh query string or the exact address, the `Age` header, browser User-Agent, no redirect
followed, a bounded read) and that the probe reads public addresses only. `tests/test_probe_workflow.py`: the
workflow file (schedule, no permissions, no secret, no third-party action).

`tests/test_poi_bake.py`, `tests/test_poi_fleet.py` and `tests/test_poi_rescore.py` run offline (Overpass and
Wikidata replaced by fakes, a real SPARQL answer as a fixture): number parsing, lifecycle, figures by date and their
ceilings, closures, station parts, airports, universities, merging, overrides, malls, names, a remark or a partial
Wikidata answer keeping the city due, the caches and `--rescore`, the Overpass query version (the three queue groups,
a failure within its group, the catch-up's end, the record after a live and a cached answer, an older cached answer
asked again, never raised by a rescore, an adoption or a catalogue rewrite, the summary count, a city out of the
catch-up after 3 failed bakes in a row and back after a good one), and the served-file
rescore (dry run, backups, idempotence, missing items, only the named files).

`tests/test_layer_sources.py` runs offline (an HTTP server on 127.0.0.1 for the downloads); its OSM and raster tests
are skipped where numpy, rasterio or osmium are missing (the deployed environment has them all). The fleet tests use
stand-ins for both clips, so they run everywhere: queue order, the shipped priority list, coverage and its sha256
check, kept-cap admission by density (a started city beyond the cap is finished), the measured density, the disk
room, the run's cities (validation cities before co-clipped ones, cities with nothing due skipped), refresh,
deferral and its recheck, one download clipped for every admitted city (several passes), postponed passes, a raw
waiting for its clip, one extract on disk at a time, a failed clip's raw kept through its back-off, a clip that never
ends given up instead of downloaded again, a raw that never gets the time for its clip, the measured clip speed and
the extract cap it sets, co-clips stopping at the cap, Pelletier bounded and hashed once, a download across runs, the
24-hour cap, a GHSL tile clipped for every admitted city whose cover is known, and `main --fleet` end to end. The
agent's tests also cover the deletion of the layer sources' transient files below the start threshold.

`tests/test_heritage.py` runs offline: `share_c3_A` on a grid and on the lattice, the file validator, the catalogue stamp,
the label weights and the whole rule on synthetic SPARQL answers (independent of row order), the shipped seed (1000 cities,
sizes, coverage counts, licence), the job (seed publication, idempotence, adoption, a lost file, the shrink guard, a broken
seed), the refresh with a fake SPARQL client (query kinds and caps, caches, the outage guard, 403, retries counted, halving),
the converter, the job as a subprocess and its entry in `jobs.json`.
