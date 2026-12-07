# Architecture

The design rule is **"the LLM proposes, code decides, a human approves"**. The model is
treated as an untrusted component: whatever it returns is validated as if an attacker
had written it, because with prompt injection, an attacker may have.

## Components

| Component | Runs as | Responsibility |
|---|---|---|
| `migrate` | `hitl_owner` | Alembic migrations (tables, grants, triggers), synthetic CRM |
| `web` | `hitl_web` | Review UI, error queue, audit view, intake API |
| `worker` | `hitl_worker` | Triage (model call + policy), execution of approved actions |
| `mail-sink` | none | Local SMTP server for the demo; can fail on purpose |
| `capture` | none | Headless Chromium for screenshots only (profile `media`) |

The core (`agent.py`, `pii.py`, `sanitize.py`, `tools/policy.py`, `llm/*`) is pure: no
database and no side effects. The worker, the tests and the offline eval all run the same
code.

## Triage of one e-mail

```mermaid
sequenceDiagram
    autonumber
    participant DB as PostgreSQL
    participant W as worker
    participant M as model (mock / Gemini)
    W->>DB: lease next request (FOR UPDATE SKIP LOCKED)
    W->>W: sanitise (NFKC, drop hidden content) + injection signals
    W->>W: mask PII → [EMAIL_1], [NAME_1] … (vault stays in memory)
    W->>DB: reserve worst-case tokens (advisory lock): rate + daily budget
    alt over the per-minute limit
        W->>DB: defer request (received, lease 30 s)
    else over the daily budget
        W->>DB: manual_triage + audit
    else within limits
        W->>M: masked prompt (once; no tool results ever go back)
        M-->>W: JSON (untrusted)
        W->>W: strict schema → restore placeholders → policy engine per call
        W->>DB: one transaction: llm_call, actions, read-only results, triage, audit
    end
```

Transient model errors (timeouts, HTTP 429/5xx) are retried with exponential back-off
and jitter. When retries are exhausted the request goes to the error queue (`error`).
Malformed output goes to `manual_triage`, as does output with characters PostgreSQL
cannot store (NUL, lone surrogates) and a draft that references personal data the
request does not contain. If storing still fails, the reservation is released and the
request ends in `error`.

The request's `attempts` counter is a fencing token. Every write after the model call
checks that this run still holds the lease, so a run that stalled past its lease cannot
overwrite the result of the run that replaced it. After `REQUEST_MAX_ATTEMPTS` leases a
request is given up (`error`) instead of being retried forever.

## Policy engine

Each proposed call is checked in this order. The first failure blocks the call, and the
reason is stored and shown to the reviewer.

1. The tool is on the allow-list (`tools/registry.py`).
2. The request has fewer than `MAX_TOOL_CALLS_PER_REQUEST` calls, the call is not a duplicate, and the per-tool cap is not used up.
3. Every placeholder can be restored from *this* request's vault.
4. The arguments pass the tool's strict schema. Extra fields such as `pre_approved` are rejected, and so are newlines in subjects.
5. Scope rules:
   - lookups only for the sender;
   - e-mail only to the sender or a contact of the same client;
   - records only on the sender's own matters, with values from an allow-list.

Calls that pass are either `auto` (read-only, run immediately inside the triage
transaction, with a mailer that cannot send) or `needs_approval`.

## Action life cycle (enforced by a PostgreSQL trigger)

```mermaid
stateDiagram-v2
    [*] --> blocked: policy refused
    [*] --> auto_done: read-only tool ran
    [*] --> pending_approval: needs a human
    pending_approval --> approved: hitl_web only (reviewer name required)
    pending_approval --> rejected: hitl_web only
    approved --> executing: hitl_worker only
    executing --> done
    executing --> approved: transient error, retry after back-off
    executing --> failed: permanent error / attempts exhausted / policy re-check / crashed on every attempt
    executing --> unknown: worker died mid-run (non-idempotent tool) or SMTP lost the connection after the message transfer
    failed --> approved: reviewer retries (error queue)
    unknown --> approved: reviewer retries after checking
    failed --> rejected
    unknown --> rejected
```

The trigger also refuses:
- inserting an action as anything other than `blocked`, `auto_done`, `auto_failed` or `pending_approval`;
- changing an action's identity columns;
- editing arguments except by `hitl_web` while the action is pending.

The column-level grants make the same rules hold a second time. For example, the worker
role cannot write `decided_by` or `args` at all.

## Data model

```mermaid
erDiagram
    clients ||--o{ contacts : has
    clients ||--o{ matters : has
    requests ||--o{ llm_calls : "model calls"
    requests ||--o{ actions : proposes
    requests {
        bigint id PK
        text source "unique with message_id"
        text message_id
        text sender_email
        text status "received → processing → awaiting_review / completed / manual_triage / error"
        jsonb signals "injection heuristics"
        text summary
        text reply_draft
    }
    llm_calls {
        text prompt_masked "what the model saw"
        text prompt_sha256
        int reserved_tokens "budget reservation"
        int input_tokens
        int output_tokens
        numeric cost_usd
    }
    actions {
        text tool
        text permission "auto / approval / null = not allow-listed"
        jsonb proposed_args "as the model wrote them (masked)"
        jsonb args "validated, unmasked"
        text status
        text decided_by
        int attempts
        timestamptz next_attempt_at
    }
    audit_log {
        bigint id PK
        text actor "agent / executor / reviewer:name / intake-api"
        text event
        jsonb data
        text prev_hash
        text hash "sha256(prev_hash + canonical row)"
    }
```

## Roles and privileges

| | clients / contacts / kb | matters | requests | llm_calls | actions | audit_log |
|---|---|---|---|---|---|---|
| `hitl_worker` | SELECT | SELECT, UPDATE(status, priority, next_step) | SELECT, UPDATE(triage columns) | SELECT, INSERT, UPDATE(result columns) | SELECT, INSERT, UPDATE(execution columns) | SELECT, INSERT |
| `hitl_web` | SELECT | SELECT | SELECT, INSERT, UPDATE(status, attempts, error) | SELECT | SELECT, UPDATE(decision columns, args) | SELECT, INSERT |

No runtime role has `DELETE` anywhere. The audit log additionally refuses `UPDATE`,
`DELETE` and `TRUNCATE` through triggers. Only the schema owner could disable them, and
only the one-shot migration job uses the owner credentials.

## Key decisions and trade-offs

**1. Security boundary in code and SQL, not in the prompt.**
Prompts ask the model to ignore instructions in e-mails, but nothing depends on that.
*Trade-off:* the policy is deliberately narrow (four tools, fixed scopes), so a new
capability means new code and new tests, not a prompt edit. That is the point.

**2. A deliberately gullible mock model.**
A well-behaved mock would make every injection test pass trivially. This one obeys
injected instructions, so the eval measures the controls.
*Trade-off:* its classification is keyword-based and says nothing about a real model's
quality. That needs a separate `LLM_PROVIDER=gemini` run.

**3. Single-shot "plan, then act".**
The model is called once per e-mail and never sees tool results. This removes indirect
injection through tool output and makes every run reproducible from `llm_calls`.
*Trade-off:* no multi-step reasoning. A ReAct-style loop would need a policy check and
a budget check between every step, and taint tracking of tool output.

**4. Masking with an in-memory vault.**
Placeholders are restored only from the current request's vault, which is never stored.
*Trade-off:* the database still holds the original e-mail (the reviewer must read it),
so masking protects the model provider, not the database. Name detection is list-based.

**5. At-most-once e-mail, at-least-once record updates.**
An e-mail cannot be un-sent, so an unknown outcome goes to a human. That covers a worker
crash and an SMTP connection lost during or after the message transfer; only explicit
refusals and failures before the transfer are retried. Setting a field to a value is
idempotent, so it is retried automatically, up to `ACTION_MAX_ATTEMPTS`.
*Trade-off:* after a worker crash a reviewer may have to confirm one e-mail by hand.

**6. Hash-chained audit log in PostgreSQL.**
The chain is simple to verify and needs no extra infrastructure. Appends are serialised
with an advisory lock.
*Trade-off:* every audit write takes a global lock. That is fine at intake-desk volume,
not at thousands of events per second. The chain detects changes to existing rows. It
does not stop a role that may append from adding a forged event (an HMAC key outside the
runtime roles would), and the owner or a superuser could rewrite it entirely (anchoring
the head hash externally closes that gap).

**7. Worst-case token reservation.**
Reserving `prompt estimate + max output` before a call keeps concurrent workers under the
daily budget.
*Trade-off:* the budget is used conservatively. A reservation whose worker crashed is
counted at its estimate until the next day.
