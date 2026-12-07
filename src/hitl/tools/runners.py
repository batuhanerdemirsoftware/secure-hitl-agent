"""Tool implementations. They receive arguments that already passed the policy engine."""

from __future__ import annotations

import re
import smtplib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any, Protocol

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from hitl.db.tables import KbArticle, MatterRow
from hitl.models import ClientContext


class ToolError(Exception):
    """A tool failed permanently (retrying will not help)."""


class TransientToolError(ToolError):
    """A tool failed in a way worth retrying (network, SMTP 4xx)."""


class Mailer(Protocol):
    """Sends one e-mail."""

    def send(self, msg: EmailMessage) -> None:
        """Deliver the message or raise `ToolError` / `TransientToolError`."""
        ...


class SmtpMailer:
    """Plain SMTP delivery (the compose stack points it at a local mail sink)."""

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    def send(self, msg: EmailMessage) -> None:
        """Send via SMTP, mapping 4xx/network errors to transient and 5xx to permanent."""
        try:
            with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as smtp:
                smtp.send_message(msg)
        except smtplib.SMTPResponseException as exc:
            if 400 <= exc.smtp_code < 500:
                raise TransientToolError(f"SMTP {exc.smtp_code}") from exc
            raise ToolError(f"SMTP {exc.smtp_code}") from exc
        except (smtplib.SMTPException, OSError) as exc:  # includes timeouts
            raise TransientToolError(f"SMTP unavailable: {type(exc).__name__}") from exc


@dataclass(frozen=True)
class ToolEnv:
    """What a tool may use while running one action."""

    session: Session
    mailer: Mailer
    mail_from: str
    ctx: ClientContext | None
    action_id: int
    in_reply_to: str


def lookup_client(env: ToolEnv, args: dict[str, Any]) -> dict[str, Any]:
    """Return the sender's client record (the policy limits lookups to the sender)."""
    if env.ctx is None:
        return {"found": False}
    return {
        "found": True,
        "client_id": env.ctx.client_id,
        "client_name": env.ctx.client_name,
        "matters": [
            {"id": m.id, "title": m.title, "status": m.status, "priority": m.priority}
            for m in env.ctx.matters
        ],
    }


def search_kb(env: ToolEnv, args: dict[str, Any]) -> dict[str, Any]:
    """Return up to three FAQ titles that share words with the query."""
    words = re.findall(r"[a-z]{3,}", str(args["query"]).lower())[:8]
    if not words:
        return {"articles": []}
    conditions = [
        func.lower(KbArticle.title + " " + KbArticle.body).contains(w, autoescape=True)
        for w in words
    ]
    rows = env.session.scalars(select(KbArticle).where(or_(*conditions)).order_by(KbArticle.id))
    scored = sorted(
        rows,
        key=lambda a: -sum(w in f"{a.title} {a.body}".lower() for w in words),
    )
    return {"articles": [a.title for a in scored[:3]]}


def update_record(env: ToolEnv, args: dict[str, Any]) -> dict[str, Any]:
    """Set one allowed field of one of the sender's matters (idempotent)."""
    if env.ctx is None:
        raise ToolError("sender is not a known client")
    matter = env.session.scalar(
        select(MatterRow)
        .where(MatterRow.id == args["matter_id"], MatterRow.client_id == env.ctx.client_id)
        .with_for_update()
    )
    if matter is None:
        raise ToolError(f"matter {args['matter_id']} not found for this client")
    field, value = str(args["field"]), str(args["value"])
    old = getattr(matter, field)
    setattr(matter, field, value)
    matter.updated_at = datetime.now(UTC)
    env.session.flush()
    return {"matter_id": matter.id, "field": field, "old": old, "new": value}


def send_email(env: ToolEnv, args: dict[str, Any]) -> dict[str, Any]:
    """Send the approved reply with a Message-ID derived from the action id."""
    msg = EmailMessage()
    msg["From"] = env.mail_from
    msg["To"] = str(args["to"])
    msg["Subject"] = str(args["subject"])
    message_id = f"<action-{env.action_id}@hitl-agent.invalid>"
    msg["Message-ID"] = message_id
    if env.in_reply_to:
        msg["In-Reply-To"] = env.in_reply_to
    msg.set_content(str(args["body"]))
    env.mailer.send(msg)
    return {"message_id": message_id, "to": str(args["to"])}


RUNNERS: dict[str, Callable[[ToolEnv, dict[str, Any]], dict[str, Any]]] = {
    "lookup_client": lookup_client,
    "search_kb": search_kb,
    "update_record": update_record,
    "send_email": send_email,
}
