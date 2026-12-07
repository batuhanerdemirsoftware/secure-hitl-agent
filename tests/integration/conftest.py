"""Integration fixtures: a real PostgreSQL with the same roles as production.

Set TEST_OWNER_URL / TEST_WORKER_URL / TEST_WEB_URL (the compose `tests` service and CI do).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text

from hitl.config import Settings
from hitl.crm import seed
from hitl.db.session import make_engine, session_scope
from hitl.executor import Executor
from hitl.intake import ingest
from hitl.models import InboundMessage
from hitl.triage import TriageService
from tests.helpers import CRM, FakeMailer, ScriptedProvider, make_settings

ROOT = Path(__file__).resolve().parents[2]
URLS = {k: os.environ.get(f"TEST_{k.upper()}_URL") for k in ("owner", "worker", "web")}

pytestmark = pytest.mark.integration


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if all(URLS.values()):
        return
    skip = pytest.mark.skip(reason="TEST_OWNER_URL/TEST_WORKER_URL/TEST_WEB_URL not set")
    for item in items:
        if "integration" in str(item.path):
            item.add_marker(skip)


def alembic_config() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return cfg


@pytest.fixture(scope="session")
def migrated() -> Iterator[None]:
    os.environ["MIGRATIONS_DATABASE_URL"] = URLS["owner"] or ""
    cfg = alembic_config()
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield


@pytest.fixture(scope="session")
def owner_engine(migrated: None) -> Engine:
    return make_engine(URLS["owner"] or "")


@pytest.fixture(scope="session")
def worker_engine(migrated: None) -> Engine:
    return make_engine(URLS["worker"] or "")


@pytest.fixture(scope="session")
def web_engine(migrated: None) -> Engine:
    return make_engine(URLS["web"] or "")


@pytest.fixture(autouse=True)
def clean_db(owner_engine: Engine) -> None:
    """Empty every table (the audit log refuses TRUNCATE, so the owner lifts that briefly)."""
    with owner_engine.begin() as conn:
        conn.execute(text("ALTER TABLE hitl.audit_log DISABLE TRIGGER audit_log_no_truncate"))
        conn.execute(
            text(
                "TRUNCATE hitl.audit_log, hitl.actions, hitl.llm_calls, hitl.requests, "
                "hitl.kb_articles, hitl.matters, hitl.contacts, hitl.clients "
                "RESTART IDENTITY CASCADE"
            )
        )
        conn.execute(text("ALTER TABLE hitl.audit_log ENABLE TRIGGER audit_log_no_truncate"))
    with session_scope(owner_engine) as session:
        seed(session, CRM)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def provider() -> ScriptedProvider:
    return ScriptedProvider()


@pytest.fixture
def mailer() -> FakeMailer:
    return FakeMailer()


@pytest.fixture
def triage(worker_engine: Engine, provider: ScriptedProvider, settings: Settings) -> TriageService:
    return TriageService(worker_engine, provider, settings, sleep=lambda _: None)


@pytest.fixture
def executor(worker_engine: Engine, mailer: FakeMailer, settings: Settings) -> Executor:
    return Executor(worker_engine, mailer, settings)


def deliver(web_engine: Engine, msg: InboundMessage) -> int:
    """Store a message through the intake path, as the web role."""
    with session_scope(web_engine) as session:
        return ingest(session, msg, actor="test")[0]
