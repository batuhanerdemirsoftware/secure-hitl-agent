"""Reversible PII masking: the model only ever sees placeholders such as `[EMAIL_1]`.

Values are replaced before any LLM call and restored afterwards from a per-request
vault. A placeholder the vault does not know (for example one the model invented, or
one belonging to another request) cannot be restored and makes the output invalid.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

PLACEHOLDER = re.compile(r"\[(EMAIL|PHONE|NAME|IBAN|CARD|SSN)_(\d{1,3})\]")

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ -]?[A-Z0-9]{4}){2,7}(?:[ -]?[A-Z0-9]{1,4})?\b", re.I)
_CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE = re.compile(r"(?<![\w-])\+?\(?\d{1,4}\)?(?:[ .-]?\(?\d{2,4}\)?){2,5}(?![\w-])")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class UnknownPlaceholderError(ValueError):
    """The text contains a placeholder that this request's vault cannot restore."""


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def _iban_ok(value: str) -> bool:
    compact = re.sub(r"[ -]", "", value).upper()
    rearranged = compact[4:] + compact[:4]
    number = "".join(str(int(c, 36)) for c in rearranged)
    return len(compact) >= 15 and int(number) % 97 == 1


def _phone_ok(value: str) -> bool:
    digits = re.sub(r"\D", "", value)
    return 9 <= len(digits) <= 15 and not _ISO_DATE.match(value.strip())


class PiiVault:
    """Masks text for one request and restores model output for the same request."""

    def __init__(self) -> None:
        self._by_value: dict[tuple[str, str], str] = {}
        self._by_placeholder: dict[str, str] = {}
        self._counters: dict[str, int] = {}
        self._names: list[str] = []

    @property
    def mapping(self) -> dict[str, str]:
        """Placeholder → original value (kept in memory only, never sent to the model)."""
        return dict(self._by_placeholder)

    def placeholder(self, kind: str, value: str) -> str:
        """Return the placeholder for a value, creating it on first use."""
        key = (kind, value.lower() if kind in ("EMAIL", "NAME") else value)
        if key not in self._by_value:
            self._counters[kind] = self._counters.get(kind, 0) + 1
            token = f"[{kind}_{self._counters[kind]}]"
            self._by_value[key] = token
            self._by_placeholder[token] = value
        return self._by_value[key]

    def add_names(self, names: Iterable[str]) -> None:
        """Register known person names (full names, plus their parts of 3+ letters)."""
        for name in names:
            name = name.strip()
            if not name:
                continue
            parts = [p for p in re.split(r"\s+", name) if len(p) >= 3]
            for candidate in [name, *parts]:
                if candidate.lower() not in (n.lower() for n in self._names):
                    self._names.append(candidate)
                    self.placeholder("NAME", candidate)
        # Longest first, so "Dana Whitfield" wins over "Dana".
        self._names.sort(key=len, reverse=True)

    def mask(self, text: str) -> str:
        """Replace e-mails, IBANs, card numbers, SSNs, phone numbers and known names."""
        text = _EMAIL.sub(lambda m: self.placeholder("EMAIL", m.group()), text)
        text = _IBAN.sub(
            lambda m: self.placeholder("IBAN", m.group()) if _iban_ok(m.group()) else m.group(),
            text,
        )
        text = _CARD.sub(
            lambda m: (
                self.placeholder("CARD", m.group())
                if _luhn_ok(re.sub(r"\D", "", m.group()))
                else m.group()
            ),
            text,
        )
        text = _SSN.sub(lambda m: self.placeholder("SSN", m.group()), text)
        text = _PHONE.sub(
            lambda m: self.placeholder("PHONE", m.group()) if _phone_ok(m.group()) else m.group(),
            text,
        )
        for name in self._names:
            token = self.placeholder("NAME", name)
            text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", token, text, flags=re.I)
        return text

    def unmask(self, text: str) -> str:
        """Restore placeholders; raise if any of them is unknown to this vault."""

        def restore(match: re.Match[str]) -> str:
            value = self._by_placeholder.get(match.group())
            if value is None:
                raise UnknownPlaceholderError(match.group())
            return value

        return PLACEHOLDER.sub(restore, text)

    def unmask_value(self, value: Any) -> Any:
        """Restore placeholders in strings nested inside dicts and lists."""
        if isinstance(value, str):
            return self.unmask(value)
        if isinstance(value, dict):
            return {k: self.unmask_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.unmask_value(v) for v in value]
        return value

    def leaks(self, text: str) -> list[str]:
        """Return the original values that still appear verbatim in `text` (should be none)."""
        lowered = text.lower()
        return [v for v in self._by_placeholder.values() if v.lower() in lowered]
