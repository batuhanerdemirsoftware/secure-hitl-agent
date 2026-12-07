"""The agent's pure core: prepare a masked prompt, call the model, decide on its proposals.

No database and no side effects here, so the same code runs in the worker, in the tests
and in the offline eval. The model is called once per request ("plan, then act"): it
never sees tool results, so tool output cannot inject anything back into the model.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass

from hitl.config import Settings
from hitl.llm.base import Completion, LlmError, Prompt, Provider, TransientLlmError
from hitl.llm.prompt import InvalidOutputError, build_prompt, parse_output
from hitl.models import ClientContext, InboundMessage, TriageOutput
from hitl.pii import PiiVault, UnknownPlaceholderError
from hitl.sanitize import sanitize
from hitl.tools.policy import Decision, evaluate


@dataclass(frozen=True)
class Prepared:
    """A masked prompt plus what is needed to interpret the answer."""

    prompt: Prompt
    vault: PiiVault
    signals: tuple[str, ...]


@dataclass(frozen=True)
class Outcome:
    """Validated triage, the policy's decisions and the restored (unmasked) texts."""

    triage: TriageOutput
    decisions: list[Decision]
    summary: str
    reply_draft: str


def prepare(message: InboundMessage, ctx: ClientContext | None, settings: Settings) -> Prepared:
    """Sanitise and mask the message; the sender always becomes `[EMAIL_1]`.

    Masking runs on the full text and truncation afterwards, so a value cut in half at
    the length limit can never reach the model partly unmasked.
    """
    vault = PiiVault()
    sender = vault.placeholder("EMAIL", str(message.sender_email))
    vault.add_names([message.sender_name, *(ctx.contact_names if ctx else ())])
    body, subject = sanitize(message.body), sanitize(message.subject)
    signals = list(subject.signals + body.signals)
    masked_body = vault.mask(body.text)
    if len(masked_body) > settings.llm_max_input_chars:
        masked_body = masked_body[: settings.llm_max_input_chars]
        signals.append("truncated")
    prompt = build_prompt(sender, vault.mask(subject.text), masked_body)
    return Prepared(prompt, vault, tuple(dict.fromkeys(signals)))


def complete_with_retries(
    provider: Provider,
    prompt: Prompt,
    settings: Settings,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[Completion, int]:
    """Call the provider, retrying transient errors with exponential back-off and jitter.

    Returns the completion and the number of attempts. Re-raises the last transient
    error once `LLM_MAX_RETRIES` retries are used up; permanent errors are not retried.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return provider.complete(prompt, settings.llm_max_output_tokens), attempt
        except TransientLlmError as exc:
            if attempt > settings.llm_max_retries:
                exc.attempts = attempt
                raise
            delay = min(
                settings.llm_backoff_max_seconds,
                settings.llm_backoff_base_seconds * 2 ** (attempt - 1),
            )
            sleep(delay * random.uniform(0.5, 1.0))  # noqa: S311 - jitter, not crypto
        except LlmError as exc:
            exc.attempts = attempt
            raise


def decide(
    completion_text: str,
    prepared: Prepared,
    message: InboundMessage,
    ctx: ClientContext | None,
    settings: Settings,
) -> Outcome:
    """Validate the answer and run every proposed call through the policy engine.

    Raises `InvalidOutputError` if the answer is malformed or its draft refers to
    personal data this request does not contain.
    """
    triage = parse_output(completion_text)
    try:
        draft = prepared.vault.unmask(triage.reply_draft)
    except UnknownPlaceholderError as exc:
        raise InvalidOutputError(f"reply draft uses unknown placeholder {exc.args[0]}") from exc
    try:
        summary = prepared.vault.unmask(triage.summary)
    except UnknownPlaceholderError:
        summary = triage.summary  # summary is for the reviewer only; keep it masked
    decisions = evaluate(
        triage.tool_calls,
        prepared.vault,
        str(message.sender_email),
        ctx,
        settings.max_tool_calls_per_request,
    )
    return Outcome(triage, decisions, summary, draft)
