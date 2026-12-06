# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses semantic versioning.

## [Unreleased]

## [0.1.0]

### Added
- `expo-updates` protocol 0 and 1: manifests, multipart responses, `noUpdateAvailable` and
  `rollBackToEmbedded` directives, RSA-SHA256 code signing.
- Content-addressed blob store with verified uploads, atomic metadata writes and per-channel locks.
- Admin API (bearer token): blob upload, register, activate, rollback (previous / embedded),
  staged rollouts (stage / promote / abort), channel listing and history.
- `expo-ota` CLI: `init` (with `--signing`), `publish`, `rollback`, `rollout`, `status`, `serve`.
- Auto-rollback guard for staged rollouts based on launch confirmations, plus `POST /health`.
- Server-rendered admin dashboard with CSRF-protected actions.
- HMAC-signed webhooks.
