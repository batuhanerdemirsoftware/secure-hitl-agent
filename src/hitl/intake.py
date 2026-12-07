"""Intake: store an incoming message once, no matter how often it is delivered."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from hitl import audit
from hitl.db.tables import RequestRow
from hitl.models import InboundMessage


def ingest(session: Session, message: InboundMessage, actor: str) -> tuple[int, bool]:
    """Insert the message if `(source, message_id)` is new. Returns (request id, created)."""
    new_id = session.scalar(
        insert(RequestRow)
        .values(
            source=message.source,
            message_id=message.message_id,
            sender_email=str(message.sender_email).lower(),
            sender_name=message.sender_name,
            subject=message.subject,
            body=message.body,
            status="received",
            attempts=0,
            signals=[],
        )
        .on_conflict_do_nothing(constraint="uq_requests_source_message")
        .returning(RequestRow.id)
    )
    if new_id is not None:
        audit.record(
            session,
            actor,
            "request.received",
            request_id=new_id,
            data={"source": message.source, "message_id": message.message_id},
        )
        return new_id, True
    existing = session.scalar(
        select(RequestRow.id).where(
            RequestRow.source == message.source, RequestRow.message_id == message.message_id
        )
    )
    assert existing is not None  # noqa: S101 - the conflict proves the row exists
    return existing, False
