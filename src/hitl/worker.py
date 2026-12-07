"""The worker loop: triage new requests and execute approved actions until stopped."""

from __future__ import annotations

import signal
import time
from collections.abc import Callable
from pathlib import Path
from types import FrameType

from sqlalchemy.exc import SQLAlchemyError

from hitl.executor import Executor
from hitl.logging import get_logger
from hitl.triage import TriageService

log = get_logger(__name__)


class Worker:
    """Polls the database; stops cleanly on SIGTERM/SIGINT after the current item."""

    def __init__(
        self,
        triage: TriageService,
        executor: Executor,
        poll_seconds: float,
        heartbeat: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.triage = triage
        self.executor = executor
        self.poll_seconds = poll_seconds
        self.heartbeat = heartbeat
        self.sleep = sleep
        self.stopping = False

    def stop(self, signum: int = 0, _frame: FrameType | None = None) -> None:
        """Ask the loop to finish the current item and exit."""
        log.info("worker.stopping", signal=signum)
        self.stopping = True

    def run_once(self) -> bool:
        """Do one round of work. Returns True if anything was processed."""
        self.executor.recover_stale()
        did = self.triage.process_next()
        did = self.executor.execute_next() or did
        if self.heartbeat is not None:
            self.heartbeat.touch()
        return did

    def run_forever(self) -> None:
        """Loop until stopped; outages and unexpected errors are logged and retried, never fatal."""
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        log.info("worker.started", provider=self.triage.provider.name)
        failures = 0
        while not self.stopping:
            try:
                did = self.run_once()
                failures = 0
            except SQLAlchemyError as exc:
                failures += 1
                log.error("worker.db_error", error=type(exc).__name__, consecutive=failures)
                self.sleep(min(30.0, self.poll_seconds * 2**failures))
                continue
            except Exception:  # a bug must not stop triage and execution for good
                failures += 1
                log.exception("worker.unexpected_error", consecutive=failures)
                self.sleep(min(30.0, self.poll_seconds * 2**failures))
                continue
            if not did:
                self.sleep(self.poll_seconds)
        log.info("worker.stopped")
