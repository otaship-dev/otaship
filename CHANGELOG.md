# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses semantic versioning.

## [Unreleased]

## [0.1.0] - 2026-12-06

First public release.

### Fixed (pre-release review)
- Assets are served with `Content-Security-Policy: sandbox` so uploaded HTML/SVG cannot script the dashboard origin.
- Unauthenticated bodies (`/health`, dashboard forms) are size-limited while streaming.
- Re-activating an update after `rollBackToEmbedded` re-publishes it newer than the directive.
- Protocol 0 manifests are signed (`expo-signature` response header).
- Unreadable metadata fails the request instead of being treated as empty state.
- Auto-rollback re-checks the rollout opt-in under the channel lock.
- Response format follows the `Accept` header with RFC 9110 specificity (multipart or JSON, else 406).
- `createdAt` ordering is compared at the millisecond precision sent on the wire.

## [0.1.0]

### Added
- `expo-updates` protocol 0 and 1: manifests, multipart responses, `noUpdateAvailable` and
  `rollBackToEmbedded` directives, RSA-SHA256 code signing.
- Content-addressed blob store with verified uploads, atomic metadata writes and per-channel locks.
- Admin API (bearer token): blob upload, register, activate, rollback (previous / embedded),
  staged rollouts (stage / promote / abort), channel listing and history.
- `otaship` CLI: `init` (with `--signing`), `publish`, `rollback`, `rollout`, `status`, `serve`.
- Auto-rollback guard for staged rollouts based on launch confirmations, plus `POST /health`.
- Server-rendered admin dashboard with CSRF-protected actions.
- HMAC-signed webhooks.
