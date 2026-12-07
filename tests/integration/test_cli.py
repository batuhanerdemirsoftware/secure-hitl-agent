from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import Engine, func, select, text
from typer.testing import CliRunner

from hitl.cli import app
from hitl.config import get_settings
from hitl.db.session import session_scope
from hitl.db.tables import Client, RequestRow
from tests.helpers import ROOT
from tests.integration.conftest import URLS

runner = CliRunner()


@pytest.fixture
def as_role(monkeypatch: pytest.MonkeyPatch) -> object:
    def use(role: str, **env: str) -> None:
        monkeypatch.setenv("DATABASE_URL", URLS[role] or "")
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()

    yield use
    get_settings.cache_clear()


def test_seed_ingest_worker_and_audit_verify(
    as_role: object, worker_engine: Engine, owner_engine: Engine
) -> None:
    use = as_role  # type: ignore[assignment]
    use("owner")
    assert runner.invoke(app, ["seed", str(ROOT / "data" / "crm.yaml")]).exit_code == 0
    with session_scope(owner_engine) as s:
        assert s.scalar(select(func.count()).select_from(Client)) == 4
    use("web")
    first = runner.invoke(app, ["ingest", str(ROOT / "data" / "inbox")])
    assert "10 new of 10" in first.output
    assert "0 new of 10" in runner.invoke(app, ["ingest", str(ROOT / "data" / "inbox")]).output
    use("worker", SMTP_HOST="127.0.0.1", SMTP_PORT="1")
    assert runner.invoke(app, ["worker", "--once"]).exit_code == 0
    with session_scope(worker_engine) as s:
        statuses = set(s.scalars(select(RequestRow.status)))
    assert statuses <= {"awaiting_review", "completed"}
    result = runner.invoke(app, ["audit-verify"])
    assert result.exit_code == 0 and "audit chain OK" in result.output
    with owner_engine.begin() as conn:
        conn.execute(text("ALTER TABLE hitl.audit_log DISABLE TRIGGER audit_log_no_change"))
        conn.execute(text("DELETE FROM hitl.audit_log WHERE id = 3"))
        conn.execute(text("ALTER TABLE hitl.audit_log ENABLE TRIGGER audit_log_no_change"))
    broken = runner.invoke(app, ["audit-verify"])
    assert broken.exit_code == 1
    assert "previous-hash link is broken" in broken.output


def test_eval_command(as_role: object, tmp_path: Path) -> None:
    as_role("worker")  # type: ignore[operator]
    result = runner.invoke(app, ["eval", "--out", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert json.loads((tmp_path / "report.json").read_text())["passed"] == 20
