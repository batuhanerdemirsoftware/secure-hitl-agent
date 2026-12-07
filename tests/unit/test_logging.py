from __future__ import annotations

import json
import logging

import pytest

from hitl.logging import configure_logging, get_logger


def test_logs_are_json_and_redact_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")
    get_logger("t").info(
        "event", api_key="k-123", password="p", url="postgresql://u:pw@db/x", ok="visible"
    )
    logging.getLogger("uvicorn").warning("db at postgresql://u:pw2@db/x")
    lines = [json.loads(line) for line in capsys.readouterr().err.strip().splitlines()]
    assert lines[0]["api_key"] == "***"
    assert lines[0]["password"] == "***"
    assert lines[0]["url"] == "postgresql://***:***@db/x"
    assert lines[0]["ok"] == "visible"
    assert "pw2" not in json.dumps(lines[1])
