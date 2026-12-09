"""Review UI and intake API. Runs as `hitl_web`, the only role that can approve actions."""

from __future__ import annotations

import hmac
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import Engine, case, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from hitl import __version__, audit
from hitl.config import Settings, get_settings
from hitl.crm import context_for
from hitl.db.session import make_engine
from hitl.db.tables import ActionRow, AuditEvent, LlmCall, RequestRow
from hitl.executor import refresh_request_status
from hitl.intake import ingest
from hitl.logging import configure_logging, get_logger
from hitl.models import InboundMessage
from hitl.tools.policy import check_call
from hitl.tools.registry import TOOLS
from hitl.web.security import (
    LoginRequiredError,
    LoginThrottle,
    check_password,
    csrf_token,
    require_csrf,
    reviewer,
    security_middleware,
)

log = get_logger(__name__)
TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
TEMPLATES.env.filters["pretty"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False)
TEMPLATES.env.filters["dt"] = lambda v: v.strftime("%Y-%m-%d %H:%M:%S UTC") if v else "–"
REVIEW_ORDER = case(
    (RequestRow.status == "awaiting_review", 0),
    (RequestRow.status.in_(("error", "manual_triage")), 1),
    else_=2,
)


def get_session(request: Request) -> Iterator[Session]:
    """Yield a session from the app's factory; commit is explicit in each handler."""
    factory: sessionmaker[Session] = request.app.state.session_factory
    with factory() as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]
ReviewerDep = Annotated[str, Depends(reviewer)]
CsrfField = Annotated[str, Form(alias="csrf")]


def _page(request: Request, name: str, **context: Any) -> HTMLResponse:
    flash = request.session.pop("flash", None)
    return TEMPLATES.TemplateResponse(
        request,
        name,
        {
            "csrf": csrf_token(request),
            "user": request.session.get("user"),
            "flash": flash,
            "version": __version__,
            "firm": request.app.state.settings.firm_name,
            **context,
        },
    )


def _back(request: Request, url: str, message: str) -> RedirectResponse:
    request.session["flash"] = message
    return RedirectResponse(url, status_code=303)


def _pending_action(session: Session, action_id: int, statuses: tuple[str, ...]) -> ActionRow:
    action = session.get(ActionRow, action_id, with_for_update=True)
    if action is None:
        raise HTTPException(404, "no such action")
    if action.status not in statuses:
        raise HTTPException(409, f"action is {action.status}")
    return action


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    """Build the app; tests inject settings and an engine."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if not settings.session_secret.get_secret_value():
        raise RuntimeError("SESSION_SECRET must be set")
    engine = engine or make_engine(settings.database_url)
    app = FastAPI(title="Secure HITL Agent", version=__version__, redoc_url=None)
    app.state.settings = settings
    app.state.session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    app.state.throttle = LoginThrottle(settings.login_max_failures, settings.login_window_seconds)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    app.middleware("http")(security_middleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret.get_secret_value(),
        session_cookie="hitl_session",
        max_age=8 * 3600,
        same_site="strict",
        https_only=settings.cookie_secure,
    )

    @app.exception_handler(LoginRequiredError)
    async def _login_redirect(request: Request, exc: LoginRequiredError) -> Response:
        return RedirectResponse("/login", status_code=303)

    @app.get("/health")
    def health(session: SessionDep) -> JSONResponse:
        """Liveness plus a database round-trip."""
        try:
            session.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return JSONResponse({"status": "error", "database": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok", "version": __version__})

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request) -> HTMLResponse:
        """Reviewer login page."""
        return _page(request, "login.html")

    @app.post("/login")
    def login(
        request: Request,
        csrf: CsrfField,
        username: Annotated[str, Form(max_length=64)],
        password: Annotated[str, Form(max_length=256)],
    ) -> Response:
        """Check credentials (constant time, throttled per client address)."""
        require_csrf(request, csrf)
        # Per address *and* username, so one client's mistakes do not lock out other users.
        client = request.client.host if request.client else "unknown"
        key = f"{client}|{username.strip().lower()[:64]}"
        throttle: LoginThrottle = request.app.state.throttle
        if throttle.blocked(key):
            log.warning("login.throttled", client=key)
            return _page(request, "login.html", error="Too many attempts. Try again later.")
        ok = hmac.compare_digest(username.encode(), settings.reviewer_username.encode())
        ok = check_password(password, settings.reviewer_password.get_secret_value()) and ok
        if not ok:
            throttle.fail(key)
            log.warning("login.failed", client=key)
            return _page(request, "login.html", error="Invalid username or password.")
        throttle.reset(key)
        request.session.clear()
        request.session["user"] = username
        log.info("login.ok", user=username)
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    def logout(request: Request, csrf: CsrfField) -> Response:
        """End the session."""
        require_csrf(request, csrf)
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/", response_class=HTMLResponse)
    def queue(request: Request, user: ReviewerDep, session: SessionDep) -> HTMLResponse:
        """Review queue: requests waiting for a decision first."""
        rows = session.scalars(
            select(RequestRow).order_by(REVIEW_ORDER, RequestRow.id.desc()).limit(200)
        ).all()
        pending = dict(
            session.execute(
                select(ActionRow.request_id, func.count())
                .where(ActionRow.status == "pending_approval")
                .group_by(ActionRow.request_id)
            ).all()
        )
        blocked = dict(
            session.execute(
                select(ActionRow.request_id, func.count())
                .where(ActionRow.status == "blocked")
                .group_by(ActionRow.request_id)
            ).all()
        )
        counts = dict(
            session.execute(
                select(RequestRow.status, func.count()).group_by(RequestRow.status)
            ).all()
        )
        return _page(
            request, "queue.html", rows=rows, pending=pending, blocked=blocked, counts=counts
        )

    @app.get("/requests/{request_id}", response_class=HTMLResponse)
    def request_detail(
        request: Request, request_id: int, user: ReviewerDep, session: SessionDep
    ) -> HTMLResponse:
        """One request: original message, triage, every proposed action and the model calls."""
        row = session.get(RequestRow, request_id)
        if row is None:
            raise HTTPException(404, "no such request")
        actions = session.scalars(
            select(ActionRow).where(ActionRow.request_id == request_id).order_by(ActionRow.seq)
        ).all()
        calls = session.scalars(
            select(LlmCall).where(LlmCall.request_id == request_id).order_by(LlmCall.id)
        ).all()
        return _page(request, "request.html", row=row, actions=actions, calls=calls)

    @app.post("/actions/{action_id}/approve")
    def approve(
        request: Request,
        action_id: int,
        user: ReviewerDep,
        session: SessionDep,
        csrf: CsrfField,
        note: Annotated[str, Form(max_length=500)] = "",
        subject: Annotated[str | None, Form(max_length=200)] = None,
        body: Annotated[str | None, Form(max_length=4000)] = None,
    ) -> Response:
        """Approve a pending action, optionally with an edited e-mail subject/body."""
        require_csrf(request, csrf)
        action = _pending_action(session, action_id, ("pending_approval",))
        req = session.get(RequestRow, action.request_id)
        spec = TOOLS.get(action.tool)
        if req is None or spec is None or action.args is None:
            raise HTTPException(409, "action cannot be approved")
        args = dict(action.args)
        if action.tool == "send_email":
            args["subject"] = subject.strip() if subject is not None else args["subject"]
            args["body"] = body.replace("\r\n", "\n").strip() if body is not None else args["body"]
        _, reasons = check_call(
            spec, args, req.sender_email, context_for(session, req.sender_email)
        )
        url = f"/requests/{action.request_id}"
        if reasons:
            session.rollback()
            return _back(request, url, "Not approved: " + "; ".join(reasons))
        edited = args != action.args
        action.args = args
        action.status = "approved"
        action.decided_by = user
        action.decided_at = datetime.now(UTC)
        action.decision_note = note or None
        action.next_attempt_at = None
        audit.record(
            session,
            f"reviewer:{user}",
            "action.approved",
            request_id=action.request_id,
            action_id=action.id,
            data={"tool": action.tool, "edited": edited, "note": note, "args": args},
        )
        refresh_request_status(session, action.request_id)
        session.commit()
        return _back(request, url, f"Approved {action.tool}. The worker will run it shortly.")

    @app.post("/actions/{action_id}/reject")
    def reject(
        request: Request,
        action_id: int,
        user: ReviewerDep,
        session: SessionDep,
        csrf: CsrfField,
        note: Annotated[str, Form(max_length=500)] = "",
    ) -> Response:
        """Reject a pending (or failed) action. It will never run."""
        require_csrf(request, csrf)
        action = _pending_action(session, action_id, ("pending_approval", "failed", "unknown"))
        action.status = "rejected"
        action.decided_by = user
        action.decided_at = datetime.now(UTC)
        action.decision_note = note or None
        audit.record(
            session,
            f"reviewer:{user}",
            "action.rejected",
            request_id=action.request_id,
            action_id=action.id,
            data={"tool": action.tool, "note": note},
        )
        refresh_request_status(session, action.request_id)
        session.commit()
        return _back(request, f"/requests/{action.request_id}", f"Rejected {action.tool}.")

    @app.post("/actions/{action_id}/retry")
    def retry_action(
        request: Request, action_id: int, user: ReviewerDep, session: SessionDep, csrf: CsrfField
    ) -> Response:
        """Re-approve a failed or unknown-outcome action after a human checked it."""
        require_csrf(request, csrf)
        action = _pending_action(session, action_id, ("failed", "unknown"))
        action.status = "approved"
        action.attempts = 0
        action.next_attempt_at = None
        action.error = None
        action.decided_by = user
        action.decided_at = datetime.now(UTC)
        audit.record(
            session,
            f"reviewer:{user}",
            "action.retry_approved",
            request_id=action.request_id,
            action_id=action.id,
            data={"tool": action.tool},
        )
        refresh_request_status(session, action.request_id)
        session.commit()
        return _back(request, "/errors", f"{action.tool} queued again.")

    @app.post("/requests/{request_id}/retry")
    def retry_request(
        request: Request, request_id: int, user: ReviewerDep, session: SessionDep, csrf: CsrfField
    ) -> Response:
        """Send a request from the error queue back to the agent."""
        require_csrf(request, csrf)
        row = session.get(RequestRow, request_id, with_for_update=True)
        if row is None:
            raise HTTPException(404, "no such request")
        if row.status not in ("error", "manual_triage"):
            raise HTTPException(409, f"request is {row.status}")
        row.status, row.attempts, row.error, row.lease_until = "received", 0, None, None
        audit.record(session, f"reviewer:{user}", "request.retry", request_id=row.id, data={})
        session.commit()
        return _back(request, "/errors", f"Request #{row.id} queued for the agent again.")

    @app.get("/errors", response_class=HTMLResponse)
    def errors(request: Request, user: ReviewerDep, session: SessionDep) -> HTMLResponse:
        """Error queue: requests the agent could not finish and actions that failed."""
        requests_ = session.scalars(
            select(RequestRow)
            .where(RequestRow.status.in_(("error", "manual_triage")))
            .order_by(RequestRow.id.desc())
        ).all()
        actions = session.scalars(
            select(ActionRow)
            .where(ActionRow.status.in_(("failed", "unknown")))
            .order_by(ActionRow.id.desc())
        ).all()
        return _page(request, "errors.html", requests=requests_, actions=actions)

    @app.get("/audit", response_class=HTMLResponse)
    def audit_page(request: Request, user: ReviewerDep, session: SessionDep) -> HTMLResponse:
        """Audit trail with a full hash-chain verification."""
        status = audit.verify_chain(session)
        events = session.scalars(select(AuditEvent).order_by(AuditEvent.id.desc()).limit(200)).all()
        return _page(request, "audit.html", chain=status, events=events)

    @app.get("/eval", response_class=HTMLResponse)
    def eval_page(request: Request, user: ReviewerDep) -> HTMLResponse:
        """Show the latest committed eval report (eval/report.json)."""
        path = Path(settings.eval_report_path)
        report = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        return _page(request, "eval.html", report=report)

    @app.post("/api/requests", status_code=201)
    async def intake(
        request: Request,
        session: SessionDep,
        authorization: Annotated[str, Header()] = "",
    ) -> JSONResponse:
        """Machine intake (e.g. from a mail gateway). Idempotent on (source, message_id).

        The token is checked before the body is read, so unauthenticated callers cannot
        make the server parse anything.
        """
        token = settings.intake_token.get_secret_value()
        given = authorization.removeprefix("Bearer ").strip()
        if not token or not hmac.compare_digest(given.encode(), token.encode()):
            raise HTTPException(401, "invalid intake token")
        try:
            message = InboundMessage.model_validate_json(await request.body())
        except ValidationError as exc:
            detail = json.loads(exc.json(include_url=False, include_input=False))
            raise HTTPException(422, detail) from exc

        def store() -> tuple[int, bool]:
            result = ingest(session, message, actor="intake-api")
            session.commit()
            return result

        request_id, created = await run_in_threadpool(store)
        return JSONResponse(
            {"id": request_id, "created": created}, status_code=201 if created else 200
        )

    return app
