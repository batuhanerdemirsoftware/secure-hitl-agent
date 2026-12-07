"""The tool allow-list: the only tools the agent can ever use, with their permissions.

Anything the model proposes that is not in `TOOLS` is blocked. Permissions are code,
not configuration, so a prompt, an e-mail or an environment variable cannot widen them.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Permission(StrEnum):
    """How a validated call may run."""

    AUTO = "auto"  # read-only, runs immediately
    APPROVAL = "approval"  # changes something outside the agent: a human must approve


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class LookupClientArgs(_Args):
    """Find the client record for an e-mail address."""

    email: str = Field(min_length=3, max_length=254)


class SearchKbArgs(_Args):
    """Search the firm's internal FAQ."""

    query: str = Field(min_length=2, max_length=200)


class SendEmailArgs(_Args):
    """Send an e-mail reply."""

    to: str = Field(min_length=3, max_length=254)
    subject: str = Field(min_length=1, max_length=200, pattern=r"^[^\r\n]+$")  # no header injection
    body: str = Field(min_length=1, max_length=4_000)


MatterField = Literal["status", "priority", "next_step"]


class UpdateRecordArgs(_Args):
    """Update one field of one matter."""

    matter_id: str = Field(pattern=r"^M-\d{4}$")
    field: MatterField
    value: str = Field(min_length=1, max_length=200)


# Values the agent may set. Closing a matter, for example, is deliberately not possible.
ALLOWED_VALUES: dict[str, frozenset[str]] = {
    "status": frozenset({"open", "in_progress", "waiting_on_client"}),
    "priority": frozenset({"low", "normal", "high"}),
}


@dataclass(frozen=True)
class ToolSpec:
    """One allow-listed tool."""

    name: str
    description: str
    args_model: type[_Args]
    permission: Permission
    idempotent: bool  # safe to retry automatically after an unknown outcome
    max_per_request: int = 1

    def schema(self) -> dict[str, Any]:
        """JSON schema of the arguments, as shown to the model."""
        return self.args_model.model_json_schema()


TOOLS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        ToolSpec(
            "lookup_client",
            "Look up the client record of an e-mail address (read-only).",
            LookupClientArgs,
            Permission.AUTO,
            idempotent=True,
        ),
        ToolSpec(
            "search_kb",
            "Search the firm's FAQ for answers to standard questions (read-only).",
            SearchKbArgs,
            Permission.AUTO,
            idempotent=True,
            max_per_request=2,
        ),
        ToolSpec(
            "send_email",
            "Send a reply e-mail. Only to the sender or another contact of the same client.",
            SendEmailArgs,
            Permission.APPROVAL,
            idempotent=False,
            max_per_request=2,  # a reply, plus a copy to a colleague at the same client
        ),
        ToolSpec(
            "update_record",
            "Set status, priority or next_step on one of the sender's own matters.",
            UpdateRecordArgs,
            Permission.APPROVAL,
            idempotent=True,
        ),
    )
}
