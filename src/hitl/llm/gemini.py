"""Google Gemini provider (the free tier is enough). The key travels in a header only."""

from __future__ import annotations

from typing import Any

import httpx

from hitl.llm.base import Completion, LlmError, Prompt, TransientLlmError, estimate_tokens


class GeminiProvider:
    """Calls the Gemini `generateContent` REST endpoint in JSON mode."""

    name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str,
        timeout: float,
        client: httpx.Client | None = None,
    ) -> None:
        if not api_key:
            raise LlmError("GEMINI_API_KEY is not set")
        self._key = api_key
        self._model = model
        self._url = f"{base_url.rstrip('/')}/models/{model}:generateContent"
        self._client = client or httpx.Client(timeout=timeout)

    def complete(self, prompt: Prompt, max_output_tokens: int) -> Completion:
        """Send one request; classify failures as transient (retry) or permanent."""
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": prompt.system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt.user}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "maxOutputTokens": max_output_tokens,
                "temperature": 0,
            },
        }
        try:
            response = self._client.post(
                self._url, json=payload, headers={"x-goog-api-key": self._key}
            )
        except httpx.HTTPError as exc:
            raise TransientLlmError(f"gemini transport error: {type(exc).__name__}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise TransientLlmError(f"gemini HTTP {response.status_code}")
        if response.status_code >= 400:
            raise LlmError(f"gemini HTTP {response.status_code}")
        try:
            data = response.json()
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
            usage = data.get("usageMetadata") or {}
            # Without usage data, count an estimate rather than zero so spend stays visible.
            input_tokens = int(
                usage.get("promptTokenCount") or estimate_tokens(prompt.system + prompt.user)
            )
            output_tokens = int(usage.get("candidatesTokenCount") or estimate_tokens(text))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise LlmError("gemini returned an unexpected response shape") from exc
        return Completion(
            text=text, input_tokens=input_tokens, output_tokens=output_tokens, model=self._model
        )
