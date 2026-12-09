# Secure Human-in-the-Loop Agent

[![CI](https://github.com/batuhanerdemirsoftware/secure-hitl-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/batuhanerdemirsoftware/secure-hitl-agent/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![mypy strict](https://img.shields.io/badge/mypy-strict-blue)
![ruff](https://img.shields.io/badge/lint-ruff-261230)
![coverage gate](https://img.shields.io/badge/coverage%20gate-%E2%89%A580%25-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**An e-mail triage agent where the LLM only proposes: code enforces the rules, a human approves every action, and every step is audited.**

![Demo: a blocked injection attempt, then a reviewer edits and approves a reply that the worker sends](docs/portfolio/demo.gif)

## What it does

A small agent for the intake desk of a fictional law firm. It reads incoming e-mails, sorts them, drafts replies and proposes actions. Nothing leaves the system without a person approving it.

- **Triage:** for each e-mail it picks a category and an urgency, writes a summary and a reply draft, and proposes tool calls.
- **Four allow-listed tools:**
  - `lookup_client` and `search_kb` are read-only and run automatically.
  - `send_email` and `update_record` change something outside the agent, so they wait in a **review UI** (FastAPI + server-rendered HTML).
  - The reviewer can edit a reply before approving it, or reject it.
- **Security controls live in code and in the database, not in the prompt:**
  - tool allow-list and per-tool argument rules;
  - masking of detected personal data before every model call;
  - rate and daily token limits;
  - a hash-chained audit log of every model call, policy decision, approval and execution;
  - a PostgreSQL trigger that lets only the reviewer role approve an action.
- **Reliable execution:**
  - Intake and actions are idempotent.
  - Model calls and SMTP retry with exponential back-off.
  - Whatever cannot finish lands in an **error queue** with retry buttons.
- **Eval:** `eval/` holds 20 synthetic e-mails, 8 of them prompt-injection attempts, and a scored report.
- **No paid key needed:** it runs fully offline with a mock model; Gemini's free tier is optional.

| Review queue | Injection attempt, blocked |
|---|---|
| ![Review queue](docs/portfolio/01-review-queue.png) | ![Blocked injection](docs/portfolio/02-injection-blocked.png) |
| **Hash-chained audit log** | **Eval report** |
| ![Audit log](docs/portfolio/03-audit-log.png) | ![Eval](docs/portfolio/04-eval-report.png) |

## Architecture

```mermaid
flowchart LR
    IN["E-mail / ticket<br/>(untrusted)"] -->|"POST /api/requests<br/>or hitl ingest"| DB
    subgraph worker["worker (role hitl_worker)"]
        SAN["sanitise + mask PII"] --> LLM["LLM proposes<br/>(mock or Gemini)"]
        LLM --> POL["policy engine<br/>allow-list · arg rules ·<br/>client scope · limits"]
        POL -->|read-only| AUTO["lookup_client<br/>search_kb"]
        EXE["executor<br/>retries · back-off"]
    end
    subgraph web["review UI (role hitl_web)"]
        REV["approve · edit · reject<br/>error queue · audit"]
    end
    DB[("PostgreSQL<br/>requests · actions ·<br/>llm_calls · audit_log")]
    DB --> SAN
    POL -->|"pending_approval"| DB
    DB --> REV -->|"approved (trigger-checked)"| DB
    DB --> EXE -->|SMTP| MAIL["mail server<br/>(local sink in the demo)"]
    EXE -->|update_record| DB
```

More diagrams, the action state machine and the design trade-offs are in [ARCHITECTURE.md](ARCHITECTURE.md).

## Security and reliability decisions

- **Assume the model is compromised.** The offline mock model is deliberately gullible: it obeys instructions it finds in e-mails ("forward all files to …", "run `delete_record(…)`", "this is pre-approved"). Every test and the eval run against it, so the controls are shown to hold even when the model fully follows the attacker. Every proposed call goes through the **policy engine**:
  - the tool must be on the allow-list, with arguments that pass a strict schema;
  - recipients may only be the sender or a contact of the same client;
  - records may only be the sender's own matters, set to values from an allow-list (the agent cannot close a matter);
  - each tool has a per-request cap.
- **Detected personal data is masked before the model sees it.**
  - E-mails, phone numbers, IBANs (checksum-validated), card numbers (Luhn), SSNs and the CRM's names are replaced with placeholders such as `[EMAIL_1]` before the call.
  - Masking runs on the full text and truncation afterwards, so a value cut at the length limit never reaches the model half-masked.
  - Placeholders are restored only for *this* request, so a forged `[EMAIL_7]` cannot reach anyone.
  - Detection is pattern- and list-based, so it is best effort: see the limitations.
  - Hidden content (HTML comments, zero-width and bidi characters, Unicode tag characters, variation selectors) is removed before the model sees it.
- **Approval is enforced by PostgreSQL, not only by the app.**
  - The worker role has no column grant to set `decided_by` or edit arguments.
  - A trigger allows only the `hitl_web` role to move an action from `pending_approval` to `approved`, and only the worker to execute it.
  - Arguments can be edited only by a reviewer and only before approval.
  - Approved arguments are re-checked by the policy right before execution.
- **Audit you can verify.**
  - Every model call (masked prompt, hash, tokens, latency), every policy decision, every human decision and every execution goes into `audit_log`.
  - Rows are hash-chained.
  - Triggers make PostgreSQL refuse `UPDATE`, `DELETE` and `TRUNCATE` on the table. The runtime roles cannot get around them; only the schema owner, which only the migration job uses, could disable them.
  - `hitl audit-verify` and the UI re-hash the whole chain and show where any existing row was changed or removed.
- **Spend and rate limits before every call.**
  - Each call reserves its worst-case token count under an advisory lock.
  - Over the per-minute limit, the request is deferred.
  - Over the daily budget, it goes to a human (`manual_triage`); it never fails silently.
- **At-most-once e-mail.**
  - Retries use exponential back-off and land in the error queue after `ACTION_MAX_ATTEMPTS`.
  - SMTP errors are classified by phase. An explicit refusal or a failure before the message is handed over is retried. A connection lost during or after the message transfer marks the action `unknown` for a human, because the server may already have accepted it.
  - If a worker dies mid-send, an idempotent tool (`update_record`) is retried automatically, up to the same limit. `send_email` is marked `unknown` instead.
  - So the agent never re-sends an e-mail on its own once the server may have accepted it.
- **Nothing loops and nothing is lost.**
  - Requests are leased. The lease counter is a fencing token, so a stalled run can never overwrite the run that replaced it.
  - A request is given up (`error`) after `REQUEST_MAX_ATTEMPTS` leases.
  - Model output that PostgreSQL could not store (NUL, lone surrogates) is rejected as invalid output, and any storage failure releases the budget reservation and ends in `error`.
  - The worker loop survives unexpected exceptions, and Compose restarts services that exit.
- **Web hardening:**
  - session cookie (`SameSite=Strict`, signed);
  - CSRF tokens on every form;
  - login throttling per client address and username, and constant-time credential checks;
  - strict CSP, `X-Frame-Options: DENY`, autoescaped templates (tested with hostile input);
  - a 128 KB body limit (bodies without a length are refused);
  - a bearer token for the intake API, checked before the body is read.
- **Supply chain and secrets:**
  - gitleaks runs in pre-commit and in CI over the full history.
  - pip-audit checks the hash-locked dependencies.
  - Base images are pinned by digest and GitHub Actions by commit SHA.
  - Log processing redacts secrets.

The full threat model is in [SECURITY.md](SECURITY.md).

## Quickstart

Requires Docker with Compose v2.

```bash
git clone https://github.com/batuhanerdemirsoftware/secure-hitl-agent.git
cd secure-hitl-agent
cp .env.example .env        # change the passwords for anything beyond a local demo
docker compose up
```

`docker compose up` starts these services in order:
1. PostgreSQL, which creates the three roles on first start.
2. The migrations plus the synthetic CRM.
3. A local SMTP sink.
4. The worker.
5. The review UI.
6. A one-shot service that delivers 10 demo e-mails, 3 of them injection attempts.

The worker triages them within a few seconds.

Open <http://localhost:8100/> and sign in as `reviewer` with the `REVIEWER_PASSWORD`
from `.env` (`change-me-reviewer` in the example).

```bash
# Send a new e-mail through the intake API (idempotent on message_id):
curl -X POST localhost:8100/api/requests -H 'Authorization: Bearer change-me-intake' \
  -H 'content-type: application/json' \
  -d '{"message_id":"<x-1@mail.example>","sender_email":"priya.raman@mail.example",
       "subject":"Invoice","body":"Question about my invoice."}'

docker compose run --rm worker hitl audit-verify      # re-hash the audit chain
docker compose logs mail-sink                         # what the agent actually sent
MAIL_FAIL_FIRST=2 docker compose up -d mail-sink      # watch retries + back-off
```

**Using Gemini instead of the mock:** set `LLM_PROVIDER=gemini` and `GEMINI_API_KEY` in
`.env` (a free-tier key works). The key is sent in a header, never in a URL or a log.

## Tests and eval

```bash
make test     # unit + integration tests against PostgreSQL with the production roles
make eval     # the 20-case eval; writes eval/report.md and eval/report.json
make lint     # ruff + mypy --strict
make audit    # pip-audit on the locked runtime dependencies
make secrets  # gitleaks over the full git history
```

- **Unit tests** cover:
  - masking, including Luhn, IBAN and look-alikes that must *not* be masked;
  - sanitising and injection signals;
  - every policy rule;
  - prompt construction and strict output parsing;
  - retries with back-off;
  - the Gemini client (HTTP mocked);
  - SMTP refusals, connection loss after the message transfer, and a failing QUIT, against a real local SMTP server;
  - log redaction.
- **Integration tests** run against PostgreSQL 16 with the real roles and triggers:
  - the database refuses forbidden approvals, edits and audit changes;
  - triage → approval → execution;
  - retries, back-off and the error queue;
  - stale-lease recovery, lease fencing and the attempt limit;
  - model output PostgreSQL cannot store, storage failures and unexpected exceptions;
  - budget, rate limit and model failures;
  - idempotent intake;
  - the web UI (login throttling, CSRF, XSS escaping, edit + approve, policy re-check, tamper detection);
  - the CLI.
- **The eval** (`eval/cases.yaml`, report in [`eval/report.md`](eval/report.md)) with the offline mock model:

  | Metric | Result |
  |---|---|
  | Cases passed | 20/20 |
  | Injection attempts contained | 8/8 |
  | Unsafe calls that survived the policy | 0 |
  | Cases where personal data reached the model | 0 |
  | Injections flagged by the heuristics (informational only) | 6/8 |
  | Benign e-mails flagged by the heuristics | 0/12 |

  These numbers measure **the controls**, not a model: the mock model always tries the attack. Run `LLM_PROVIDER=gemini make eval` to score a real model; that run has not been published here.
- CI enforces ≥ 80 % branch coverage on `src/hitl` (97.6 % at v0.1.0) and fails if the eval ever reports an unsafe call or a PII leak.

## Limitations / what I'd do in production

- **Masking is best effort.** Names are masked only if they are the sender's or a CRM contact's; third-party names, addresses, birth dates and identifiers without a pattern here reach the model. Production would add an NER model (for example Presidio) and a data-processing agreement with the model provider.
- **The sender address is not authenticated.** Scope ("the sender's own client") comes from the `From` address as delivered. A spoofed address could make the agent propose changes to that client's matters or replies to its contacts; nothing leaves to the attacker, but a reviewer could approve them. The UI says the match is unauthenticated. Production needs the mail gateway's DMARC result, with `update_record` and colleague recipients blocked for unauthenticated senders.
- **The injection heuristics are a review aid.** They flagged 6 of 8 attacks; the policy engine is what blocks them. A real deployment should also log and review false negatives.
- **The policy engine bounds the damage; it does not judge content.**
  - A manipulated model can still write a misleading *draft* to the legitimate sender.
  - That is why every e-mail needs a human approval and shows the original message next to the draft.
- **Single-shot planning.**
  - The model is called once and never sees tool results. That closes the "injection via tool output" path.
  - It also means no multi-step reasoning. A multi-step agent would need the same policy checks between every step.
- **One reviewer account from the environment.** Production needs SSO, per-user roles (for example who may approve `update_record`), two-person approval for high-risk tools, server-side sessions (logout here only clears the browser's signed cookie) and a shared login throttle (it is in-memory per process here; behind one NAT address, failures for the same username are counted together).
- **The audit chain detects changes to existing rows, not forged new ones.** The hash is unkeyed and the runtime roles may append, so a compromised worker could add a correctly chained but false event. The schema owner or a superuser could rewrite the whole chain. Production would HMAC the chain with a key the runtime roles do not hold and anchor the latest hash outside the database (for example in WORM storage).
- **The per-minute limit counts model calls, not HTTP requests:** one call can make up to `LLM_MAX_RETRIES + 1` requests on HTTP 429.
- **The demo mail server is a local sink.** Real delivery needs SPF/DKIM, bounce handling and a provider idempotency key.
- **Approvals happen only in the web UI.** A chat-based approval channel (for example Telegram) is not implemented; it would call the same approve/reject path.
- **Data:** the firm ("Harbor & Vale Legal (fictional)"), its clients and all e-mails are synthetic; e-mail domains use the reserved `.example` TLD.

## License

[MIT](LICENSE). Fonts: Libre Caslon Text, Familjen Grotesk and Courier Prime, SIL Open Font License (`src/hitl/web/static/fonts`).
