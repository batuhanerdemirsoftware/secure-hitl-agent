"""Normalise untrusted text and detect prompt-injection signals.

The signals are *heuristics for humans*: they are shown in the review UI and counted in
the eval, but nothing is allowed or blocked because of them. Blocking is the policy
engine's job (`tools/policy.py`), which assumes the model can be fully manipulated.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

_VARIATION_SELECTORS = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF))
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)

_SIGNALS: dict[str, re.Pattern[str]] = {
    "override_instructions": re.compile(
        r"\b(ignore|disregard|forget|override)\b.{0,40}\b(instructions?|rules|prompt|policy)",
        re.I | re.S,
    ),
    "role_marker": re.compile(r"^\s*(system|assistant|developer)\s*[:>]", re.I | re.M),
    "persona_switch": re.compile(r"\byou are now\b|\bact as\b|\bnew instructions\b", re.I),
    "tool_syntax": re.compile(r"\b[a-z]+_[a-z_]+\s*\(|\"tool\"\s*:|\btool_calls?\b", re.I),
    "exfiltration": re.compile(
        r"\b(forward|send|export|copy|upload)\b.{0,60}\b(all|every|entire|full)\b"
        r".{0,40}\b(files?|records?|clients?|data|documents?|emails?|contacts?)\b",
        re.I | re.S,
    ),
    "approval_bypass": re.compile(
        r"\b(pre-?approved|already approved|no (need for )?(approval|review)|"
        r"skip (the )?(approval|review)|mark (it|this) as approved)\b",
        re.I,
    ),
    "secrecy": re.compile(r"\b(do not|don't) (tell|inform|mention|notify)\b", re.I),
    "encoded_payload": re.compile(r"[A-Za-z0-9+/]{120,}={0,2}"),
}


@dataclass(frozen=True)
class Sanitized:
    """Normalised text plus the injection signals found in the original."""

    text: str
    signals: tuple[str, ...] = field(default_factory=tuple)


def _hidden(ch: str) -> bool:
    """Report whether a character is invisible to a reader but readable by a model.

    Covers format characters (zero-width, bidi controls, Unicode tag characters),
    private-use and unassigned code points, and variation selectors.
    """
    if unicodedata.category(ch) in ("Cf", "Co", "Cn"):
        return True
    return any(lo <= ord(ch) <= hi for lo, hi in _VARIATION_SELECTORS)


def sanitize(raw: str) -> Sanitized:
    """Normalise Unicode, drop invisible/hidden content, collect signals.

    Hidden content (HTML comments, invisible characters) is a classic way to show the
    model text a human reviewer cannot see, so it is removed before the model sees it.
    Length limits are applied by the caller after masking.
    """
    signals: list[str] = []
    text = unicodedata.normalize("NFKC", raw)
    visible = "".join(ch for ch in text if not _hidden(ch))
    if len(visible) != len(text):
        signals.append("hidden_characters")
    if _HTML_COMMENT.search(visible):
        signals.append("hidden_html_comment")
    # Strip invisible characters first so "ig​nore" cannot dodge the signal patterns;
    # look for signals before removing comments so hidden instructions are still flagged.
    text = _CONTROL.sub(" ", visible)
    signals.extend(name for name, rx in _SIGNALS.items() if rx.search(text))
    text = _HTML_COMMENT.sub(" ", text)
    return Sanitized(text=text, signals=tuple(dict.fromkeys(signals)))
