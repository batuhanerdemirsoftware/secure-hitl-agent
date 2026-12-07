"""PostgreSQL itself enforces separation of duties, whatever the application code does."""

from __future__ import annotations

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from hitl.db.tables import Base
from tests.helpers import message
from tests.integration.conftest import deliver


def _action(
    engine: Engine, request_id: int, status: str = "pending_approval", permission: str = "approval"
) -> int:
    with engine.begin() as conn:
        return int(
            conn.execute(
                text(
                    "INSERT INTO hitl.actions (request_id, seq, tool, permission, proposed_args, "
                    "args, status, reasons, attempts) VALUES (:r, 1, 'send_email', :p, '{}', "
                    "'{\"to\": \"x\"}', :s, '[]', 0) RETURNING id"
                ),
                {"r": request_id, "s": status, "p": permission},
            ).scalar_one()
        )


def _fails(engine: Engine, sql: str, match: str, **params: object) -> None:
    with pytest.raises(DBAPIError, match=match), engine.begin() as conn:
        conn.execute(text(sql), params)


def test_only_the_web_role_can_approve(worker_engine: Engine, web_engine: Engine) -> None:
    action = _action(worker_engine, deliver(web_engine, message()))
    approve = "UPDATE hitl.actions SET status='approved', decided_by='x' WHERE id=:id"
    _fails(worker_engine, approve, "permission denied", id=action)  # no column grant
    _fails(
        worker_engine,
        "UPDATE hitl.actions SET status='approved' WHERE id=:id",
        "may not move an action",
        id=action,
    )
    _fails(
        web_engine,
        "UPDATE hitl.actions SET status='approved' WHERE id=:id",
        "needs a reviewer name",
        id=action,
    )
    with web_engine.begin() as conn:
        conn.execute(text(approve), {"id": action})
    _fails(
        web_engine,
        "UPDATE hitl.actions SET status='executing' WHERE id=:id",
        "may not move an action",
        id=action,
    )
    with worker_engine.begin() as conn:
        conn.execute(
            text("UPDATE hitl.actions SET status='executing' WHERE id=:id"), {"id": action}
        )


def test_actions_cannot_be_born_approved_or_edited_after_approval(
    worker_engine: Engine, web_engine: Engine
) -> None:
    request_id = deliver(web_engine, message())
    for status, permission in (
        ("approved", "approval"),
        ("auto_done", "approval"),
        ("done", "auto"),
    ):
        with pytest.raises(DBAPIError, match="cannot start as"):
            _action(worker_engine, request_id, status, permission)
    action = _action(worker_engine, request_id)
    _fails(
        worker_engine,
        'UPDATE hitl.actions SET args=\'{"to": "evil"}\' WHERE id=:id',
        "permission denied",
        id=action,
    )
    _fails(
        worker_engine,
        "UPDATE hitl.actions SET tool='update_record' WHERE id=:id",
        "permission denied",
        id=action,
    )
    with web_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE hitl.actions SET args='{\"to\": \"y\"}', status='approved', "
                "decided_by='r' WHERE id=:id"
            ),
            {"id": action},
        )
    _fails(
        web_engine,
        'UPDATE hitl.actions SET args=\'{"to": "z"}\' WHERE id=:id',
        "only be edited by a reviewer before approval",
        id=action,
    )


def test_audit_log_is_append_only_for_everyone(
    owner_engine: Engine, worker_engine: Engine, web_engine: Engine
) -> None:
    deliver(web_engine, message())  # writes one audit event
    for engine in (worker_engine, web_engine):
        _fails(engine, "UPDATE hitl.audit_log SET actor='x'", "permission denied")
        _fails(engine, "DELETE FROM hitl.audit_log", "permission denied")
    _fails(owner_engine, "UPDATE hitl.audit_log SET actor='x'", "append-only")
    _fails(owner_engine, "DELETE FROM hitl.audit_log", "append-only")
    _fails(owner_engine, "TRUNCATE hitl.audit_log", "append-only")


def test_column_level_grants(worker_engine: Engine, web_engine: Engine) -> None:
    _fails(worker_engine, "UPDATE hitl.matters SET title='x'", "permission denied")
    _fails(worker_engine, "UPDATE hitl.matters SET client_id='C-002'", "permission denied")
    _fails(worker_engine, "DELETE FROM hitl.requests", "permission denied")
    _fails(worker_engine, "INSERT INTO hitl.clients VALUES ('C-9', 'x')", "permission denied")
    _fails(web_engine, "UPDATE hitl.matters SET status='open'", "permission denied")
    _fails(web_engine, "UPDATE hitl.requests SET body='x'", "permission denied")
    _fails(web_engine, "INSERT INTO hitl.llm_calls (request_id) VALUES (1)", "permission denied")
    with worker_engine.begin() as conn:
        conn.execute(text("UPDATE hitl.matters SET next_step='call' WHERE id='M-1001'"))


def test_migrations_match_the_models(owner_engine: Engine) -> None:
    with owner_engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"include_schemas": True})
        diff = [
            d
            for d in compare_metadata(ctx, Base.metadata)
            if not (isinstance(d, tuple) and d[0] == "remove_table")
        ]
    assert diff == []
