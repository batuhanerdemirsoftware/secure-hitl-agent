"""Build the configured provider."""

from __future__ import annotations

from hitl.config import Settings
from hitl.llm.base import Provider
from hitl.llm.gemini import GeminiProvider
from hitl.llm.mock import MockProvider


def build_provider(settings: Settings) -> Provider:
    """Return the provider selected by `LLM_PROVIDER` (default: the offline mock)."""
    if settings.llm_provider == "gemini":
        return GeminiProvider(
            api_key=settings.gemini_api_key.get_secret_value(),
            model=settings.gemini_model,
            base_url=settings.gemini_base_url,
            timeout=settings.llm_timeout_seconds,
        )
    return MockProvider()
