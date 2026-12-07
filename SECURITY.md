# Security

This is a portfolio/demo project. It processes only synthetic e-mails for a fictional
firm and stores no real personal data. The controls below are the ones I would apply to a
real deployment. Each one is enforced in code, SQL or configuration and covered by tests.

## Reporting a vulnerability

Please open a private security advisory on the GitHub repository
("Security" → "Report a vulnerability"). Do not file a public issue.

## Threat model

The central assumption: **anyone who can send an e-mail can fully control the model's
output.** Prompt injection is treated as inevitable, so the controls sit *after* the
model.

| Asset | Threat | Control | Where / test |
|---|---|---|---|
| Outgoing e-mail | Injected instructions make the agent mail data to an attacker | Allow-list; recipient must be the sender or a contact of the same client; human approval for every e-mail; policy re-check at execution | `tools/policy.py`; `test_policy.py`, eval I01/I07/I08 |
| Client records | Injection changes or closes another client's matter, or calls a destructive tool | Only `update_record` exists; only on the sender's own matters; fields and values allow-listed (no closing); unknown tools blocked; approval required | `tools/registry.py`, `tools/policy.py`; eval I03/I04/I05, E11/E12 |
| Approval step | Model or a compromised worker approves its own actions | Only `hitl_web` can move `pending_approval → approved` (PostgreSQL trigger); the worker has no grant on `decided_by`/`args`; actions cannot be inserted as approved; extra fields such as `pre_approved` are rejected | migration `0001`; `test_db_security.py`, eval I06 |
| Approved actions | Bait and switch: arguments changed after approval | Arguments are editable only by a reviewer while pending (trigger); re-validated by the policy at execution | `test_actions_cannot_be_born_approved_or_edited_after_approval` |
| Personal data | Sent to the model provider | E-mails, phones, IBAN (mod-97, any case or separator), cards (Luhn), SSNs and CRM names masked before every call, on the full text before truncation; placeholders restored only from the same request's vault; the eval fails if any value reaches the prompt | `pii.py`, `agent.prepare`; `test_sanitize_pii.py`, eval E02/E08/E09 |
| Model input | Hidden instructions a reviewer cannot see | HTML comments, control characters and every invisible code point (Unicode format characters including tag characters, private-use, unassigned, variation selectors) removed before the model; the e-mail cannot close its `<email>` delimiter; heuristic signals shown to the reviewer | `sanitize.py`, `llm/prompt.py`; `test_invisible_unicode_is_removed_and_flagged`, eval I02/I07 |
| Model output | Malformed or hostile JSON, invented placeholders, values the database cannot store | Strict pydantic schema (`extra=forbid`); NUL and lone surrogates rejected anywhere in the output; unknown placeholders invalidate the draft (→ `manual_triage`); any storage failure ends in `error` | `llm/prompt.py`, `agent.decide`, `triage.py`; `test_agent_llm.py`, `test_failure_paths.py` |
| Scope | Spoofed `From` address of a known client | **Not prevented** (see known gaps): the reviewer is told the match is unauthenticated; nothing can be sent to an address outside that client | `request.html`, `tools/policy.py` |
| Budget | Runaway spend or provider ban (loops, floods, huge e-mails) | Per-minute call limit and daily token budget, reserved under an advisory lock before every call; input truncated to `LLM_MAX_INPUT_CHARS`; output capped | `budget.py`; `test_budget_rate_limit_and_model_failures_end_in_defined_states` |
| Audit trail | Actions denied or covered up afterwards | Every model call, decision, approval and execution logged; hash-chained; `UPDATE`/`DELETE`/`TRUNCATE` refused by triggers the runtime roles cannot disable; detection of changed or removed rows in UI and CLI | `audit.py`; `test_audit_page_detects_tampering`, `test_seed_ingest_worker_and_audit_verify` |
| Review UI | Session theft, CSRF, XSS, clickjacking, brute force | Signed `SameSite=Strict` cookie, session cleared at login; CSRF token on every form; autoescaping; CSP `default-src 'self'`, `frame-ancestors 'none'`; login throttling per address and username; constant-time checks | `web/security.py`; `test_web.py`, `test_security_headers_and_body_rules`, `test_login_throttle_is_per_username` |
| Intake API | Spoofed or oversized submissions, duplicate delivery | Bearer token (constant-time) checked before the body is read; 128 KB body limit, bodies without a length refused; strict schema (no header-injection characters, no NUL); idempotent on `(source, message_id)` | `test_intake_api`, `test_security_headers_and_body_rules`, `test_intake_is_idempotent` |
| E-mail delivery | Duplicate replies after a network failure | SMTP errors classified by phase; connection loss during or after the message transfer marks the action `unknown` for a human; a failing QUIT after acceptance is ignored | `tools/runners.py`; `test_smtp_connection_lost_after_data_is_ambiguous_never_transient` |
| Availability | One bad e-mail or bug stalling the queue or the budget | Leases with a fencing token; at most `REQUEST_MAX_ATTEMPTS` leases per request; reservations released on every failure path; worker loop survives unexpected exceptions; `restart: unless-stopped` | `triage.py`, `worker.py`; `test_failure_paths.py` |
| Database | Over-privileged services | Three roles: owner (DDL, used only by the migration job), worker and web with column-level grants; no `DELETE` for runtime roles; per-role `statement_timeout` (worker 60 s, web 10 s); SQL parameters hidden from error logs | `docker/db/init-roles.sh`, migration grants; `test_column_level_grants`, `test_runtime_roles_have_statement_timeouts` |
| Secrets | Committed to git or written to logs | `.env` git-ignored, placeholders only in `.env.example`; gitleaks in pre-commit and CI (full history); `SecretStr` settings; log redaction; Gemini key in a header only | `logging.py`; `test_logs_are_json_and_redact_secrets`, `test_gemini_sends_key_in_header_and_parses_usage` |
| Supply chain | Vulnerable or hijacked dependency | Hash-locked `uv.lock` + `pip-audit` in CI; uv `exclude-newer` cooldown; base images pinned by digest; Actions pinned to SHAs; `contents: read` CI token | `pyproject.toml`, `Dockerfile`, `.github/workflows/ci.yml` |
| Containers | Breakout / privilege escalation | App containers: non-root user, read-only root filesystem, all capabilities dropped, `no-new-privileges`. PostgreSQL: only the capabilities its entrypoint needs. Only the web port is published, on `127.0.0.1` | `Dockerfile`, `docker-compose.yml` |

## Known gaps (accepted for a demo, required for production)

- **Masking is best effort.** Names are masked only for the sender and the client's
  contacts; third-party names, postal addresses, birth dates and identifiers without a
  pattern here can reach the model. Production would add NER-based detection.
- **The `From` address is not authenticated.** A spoofed address of a known client makes
  the agent propose actions within that client's scope (its matters, its contacts).
  Nothing can go to the attacker, but a reviewer could approve a change or a reply.
  Production needs the gateway's DMARC result and stricter rules for unauthenticated
  senders.
- **A manipulated model can still write a misleading draft to the legitimate sender.**
  The policy bounds *where* things go, not *what* the text says; the human review is the
  control for content.
- **One reviewer account** configured through the environment; login throttling is
  in-memory per process. Production needs SSO, per-user permissions, two-person approval
  for high-risk tools and a shared rate limiter.
- **The audit chain detects changed or removed rows, not forged additions.** The hash is
  unkeyed and the runtime roles may append, so a compromised worker could add a false
  but correctly chained event. The schema owner can disable the triggers (the test
  suite does so to reset the database) and a superuser can rewrite everything. Keep the
  owner credentials out of the running stack, HMAC the chain with a key the runtime
  roles do not hold, and anchor the head hash outside the database.
- **Sessions are stateless.** Logout clears the browser's signed cookie; a copied cookie
  stays valid until it expires. Production needs server-side sessions.
- **The login throttle is in memory and per process.** Behind one NAT address, failures
  for the same username count together.
- **The original e-mails are stored unmasked** so reviewers can read them; access to the
  database must be restricted accordingly, and retention defined.
- **No TLS between containers and no secret manager.** Production would use
  `sslmode=verify-full` and Docker/Kubernetes secrets or Vault.
- **Swagger UI (`/docs`)** loads assets from a CDN and keeps FastAPI's default headers.
  Disable it in production.
- **The capture image** (screenshots only, never part of the running stack) installs an
  exactly pinned but not hash-locked Playwright package.
- `pip-audit` reports only *known* vulnerabilities.
