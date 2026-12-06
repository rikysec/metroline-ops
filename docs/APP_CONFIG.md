# The app config file

`https://data.metroline.app/demand/app_config.json` is the one file the Metroline apps (iOS, Android, Web) read at
launch. It answers two questions:

1. **Is this build still allowed to run?** A per-platform minimum build: an app below it asks the player to update.
   After a serious defect this is the only way to move players to a fixed version.
2. **Is anything switched off?** A few emergency switches, for example "use the base plan's engines" when a Pro
   engine turns out to be wrong.

Everything else in this document follows from one principle: the file can only ever *restrict* an app that has
received it, is valid and is fresh. Anything else — no network, an error, a malformed or unknown document — leaves
the app exactly as it would be with no minimum and every switch at its default (**fail-open**).

The rules exist twice: here in prose and in `fleet/app_config.py` in code (strict validation of what is published,
and a reference of the client rules). `docs/app_config_vectors.json` holds test vectors that every port runs.

## Address

```
GET https://data.metroline.app/demand/app_config.json?t=<bucket>      bucket = floor(unix time in seconds / 300)
```

* The only query parameter is `t`, the 5-minute bucket. Nothing about the player, the device, the build, the
  platform or the language ever goes into the address or into a header.
* Why the bucket. The CDN keys its cache on the whole address, query string included. Every 5 minutes is therefore a
  new cache entry: a change reaches every client within 5 minutes whatever TTL the CDN applies, an address that was
  never asked before cannot be a cached "not found", and the home server sees at most one request per bucket and CDN
  location however many players launch the app.
* The address **without** `?t=` is not part of the contract. The server sends this file like every other file of
  `/demand/` (`Cache-Control: public, max-age=86400, stale-if-error=604800`, `Content-Type: application/json;
  charset=utf-8`, `X-Content-Type-Options: nosniff`, a sandboxing `Content-Security-Policy`,
  `Access-Control-Allow-Origin: *`), so without the bucket a copy can be a day old at the CDN, and a "not found"
  cached before the first publication can outlive it. To look by hand use a fresh value:
  `curl -s -A "Mozilla/5.0" "https://data.metroline.app/demand/app_config.json?t=$(date +%s)"`. Nothing has to be
  purged at the CDN for the apps; purging the bare address (Cloudflare: Caching › Configuration › Custom Purge › URL)
  only matters to someone who opens it without `?t=`.
* The name is `/demand/app_config.json` because the file server only serves `/demand/<name>.json`: no change to its
  configuration was needed.

## The document (`"schema": 1`)

The file as first published (no minimum, every switch at its default, no message):

```json
{
  "schema": 1,
  "updated": "2026-12-07",
  "platforms": {
    "ios": {
      "min_build": 0,
      "min_version": "",
      "store_url": null,
      "flags": {}
    },
    "android": {
      "min_build": 0,
      "min_version": "",
      "store_url": null,
      "flags": {}
    },
    "web": {
      "min_build": 0,
      "min_version": "",
      "store_url": null,
      "flags": {}
    }
  },
  "flags": {
    "pro_engines": true,
    "ridership_model": true,
    "cost_engine": true,
    "rewarded_ads": true,
    "store": true
  },
  "message": null
}
```

| Key | Type | Meaning |
|---|---|---|
| `schema` | integer | Always `1`. A client ignores the whole file when it is anything else (see "Changing the contract"). |
| `updated` | string | Date of the last change, `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SSZ`. Informative: clients treat it as an opaque text. |
| `platforms` | object | One object per platform: `ios`, `android`, `web`. A client reads only its own. |
| `platforms.<p>.min_build` | integer | `0` = no minimum. A client whose own build number is **lower** must update. iOS: `CFBundleVersion`; Android: `versionCode`; Web: the build number the site embeds when it is built. |
| `platforms.<p>.min_version` | string | The version name of that build ("1.2"), for the text shown to the player. Informative: never compared. |
| `platforms.<p>.store_url` | string or null | Where the player gets the update. Published only when it starts with the platform's store: `https://apps.apple.com/` (ios), `https://play.google.com/store/apps/details?id=` (android), `https://metroline.app/` (web). Required when `min_build` is above 0. |
| `platforms.<p>.flags` | object | Switches for that platform only; each one present overrides the top-level switch of the same name. Usually empty. |
| `platforms.<p>.message` | object, absent or null | A message for that platform only; when it is an object it replaces the top-level `message`. |
| `flags` | object | The emergency switches, for every platform. `true` = normal. Always published with every switch spelt out. |
| `message` | object or null | Texts by language code (`{"en": "…", "it": "…"}`, BCP 47 tags such as `pt-BR`), or `null`. `en` is always present when there is a message. Plain text, at most 500 characters each, a line break allowed. |

### The switches

Every switch defaults to `true` when it is absent, when it is not a boolean, when `flags` is missing and when the
file could not be used at all. Switching one off never deletes anything and never changes what a player owns.

| Switch | Default | `false` means |
|---|---|---|
| `pro_engines` | `true` | Master switch of the Pro simulation: the apps fall back to the base plan's engines for everybody, Pro players included. It switches `ridership_model` and `cost_engine` off with it. |
| `ridership_model` | `true` | The Pro ridership model is not used: passenger figures come from the base plan's model. |
| `cost_engine` | `true` | The Pro construction-cost engine is not used: costs come from the base plan's rules. |
| `rewarded_ads` | `true` | Rewarded ads are neither offered nor loaded. |
| `store` | `true` | The in-app store is closed: nothing can be bought; what a player already owns keeps working. |

## Client rules

1. **When.** At every launch. A client may ask again when it returns to the foreground, never more than once per
   bucket.
2. **How.** One `GET` of the address above. Timeout **4 seconds** for the whole request. No cookie, no credential,
   no identifying header, no other query parameter. The platform's HTTP cache is not used (the bucket is the cache
   key). No second host is tried, and a redirect is not followed.
3. **Never blocking.** The launch does not wait for the answer. The app starts at once with what it has (rule 6)
   and applies a fresh document when it arrives. The first launch with no network starts with the defaults.
4. **Usable.** A download is usable when the answer is `200`, the body is at most **16384 bytes**, it is UTF-8 JSON,
   it is an object and its `schema` is the number 1. Anything else (no answer in time, another status, a larger
   body, text that is not JSON, another `schema`) is "no download".
5. **Fail-open, part by part.** In a usable document every part falls back on its own: a `min_build` that is not a
   whole number from 0 to 2 000 000 000 counts as 0; a switch that is not a boolean, at either level, is skipped; a
   `store_url` that is not a string starting with the platform's own store address is dropped (the app then uses its
   built-in link); a `message` that is not an object, or an entry that is not a non-empty text, is skipped; unknown
   keys, switches and platforms are ignored.
6. **Cached.** A usable download replaces the cached copy (the bytes and the time). Without a usable download the
   client uses its cached copy if it is **at most 7 days** old, otherwise nothing, which means the defaults. So a
   failed download never makes an app stricter than it already was, and no restriction outlives a week without a
   live server confirming it.
7. **Update required** = the client knows its own build as an integer and it is lower than `min_build`. The app then
   shows a screen that cannot be dismissed: the `message` if there is one (otherwise its own text, which may quote
   `min_version`) and one button that opens `store_url` (or the built-in store link). Saved games are not touched.
   The screen goes away on its own as soon as the rule no longer holds.
8. **Switches.** For each switch: the platform's own value if it is a boolean, else the top-level value if it is a
   boolean, else the default. Then `ridership_model` and `cost_engine` are off whenever `pro_engines` is off.
9. **Message.** The table is the platform's `message` when that is an object, otherwise the top-level one. For each
   of the player's preferred languages in order: the exact tag, then the tag shortened from the right
   (`zh-Hant-TW`, `zh-Hant`, `zh`), compared without case and with `_` read as `-`; then `en`; otherwise no message.
   The text is trimmed and shown as plain text (never HTML or Markdown, no automatic links): on the update screen
   when an update is required, otherwise as a notice the player can close, shown once per text.
10. **Nothing personal.** The request carries nothing about the player and the file holds no personal data. The
    file server keeps no access log.

`fleet/app_config.py` implements rules 4–9 as `url()`, `choose()` and `resolve()`; `docs/app_config_vectors.json`
pins them with named cases (`resolve`: which bytes, platform, build and languages give which result; `choose`: the
fresh download or the cached copy; `url`: the address at a given time). A port is conformant when all of them pass.

## Changing the contract

* **Only add.** New keys and new switches may be added at any time: older builds ignore what they do not know. A new
  switch must mean "normal" when it is absent, so that an older build, and a build that could not read the file,
  behave correctly.
* **Never reuse** a key or a switch with another meaning.
* **Never change `schema` at this address.** A build ignores a file whose `schema` it does not know — the forced
  update included — so a file with `"schema": 2` here would switch the whole mechanism off for every build already
  installed. A different format gets a new file name, and this file stays served for the builds that read it.

## How it is published

The source of truth is `app_config.json` at the root of this repository. The job `app_config`
(`fleet/publish_app_config.py`), first in `jobs.json` and due at every tick of the agent, validates it and writes its
canonical form (known keys only, every top-level switch spelt out, comment keys starting with `_` dropped) into the
served folder, atomically, when the served file is missing or different. An invalid source publishes nothing: the
tests and the deploy check (`agent/ops_agent.py --controllo`) refuse such a commit before it goes live, and if one
got through the job would report `ko` and leave the served file as it was.

The public status (`https://data.metroline.app/demand/_ops/status.json`) says which file is published:
`"app_config": {"schema": 1, "updated": "…", "sha12": "<first 12 hex digits of the SHA-256 of the served bytes>"}`.
The external probe (`probe/check.py`) downloads the file every 15 minutes, validates it and compares it with that
hash.

To change the file — force an update, flip a switch, set a message — see the README, "How to force an update / flip
a switch". From the deploy to the players: the tick that publishes the file (immediate, see there), at most 5
minutes of bucket, then each player's next launch.
