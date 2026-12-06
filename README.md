# otaship

[![CI](https://github.com/otaship-dev/otaship/actions/workflows/ci.yml/badge.svg)](https://github.com/otaship-dev/otaship/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/otaship.svg)](https://pypi.org/project/otaship/)
[![Python](https://img.shields.io/pypi/pyversions/otaship.svg)](https://pypi.org/project/otaship/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A small, self-hosted update server for Expo / React Native apps that speaks the
[`expo-updates` protocol](https://docs.expo.dev/technical-specs/expo-updates-1/).
Publish over-the-air updates from your own machine to your own server.

- **Unlimited MAU, zero per-user fees.** Cost is your server and bandwidth, nothing per device.
- **Your storage, your CDN.** Assets are immutable, content-addressed files; serve them from
  nginx, a CDN, or anything that can serve static files.
- **No vendor lock-in.** Plain files on disk, a documented JSON layout, one Python package (MIT).
- **Auto-rollback.** Staged rollouts can abort themselves when devices fail to launch the update.
- **Built-in dashboard.** One server-rendered page: active updates, rollouts, adoption, health,
  history, and promote / abort / rollback buttons. No JavaScript framework, no external CDN.
- **Signed webhooks** for publish, promote, abort, rollback and auto-rollback.
- **Code signing** compatible with `expo-updates` (`rsa-v1_5-sha256`).

It works with stock `expo-updates`: no native changes, no custom client library.

## Used in production

otaship is extracted from the update server behind [Yaqeen](https://getyaqeen.com), a Quran
and prayer app for Android and iOS. That server has delivered over-the-air updates to tens of
thousands of devices on two channels since September 2026. otaship is a clean rewrite of it as a
general-purpose package; the protocol handling, storage layout and rollout logic come from that
production code.

Running otaship in production? Open a pull request to add your app here.

## Contents

- [Used in production](#used-in-production)
- [Quickstart](#quickstart)
- [App configuration](#app-configuration)
- [Publishing](#publishing)
- [Staged rollouts](#staged-rollouts)
- [Auto-rollback](#auto-rollback)
- [Rollback](#rollback)
- [Dashboard](#dashboard)
- [Webhooks](#webhooks)
- [Code signing](#code-signing)
- [Deployment, nginx and CDN caching](#deployment-nginx-and-cdn-caching)
- [Configuration reference](#configuration-reference)
- [Comparison with EAS Update](#comparison-with-eas-update)
- [Limitations](#limitations)

## Quickstart

```bash
pip install otaship

# on the server
export OTASHIP_ADMIN_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export OTASHIP_PUBLIC_URL="https://updates.example.com"
export OTASHIP_DATA_DIR=/var/lib/otaship
otaship serve --host 127.0.0.1 --port 8000   # put it behind TLS (see below)

# in your Expo project
otaship init --server https://updates.example.com
export OTASHIP_ADMIN_TOKEN=...               # same token as the server
otaship publish -m "Fix checkout button"
```

Or with Docker:

```bash
docker build -t otaship .
docker run -p 8000:8000 -v otaship-data:/data \
  -e OTASHIP_ADMIN_TOKEN=... -e OTASHIP_PUBLIC_URL=https://updates.example.com otaship
```

## App configuration

In `app.json` (or `app.config.js`), point `expo-updates` at the server and choose a channel
with a request header. `otaship init` prints this snippet for you.

```json
{
  "expo": {
    "runtimeVersion": { "policy": "appVersion" },
    "updates": {
      "url": "https://updates.example.com/manifest",
      "requestHeaders": { "expo-channel-name": "production" }
    }
  }
}
```

- **Channel**: the `expo-channel-name` header. Builds without it use `OTASHIP_DEFAULT_CHANNEL`
  (`production`). Use a different value per build profile (for example `staging`).
- **Runtime version**: the server only serves updates published for the runtime version the build
  reports. `otaship publish` reads a string `runtimeVersion` from your expo config; with a policy
  (`appVersion`, `fingerprint`, ...) pass the resolved value with `--runtime-version`.
- Responses follow the `Accept` header: multipart (the `expo-updates` default) or
  `application/expo+json` for JSON-only clients (directives need multipart; otherwise `406`).
- The manifest URL also accepts `?platform=`, `?runtime-version=` and `?channel=` query parameters
  as fallbacks, which is handy for debugging with `curl`.

## Publishing

```bash
otaship publish -m "message"                      # npx expo export + upload + activate (100%)
otaship publish --dist dist --runtime-version 1.4.0  # use an existing `expo export` output
otaship publish --rollout 10 --auto-rollback       # staged rollout to 10% of devices
otaship publish --no-activate                      # upload and register only
otaship status                                     # what is live where
```

`publish` runs `npx expo export`, reads `dist/metadata.json`, hashes every file, asks the server
which blobs it is missing, uploads only those, then registers one update group (Android + iOS)
for the runtime version and channel. The server verifies every blob's md5 key and sha256 hash
before it accepts the update, so a partial upload can never go live.

## Staged rollouts

```bash
otaship publish --rollout 5
otaship rollout stage   --runtime-version 1.4.0 --percent 25
otaship rollout promote --runtime-version 1.4.0     # 100%
otaship rollout abort   --runtime-version 1.4.0     # everyone back to the previous update
```

Devices are bucketed by `sha256(group + eas-client-id) % 100`, so a device stays on the same side
for the whole rollout, and each rollout picks a different slice of devices. Devices that do not
send `eas-client-id` always get the current (non-rollout) update. Only one rollout per channel at a
time; percentages can go up but not down (abort instead).

Aborting does not just stop serving the candidate: `expo-updates` never moves to an update whose
commit time is older than the one it runs, so the server re-publishes the previous update with
fresh ids and a newer timestamp (same assets, nothing re-uploaded). Devices that took the candidate
move back on their next check.

## Auto-rollback

A staged rollout can watch its own health and abort itself.

```bash
export OTASHIP_AUTO_ROLLBACK=true                  # default for new rollouts
otaship publish --rollout 10                       # or --auto-rollback / --no-auto-rollback
```

**How health is measured.** For each device served the candidate, the server records the serve
(keyed by an HMAC of `eas-client-id`, never the raw id). A launch counts as **confirmed** when:

1. a later update check from that device reports the candidate as its running update
   (`expo-current-update-id`) - this needs no app code; or
2. the app calls `POST /health` after a successful start (recommended, faster and more precise).

When `expo-updates` cannot launch a downloaded update it falls back to the previous one, so the
device's next check reports the old id: the device is **observed** but not confirmed. Once at least
`OTASHIP_AUTO_ROLLBACK_MIN_DEVICES` devices are observed and the confirmed share falls below
`OTASHIP_AUTO_ROLLBACK_MIN_RATIO`, the rollout is aborted exactly like a manual abort, the
history records `auto_rollback` with the numbers, and an `auto_rollback` webhook fires.

Optional explicit confirmation from the app (call once, after your first screen rendered):

```js
import * as Updates from 'expo-updates';

export async function reportLaunchHealthy() {
  const token = Updates.manifest?.extra?.expoOtaServer?.healthToken;
  if (!Updates.isEnabled || Updates.isEmbeddedLaunch || !Updates.updateId || !token) return;
  try {
    await fetch('https://updates.example.com/health', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ updateId: Updates.updateId, token }),
    });
  } catch {}
}
```

`healthToken` is the device's pseudonymous marker, embedded in the manifest it was served; a
confirmation only counts for a device that was actually served that update.

Tuning: `OTASHIP_AUTO_ROLLBACK_GRACE_SECONDS` (wait this long after a serve before judging a
device), `OTASHIP_AUTO_ROLLBACK_MIN_GAP_SECONDS` (ignore checks within this many seconds of the
serve, i.e. the same app session). Devices that download the update but report the old id because
they have not restarted yet count as unconfirmed until they do; keep the threshold conservative or
use the explicit `/health` call.

## Rollback

```bash
otaship rollback --runtime-version 1.4.0                 # previous update (re-published)
otaship rollback --runtime-version 1.4.0 --to embedded   # back to the build's embedded bundle
```

`--to embedded` serves a `rollBackToEmbedded` directive (protocol 1). Devices already running their
embedded update get "no update"; protocol-0 clients cannot receive directives and also get "no
update". Publishing or activating an update clears the directive.

## Dashboard

Open `https://updates.example.com/admin` and sign in with the admin token. Per runtime and channel
it shows the active update, an in-flight rollout with its percentage and health ratio, adoption
(unique devices whose last check reported each update, last 30 days), the history, and buttons for
raise / promote / abort / start rollout / make active / roll back.

Security: the session is an HMAC-signed, `HttpOnly`, `SameSite=Strict` cookie scoped to `/admin`
(set `OTASHIP_SECURE_COOKIES=false` only for plain-HTTP local testing); every action needs a
per-session CSRF token and a same-origin `Origin`/`Referer`; pages send a strict CSP and
`X-Frame-Options: DENY`; all output is HTML-escaped. Rate-limit `/admin/login` at your proxy.

## Webhooks

```bash
export OTASHIP_WEBHOOK_URLS="https://hooks.example.com/ota,https://chat.example.com/hook"
export OTASHIP_WEBHOOK_SECRET="long random string"
```

Events: `publish`, `activate`, `stage`, `promote`, `abort`, `rollback`, `rollback_embedded`,
`auto_rollback`. Body: `{"event": ..., "timestamp": ..., "data": {...}}`. Headers:
`X-Otaship-Event`, `X-Otaship-Timestamp`, and
`X-Otaship-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<body>">`. Verify in constant time
and reject old timestamps; `otaship.webhooks.verify` is a reference implementation.
Delivery is asynchronous, best effort, 3 attempts.

## Code signing

```bash
otaship init --signing            # writes keys/certificate.pem and keys/private-key.pem
```

Add to `app.json` (printed by `init`):

```json
"updates": {
  "codeSigningCertificate": "./keys/certificate.pem",
  "codeSigningMetadata": { "keyid": "main", "alg": "rsa-v1_5-sha256" }
}
```

Copy `private-key.pem` to the server only (never commit it) and set
`OTASHIP_SIGNING_KEY=/path/to/private-key.pem` (and `OTASHIP_SIGNING_KEYID` if not `main`).
Manifests and directives are then signed with `expo-signature`. Signing settings are part of the
native build, so a new certificate requires a new build. The key file is re-read when it changes.

## Deployment, nginx and CDN caching

- Terminate TLS in front of the server. Set `OTASHIP_PUBLIC_URL` to the public origin; asset URLs
  in manifests are built from it (or from `OTASHIP_ASSET_BASE_URL`, for example a CDN host).
- **Do not cache `/manifest` at the edge.** The response varies on `expo-platform`,
  `expo-runtime-version`, `expo-channel-name`, `expo-current-update-id` and `eas-client-id`.
  Most CDNs do not key on custom headers, so an edge cache would serve one platform's manifest to
  another. The server sends `Cache-Control: private, no-store`; make sure your CDN honours it.
- **Do cache `/assets/` aggressively.** Names are content hashes and responses are
  `public, max-age=31536000, immutable`. Serving `$OTASHIP_DATA_DIR/blobs/` directly is fastest:

```nginx
location /assets/ {
    alias /var/lib/otaship/blobs/;
    add_header Cache-Control "public, max-age=31536000, immutable";
    add_header Content-Security-Policy "sandbox; default-src 'none'";   # assets share the /admin origin
    add_header X-Content-Type-Options nosniff;
    types { application/javascript js; }
    try_files $uri =404;
}
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 100m;   # blob uploads
}
```

- Back up `$OTASHIP_DATA_DIR` (blobs, update documents, `telemetry.secret`). Storage layout and
  the extension point for S3/R2 are described in [docs/STORAGE.md](docs/STORAGE.md).

## Configuration reference

| Variable | Default | Purpose |
| --- | --- | --- |
| `OTASHIP_DATA_DIR` | `./data` | Blobs, update documents, telemetry |
| `OTASHIP_ADMIN_TOKEN` | (unset: admin disabled) | Bearer token for the admin API and dashboard (16+ chars) |
| `OTASHIP_PUBLIC_URL` | request URL | Public origin used for asset URLs |
| `OTASHIP_ASSET_BASE_URL` | `$PUBLIC_URL/assets` | Serve assets from another host (CDN) |
| `OTASHIP_DEFAULT_CHANNEL` | `production` | Channel for builds without `expo-channel-name` |
| `OTASHIP_SIGNING_KEY` / `_KEYID` | unset / `main` | Code signing private key (PEM) |
| `OTASHIP_MAX_BLOB_MB` | `100` | Upload size limit per file |
| `OTASHIP_HISTORY_MAX` | `100` | History entries kept per channel |
| `OTASHIP_SECURE_COOKIES` | `true` | `Secure` flag on the dashboard cookie |
| `OTASHIP_WEBHOOK_URLS` / `_SECRET` | unset | Webhook targets and HMAC secret |
| `OTASHIP_AUTO_ROLLBACK` | `false` | Auto-rollback default for new rollouts |
| `OTASHIP_AUTO_ROLLBACK_MIN_DEVICES` | `50` | Observed devices needed before deciding |
| `OTASHIP_AUTO_ROLLBACK_MIN_RATIO` | `0.5` | Abort below this confirmed share |
| `OTASHIP_AUTO_ROLLBACK_GRACE_SECONDS` | `21600` | Wait after a serve before judging a device |
| `OTASHIP_AUTO_ROLLBACK_MIN_GAP_SECONDS` | `60` | Ignore checks this soon after a serve |

CLI: `OTASHIP_SERVER` (or `.otaship.json`) and `OTASHIP_ADMIN_TOKEN`. The token is never written
to disk by the CLI.

## Comparison with EAS Update

A factual summary as of writing; EAS Update changes over time, so check
[its documentation and pricing](https://docs.expo.dev/eas-update/introduction/) for current details.

| | otaship | EAS Update |
| --- | --- | --- |
| Hosting | You run it (one Python process + files) | Managed by Expo |
| Pricing model | Your server/bandwidth; no per-user fees | Plans priced by monthly active users and bandwidth, with a free tier |
| Client | Stock `expo-updates` | Stock `expo-updates` |
| Channels, runtime versions, code signing | Yes | Yes |
| Percentage rollouts | Yes | Yes |
| Rollback to previous / to embedded | Yes | Yes |
| Automatic rollback on failed launches | Yes (opt-in, per rollout) | Not a built-in feature to our knowledge |
| Dashboard | Built-in, self-hosted | Expo website |
| Webhooks | Signed, per event | See Expo docs |
| Storage / CDN | Your choice | Expo's |
| Branches decoupled from channels, insights, EAS Build/Workflows integration | No | Yes |
| Operational burden (uptime, TLS, backups) | Yours | Expo's |

## Limitations

- One server process owns the data directory; the per-channel lock is `flock`, so multiple
  instances need a shared POSIX filesystem (not NFS without lock support). S3/R2 blob storage is an
  extension point, not built in yet.
- Branches are not modelled separately: a channel *is* the branch (`metadata.branchName`).
- Rollout targeting is by percentage only. Targeting by app version or other headers is on the roadmap.
- Telemetry (adoption, health) is per-installation SQLite and best effort; it is not analytics.
- Web (`expo export --platform web`) is not served; this is for native iOS/Android updates.
- Auto-rollback trusts `eas-client-id`, which devices do not authenticate. Someone who can send many
  update checks with invented client ids can make a rollout look unhealthy and trigger an abort. The
  abort only returns devices to the previous known-good update, but if that matters for you, keep
  `MIN_DEVICES` high, rate-limit `/manifest` per IP at your proxy, or leave auto-rollback off and
  watch the health ratio in the dashboard instead.
- `/health` is unauthenticated by design (it can only confirm a serve the server already made); put
  normal request-rate limits in front of the server.

## Roadmap

- Targeting rules beyond percentage (app version, platform, custom headers).
- S3 / R2 blob storage backend.
- Asset patching / bundle diffs.

## License

MIT, see [LICENSE](LICENSE). Contributions welcome, see [CONTRIBUTING.md](CONTRIBUTING.md).
