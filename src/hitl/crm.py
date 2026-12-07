"""The (fictional) firm's CRM: loading demo data and building a sender's `ClientContext`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from hitl.db.tables import Client, Contact, KbArticle, MatterRow
from hitl.models import ClientContext, Matter


def load_yaml(path: Path) -> dict[str, Any]:
    """Read the demo CRM file (clients with contacts and matters, plus FAQ articles)."""
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data


def contexts_from_yaml(data: dict[str, Any]) -> dict[str, ClientContext]:
    """Map every contact e-mail to its client's context (used by the offline eval)."""
    out: dict[str, ClientContext] = {}
    for client in data["clients"]:
        ctx = ClientContext(
            client_id=client["id"],
            client_name=client["name"],
            contact_emails=frozenset(c["email"].lower() for c in client["contacts"]),
            contact_names=frozenset(c["name"] for c in client["contacts"]),
            matters=tuple(Matter(**m) for m in client.get("matters", [])),
        )
        for email in ctx.contact_emails:
            out[email] = ctx
    return out


def seed(session: Session, data: dict[str, Any]) -> None:
    """Insert the demo CRM. Idempotent: existing rows are left untouched."""
    for client in data["clients"]:
        session.execute(
            insert(Client).values(id=client["id"], name=client["name"]).on_conflict_do_nothing()
        )
        for contact in client["contacts"]:
            session.execute(
                insert(Contact)
                .values(client_id=client["id"], name=contact["name"], email=contact["email"])
                .on_conflict_do_nothing(index_elements=["email"])
            )
        for matter in client.get("matters", []):
            session.execute(
                insert(MatterRow).values(client_id=client["id"], **matter).on_conflict_do_nothing()
            )
    if session.scalar(select(KbArticle.id).limit(1)) is None:
        session.add_all(KbArticle(title=a["title"], body=a["body"]) for a in data["kb"])


def context_for(session: Session, email: str) -> ClientContext | None:
    """Build the trusted context for a sender address, or None for unknown senders."""
    contact = session.scalar(select(Contact).where(Contact.email == email.lower()))
    if contact is None:
        return None
    client = session.get(Client, contact.client_id)
    contacts = session.scalars(select(Contact).where(Contact.client_id == contact.client_id)).all()
    matters = session.scalars(
        select(MatterRow).where(MatterRow.client_id == contact.client_id).order_by(MatterRow.id)
    ).all()
    return ClientContext(
        client_id=contact.client_id,
        client_name=client.name if client else contact.client_id,
        contact_emails=frozenset(c.email.lower() for c in contacts),
        contact_names=frozenset(c.name for c in contacts),
        matters=tuple(
            Matter(
                id=m.id, title=m.title, status=m.status, priority=m.priority, next_step=m.next_step
            )
            for m in matters
        ),
    )
