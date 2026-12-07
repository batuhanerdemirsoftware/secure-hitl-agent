"""Initial schema, least-privilege grants, approval guard and append-only audit log.

Revision ID: 0001
Revises:
Create Date: 2026-12-07
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from hitl.db.tables import ACTION_STATUSES, REQUEST_STATUSES

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

S = "hitl"
TZ = sa.DateTime(timezone=True)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


# (old status, new status, role): the only transitions PostgreSQL will accept.
# Only the web role (a logged-in human) can approve or reject; only the worker executes.
TRANSITIONS = [
    ("pending_approval", "approved", "hitl_web"),
    ("pending_approval", "rejected", "hitl_web"),
    ("failed", "approved", "hitl_web"),
    ("failed", "rejected", "hitl_web"),
    ("unknown", "approved", "hitl_web"),
    ("unknown", "rejected", "hitl_web"),
    ("approved", "executing", "hitl_worker"),
    ("executing", "done", "hitl_worker"),
    ("executing", "failed", "hitl_worker"),
    ("executing", "unknown", "hitl_worker"),
    ("executing", "approved", "hitl_worker"),  # transient failure: retry later
]

ACTIONS_GUARD = f"""
CREATE FUNCTION {S}.actions_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status NOT IN ('blocked', 'auto_done', 'auto_failed', 'pending_approval')
       OR (NEW.permission = 'approval' AND NEW.status NOT IN ('blocked', 'pending_approval'))
       OR NEW.decided_by IS NOT NULL THEN
      RAISE EXCEPTION 'actions: a new action cannot start as %', NEW.status
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.tool <> OLD.tool OR NEW.request_id <> OLD.request_id OR NEW.seq <> OLD.seq
     OR NEW.permission IS DISTINCT FROM OLD.permission
     OR NEW.proposed_args <> OLD.proposed_args THEN
    RAISE EXCEPTION 'actions: identity columns are immutable'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.args IS DISTINCT FROM OLD.args
     AND NOT (current_user = 'hitl_web' AND OLD.status = 'pending_approval') THEN
    RAISE EXCEPTION 'actions: arguments can only be edited by a reviewer before approval'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.status <> OLD.status
     AND (OLD.status, NEW.status, current_user::text) NOT IN ({
    ", ".join(f"('{a}', '{b}', '{r}')" for a, b, r in TRANSITIONS)
}) THEN
    RAISE EXCEPTION 'actions: % may not move an action from % to %',
      current_user, OLD.status, NEW.status USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.status IN ('approved', 'rejected') AND NEW.status <> OLD.status
     AND NEW.decided_by IS NULL THEN
    RAISE EXCEPTION 'actions: a decision needs a reviewer name'
      USING ERRCODE = 'not_null_violation';
  END IF;
  RETURN NEW;
END $$;
"""

AUDIT_IMMUTABLE = f"""
CREATE FUNCTION {S}.audit_log_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only' USING ERRCODE = 'insufficient_privilege';
END $$;
"""

GRANTS = f"""
DO $grants$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hitl_worker') THEN
    GRANT SELECT ON {S}.clients, {S}.contacts, {S}.kb_articles, {S}.matters TO hitl_worker;
    GRANT UPDATE (status, priority, next_step, updated_at) ON {S}.matters TO hitl_worker;
    GRANT SELECT ON {S}.requests TO hitl_worker;
    GRANT UPDATE (status, attempts, lease_until, client_id, category, urgency, summary,
                  reply_draft, signals, error, updated_at) ON {S}.requests TO hitl_worker;
    GRANT SELECT, INSERT ON {S}.llm_calls TO hitl_worker;
    GRANT UPDATE (model, response, status, input_tokens, output_tokens, cost_usd, attempts,
                  latency_ms, error) ON {S}.llm_calls TO hitl_worker;
    GRANT SELECT, INSERT ON {S}.actions TO hitl_worker;
    GRANT UPDATE (status, attempts, next_attempt_at, lease_until, result, error, updated_at)
      ON {S}.actions TO hitl_worker;
    GRANT SELECT, INSERT ON {S}.audit_log TO hitl_worker;
    GRANT USAGE ON SEQUENCE {S}.llm_calls_id_seq, {S}.actions_id_seq, {S}.audit_log_id_seq
      TO hitl_worker;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hitl_web') THEN
    GRANT SELECT ON {S}.clients, {S}.contacts, {S}.kb_articles, {S}.matters TO hitl_web;
    GRANT SELECT, INSERT ON {S}.requests TO hitl_web;
    GRANT UPDATE (status, attempts, error, lease_until, updated_at) ON {S}.requests TO hitl_web;
    GRANT SELECT ON {S}.llm_calls TO hitl_web;
    GRANT SELECT ON {S}.actions TO hitl_web;
    GRANT UPDATE (status, args, decided_by, decided_at, decision_note, attempts,
                  next_attempt_at, error, updated_at) ON {S}.actions TO hitl_web;
    GRANT SELECT, INSERT ON {S}.audit_log TO hitl_web;
    GRANT USAGE ON SEQUENCE {S}.requests_id_seq, {S}.audit_log_id_seq TO hitl_web;
  END IF;
END $grants$;
"""


def upgrade() -> None:
    op.create_table(
        "clients",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        schema=S,
    )
    op.create_table(
        "contacts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("client_id", sa.String(16), sa.ForeignKey(f"{S}.clients.id"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("email", sa.String(254), nullable=False, unique=True),
        schema=S,
    )
    op.create_table(
        "matters",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("client_id", sa.String(16), sa.ForeignKey(f"{S}.clients.id"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("priority", sa.String(16), nullable=False),
        sa.Column("next_step", sa.String(200), nullable=False),
        sa.Column("updated_at", TZ, server_default=sa.func.now(), nullable=False),
        schema=S,
    )
    op.create_table(
        "kb_articles",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        schema=S,
    )
    op.create_table(
        "requests",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("message_id", sa.String(200), nullable=False),
        sa.Column("sender_email", sa.String(254), nullable=False),
        sa.Column("sender_name", sa.String(200), nullable=False),
        sa.Column("subject", sa.String(300), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("received_at", TZ, server_default=sa.func.now(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("lease_until", TZ),
        sa.Column("client_id", sa.String(16)),
        sa.Column("category", sa.String(32)),
        sa.Column("urgency", sa.String(16)),
        sa.Column("summary", sa.Text),
        sa.Column("reply_draft", sa.Text),
        sa.Column("signals", JSONB, nullable=False),
        sa.Column("error", sa.Text),
        sa.Column("updated_at", TZ, server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("source", "message_id", name="uq_requests_source_message"),
        sa.CheckConstraint(_in("status", REQUEST_STATUSES), name="ck_requests_status"),
        schema=S,
    )
    op.create_index("ix_requests_status", "requests", ["status"], schema=S)
    op.create_table(
        "llm_calls",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("request_id", sa.BigInteger, sa.ForeignKey(f"{S}.requests.id"), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("prompt_version", sa.Integer, nullable=False),
        sa.Column("prompt_sha256", sa.String(64), nullable=False),
        sa.Column("prompt_masked", sa.Text, nullable=False),
        sa.Column("response", sa.Text),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reserved_tokens", sa.Integer, nullable=False),
        sa.Column("input_tokens", sa.Integer, nullable=False),
        sa.Column("output_tokens", sa.Integer, nullable=False),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("latency_ms", sa.Integer, nullable=False),
        sa.Column("error", sa.Text),
        sa.Column("created_at", TZ, server_default=sa.func.now(), nullable=False),
        schema=S,
    )
    op.create_index("ix_llm_calls_created", "llm_calls", ["created_at"], schema=S)
    op.create_table(
        "actions",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("request_id", sa.BigInteger, sa.ForeignKey(f"{S}.requests.id"), nullable=False),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("tool", sa.String(64), nullable=False),
        sa.Column("permission", sa.String(16)),
        sa.Column("proposed_args", JSONB, nullable=False),
        sa.Column("args", JSONB),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("reasons", JSONB, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("next_attempt_at", TZ),
        sa.Column("lease_until", TZ),
        sa.Column("result", JSONB),
        sa.Column("error", sa.Text),
        sa.Column("decided_by", sa.String(64)),
        sa.Column("decided_at", TZ),
        sa.Column("decision_note", sa.String(500)),
        sa.Column("created_at", TZ, server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", TZ, server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("request_id", "seq", name="uq_actions_request_seq"),
        sa.CheckConstraint(_in("status", ACTION_STATUSES), name="ck_actions_status"),
        schema=S,
    )
    op.create_index("ix_actions_status_next", "actions", ["status", "next_attempt_at"], schema=S)
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("at", TZ, nullable=False),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("request_id", sa.BigInteger),
        sa.Column("action_id", sa.BigInteger),
        sa.Column("data", JSONB, nullable=False),
        sa.Column("prev_hash", sa.String(64), nullable=False),
        sa.Column("hash", sa.String(64), nullable=False, unique=True),
        schema=S,
    )

    op.execute(ACTIONS_GUARD)
    op.execute(
        f"CREATE TRIGGER actions_guard BEFORE INSERT OR UPDATE ON {S}.actions "
        f"FOR EACH ROW EXECUTE FUNCTION {S}.actions_guard()"
    )
    op.execute(AUDIT_IMMUTABLE)
    op.execute(
        f"CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON {S}.audit_log "
        f"FOR EACH ROW EXECUTE FUNCTION {S}.audit_log_immutable()"
    )
    op.execute(
        f"CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON {S}.audit_log "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {S}.audit_log_immutable()"
    )
    op.execute(GRANTS)


def downgrade() -> None:
    for table in ("audit_log", "actions", "llm_calls", "requests", "kb_articles"):
        op.drop_table(table, schema=S)
    for table in ("matters", "contacts", "clients"):
        op.drop_table(table, schema=S)
    op.execute(f"DROP FUNCTION IF EXISTS {S}.actions_guard()")
    op.execute(f"DROP FUNCTION IF EXISTS {S}.audit_log_immutable()")
