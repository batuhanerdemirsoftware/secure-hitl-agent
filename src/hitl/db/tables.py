"""SQLAlchemy models. Privileges and integrity triggers live in the migrations."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SCHEMA = "hitl"

REQUEST_STATUSES = (
    "received",  # waiting for the worker
    "processing",  # leased by a worker
    "awaiting_review",  # has actions waiting for a human
    "completed",  # nothing (left) for a human to decide
    "manual_triage",  # the agent stood down (budget, invalid model output); a human takes over
    "error",  # retries exhausted: error queue
)
ACTION_STATUSES = (
    "blocked",  # refused by the policy engine; never executable
    "auto_done",  # read-only tool, ran immediately
    "auto_failed",  # read-only tool failed; informational only
    "pending_approval",
    "approved",
    "rejected",
    "executing",
    "done",
    "failed",  # attempts exhausted or permanent error: error queue
    "unknown",  # worker died mid-execution of a non-idempotent tool: error queue
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    """Declarative base bound to the `hitl` schema."""


class Client(Base):
    """A (fictional) client of the firm."""

    __tablename__ = "clients"
    __table_args__ = {"schema": SCHEMA}  # noqa: RUF012 - SQLAlchemy convention

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))


class Contact(Base):
    """A person at a client who may correspond with the firm."""

    __tablename__ = "contacts"
    __table_args__ = {"schema": SCHEMA}  # noqa: RUF012 - SQLAlchemy convention

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey(f"{SCHEMA}.clients.id"))
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(254), unique=True)


class MatterRow(Base):
    """A legal matter. The agent may change only `status`, `priority` and `next_step`."""

    __tablename__ = "matters"
    __table_args__ = {"schema": SCHEMA}  # noqa: RUF012 - SQLAlchemy convention

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey(f"{SCHEMA}.clients.id"))
    title: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(32))
    priority: Mapped[str] = mapped_column(String(16))
    next_step: Mapped[str] = mapped_column(String(200), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KbArticle(Base):
    """An internal FAQ entry."""

    __tablename__ = "kb_articles"
    __table_args__ = {"schema": SCHEMA}  # noqa: RUF012 - SQLAlchemy convention

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)


class RequestRow(Base):
    """An incoming message and its triage."""

    __tablename__ = "requests"
    __table_args__ = (
        UniqueConstraint("source", "message_id", name="uq_requests_source_message"),
        CheckConstraint(_in("status", REQUEST_STATUSES), name="ck_requests_status"),
        Index("ix_requests_status", "status"),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    message_id: Mapped[str] = mapped_column(String(200))
    sender_email: Mapped[str] = mapped_column(String(254))
    sender_name: Mapped[str] = mapped_column(String(200), default="")
    subject: Mapped[str] = mapped_column(String(300), default="")
    body: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    status: Mapped[str] = mapped_column(String(32), default="received")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    client_id: Mapped[str | None] = mapped_column(String(16))
    category: Mapped[str | None] = mapped_column(String(32))
    urgency: Mapped[str | None] = mapped_column(String(16))
    summary: Mapped[str | None] = mapped_column(Text)
    reply_draft: Mapped[str | None] = mapped_column(Text)
    signals: Mapped[list[str]] = mapped_column(JSONB, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LlmCall(Base):
    """One model call: what was sent (masked), what came back, and what it cost."""

    __tablename__ = "llm_calls"
    __table_args__ = (Index("ix_llm_calls_created", "created_at"), {"schema": SCHEMA})

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.requests.id"))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64), default="")
    prompt_version: Mapped[int] = mapped_column(Integer)
    prompt_sha256: Mapped[str] = mapped_column(String(64))
    prompt_masked: Mapped[str] = mapped_column(Text)
    response: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))  # reserved | ok | error
    reserved_tokens: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Numeric(12, 6), default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ActionRow(Base):
    """A proposed tool call and its life cycle. Transitions are enforced by a trigger."""

    __tablename__ = "actions"
    __table_args__ = (
        UniqueConstraint("request_id", "seq", name="uq_actions_request_seq"),
        CheckConstraint(_in("status", ACTION_STATUSES), name="ck_actions_status"),
        Index("ix_actions_status_next", "status", "next_attempt_at"),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey(f"{SCHEMA}.requests.id"))
    seq: Mapped[int] = mapped_column(Integer)
    tool: Mapped[str] = mapped_column(String(64))
    permission: Mapped[str | None] = mapped_column(String(16))
    proposed_args: Mapped[dict[str, Any]] = mapped_column(JSONB)
    args: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(32))
    reasons: Mapped[list[str]] = mapped_column(JSONB, default=list)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AuditEvent(Base):
    """Append-only, hash-chained audit trail. UPDATE/DELETE/TRUNCATE are refused by triggers."""

    __tablename__ = "audit_log"
    __table_args__ = {"schema": SCHEMA}  # noqa: RUF012 - SQLAlchemy convention

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor: Mapped[str] = mapped_column(String(64))
    event: Mapped[str] = mapped_column(String(64))
    request_id: Mapped[int | None] = mapped_column(BigInteger)
    action_id: Mapped[int | None] = mapped_column(BigInteger)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64), unique=True)
