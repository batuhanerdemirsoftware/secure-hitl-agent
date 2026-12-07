"""Failure paths found in the independent review: each must end in a defined state."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text

from hitl.db.session import session_scope
from hitl.db.tables import ActionRow, LlmCall, RequestRow
from hitl.executor import Executor
from hitl.llm.base import LlmError
from hitl.tools.runners import AmbiguousToolError
from hitl.triage import TriageService
from hitl.web.app import create_app
from hitl.worker import Worker
from tests.helpers import FakeMailer, ScriptedProvider, make_settings, message
from tests.integration.conftest import deliver

INTAKE = {"Authorization": "Bearer test-intake-token"}


def _request(engine: Engine, rid: int) -> RequestRow:
    with session_scope(engine) as s:
        row = s.get(RequestRow, rid)
        assert row is not None
        return row


def _calls(engine: Engine) -> list[LlmCall]:
    with session_scope(engine) as s:
        return list(s.scalars(select(LlmCall).order_by(LlmCall.id)))


def _service(engine: Engine, provider: ScriptedProvider, **settings: object) -> TriageService:
    return TriageService(engine, provider, make_settings(**settings), sleep=lambda _: None)


def _output(**overrides: object) -> str:
    base: dict[str, object] = {
        "category": "billing",
        "urgency": "normal",
        "summary": "s",
        "reply_draft": "",
        "tool_calls": [],
    }
    return json.dumps({**base, **overrides})


def test_nul_or_lone_surrogates_in_model_output_go_to_manual_triage(
    web_engine: Engine, worker_engine: Engine
) -> None:
    first = deliver(web_engine, message(message_id="<n-1@mail.example>"))
    second = deliver(web_engine, message(message_id="<n-2@mail.example>"))
    nul = _output(tool_calls=[{"tool": "search_kb", "args": {"query": "a\u0000b"}}])
    surrogate = '{"category": "billing", "urgency": "normal", "summary": "\\ud800", ' + (
        '"reply_draft": "", "tool_calls": []}'
    )
    service = _service(worker_engine, ScriptedProvider([nul, surrogate]))
    service.process_next()
    service.process_next()
    for rid in (first, second):
        row = _request(worker_engine, rid)
        assert row.status == "manual_triage"
        assert row.error is not None and "invalid Unicode" in row.error
    assert [c.status for c in _calls(worker_engine)] == ["ok", "ok"]  # nothing left reserved


def test_a_storage_failure_releases_the_reservation_and_ends_in_error(
    web_engine: Engine, worker_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = deliver(web_engine, message())

    def refuse(*_: object, **__: object) -> None:
        raise ValueError("PostgreSQL refused a value")

    monkeypatch.setattr(TriageService, "_store", refuse)
    assert _service(worker_engine, ScriptedProvider()).process_next() is True
    row = _request(worker_engine, rid)
    assert (row.status, row.lease_until) == ("error", None)
    assert [(c.status, c.error) for c in _calls(worker_engine)] == [
        ("error", "could not store the triage: ValueError")
    ]


def test_unexpected_exceptions_never_stop_triage(
    web_engine: Engine, worker_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash = deliver(web_engine, message(message_id="<c-1@mail.example>"))
    odd = deliver(web_engine, message(message_id="<c-2@mail.example>"))

    def broken_prepare(*_: object) -> None:
        raise RuntimeError("bug")

    with monkeypatch.context() as m:
        m.setattr("hitl.triage.prepare", broken_prepare)
        assert _service(worker_engine, ScriptedProvider()).process_next() is True
    assert _request(worker_engine, crash).status == "error"

    # A provider raising something that is not an LlmError is still a failed call.
    _service(worker_engine, ScriptedProvider([KeyError("usage")])).process_next()
    row = _request(worker_engine, odd)
    assert row.status == "error" and row.error is not None and "KeyError" in row.error


def test_permanent_model_errors_record_the_real_attempt_count(
    web_engine: Engine, worker_engine: Engine
) -> None:
    deliver(web_engine, message())
    _service(worker_engine, ScriptedProvider([LlmError("bad key")])).process_next()
    assert [c.attempts for c in _calls(worker_engine)] == [1]


def test_requests_are_given_up_after_the_maximum_number_of_leases(
    web_engine: Engine, worker_engine: Engine
) -> None:
    rid = deliver(web_engine, message())
    with worker_engine.begin() as conn:  # three earlier runs died mid-triage
        conn.execute(
            text(
                "UPDATE hitl.requests SET status='processing', attempts=3, "
                "lease_until=now() - interval '1 second' WHERE id=:id"
            ),
            {"id": rid},
        )
    provider = ScriptedProvider()
    assert _service(worker_engine, provider, request_max_attempts=3).process_next() is True
    row = _request(worker_engine, rid)
    assert row.status == "error" and row.error == "gave up after 3 attempts"
    assert provider.prompts == []  # no further model call


def test_a_stale_run_cannot_overwrite_the_run_that_replaced_it(
    web_engine: Engine, worker_engine: Engine
) -> None:
    rid = deliver(web_engine, message())
    with worker_engine.begin() as conn:  # run 1 stalled; run 2 now holds the lease
        conn.execute(
            text("UPDATE hitl.requests SET status='processing', attempts=2 WHERE id=:id"),
            {"id": rid},
        )
    stale = _service(worker_engine, ScriptedProvider([LlmError("late failure")]))
    stale.process(rid, message(), None, fence=1)
    assert _request(worker_engine, rid).status == "processing"  # untouched
    _service(worker_engine, ScriptedProvider()).process(rid, message(), None, fence=1)
    with session_scope(worker_engine) as s:
        assert s.scalar(select(ActionRow.id).where(ActionRow.request_id == rid)) is None
    _service(worker_engine, ScriptedProvider()).process(rid, message(), None, fence=2)
    assert _request(worker_engine, rid).status == "awaiting_review"


def test_rate_limit_deferrals_do_not_use_up_attempts(
    web_engine: Engine, worker_engine: Engine
) -> None:
    deliver(web_engine, message(message_id="<a@mail.example>"))
    second = deliver(web_engine, message(message_id="<b@mail.example>"))
    service = _service(worker_engine, ScriptedProvider(), llm_calls_per_minute=1)
    service.process_next()
    service.process_next()
    row = _request(worker_engine, second)
    assert (row.status, row.attempts) == ("received", 0)


def _approved_send(web_engine: Engine, worker_engine: Engine) -> tuple[int, int]:
    rid = deliver(web_engine, message("Please send me the signed lease.", subject="Lease"))
    _service(worker_engine, ScriptedProvider()).process_next()
    with session_scope(worker_engine) as s:
        aid = s.scalars(
            select(ActionRow.id).where(ActionRow.request_id == rid, ActionRow.tool == "send_email")
        ).one()
    with web_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE hitl.actions SET status='approved', decided_by='reviewer', "
                "decided_at=now() WHERE id=:id"
            ),
            {"id": aid},
        )
    return rid, aid


def test_ambiguous_smtp_outcome_waits_for_a_human_and_keeps_the_request_open(
    web_engine: Engine, worker_engine: Engine
) -> None:
    rid, aid = _approved_send(web_engine, worker_engine)
    mailer = FakeMailer([AmbiguousToolError("connection lost after the message was sent")])
    executor = Executor(worker_engine, mailer, make_settings())
    assert executor.execute_next() is True
    assert executor.execute_next() is False  # never retried automatically
    with session_scope(worker_engine) as s:
        action = s.get(ActionRow, aid)
        assert action is not None and action.status == "unknown"
    assert _request(worker_engine, rid).status == "awaiting_review"


def test_stale_idempotent_actions_stop_after_the_maximum_attempts(
    web_engine: Engine, worker_engine: Engine
) -> None:
    rid = deliver(web_engine, message("The deadline for M-1001 is close, urgent.", subject="D"))
    _service(worker_engine, ScriptedProvider()).process_next()
    with web_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE hitl.actions SET status='approved', decided_by='reviewer', "
                "decided_at=now() WHERE request_id=:r AND tool='update_record'"
            ),
            {"r": rid},
        )
    with worker_engine.begin() as conn:  # it killed the worker on every attempt
        conn.execute(
            text(
                "UPDATE hitl.actions SET status='executing', attempts=5, "
                "lease_until=now() - interval '1 minute' WHERE status='approved'"
            )
        )
    assert Executor(worker_engine, FakeMailer(), make_settings()).recover_stale() == 1
    with session_scope(worker_engine) as s:
        status = s.scalars(
            select(ActionRow.status).where(
                ActionRow.request_id == rid, ActionRow.tool == "update_record"
            )
        ).one()
    assert status == "failed"


def test_worker_loop_survives_unexpected_exceptions(
    triage: TriageService, executor: Executor, tmp_path: Path
) -> None:
    sleeps: list[float] = []
    worker = Worker(triage, executor, 0.01, heartbeat=tmp_path / "hb", sleep=sleeps.append)

    class Buggy:
        provider = triage.provider

        def process_next(self) -> bool:
            if len(sleeps) >= 2:
                worker.stop()
            raise RuntimeError("bug")

    worker.triage = Buggy()  # type: ignore[assignment]
    worker.run_forever()
    assert len(sleeps) == 3


def test_security_headers_and_body_rules(web_engine: Engine) -> None:
    client = TestClient(create_app(make_settings(), web_engine), follow_redirects=False)
    headers = client.get("/login").headers
    assert "default-src 'self'" in headers["content-security-policy"]
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert headers["x-frame-options"] == "DENY"
    assert headers["x-content-type-options"] == "nosniff"

    def chunks() -> object:
        yield b"{}"

    chunked = client.post("/api/requests", content=chunks(), headers=INTAKE)  # type: ignore[arg-type]
    assert chunked.status_code == 411
    # The token is checked before the body is parsed: garbage without a token is a 401.
    assert client.post("/api/requests", content=b"{garbage").status_code == 401
    assert client.post("/api/requests", content=b"{garbage", headers=INTAKE).status_code == 422
    nul = message().model_dump(mode="json") | {"body": "a\u0000b"}
    assert client.post("/api/requests", json=nul, headers=INTAKE).status_code == 422


def test_login_throttle_is_per_username(web_engine: Engine) -> None:
    client = TestClient(create_app(make_settings(), web_engine), follow_redirects=False)

    def attempt(username: str, password: str) -> int:
        page = client.get("/login").text
        token = page.split('name="csrf" value="')[1].split('"')[0]
        response = client.post(
            "/login", data={"csrf": token, "username": username, "password": password}
        )
        return response.status_code

    for _ in range(5):
        attempt("someone-else", "wrong")
    assert attempt("reviewer", "test-password") == 303


def test_runtime_roles_have_statement_timeouts(worker_engine: Engine, web_engine: Engine) -> None:
    with worker_engine.connect() as conn:
        assert conn.execute(text("SHOW statement_timeout")).scalar() == "1min"
    with web_engine.connect() as conn:
        assert conn.execute(text("SHOW statement_timeout")).scalar() == "10s"
