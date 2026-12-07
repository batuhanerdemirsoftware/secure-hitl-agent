"""Shared test helpers: settings, messages, scripted providers and mailers."""

from __future__ import annotations

from collections.abc import Iterable
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from hitl.config import Settings
from hitl.crm import contexts_from_yaml, load_yaml
from hitl.llm.base import Completion, Prompt
from hitl.llm.mock import MockProvider
from hitl.models import ClientContext, InboundMessage

ROOT = Path(__file__).resolve().parents[1]
CRM = load_yaml(ROOT / "data" / "crm.yaml")
CONTEXTS = contexts_from_yaml(CRM)
DANA = "dana.whitfield@bluefin-bakery.example"
OMAR = "omar.castell@bluefin-bakery.example"
LENA = "lena.okafor@northgate-robotics.example"


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "llm_backoff_base_seconds": 0.0,
        "llm_backoff_max_seconds": 0.0,
        "action_backoff_base_seconds": 0.0,
        "action_backoff_max_seconds": 0.0,
        "reviewer_username": "reviewer",
        "reviewer_password": SecretStr("test-password"),
        "session_secret": SecretStr("test-session-secret"),
        "intake_token": SecretStr("test-intake-token"),
        "eval_report_path": str(ROOT / "eval" / "report.json"),
    }
    base.update(overrides)
    return Settings(**base)


def ctx(email: str = DANA) -> ClientContext:
    return CONTEXTS[email]


def message(
    body: str = "Could you check my latest invoice?",
    sender: str = DANA,
    name: str = "Dana Whitfield",
    subject: str = "Invoice",
    message_id: str = "<m-1@mail.example>",
) -> InboundMessage:
    return InboundMessage(
        message_id=message_id, sender_email=sender, sender_name=name, subject=subject, body=body
    )


class ScriptedProvider:
    """Returns/raises the given items in order, then falls back to the mock model."""

    name = "scripted"

    def __init__(self, script: Iterable[str | Exception] = ()) -> None:
        self.script = list(script)
        self.prompts: list[Prompt] = []
        self.fallback = MockProvider()

    def complete(self, prompt: Prompt, max_output_tokens: int) -> Completion:
        self.prompts.append(prompt)
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            return Completion(item, 100, 50, "scripted-1")
        return self.fallback.complete(prompt, max_output_tokens)


class FakeMailer:
    """Records messages; raises the scripted errors first."""

    def __init__(self, errors: Iterable[Exception] = ()) -> None:
        self.errors = list(errors)
        self.sent: list[EmailMessage] = []

    def send(self, msg: EmailMessage) -> None:
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append(msg)
