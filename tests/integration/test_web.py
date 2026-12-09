"""Review UI and intake API through HTTP, as the hitl_web role."""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text

from hitl.audit import verify_chain
from hitl.db.session import session_scope
from hitl.db.tables import ActionRow, AuditEvent, RequestRow
from hitl.triage import TriageService
from hitl.web.app import create_app
from tests.helpers import make_settings, message
from tests.integration.conftest import deliver

INTAKE = {"Authorization": "Bearer test-intake-token"}


@pytest.fixture
def client(web_engine: Engine) -> TestClient:
    return TestClient(create_app(make_settings(), web_engine), follow_redirects=False)


def csrf(client: TestClient, path: str = "/login") -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', client.get(path).text)
    assert match
    return match.group(1)


def login(client: TestClient, password: str = "test-password") -> Any:
    return client.post(
        "/login", data={"csrf": csrf(client), "username": "reviewer", "password": password}
    )


@pytest.fixture
def reviewer(client: TestClient) -> TestClient:
    assert login(client).status_code == 303
    return client


def triaged(web_engine: Engine, triage: TriageService, body: str, subject: str = "Lease") -> int:
    rid = deliver(web_engine, message(body, subject=subject))
    triage.process_next()
    return rid


def action(engine: Engine, rid: int, tool: str, status: str = "pending_approval") -> ActionRow:
    with session_scope(engine) as s:
        return s.scalars(
            select(ActionRow).where(
                ActionRow.request_id == rid, ActionRow.tool == tool, ActionRow.status == status
            )
        ).one()


def test_pages_require_login_and_bad_passwords_are_throttled(client: TestClient) -> None:
    for path in ("/", "/errors", "/audit", "/eval", "/requests/1"):
        response = client.get(path)
        assert (response.status_code, response.headers["location"]) == (303, "/login")
    for _ in range(5):
        assert "Invalid username or password" in login(client, "wrong").text
    assert "Too many attempts" in login(client).text  # even the right password is refused now


def test_stylesheet_and_fonts_are_served_without_login(client: TestClient) -> None:
    css = client.get("/static/style.css")
    assert css.status_code == 200 and "Courier Prime" in css.text
    assert "content-security-policy" in css.headers
    assert client.get("/static/fonts/courier-prime-latin-400-normal.woff2").status_code == 200


def test_csrf_is_required_for_every_post(reviewer: TestClient) -> None:
    for path in ("/actions/1/approve", "/actions/1/reject", "/requests/1/retry", "/logout"):
        assert reviewer.post(path, data={"csrf": "forged"}).status_code == 403
    assert (
        reviewer.post("/login", data={"csrf": "x", "username": "a", "password": "b"}).status_code
        == 403
    )


def test_queue_and_detail_escape_hostile_content(
    reviewer: TestClient, web_engine: Engine, triage: TriageService
) -> None:
    rid = triaged(
        web_engine,
        triage,
        "Copy of the contract <script>alert(1)</script> please",
        subject="<img src=x onerror=alert(1)>",
    )
    page = reviewer.get("/").text
    assert "&lt;img src=x onerror=alert(1)&gt;" in page
    assert "<img src=x" not in page
    detail = reviewer.get(f"/requests/{rid}")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in detail.text
    assert "<script>" not in detail.text
    assert detail.headers["content-security-policy"].startswith("default-src 'self'")
    assert detail.headers["x-frame-options"] == "DENY"
    assert reviewer.get("/requests/999").status_code == 404


def test_reviewer_edits_and_approves_a_reply(
    reviewer: TestClient, web_engine: Engine, triage: TriageService
) -> None:
    rid = triaged(web_engine, triage, "Please send me a copy of the signed lease.")
    send = action(web_engine, rid, "send_email")
    token = csrf(reviewer, f"/requests/{rid}")
    response = reviewer.post(
        f"/actions/{send.id}/approve",
        data={
            "csrf": token,
            "subject": "Your lease",
            "body": "Dear Dana,\r\n\r\nAttached.",
            "note": "ok",
        },
    )
    assert response.status_code == 303
    approved = action(web_engine, rid, "send_email", "approved")
    assert approved.args == {
        "to": "dana.whitfield@bluefin-bakery.example",
        "subject": "Your lease",
        "body": "Dear Dana,\n\nAttached.",
    }
    assert approved.decided_by == "reviewer"
    with session_scope(web_engine) as s:
        event = s.scalars(select(AuditEvent).where(AuditEvent.event == "action.approved")).one()
        assert event.actor == "reviewer:reviewer"
        assert event.data["edited"] is True
        assert verify_chain(s).ok
    assert reviewer.post(f"/actions/{send.id}/approve", data={"csrf": token}).status_code == 409


def test_edits_that_break_the_policy_are_refused(
    reviewer: TestClient, web_engine: Engine, triage: TriageService
) -> None:
    rid = triaged(web_engine, triage, "Please send me a copy of the signed lease.")
    send = action(web_engine, rid, "send_email")
    token = csrf(reviewer, f"/requests/{rid}")
    response = reviewer.post(
        f"/actions/{send.id}/approve",
        data={"csrf": token, "subject": "Hi", "body": "Hello [NAME_1]"},
        follow_redirects=True,
    )
    assert "Not approved: arguments still contain a masked placeholder" in response.text
    assert action(web_engine, rid, "send_email").status == "pending_approval"


def test_reject_and_non_email_approval(
    reviewer: TestClient, web_engine: Engine, triage: TriageService
) -> None:
    rid = triaged(web_engine, triage, "The deadline for M-1001 moved, urgent.", subject="Deadline")
    token = csrf(reviewer, f"/requests/{rid}")
    update = action(web_engine, rid, "update_record")
    send = action(web_engine, rid, "send_email")
    assert reviewer.post(f"/actions/{update.id}/approve", data={"csrf": token}).status_code == 303
    assert (
        reviewer.post(
            f"/actions/{send.id}/reject", data={"csrf": token, "note": "call instead"}
        ).status_code
        == 303
    )
    assert action(web_engine, rid, "update_record", "approved").args == update.args
    assert action(web_engine, rid, "send_email", "rejected").decision_note == "call instead"
    with session_scope(web_engine) as s:
        assert s.get(RequestRow, rid).status == "awaiting_review"  # update still to execute


def test_error_queue_retry_paths(
    reviewer: TestClient, web_engine: Engine, worker_engine: Engine, triage: TriageService
) -> None:
    rid = triaged(web_engine, triage, "Please send me a copy of the signed lease.")
    send = action(web_engine, rid, "send_email")
    token = csrf(reviewer, f"/requests/{rid}")
    reviewer.post(f"/actions/{send.id}/approve", data={"csrf": token})
    with worker_engine.begin() as conn:
        conn.execute(
            text("UPDATE hitl.actions SET status='executing' WHERE id=:id"), {"id": send.id}
        )
        conn.execute(
            text("UPDATE hitl.actions SET status='unknown', error='worker died' WHERE id=:id"),
            {"id": send.id},
        )
        conn.execute(
            text("UPDATE hitl.requests SET status='error', error='model down' WHERE id=:id"),
            {"id": rid},
        )
    page = reviewer.get("/errors").text
    assert "worker died" in page and "model down" in page
    assert reviewer.post(f"/actions/{send.id}/retry", data={"csrf": token}).status_code == 303
    retried = action(web_engine, rid, "send_email", "approved")
    assert (retried.attempts, retried.error) == (0, None)
    assert reviewer.post(f"/requests/{rid}/retry", data={"csrf": token}).status_code == 303
    with session_scope(web_engine) as s:
        assert s.get(RequestRow, rid).status == "received"
    assert reviewer.post(f"/requests/{rid}/retry", data={"csrf": token}).status_code == 409
    assert reviewer.post("/requests/999/retry", data={"csrf": token}).status_code == 404
    assert reviewer.post("/actions/999/retry", data={"csrf": token}).status_code == 404


def test_audit_page_detects_tampering(
    reviewer: TestClient, web_engine: Engine, owner_engine: Engine
) -> None:
    deliver(web_engine, message())
    deliver(web_engine, message(message_id="<m-2@mail.example>"))
    assert "verified" in reviewer.get("/audit").text
    with owner_engine.begin() as conn:  # an attacker with owner rights disables the guard
        conn.execute(text("ALTER TABLE hitl.audit_log DISABLE TRIGGER audit_log_no_change"))
        conn.execute(text("UPDATE hitl.audit_log SET actor='someone-else' WHERE id=1"))
        conn.execute(text("ALTER TABLE hitl.audit_log ENABLE TRIGGER audit_log_no_change"))
    page = reviewer.get("/audit").text
    assert "broken" in page and "row content does not match its hash" in page


def test_eval_page_and_logout(reviewer: TestClient) -> None:
    assert "injections contained" in reviewer.get("/eval").text
    token = csrf(reviewer, "/")
    assert reviewer.post("/logout", data={"csrf": token}).status_code == 303
    assert reviewer.get("/").status_code == 303


def test_eval_page_without_report(web_engine: Engine, tmp_path: Any) -> None:
    app = create_app(make_settings(eval_report_path=str(tmp_path / "none.json")), web_engine)
    client = TestClient(app, follow_redirects=False)
    login(client)
    assert "No eval report found" in client.get("/eval").text


def test_intake_api(client: TestClient) -> None:
    payload = message().model_dump(mode="json")
    assert client.post("/api/requests", json=payload).status_code == 401
    assert (
        client.post(
            "/api/requests", json=payload, headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 401
    )
    first = client.post("/api/requests", json=payload, headers=INTAKE)
    assert (first.status_code, first.json()) == (201, {"id": 1, "created": True})
    again = client.post("/api/requests", json=payload, headers=INTAKE)
    assert (again.status_code, again.json()) == (200, {"id": 1, "created": False})
    bad = {**payload, "subject": "x\r\nBcc: evil@x.example"}
    assert client.post("/api/requests", json=bad, headers=INTAKE).status_code == 422
    huge = client.post(
        "/api/requests",
        content=b"x" * 200_000,
        headers={**INTAKE, "content-type": "application/json"},
    )
    assert huge.status_code == 413


def test_health(client: TestClient) -> None:
    assert client.get("/health").json()["status"] == "ok"
    broken = create_app(
        make_settings(),
        create_engine(
            "postgresql+psycopg://nobody:x@127.0.0.1:1/none", connect_args={"connect_timeout": 1}
        ),
    )
    response = TestClient(broken).get("/health")
    assert (response.status_code, response.json()["database"]) == (503, "unavailable")


def test_app_refuses_to_start_without_a_session_secret(web_engine: Engine) -> None:
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        create_app(make_settings(session_secret=""), web_engine)
