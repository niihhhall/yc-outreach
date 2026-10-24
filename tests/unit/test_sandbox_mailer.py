"""SandboxMailer + AgentMail guards: no email ever reaches an address but the sandbox one."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from outreach.adapters.mailer import ApprovalNotifier
from outreach.domain.sandbox import SANDBOX_PREFIX
from outreach.domain.text import find_dashes
from outreach.errors import ConfigError, GuardrailError, OutreachError
from outreach.sandbox.mailer import SandboxIntent, SandboxMailer, SandboxNotifier
from outreach.services.agentmail import AgentMailMailer
from tests.unit.sandbox_helpers import AM_INBOX, AM_KEY, TARGET, InnerMailer, sandbox_mailer

FOUNDER = "ada@example.com"
INTENT = SandboxIntent("recFOUNDER0000001", "Ada Example")


def _send(m: SandboxMailer, **kw: Any) -> Any:
    args: dict[str, Any] = {"to": FOUNDER, "subject": "Quick test", "text": "Hi Ada",
                            "headers": {}, "labels": ["yc-outreach"],
                            "intended": INTENT}  # fmt: skip
    args.update(kw)
    return m.send(**args)


def test_sandbox_mailer_replaces_to_with_target() -> None:
    m, inner = sandbox_mailer()
    _send(m, to="someone@example.org")
    assert [s["to"] for s in inner.sent] == [TARGET]


def test_sandbox_mailer_ignores_founder_address_passed_as_to() -> None:
    m, inner = sandbox_mailer()
    _send(m)
    sent = inner.sent[0]
    assert sent["to"] == TARGET
    assert FOUNDER not in json.dumps(sent)  # not in subject, body or headers either


@pytest.mark.parametrize("field", ["cc", "bcc"])
@pytest.mark.parametrize(
    "values", [[FOUNDER], [TARGET, FOUNDER], ["other@example.org"], FOUNDER, [" " + FOUNDER]]
)
def test_sandbox_mailer_refuses_cc_bcc_to_other_address(field: str, values: Any) -> None:
    m, inner = sandbox_mailer()
    with pytest.raises(GuardrailError, match=f"sandbox_{field}_blocked"):
        _send(m, **{field: values})
    assert inner.sent == []


def test_sandbox_mailer_allows_cc_of_target_only() -> None:
    m, inner = sandbox_mailer()
    _send(m, cc=[TARGET.upper()], bcc=[TARGET])
    assert [s["to"] for s in inner.sent] == [TARGET]


@pytest.mark.parametrize("name", ["To", "cc", "BCC", "Reply-To", "from", "Sender",
                                  "Return-Path", " to "])  # fmt: skip
def test_sandbox_mailer_refuses_recipient_headers(name: str) -> None:
    m, inner = sandbox_mailer()
    with pytest.raises(GuardrailError, match="sandbox_recipient_header_blocked"):
        _send(m, headers={name: FOUNDER})
    assert inner.sent == []


def test_list_unsubscribe_header_passes() -> None:
    m, inner = sandbox_mailer()
    _send(m, headers={"List-Unsubscribe": f"<mailto:{AM_INBOX}?subject=unsubscribe>"})
    assert inner.sent[0]["headers"]["List-Unsubscribe"].startswith("<mailto:")


def test_subject_prefixed_and_body_first_line_names_founder() -> None:
    m, inner = sandbox_mailer()
    _send(m)
    _send(m, subject=SANDBOX_PREFIX + "Again")
    first, second = inner.sent
    assert first["subject"] == "[SANDBOX] Quick test"
    assert second["subject"] == "[SANDBOX] Again"  # never twice
    line, rest = first["text"].split("\n\n", 1)
    assert line.startswith("SANDBOX: intended for founder record recFOUNDER0000001 (Ada Example)")
    assert "@" not in line
    assert rest == "Hi Ada"


def test_marker_line_has_no_dash_even_for_dashed_name() -> None:
    m, inner = sandbox_mailer()
    _send(m, intended=SandboxIntent("recFOUNDER0000001", "Ada \u2014 Example"))
    assert find_dashes(inner.sent[0]["text"]) == []


def test_marker_when_intent_missing() -> None:
    m, inner = sandbox_mailer()
    _send(m, intended=None)
    assert inner.sent[0]["text"].startswith("SANDBOX: intended recipient not given")


def test_sandbox_mailer_needs_a_valid_target() -> None:
    with pytest.raises(ConfigError):
        SandboxMailer(InnerMailer(), "Name <a@b.co>")
    with pytest.raises(ConfigError):
        SandboxMailer(InnerMailer(), "")


def test_sandbox_mailer_exposes_no_inner_mailer() -> None:
    m, inner = sandbox_mailer()
    assert not [k for k, v in vars(m).items() if v is inner and not k.startswith("_Sandbox")]
    assert m.sender_address == AM_INBOX
    assert m.sandbox_email == TARGET


# ---------- AgentMailMailer guards (second line of defence) ----------


class Transport:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"message_id": "m1", "thread_id": "t1"})


def _agentmail(**kw: Any) -> tuple[AgentMailMailer, Transport]:
    t = Transport()
    client = httpx.Client(transport=httpx.MockTransport(t))
    return AgentMailMailer(AM_KEY, AM_INBOX, client=client, **kw), t


def test_agentmail_inbox_rejected_when_off() -> None:
    with pytest.raises(ConfigError, match=r"not agentmail\.to"):
        AgentMailMailer(AM_KEY, AM_INBOX)


def test_agentmail_inbox_allowed_with_flag() -> None:
    m, _ = _agentmail(allow_agentmail_domain=True, only_recipient=TARGET)
    assert m.sender_address == AM_INBOX


@pytest.mark.parametrize("to", [FOUNDER, "other@example.org", TARGET + ".evil.com", ""])
def test_agentmail_only_recipient_blocks_other_address(to: str) -> None:
    m, t = _agentmail(allow_agentmail_domain=True, only_recipient=TARGET)
    with pytest.raises(GuardrailError, match="sandbox_recipient_blocked"):
        m.send(to=to, subject="s", text="t", headers={}, labels=[])
    assert t.requests == []


def test_agentmail_only_recipient_blocks_recipient_headers() -> None:
    m, t = _agentmail(allow_agentmail_domain=True, only_recipient=TARGET)
    with pytest.raises(GuardrailError, match="sandbox_recipient_header_blocked"):
        m.send(to=TARGET, subject="s", text="t", headers={"Bcc": FOUNDER}, labels=[])
    assert t.requests == []


def test_agentmail_only_recipient_allows_target() -> None:
    m, t = _agentmail(allow_agentmail_domain=True, only_recipient=TARGET)
    m.send(to=TARGET.upper(), subject="s", text="t", headers={}, labels=[])
    assert len(t.requests) == 1
    assert json.loads(t.requests[0].content)["to"] == [TARGET.upper()]


def test_sandbox_mailer_over_agentmail_end_to_end() -> None:
    inner, t = _agentmail(allow_agentmail_domain=True, only_recipient=TARGET)
    m = SandboxMailer(inner, TARGET)
    _send(m)
    body = json.loads(t.requests[0].content)
    assert body["to"] == [TARGET]
    assert FOUNDER not in t.requests[0].content.decode()


# ---------- SandboxNotifier ----------


class Posts:
    def __init__(self) -> None:
        self.posts: list[str] = []
        self.approvals: list[tuple[str, str]] = []

    def post(self, text: str) -> None:
        self.posts.append(text)

    def post_approval(self, text: str, company_id: str) -> None:
        self.approvals.append((text, company_id))


class PlainPosts:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, text: str) -> None:
        self.posts.append(text)


def test_notifier_prefixes_post_and_approval() -> None:
    inner = Posts()
    n = SandboxNotifier(inner)
    assert isinstance(n, ApprovalNotifier)
    n.post("hello")
    n.post_approval("[approval_needed] company recC", "recCOMPANY0000001")
    n.post("[SANDBOX] once")
    assert inner.posts == ["[SANDBOX] hello", "[SANDBOX] once"]
    assert inner.approvals == [("[SANDBOX] [approval_needed] company recC", "recCOMPANY0000001")]
    plain = PlainPosts()
    SandboxNotifier(plain).post_approval("x", "recCOMPANY0000001")
    assert plain.posts == ["[SANDBOX] x"]


def test_inner_mailer_records_labels_and_can_fail() -> None:
    inner = InnerMailer()
    inner.send(to="a@b.co", subject="s", text="t", headers={}, labels=["yc-outreach"])
    assert inner.sent[0]["labels"] == ["yc-outreach"]
    failing = InnerMailer(fail=True)
    with pytest.raises(OutreachError):
        failing.send(to="a@b.co", subject="s", text="t", headers={}, labels=[])
    assert failing.sent == []
