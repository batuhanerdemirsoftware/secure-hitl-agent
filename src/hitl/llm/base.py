"""Provider interface: a provider turns a prompt into raw text plus token counts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class LlmError(Exception):
    """A provider failure that retrying will not fix (bad key, bad request)."""

    attempts: int = 1  # set by the retry loop to the number of calls actually made


class TransientLlmError(LlmError):
    """A provider failure worth retrying (timeout, HTTP 429/5xx)."""


@dataclass(frozen=True)
class Prompt:
    """System instructions and the (already masked) user content, kept separate."""

    system: str
    user: str


@dataclass(frozen=True)
class Completion:
    """Raw provider output. It is parsed and validated by the caller, never trusted."""

    text: str
    input_tokens: int
    output_tokens: int
    model: str


class Provider(Protocol):
    """Anything that can complete a prompt."""

    name: str

    def complete(self, prompt: Prompt, max_output_tokens: int) -> Completion:
        """Return the model's raw text for this prompt."""
        ...


def estimate_tokens(text: str) -> int:
    """Rough token estimate (about 4 characters per token) used for budgeting."""
    return max(1, len(text) // 4)
