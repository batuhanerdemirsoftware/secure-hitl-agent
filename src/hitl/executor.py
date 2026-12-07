"""Executes actions a human approved: lease, re-check, run, retry with back-off.

* The policy check runs again on the approved arguments (defence in depth).
* Transient failures are retried with exponential back-off until `ACTION_MAX_ATTEMPTS`;
  then the action lands in the error queue (`failed`).
* An action whose worker died mid-run is retried only if its tool is idempotent and has
  attempts left. Otherwise it becomes `unknown` (or `failed`) and waits for a human. The
  same holds when SMTP loses the connection after the message was handed over: an
  e-mail is never re-sent automatically once the server may have accepted it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, exists, select
from sqlalchemy.orm import Session

from hitl import audit
from hitl.config import Settings
from hitl.crm import context_for
from hitl.db.session import session_scope
from hitl.db.tables import ActionRow, RequestRow
from hitl.logging import get_logger
from hitl.tools.policy import check_call
from hitl.tools.registry import TOOLS
from hitl.tools.runners import (
    RUNNERS,
    AmbiguousToolError,
    Mailer,
    ToolEnv,
    TransientToolError,
)

log = get_logger(__name__)
ACTOR = "executor"
# Actions that still need the system or a human; a request with any of them stays open.
OPEN_STATUSES = ("pending_approval", "approved", "executing", "failed", "unknown")


def refresh_request_status(session: Session, request_id: int) -> None:
    """Keep a request in the review queue while any action needs work or a decision."""
    row = session.get(RequestRow, request_id)
    if row is None or row.status not in ("awaiting_review", "completed"):
        return
    still_open = session.scalar(
        select(
            exists().where(ActionRow.request_id == request_id, ActionRow.status.in_(OPEN_STATUSES))
        )
    )
    row.status = "awaiting_review" if still_open else "completed"


def backoff(settings: Settings, attempts: int) -> timedelta:
    """Delay before the next attempt: base * 2^(attempts-1), capped."""
    seconds = min(
        settings.action_backoff_max_seconds,
        settings.action_backoff_base_seconds * 2 ** max(0, attempts - 1),
    )
    return timedelta(seconds=seconds)


class Executor:
    """Runs approved actions one at a time."""

    def __init__(self, engine: Engine, mailer: Mailer, settings: Settings) -> None:
        self.engine = engine
        self.mailer = mailer
        self.settings = settings

    def recover_stale(self) -> int:
        """Handle actions whose worker died mid-run (lease expired). Returns how many."""
        now = datetime.now(UTC)
        with session_scope(self.engine) as session:
            stale = session.scalars(
                select(ActionRow)
                .where(ActionRow.status == "executing", ActionRow.lease_until < now)
                .with_for_update(skip_locked=True)
            ).all()
            for action in stale:
                spec = TOOLS.get(action.tool)
                if action.attempts >= self.settings.action_max_attempts:
                    action.status = "failed"
                    action.error = "worker stopped mid-execution on every attempt"
                elif spec is not None and spec.idempotent:
                    action.status, action.next_attempt_at = "approved", now
                else:
                    action.status = "unknown"
                    action.error = "worker stopped mid-execution; outcome unknown"
                action.lease_until = None
                refresh_request_status(session, action.request_id)
                audit.record(
                    session,
                    ACTOR,
                    f"action.recovered_{action.status}",
                    request_id=action.request_id,
                    action_id=action.id,
                    data={"tool": action.tool},
                )
            return len(stale)

    def execute_next(self) -> bool:
        """Lease and run one due approved action. Returns False when there was nothing to do."""
        now = datetime.now(UTC)
        with session_scope(self.engine) as session:
            action = session.scalar(
                select(ActionRow)
                .where(
                    ActionRow.status == "approved",
                    (ActionRow.next_attempt_at.is_(None)) | (ActionRow.next_attempt_at <= now),
                )
                .order_by(ActionRow.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if action is None:
                return False
            action.status = "executing"
            action.attempts += 1
            action.lease_until = now + timedelta(seconds=self.settings.lease_seconds)
            action_id = action.id
        self._run(action_id)
        return True

    def _run(self, action_id: int) -> None:
        with session_scope(self.engine) as session:
            action = session.get(ActionRow, action_id, with_for_update=True)
            if action is None or action.status != "executing":
                return
            request = session.get(RequestRow, action.request_id)
            if request is None:  # impossible with the FK; fail safe rather than crash
                self._finish(session, action, "failed", error="request not found")
                return
            ctx = context_for(session, request.sender_email)
            spec = TOOLS.get(action.tool)
            reasons = ["tool is not on the allow-list"] if spec is None else []
            if spec is not None:
                _, reasons = check_call(spec, action.args or {}, request.sender_email, ctx)
            if reasons:
                self._finish(
                    session, action, "failed", error="policy re-check: " + "; ".join(reasons)
                )
                return
            env = ToolEnv(
                session, self.mailer, self.settings.mail_from, ctx, action.id, request.message_id
            )
            try:
                with session.begin_nested():
                    result = RUNNERS[action.tool](env, action.args or {})
            except AmbiguousToolError as exc:
                self._finish(session, action, "unknown", error=str(exc))
                return
            except TransientToolError as exc:
                if action.attempts >= self.settings.action_max_attempts:
                    self._finish(session, action, "failed", error=f"gave up: {exc}")
                else:
                    action.status = "approved"
                    action.next_attempt_at = datetime.now(UTC) + backoff(
                        self.settings, action.attempts
                    )
                    action.lease_until = None
                    action.error = str(exc)[:500]
                    audit.record(
                        session,
                        ACTOR,
                        "action.retry_scheduled",
                        request_id=action.request_id,
                        action_id=action.id,
                        data={"attempts": action.attempts, "error": action.error},
                    )
                return
            except Exception as exc:  # permanent tool error or a bug: error queue, never a crash
                self._finish(session, action, "failed", error=f"{type(exc).__name__}: {exc}")
                return
            self._finish(session, action, "done", result=result)

    def _finish(
        self,
        session: Session,
        action: ActionRow,
        status: str,
        *,
        result: dict[str, object] | None = None,
        error: str | None = None,
    ) -> None:
        action.status = status
        action.lease_until = None
        action.result = result
        action.error = error[:500] if error else None
        audit.record(
            session,
            ACTOR,
            f"action.{status}",
            request_id=action.request_id,
            action_id=action.id,
            data={
                "tool": action.tool,
                "attempts": action.attempts,
                "result": result,
                "error": error,
            },
        )
        refresh_request_status(session, action.request_id)
        log.info("action.finished", action_id=action.id, tool=action.tool, status=status)
