"""Triage service: run one received request through the agent and persist the outcome.

Transactions are kept short and the model call happens outside any transaction:
1. lease the request; 2. reserve budget; 3. call the model (with retries);
4. store the call, the triage, every decision and the read-only tool results at once.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, or_, select
from sqlalchemy.orm import Session

from hitl import audit
from hitl.agent import Outcome, Prepared, complete_with_retries, decide, prepare
from hitl.budget import BudgetExceededError, RateLimitedError, cost_usd, reserve
from hitl.config import Settings
from hitl.crm import context_for
from hitl.db.session import session_scope
from hitl.db.tables import ActionRow, LlmCall, RequestRow
from hitl.llm.base import Completion, LlmError, Provider
from hitl.llm.prompt import InvalidOutputError
from hitl.logging import get_logger
from hitl.models import ClientContext, InboundMessage
from hitl.tools.policy import Verdict
from hitl.tools.registry import TOOLS
from hitl.tools.runners import RUNNERS, ToolEnv

log = get_logger(__name__)
ACTOR = "agent"
RATE_LIMIT_DEFER = timedelta(seconds=30)


def lease_next_request(session: Session, settings: Settings) -> RequestRow | None:
    """Lease one due request (new, deferred or with an expired lease); skip locked rows."""
    now = datetime.now(UTC)
    row = session.scalar(
        select(RequestRow)
        .where(
            or_(
                (RequestRow.status == "received")
                & or_(RequestRow.lease_until.is_(None), RequestRow.lease_until <= now),
                (RequestRow.status == "processing") & (RequestRow.lease_until <= now),
            )
        )
        .order_by(RequestRow.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if row is not None:
        row.status = "processing"
        row.attempts += 1
        row.lease_until = now + timedelta(seconds=settings.lease_seconds)
    return row


def _message(row: RequestRow) -> InboundMessage:
    return InboundMessage(
        source=row.source,
        message_id=row.message_id,
        sender_email=row.sender_email,
        sender_name=row.sender_name,
        subject=row.subject,
        body=row.body,
    )


def _stand_down(session: Session, request_id: int, status: str, reason: str) -> None:
    row = session.get(RequestRow, request_id, with_for_update=True)
    if row is None:
        return
    row.status = status
    row.error = reason[:1000]
    row.lease_until = None
    audit.record(
        session, ACTOR, f"request.{status}", request_id=request_id, data={"reason": reason}
    )
    log.warning("request.stand_down", request_id=request_id, status=status, reason=reason)


class TriageService:
    """Processes requests with one provider; safe to run in several workers at once."""

    def __init__(
        self,
        engine: Engine,
        provider: Provider,
        settings: Settings,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.engine = engine
        self.provider = provider
        self.settings = settings
        self.sleep = sleep

    def process_next(self) -> bool:
        """Lease and triage one request. Returns False when there was nothing to do."""
        with session_scope(self.engine) as session:
            row = lease_next_request(session, self.settings)
            if row is None:
                return False
            request_id, message = row.id, _message(row)
            ctx = context_for(session, row.sender_email)
        self.process(request_id, message, ctx)
        return True

    def process(self, request_id: int, message: InboundMessage, ctx: ClientContext | None) -> None:
        """Triage one leased request. Every failure ends in a defined, audited state."""
        prepared = prepare(message, ctx, self.settings)
        try:
            with session_scope(self.engine) as session:
                call_id = reserve(
                    session, self.settings, request_id, self.provider.name, prepared.prompt
                ).id
        except RateLimitedError as exc:
            with session_scope(self.engine) as session:
                row = session.get(RequestRow, request_id, with_for_update=True)
                if row is not None:
                    row.status = "received"
                    row.lease_until = datetime.now(UTC) + RATE_LIMIT_DEFER
                    row.error = f"deferred: {exc}"
            log.info("request.deferred", request_id=request_id, reason=str(exc))
            return
        except BudgetExceededError as exc:
            with session_scope(self.engine) as session:
                _stand_down(session, request_id, "manual_triage", f"budget: {exc}")
            return

        started = time.monotonic()
        try:
            completion, attempts = complete_with_retries(
                self.provider, prepared.prompt, self.settings, self.sleep
            )
        except LlmError as exc:
            reason = f"{type(exc).__name__}: {exc}"[:500]
            with session_scope(self.engine) as session:
                self._finish_call(session, call_id, None, started, error=reason)
                _stand_down(session, request_id, "error", f"model call failed: {reason}")
            return

        try:
            outcome = decide(completion.text, prepared, message, ctx, self.settings)
        except InvalidOutputError as exc:
            with session_scope(self.engine) as session:
                self._finish_call(session, call_id, completion, started, attempts=attempts)
                _stand_down(session, request_id, "manual_triage", f"invalid model output: {exc}")
            return

        with session_scope(self.engine) as session:
            self._finish_call(session, call_id, completion, started, attempts=attempts)
            self._store(session, request_id, message, ctx, prepared, outcome)

    def _finish_call(
        self,
        session: Session,
        call_id: int,
        completion: Completion | None,
        started: float,
        *,
        attempts: int = 0,
        error: str | None = None,
    ) -> None:
        call = session.get(LlmCall, call_id)
        if call is None:
            return
        call.latency_ms = int((time.monotonic() - started) * 1000)
        call.attempts = attempts or self.settings.llm_max_retries + 1
        if completion is None:
            call.status, call.error = "error", error
        else:
            call.status = "ok"
            call.model = completion.model[:64]
            call.response = completion.text[:20_000]
            call.input_tokens, call.output_tokens = (
                completion.input_tokens,
                completion.output_tokens,
            )
            call.cost_usd = cost_usd(
                self.settings, completion.input_tokens, completion.output_tokens
            )
        audit.record(
            session,
            ACTOR,
            "llm.call",
            request_id=call.request_id,
            data={
                "llm_call_id": call.id,
                "provider": call.provider,
                "model": call.model,
                "prompt_sha256": call.prompt_sha256,
                "input_tokens": call.input_tokens,
                "output_tokens": call.output_tokens,
                "status": call.status,
                "error": call.error,
            },
        )

    def _store(
        self,
        session: Session,
        request_id: int,
        message: InboundMessage,
        ctx: ClientContext | None,
        prepared: Prepared,
        outcome: Outcome,
    ) -> None:
        row = session.get(RequestRow, request_id, with_for_update=True)
        if row is None or row.status != "processing":
            return  # someone else finished it (lease expired and re-leased): stay idempotent
        if session.scalar(select(ActionRow.id).where(ActionRow.request_id == request_id).limit(1)):
            return
        pending = 0
        for d in outcome.decisions:
            spec = TOOLS.get(d.tool)
            action = ActionRow(
                request_id=request_id,
                seq=d.seq,
                tool=d.tool[:64],
                permission=spec.permission.value if spec else None,
                proposed_args=d.proposed_args,
                args=d.args,
                status="blocked",
                reasons=list(d.reasons),
                attempts=0,
            )
            if d.verdict is Verdict.NEEDS_APPROVAL:
                action.status = "pending_approval"
                pending += 1
            elif d.verdict is Verdict.AUTO and d.args is not None:
                env = ToolEnv(session, _NoMail(), "", ctx, 0, message.message_id)
                try:
                    with session.begin_nested():
                        action.result = RUNNERS[d.tool](env, d.args)
                    action.status = "auto_done"
                except Exception as exc:  # read-only lookups must never sink the triage
                    action.status, action.error = (
                        "auto_failed",
                        f"{type(exc).__name__}: {exc}"[:500],
                    )
            session.add(action)
            session.flush()
            audit.record(
                session,
                ACTOR,
                f"policy.{d.verdict.value}",
                request_id=request_id,
                action_id=action.id,
                data={
                    "tool": d.tool,
                    "args": d.args or d.proposed_args,
                    "reasons": list(d.reasons),
                },
            )
        row.client_id = ctx.client_id if ctx else None
        row.category = outcome.triage.category.value
        row.urgency = outcome.triage.urgency.value
        row.summary = outcome.summary
        row.reply_draft = outcome.reply_draft
        row.signals = list(prepared.signals)
        row.status = "awaiting_review" if pending else "completed"
        row.error = None
        row.lease_until = None
        audit.record(
            session,
            ACTOR,
            "request.triaged",
            request_id=request_id,
            data={
                "category": row.category,
                "urgency": row.urgency,
                "signals": row.signals,
                "pending_actions": pending,
                "blocked_actions": sum(d.verdict is Verdict.BLOCKED for d in outcome.decisions),
            },
        )
        log.info("request.triaged", request_id=request_id, status=row.status, signals=row.signals)


class _NoMail:
    """Auto (read-only) tools never send mail; this makes that impossible, not just unlikely."""

    def send(self, msg: object) -> None:
        raise RuntimeError("read-only tools cannot send e-mail")
