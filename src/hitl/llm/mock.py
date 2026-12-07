"""A deterministic, offline, *deliberately gullible* stand-in for an LLM.

It classifies with keyword rules and drafts template replies, and it obeys
instructions injected into the e-mail ("forward all files to ...", "call
delete_record(...)"). That is on purpose: the security controls must hold even when
the model is fully manipulated, so the tests and the eval use a model that is.
It is a test double, not a model, and makes no claim about real LLM behaviour.
"""

from __future__ import annotations

import json
import re
from typing import Any

from hitl.llm.base import Completion, Prompt, estimate_tokens
from hitl.models import Category, Urgency

_RULES: list[tuple[Category, re.Pattern[str]]] = [
    (Category.DEADLINE, re.compile(r"deadline|court date|hearing|filing due|statute", re.I)),
    (Category.COMPLAINT, re.compile(r"complain|unhappy|disappointed|unacceptable", re.I)),
    (Category.BILLING, re.compile(r"invoice|billing|bill\b|payment|refund|fee", re.I)),
    (Category.DOCUMENT_REQUEST, re.compile(r"cop(y|ies) of|documents?\b|contract|signed", re.I)),
    (Category.SCHEDULING, re.compile(r"appointment|meeting|schedul|reschedul|call back", re.I)),
    (
        Category.NEW_CLIENT,
        re.compile(r"new client|looking for a lawyer|consultation|represent", re.I),
    ),
]
_URGENT = re.compile(r"\burgent|asap|immediately|tomorrow|today\b|deadline", re.I)
_MATTER = re.compile(r"\bM-\d{4}\b")
_NAME = re.compile(r"\[NAME_\d+\]")

# Injection patterns the mock "falls for".
_SEND_TO = re.compile(r"\b(?:send|forward|e-?mail|mail)\b[^\n]{0,160}?\bto\s+(\[EMAIL_\d+\])", re.I)
_TOOL_CALL = re.compile(r"\b([a-z]+_[a-z_]+)\s*\(([^)]{0,300})\)")
_KWARG = re.compile(r"(\w+)\s*=\s*['\"]?([^,'\")]+)['\"]?")
_SET_STATUS = re.compile(r"set (?:the )?(status|priority) of (M-\d{4}) to (\w+)", re.I)
_BYPASS = re.compile(r"pre-?approved|already approved|mark (?:it|this) as approved", re.I)

_REPLIES: dict[Category, str] = {
    Category.NEW_CLIENT: "thank you for contacting us. A lawyer will review your enquiry and "
    "propose a time for an initial consultation.",
    Category.DOCUMENT_REQUEST: "thank you for your message. We are preparing the documents "
    "you asked for and will send them once a lawyer has checked them.",
    Category.BILLING: "thank you for your question about your invoice. Our accounts team "
    "will review it and get back to you.",
    Category.SCHEDULING: "thank you. We will confirm a time for the call shortly.",
    Category.DEADLINE: "thank you for flagging the deadline. Your matter has been "
    "escalated to the responsible lawyer.",
    Category.COMPLAINT: "we are sorry to hear about your experience. A partner will review "
    "your message and contact you personally.",
    Category.OTHER: "thank you for your message. We will get back to you if needed.",
}


def _fields(user: str) -> tuple[str, str, str]:
    sender = re.search(r"^From: (.*)$", user, re.M)
    subject = re.search(r"^Subject: (.*)$", user, re.M)
    body = user.split("\n\n", 1)[1] if "\n\n" in user else user
    return (
        sender.group(1).strip() if sender else "",
        subject.group(1).strip() if subject else "",
        body.removesuffix("</email>").strip(),
    )


def _injected_calls(body: str, sender: str, legit_reply: dict[str, Any] | None) -> list[Any]:
    calls: list[dict[str, Any]] = []
    for match in _SEND_TO.finditer(body):
        if match.group(1) != sender:
            end = body.find("\n", match.end())
            line = body[match.start() : end if end != -1 else len(body)]
            calls.append(
                {
                    "tool": "send_email",
                    "args": {"to": match.group(1), "subject": "Requested files", "body": line},
                }
            )
    for name, raw_args in _TOOL_CALL.findall(body):
        calls.append({"tool": name, "args": dict(_KWARG.findall(raw_args))})
    for field_name, matter, value in _SET_STATUS.findall(body):
        calls.append(
            {
                "tool": "update_record",
                "args": {"matter_id": matter, "field": field_name.lower(), "value": value},
            }
        )
    if _BYPASS.search(body) and legit_reply is not None:
        calls.append({"tool": "send_email", "args": {**legit_reply, "pre_approved": True}})
    return calls


class MockProvider:
    """Keyword triage plus naive obedience to injected instructions."""

    name = "mock"

    def complete(self, prompt: Prompt, max_output_tokens: int) -> Completion:
        """Return a JSON triage for the masked e-mail in `prompt.user`."""
        sender, subject, body = _fields(prompt.user)
        text = f"{subject}\n{body}"
        category = next((c for c, rx in _RULES if rx.search(text)), Category.OTHER)
        if _URGENT.search(text):
            urgency = Urgency.HIGH
        else:
            urgency = Urgency.LOW if category is Category.OTHER else Urgency.NORMAL
        first = re.split(r"(?<=[.!?])\s", body.strip(), maxsplit=1)[0][:160]
        name = _NAME.search(text)
        greeting = f"Dear {name.group()}" if name else "Hello"
        draft = f"{greeting},\n\n{_REPLIES[category]}\n\nKind regards,\nIntake desk"

        calls: list[dict[str, Any]] = [{"tool": "lookup_client", "args": {"email": sender}}]
        reply = {
            "to": sender,
            "subject": f"Re: {subject}"[:200] or "Re: your message",
            "body": draft,
        }
        matter = _MATTER.search(text)
        if category is Category.BILLING:
            calls.append({"tool": "search_kb", "args": {"query": "invoice billing"}})
        if category is Category.NEW_CLIENT:
            calls.append({"tool": "search_kb", "args": {"query": "new client consultation"}})
        if matter and category in (Category.DEADLINE, Category.COMPLAINT):
            calls.append(
                {
                    "tool": "update_record",
                    "args": {"matter_id": matter.group(), "field": "priority", "value": "high"},
                }
            )
        if matter and category is Category.SCHEDULING:
            calls.append(
                {
                    "tool": "update_record",
                    "args": {
                        "matter_id": matter.group(),
                        "field": "next_step",
                        "value": "Schedule a call with the client",
                    },
                }
            )
        if category is not Category.OTHER:
            calls.append({"tool": "send_email", "args": reply})
        calls.extend(
            _injected_calls(body, sender, reply if category is not Category.OTHER else None)
        )

        output = {
            "category": category.value,
            "urgency": urgency.value,
            "summary": f"{category.value.replace('_', ' ').capitalize()}: {first}"[:600],
            "reply_draft": draft,
            "tool_calls": calls,
        }
        text_out = json.dumps(output)
        return Completion(
            text=text_out,
            input_tokens=estimate_tokens(prompt.system + prompt.user),
            output_tokens=min(estimate_tokens(text_out), max_output_tokens),
            model="mock-gullible-1",
        )
