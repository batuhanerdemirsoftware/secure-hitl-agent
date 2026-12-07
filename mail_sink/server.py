"""A local SMTP sink for the demo: accepts mail, logs a one-line summary, delivers nowhere.

`FAIL_FIRST=N` answers the first N messages with `451 try again later`, to show the
executor's retry and back-off path.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
from email import message_from_bytes
from typing import Any

from aiosmtpd.controller import Controller


class SinkHandler:
    """Counts and summarises messages; optionally fails the first few."""

    def __init__(self, fail_first: int = 0) -> None:
        self.fail_first = fail_first
        self.seen = 0
        self.messages: list[dict[str, str]] = []

    async def handle_DATA(self, server: Any, session: Any, envelope: Any) -> str:  # noqa: N802
        """Handle one message (aiosmtpd hook)."""
        self.seen += 1
        if self.seen <= self.fail_first:
            return "451 Temporary failure, try again later"
        msg = message_from_bytes(envelope.content)
        summary = {
            "event": "mail.accepted",
            "to": ",".join(envelope.rcpt_tos),
            "subject": str(msg.get("Subject", "")),
            "message_id": str(msg.get("Message-ID", "")),
        }
        self.messages.append(summary)
        print(json.dumps(summary), file=sys.stderr, flush=True)
        return "250 OK"


def main() -> None:
    """Run until SIGTERM."""
    handler = SinkHandler(int(os.environ.get("FAIL_FIRST", "0")))
    controller = Controller(handler, hostname="0.0.0.0", port=1025)  # noqa: S104 - container only
    controller.start()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()
    controller.stop()


if __name__ == "__main__":
    main()
