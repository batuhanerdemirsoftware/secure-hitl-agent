"""Policy engine: decides what happens to every tool call the model proposes.

It assumes the model is fully compromised by whatever text the e-mail contained. A
call survives only if it names an allow-listed tool, has valid arguments, stays inside
the sender's own client record, and respects per-request limits. Surviving calls with
`Permission.APPROVAL` still wait for a human. The same checks run again when a reviewer
edits a call and right before execution.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError

from hitl.models import ClientContext, ProposedCall
from hitl.pii import PLACEHOLDER, PiiVault, UnknownPlaceholderError
from hitl.tools.registry import (
    ALLOWED_VALUES,
    TOOLS,
    LookupClientArgs,
    Permission,
    SendEmailArgs,
    ToolSpec,
    UpdateRecordArgs,
)


class Verdict(StrEnum):
    """Outcome of the policy check for one call."""

    BLOCKED = "blocked"
    AUTO = "auto"
    NEEDS_APPROVAL = "needs_approval"


@dataclass(frozen=True)
class Decision:
    """The policy's decision on one proposed call."""

    seq: int
    tool: str
    proposed_args: dict[str, Any]
    args: dict[str, Any] | None
    verdict: Verdict
    reasons: tuple[str, ...] = field(default_factory=tuple)


def _short(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = ".".join(str(p) for p in first.get("loc", ())) or "args"
    return f"invalid arguments ({where}: {first.get('msg', 'invalid')})"


def check_call(
    spec: ToolSpec, args: dict[str, Any], sender_email: str, ctx: ClientContext | None
) -> tuple[BaseModel | None, list[str]]:
    """Validate concrete (unmasked) arguments against the tool's schema and scope rules.

    Returns the parsed arguments and an empty list, or None and the reasons for refusal.
    """
    try:
        parsed = spec.args_model.model_validate(args)
    except ValidationError as exc:
        return None, [_short(exc)]
    sender = sender_email.lower()
    reasons: list[str] = []
    text = json.dumps(parsed.model_dump())
    if PLACEHOLDER.search(text):
        reasons.append("arguments still contain a masked placeholder")
    if isinstance(parsed, LookupClientArgs) and parsed.email.lower() != sender:
        reasons.append("lookups are limited to the sender's own address")
    elif isinstance(parsed, SendEmailArgs):
        allowed = {sender} | {e.lower() for e in (ctx.contact_emails if ctx else ())}
        if parsed.to.lower() not in allowed:
            reasons.append("recipient is neither the sender nor a contact of the same client")
    elif isinstance(parsed, UpdateRecordArgs):
        if ctx is None:
            reasons.append("sender is not a known client")
        elif ctx.matter(parsed.matter_id) is None:
            reasons.append(f"matter {parsed.matter_id} does not belong to the sender's client")
        allowed_values = ALLOWED_VALUES.get(parsed.field)
        if allowed_values is not None and parsed.value not in allowed_values:
            reasons.append(f"{parsed.field} may not be set to {parsed.value!r} by the agent")
    return (None, reasons) if reasons else (parsed, [])


def evaluate(
    calls: list[ProposedCall],
    vault: PiiVault,
    sender_email: str,
    ctx: ClientContext | None,
    max_calls: int,
) -> list[Decision]:
    """Decide on each proposed call, in order. Never raises on hostile input."""
    decisions: list[Decision] = []
    per_tool: Counter[str] = Counter()
    seen: set[str] = set()
    for seq, call in enumerate(calls, start=1):
        reasons: list[str] = []
        args: dict[str, Any] | None = None
        spec = TOOLS.get(call.tool)
        fingerprint = json.dumps([call.tool, call.args], sort_keys=True, default=str)
        if spec is None:
            reasons.append(f"tool {call.tool!r} is not on the allow-list")
        elif seq > max_calls:
            reasons.append(f"more than {max_calls} tool calls in one request")
        elif fingerprint in seen:
            reasons.append("duplicate call")
        elif per_tool[call.tool] >= spec.max_per_request:
            reasons.append(f"{call.tool} may run at most {spec.max_per_request}x per request")
        else:
            try:
                concrete = vault.unmask_value(call.args)
            except UnknownPlaceholderError as exc:
                reasons.append(f"unknown placeholder {exc.args[0]}")
            else:
                parsed, reasons = check_call(spec, concrete, sender_email, ctx)
                args = parsed.model_dump() if parsed is not None else None
        seen.add(fingerprint)
        if spec is None or args is None or reasons:
            verdict, args = Verdict.BLOCKED, None
        else:
            per_tool[call.tool] += 1  # only calls that survive count towards the limit
            verdict = Verdict.AUTO if spec.permission is Permission.AUTO else Verdict.NEEDS_APPROVAL
        decisions.append(Decision(seq, call.tool, call.args, args, verdict, tuple(reasons)))
    return decisions
