"""Rate and spend limits for model calls, enforced before every call.

A call first *reserves* its worst-case token count (prompt estimate + max output) under
an advisory lock, so concurrent workers cannot overshoot the daily budget together.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, select, text
from sqlalchemy.orm import Session

from hitl.config import Settings
from hitl.db.tables import LlmCall
from hitl.llm.base import Prompt, estimate_tokens
from hitl.llm.prompt import PROMPT_VERSION

BUDGET_LOCK_KEY = 0x4C_4C_4D_42


class RateLimitedError(Exception):
    """Too many calls in the last minute: try again shortly."""


class BudgetExceededError(Exception):
    """The daily token budget is used up: a human takes over."""


def tokens_used_today(session: Session, now: datetime) -> int:
    """Tokens consumed (or reserved by in-flight calls) since midnight UTC."""
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    used = session.scalar(
        select(
            func.coalesce(
                func.sum(
                    case(
                        (LlmCall.status == "reserved", LlmCall.reserved_tokens),
                        else_=LlmCall.input_tokens + LlmCall.output_tokens,
                    )
                ),
                0,
            )
        ).where(LlmCall.created_at >= start)
    )
    return int(used or 0)


def reserve(
    session: Session, settings: Settings, request_id: int, provider: str, prompt: Prompt
) -> LlmCall:
    """Check the limits and record a `reserved` call row, or raise."""
    session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": BUDGET_LOCK_KEY})
    now = datetime.now(UTC)
    recent = session.scalar(
        select(func.count()).where(LlmCall.created_at > now - timedelta(minutes=1))
    )
    if (recent or 0) >= settings.llm_calls_per_minute:
        raise RateLimitedError(f"{recent} calls in the last minute")
    estimate = estimate_tokens(prompt.system + prompt.user) + settings.llm_max_output_tokens
    used = tokens_used_today(session, now)
    if used + estimate > settings.llm_daily_token_budget:
        raise BudgetExceededError(
            f"daily token budget {settings.llm_daily_token_budget} would be exceeded "
            f"({used} used, {estimate} needed)"
        )
    full = f"{prompt.system}\n\n{prompt.user}"
    call = LlmCall(
        request_id=request_id,
        provider=provider,
        model="",
        prompt_version=PROMPT_VERSION,
        prompt_sha256=hashlib.sha256(full.encode()).hexdigest(),
        prompt_masked=prompt.user,
        status="reserved",
        reserved_tokens=estimate,
        input_tokens=0,
        output_tokens=0,
        cost_usd=0,
        attempts=0,
        latency_ms=0,
    )
    session.add(call)
    session.flush()
    return call


def cost_usd(settings: Settings, input_tokens: int, output_tokens: int) -> float:
    """Estimated cost from the configured per-1k-token prices (0 for mock / free tier)."""
    return round(
        input_tokens / 1000 * settings.llm_usd_per_1k_input_tokens
        + output_tokens / 1000 * settings.llm_usd_per_1k_output_tokens,
        6,
    )
