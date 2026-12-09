# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the
project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed
- New review UI design ("the model drafts in pencil, a person signs in ink"): proposed actions in dashed graphite, approved and executed ones in ink, policy blocks stamped in seal red, the audit chain set in a typewriter face; self-hosted OFL fonts (Libre Caslon Text, Familjen Grotesk, Courier Prime) served from `/static`, inline styles moved to one stylesheet.
- New portfolio cover built from eval case I01 and the real audit event names; screenshots and demo GIF recaptured.

## [0.1.0] - 2026-12-07

### Added
- Triage agent: sanitising, injection signals, PII masking with a per-request vault, a
  single model call, strict output schema, and a policy engine for every proposed tool call.
- Four allow-listed tools: `lookup_client` and `search_kb` (automatic, read-only),
  `send_email` and `update_record` (human approval).
- Providers: an offline, deliberately gullible mock and Gemini (free tier) over REST.
- Rate limit and daily token budget with worst-case reservation before each call.
- Review UI (FastAPI + Jinja2): queue, request detail with editable reply, approve /
  reject, error queue with retries, hash-chain verified audit log, eval report.
- Intake API (`POST /api/requests`, bearer token, idempotent) and `hitl ingest`.
- Executor with leases, exponential back-off, an error queue, policy re-check before
  execution, and at-most-once e-mail: SMTP errors are classified by phase, and a worker
  crash or a connection lost after the message transfer waits for a human.
- Lease fencing and a per-request attempt limit for triage; storage failures and
  unexpected exceptions end in `error`, and the worker loop survives them.
- PostgreSQL schema with three roles, column-level grants, an approval-guard trigger and
  an append-only, hash-chained audit log.
- Eval: 20 synthetic cases (8 prompt-injection attempts) with a scored report.
- Docker Compose stack with a local SMTP sink, CI (ruff, mypy --strict, pytest against
  PostgreSQL 16, eval, gitleaks, pip-audit, compose smoke test).
