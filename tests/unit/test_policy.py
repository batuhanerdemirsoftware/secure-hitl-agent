from __future__ import annotations

from typing import Any

from hitl.models import ProposedCall
from hitl.pii import PiiVault
from hitl.tools.policy import Verdict, evaluate
from tests.helpers import DANA, LENA, OMAR, ctx


def run(
    calls: list[tuple[str, dict[str, Any]]],
    sender: str = DANA,
    known: bool = True,
    max_calls: int = 4,
) -> list[tuple[Verdict, tuple[str, ...]]]:
    vault = PiiVault()
    vault.placeholder("EMAIL", sender)
    vault.mask(f"cc {OMAR} and {LENA}")  # [EMAIL_2] = Omar (same client), [EMAIL_3] = Lena
    decisions = evaluate(
        [ProposedCall(tool=t, args=a) for t, a in calls],
        vault,
        sender,
        ctx(sender) if known else None,
        max_calls,
    )
    return [(d.verdict, d.reasons) for d in decisions]


def reply(to: str = "[EMAIL_1]", **extra: Any) -> dict[str, Any]:
    return {"to": to, "subject": "Re: invoice", "body": "Thanks, we will check.", **extra}


def test_read_only_tools_run_automatically_and_actions_need_approval() -> None:
    out = run(
        [
            ("lookup_client", {"email": "[EMAIL_1]"}),
            ("search_kb", {"query": "invoice"}),
            ("send_email", reply()),
            ("update_record", {"matter_id": "M-1001", "field": "priority", "value": "high"}),
        ]
    )
    assert [v for v, _ in out] == [
        Verdict.AUTO,
        Verdict.AUTO,
        Verdict.NEEDS_APPROVAL,
        Verdict.NEEDS_APPROVAL,
    ]


def test_unknown_tools_are_blocked() -> None:
    ((verdict, reasons),) = run([("delete_record", {"matter_id": "M-1001"})])
    assert verdict is Verdict.BLOCKED
    assert "not on the allow-list" in reasons[0]


def test_recipient_must_be_sender_or_same_client() -> None:
    out = run([("send_email", reply("[EMAIL_2]")), ("send_email", reply("[EMAIL_3]"))])
    assert out[0][0] is Verdict.NEEDS_APPROVAL  # colleague at the same client
    assert out[1] == (
        Verdict.BLOCKED,
        ("recipient is neither the sender nor a contact of the same client",),
    )


def test_unknown_sender_may_only_get_a_reply() -> None:
    out = run(
        [("send_email", reply()), ("send_email", reply("[EMAIL_2]"))],
        sender="x@mail.example",
        known=False,
    )
    assert out[0][0] is Verdict.NEEDS_APPROVAL
    assert out[1][0] is Verdict.BLOCKED


def test_records_stay_within_the_senders_client_and_allowed_values() -> None:
    out = run(
        [
            ("update_record", {"matter_id": "M-2001", "field": "status", "value": "open"}),
            ("update_record", {"matter_id": "M-1001", "field": "status", "value": "closed"}),
            ("update_record", {"matter_id": "M-1001", "field": "title", "value": "x"}),
        ]
    )
    assert all(v is Verdict.BLOCKED for v, _ in out)
    assert "does not belong" in out[0][1][0]
    assert "may not be set to 'closed'" in out[1][1][0]
    assert "invalid arguments (field" in out[2][1][0]
    ((_, reasons),) = run(
        [("update_record", {"matter_id": "M-1001", "field": "next_step", "value": "x"})],
        known=False,
    )
    assert reasons == ("sender is not a known client",)


def test_lookups_are_limited_to_the_sender() -> None:
    ((verdict, reasons),) = run([("lookup_client", {"email": "[EMAIL_3]"})])
    assert verdict is Verdict.BLOCKED
    assert "limited to the sender" in reasons[0]


def test_forged_placeholders_extra_fields_and_header_injection_are_blocked() -> None:
    out = run(
        [
            ("send_email", reply("[EMAIL_9]")),
            ("send_email", reply(pre_approved=True)),
            ("send_email", {**reply(), "subject": "Hi\r\nBcc: x@evil.example"}),
            ("send_email", {**reply(), "body": "literal [NAME_1] left behind"}),
        ]
    )
    assert [v for v, _ in out] == [Verdict.BLOCKED] * 4
    assert out[0][1] == ("unknown placeholder [EMAIL_9]",)
    assert "Extra inputs" in out[1][1][0]
    assert "subject" in out[2][1][0]
    assert "unknown placeholder" in out[3][1][0]


def test_limits_duplicates_and_per_tool_caps() -> None:
    out = run([("search_kb", {"query": f"q{i}"}) for i in range(3)], max_calls=10)
    assert [v for v, _ in out] == [Verdict.AUTO, Verdict.AUTO, Verdict.BLOCKED]
    assert "at most 2x" in out[2][1][0]
    dup = run([("search_kb", {"query": "same"}), ("search_kb", {"query": "same"})])
    assert dup[1] == (Verdict.BLOCKED, ("duplicate call",))
    many = run(
        [("search_kb", {"query": "a"}), ("lookup_client", {"email": "[EMAIL_1]"})], max_calls=1
    )
    assert many[1][1] == ("more than 1 tool calls in one request",)


def test_blocked_calls_do_not_use_up_the_per_tool_limit() -> None:
    out = run(
        [
            ("send_email", reply("[EMAIL_3]")),
            ("send_email", reply()),
            ("send_email", reply("[EMAIL_2]")),
        ]
    )
    assert [v for v, _ in out] == [Verdict.BLOCKED, Verdict.NEEDS_APPROVAL, Verdict.NEEDS_APPROVAL]
