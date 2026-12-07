"""Engine/session helpers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def make_engine(url: str) -> Engine:
    """Create an engine with connection health checks.

    Statement timeouts are set per database role (`docker/db/init-roles.sh`), so the
    web role (10 s) and the worker role (60 s) keep their own limits.
    """
    return create_engine(
        url,
        pool_pre_ping=True,
        hide_parameters=True,  # SQL errors in logs must not carry e-mail bodies or PII
    )


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    """Yield a session that commits on success and rolls back on error."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
