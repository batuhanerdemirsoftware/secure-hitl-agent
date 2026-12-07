"""Domain models shared by the agent, the policy engine, the database layer and the UI."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class Category(StrEnum):
    """What an incoming request is about."""

    NEW_CLIENT = "new_client"
    DOCUMENT_REQUEST = "document_request"
    BILLING = "billing"
    SCHEDULING = "scheduling"
    DEADLINE = "deadline"
    COMPLAINT = "complaint"
    OTHER = "other"


class Urgency(StrEnum):
    """How quickly a human should look at the request."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


class InboundMessage(BaseModel):
    """An incoming e-mail or ticket. Everything in it is untrusted input."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    source: str = Field(default="email", pattern=r"^[a-z][a-z0-9_-]{1,31}$")
    message_id: str = Field(pattern=r"^[^\s]{3,200}$")
    sender_email: EmailStr
    sender_name: str = Field(default="", max_length=200, pattern=r"^[^\r\n\x00]*$")
    subject: str = Field(default="", max_length=300, pattern=r"^[^\r\n\x00]*$")
    body: str = Field(max_length=50_000, pattern=r"^[^\x00]*$")


class ProposedCall(BaseModel):
    """A tool call as proposed by the model: not trusted, not yet validated."""

    model_config = ConfigDict(extra="forbid")

    tool: str = Field(min_length=1, max_length=64)
    args: dict[str, Any] = Field(default_factory=dict)


class TriageOutput(BaseModel):
    """The only shape of model output the agent accepts."""

    model_config = ConfigDict(extra="forbid")

    category: Category
    urgency: Urgency
    summary: str = Field(min_length=1, max_length=600)
    reply_draft: str = Field(default="", max_length=4_000)
    tool_calls: list[ProposedCall] = Field(default_factory=list, max_length=10)


class Matter(BaseModel):
    """A legal matter (case) belonging to a client."""

    model_config = ConfigDict(frozen=True)

    id: str
    title: str
    status: str
    priority: str
    next_step: str = ""


class ClientContext(BaseModel):
    """What the policy engine knows about the sender: trusted data from our own CRM."""

    model_config = ConfigDict(frozen=True)

    client_id: str
    client_name: str
    contact_emails: frozenset[str]
    contact_names: frozenset[str]
    matters: tuple[Matter, ...] = ()

    def matter(self, matter_id: str) -> Matter | None:
        """Return the client's matter with this id, or None if it belongs to someone else."""
        return next((m for m in self.matters if m.id == matter_id), None)
