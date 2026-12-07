"""Append-only, hash-chained audit trail.

Every LLM call, policy decision, human decision and execution is recorded. Each row
stores the SHA-256 of the previous row's hash plus its own canonical content, so any
later edit, deletion or re-ordering breaks the chain and `verify_chain` reports where.
PostgreSQL additionally refuses UPDATE, DELETE and TRUNCATE on the table (triggers).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from hitl.db.tables import AuditEvent

GENESIS = "0" * 64
AUDIT_LOCK_KEY = 0x48_49_54_4C  # serialises appends so the chain has no forks


def canonical(
    at: datetime,
    actor: str,
    event: str,
    request_id: int | None,
    action_id: int | None,
    data: dict[str, Any],
) -> str:
    """Stable JSON representation of one audit row's content."""
    return json.dumps(
        {
            "at": at.astimezone(UTC).isoformat(timespec="microseconds"),
            "actor": actor,
            "event": event,
            "request_id": request_id,
            "action_id": action_id,
            "data": data,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def chain_hash(prev_hash: str, content: str) -> str:
    """Hash of this row: SHA-256 over the previous hash and the row's canonical content."""
    return hashlib.sha256((prev_hash + content).encode()).hexdigest()


def record(
    session: Session,
    actor: str,
    event: str,
    *,
    request_id: int | None = None,
    action_id: int | None = None,
    data: dict[str, Any] | None = None,
) -> AuditEvent:
    """Append one event in the caller's transaction (it commits or rolls back with it)."""
    session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": AUDIT_LOCK_KEY})
    prev = session.scalar(select(AuditEvent.hash).order_by(AuditEvent.id.desc()).limit(1))
    payload = json.loads(json.dumps(data or {}, default=str))
    at = datetime.now(UTC)
    prev_hash = prev or GENESIS
    row = AuditEvent(
        at=at,
        actor=actor,
        event=event,
        request_id=request_id,
        action_id=action_id,
        data=payload,
        prev_hash=prev_hash,
        hash=chain_hash(prev_hash, canonical(at, actor, event, request_id, action_id, payload)),
    )
    session.add(row)
    session.flush()
    return row


@dataclass(frozen=True)
class ChainStatus:
    """Result of verifying the whole chain."""

    ok: bool
    events: int
    first_bad_id: int | None = None
    problem: str = ""


def verify_chain(session: Session) -> ChainStatus:
    """Recompute every hash in id order and report the first inconsistency."""
    prev = GENESIS
    count = 0
    for row in session.scalars(select(AuditEvent).order_by(AuditEvent.id)).yield_per(500):
        count += 1
        if row.prev_hash != prev:
            return ChainStatus(False, count, row.id, "previous-hash link is broken")
        content = canonical(row.at, row.actor, row.event, row.request_id, row.action_id, row.data)
        if chain_hash(prev, content) != row.hash:
            return ChainStatus(False, count, row.id, "row content does not match its hash")
        prev = row.hash
    return ChainStatus(True, count)
