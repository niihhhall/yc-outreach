"""Sender in sandbox: only agentmail.to, the warmed domain, DNS and the postal address are
relaxed; every other guardrail still blocks. Synthetic data only."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest

from outreach.actions.send import check_sending_domain
from outreach.adapters.mailer import SentMessage
from outreach.config import ComplianceConfig, GuardrailsConfig, load_config
from outreach.domain import Confidence, EmailStatus, SuppressionReason
from outreach.domain.models import suppression_for
from outreach.errors import LockHeldError
from outreach.guardrails import build_email_counters, can_send_email, sandbox_guardrails
from outreach.sandbox.mailer import SandboxMailer
from outreach.services.memory_store import InMemoryStore
from tests.conftest import REPO_CONFIG, make_draft, make_founder
from tests.unit.sandbox_helpers import AM_INBOX, TARGET, InnerMailer, sandbox_sender
from tests.unit.test_send import (
    GOOD_DNS,
    NOW,
    FakeMailer,
    FakeVerifier,
    sender,
    setup,
    with_cap,
)


def test_sandbox_send_goes_to_target_only_and_records_sent(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    inner = InnerMailer()
    report = sandbox_sender(store, gcfg, SandboxMailer(inner, TARGET)).run()
    assert report.sent == [did]
    assert report.domain_problems == []
    assert "sandbox: every message goes to the sandbox inbox" in report.warnings
    (msg,) = inner.sent
    assert msg["to"] == TARGET
    assert msg["subject"].startswith("[SANDBOX] ")
    d = store.get_draft(did)
    assert msg["text"].startswith(f"SANDBOX: intended for founder record {d.founder_id} (Ada0")
    assert "ada0@example.com" not in msg["text"]
    assert (d.sent_from, d.message_id) == (AM_INBOX, "sbx-1")


def test_sandbox_footer_uses_sandbox_postal_address() -> None:
    """The repo config: placeholder postal address, no warmed domain. Sandbox still sends,
    with the sandbox footer line instead of the placeholder."""
    cfg = load_config(REPO_CONFIG).guardrails
    store, (did,) = setup(cfg)
    inner = InnerMailer()
    assert sandbox_sender(store, cfg, SandboxMailer(inner, TARGET)).run().sent == [did]
    text = inner.sent[0]["text"]
    assert text.rstrip().endswith(cfg.compliance.sandbox_postal_address)
    assert "{{" not in text
    assert cfg.compliance.sandbox_postal_address == "Sandbox test, not a real send"


def test_off_sender_uses_real_rules_with_plain_mailer() -> None:
    cfg = load_config(REPO_CONFIG).guardrails
    store, (_did,) = setup(cfg)
    mailer = FakeMailer()
    report = sender(store, cfg, mailer).run()
    assert mailer.sent == []
    assert "domain_not_warmed" in report.domain_problems


def test_fake_mailer_on_agentmail_still_blocked_without_sandbox_mailer(
    gcfg: GuardrailsConfig,
) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer(address=AM_INBOX)
    report = sender(store, gcfg, mailer).run()
    assert mailer.sent == []
    assert {"agentmail_domain", "domain_not_warmed"} <= set(report.domain_problems)
    assert report.blocked[did] == ["sending_domain_not_ready"]
    assert "sandbox: every message goes to the sandbox inbox" not in report.warnings


def test_check_sending_domain_agentmail_blocked_off(gcfg: GuardrailsConfig) -> None:
    assert {"agentmail_domain", "domain_not_warmed"} <= set(
        check_sending_domain("agentmail.to", gcfg, GOOD_DNS)
    )
    assert "dns_not_checked" in check_sending_domain("send.example.com", gcfg, None)


def test_check_sending_domain_sandbox_skips_domain_and_dns(gcfg: GuardrailsConfig) -> None:
    assert check_sending_domain("agentmail.to", gcfg, None, sandbox=True) == []


def test_can_send_email_agentmail_blocked_off_allowed_sandbox(gcfg: GuardrailsConfig) -> None:
    d, f = make_draft(), make_founder()
    counters = build_email_counters([], {}, NOW, gcfg)
    off = can_send_email(d, f, counters, NOW, cfg=gcfg, sender_address=AM_INBOX,
                         suppressed=False)  # fmt: skip
    assert {"agentmail_domain", "domain_not_warmed"} <= set(off.reasons)
    on = can_send_email(d, f, counters, NOW, cfg=gcfg, sender_address=AM_INBOX,
                        suppressed=False, sandbox=True)  # fmt: skip
    assert on.allowed, on.reasons


def test_sandbox_guardrails_change_only_the_postal_address(gcfg: GuardrailsConfig) -> None:
    s = sandbox_guardrails(gcfg)
    assert s.compliance.postal_address == gcfg.compliance.sandbox_postal_address
    assert s.email == gcfg.email
    assert s.model_dump(exclude={"compliance"}) == gcfg.model_dump(exclude={"compliance"})


def _suppress(store: InMemoryStore, did: str) -> None:
    f = store.get_founder(store.get_draft(did).founder_id)
    store.add_suppression(suppression_for(f, SuppressionReason.UNSUBSCRIBE, NOW))


def _founder(store: InMemoryStore, did: str, **kw: Any) -> None:
    f = store.get_founder(store.get_draft(did).founder_id)
    store.update_founder(f.model_copy(update=kw))


@pytest.mark.parametrize(
    ("draft_kw", "change", "reason"),
    [
        ({"approved": False}, None, None),  # never queued
        ({"gate_result": None}, None, "not_gated"),
        ({"body": "Hi {{proof}} 15 min Thu?"}, None, "placeholder"),
        ({"body": "Hi Ada \u2014 15 min Thu?"}, None, "dash"),
        ({"message_id": "msg-old"}, None, "already_sent"),
        ({"send_attempt_at": NOW - timedelta(hours=1)}, None, "send_attempt_unresolved"),
        ({}, "suppressed", "suppressed"),
        ({}, {"confidence": Confidence.LOW}, "confidence_low"),
        ({}, {"email_status": EmailStatus.INVALID}, "email_invalid"),
        ({}, {"email": None}, "no_email"),
    ],
)
def test_sandbox_still_blocks(gcfg: GuardrailsConfig, draft_kw: dict[str, Any], change: Any,
                              reason: str | None) -> None:  # fmt: skip
    store, (did,) = setup(gcfg, **draft_kw)
    if change == "suppressed":
        _suppress(store, did)  # a real suppression blocks in sandbox too
    elif change:
        _founder(store, did, **change)
    inner = InnerMailer()
    report = sandbox_sender(store, gcfg, SandboxMailer(inner, TARGET)).run()
    assert inner.sent == []
    assert report.sent == []
    if reason:
        assert reason in report.blocked[did]


def test_sandbox_domain_cap_still_applies(gcfg: GuardrailsConfig) -> None:
    store, (first, second) = setup(gcfg, n_founders=2, same_company=False)
    inner = InnerMailer()
    report = sandbox_sender(store, with_cap(gcfg, 1), SandboxMailer(inner, TARGET)).run()
    assert len(report.sent) == 1  # queue order follows the (random) company ids
    (blocked,) = {first, second} - set(report.sent)
    assert "domain_cap" in report.blocked[blocked]
    assert len(inner.sent) == 1


def test_sandbox_second_founder_same_company_blocked(gcfg: GuardrailsConfig) -> None:
    store, (first, second) = setup(gcfg, n_founders=2)
    report = sandbox_sender(store, gcfg).run()
    assert report.sent == [first]
    assert "company_already_emailed_today" in report.blocked[second]


def test_sandbox_no_verifier_blocks(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    inner = InnerMailer()
    report = sandbox_sender(store, gcfg, SandboxMailer(inner, TARGET), verifier=None).run()
    assert report.blocked[did] == ["no_verifier"]
    assert inner.sent == []


def test_sandbox_reverify_invalid_blocks(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    inner = InnerMailer()
    v = FakeVerifier(EmailStatus.INVALID)
    report = sandbox_sender(store, gcfg, SandboxMailer(inner, TARGET), verifier=v).run()
    assert report.blocked[did] == ["reverify_invalid"]
    assert v.calls == ["ada0@example.com"]  # the real address is verified, never mailed
    assert inner.sent == []


class HeldLock:
    @contextmanager
    def hold(self, name: str) -> Iterator[None]:
        raise LockHeldError(name)
        yield  # pragma: no cover


def test_sandbox_lock_held_blocks(gcfg: GuardrailsConfig) -> None:
    store, _ = setup(gcfg)
    inner = InnerMailer()
    with pytest.raises(LockHeldError):
        sandbox_sender(store, gcfg, SandboxMailer(inner, TARGET), lock=HeldLock()).run()
    assert inner.sent == []


class ClaimCheckingMailer(InnerMailer):
    def __init__(self, store: InMemoryStore, did: str) -> None:
        super().__init__()
        self.store, self.did = store, did
        self.claimed: list[bool] = []

    def send(self, *, to: str, subject: str, text: str, headers: Mapping[str, str],
             labels: list[str], idempotency_key: str | None = None) -> SentMessage:  # fmt: skip
        d = self.store.get_draft(self.did)
        self.claimed.append(d.send_key is not None and d.send_attempt_at is not None)
        return super().send(to=to, subject=subject, text=text, headers=headers, labels=labels,
                            idempotency_key=idempotency_key)  # fmt: skip


def test_sandbox_claim_written_before_mailer(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    inner = ClaimCheckingMailer(store, did)
    sandbox_sender(store, gcfg, SandboxMailer(inner, TARGET)).run()
    assert inner.claimed == [True]


def test_sandbox_dry_run_matches_real_run(gcfg: GuardrailsConfig) -> None:
    store, (first, _second) = setup(gcfg, n_founders=2)
    inner = InnerMailer()
    dry = sandbox_sender(store, gcfg, SandboxMailer(inner, TARGET)).run(dry_run=True)
    assert inner.sent == []
    real = sandbox_sender(store, gcfg, SandboxMailer(inner, TARGET)).run()
    assert dry.previewed == real.sent == [first]
    assert dry.blocked == real.blocked


def test_sandbox_postal_address_config_validation(gcfg: GuardrailsConfig) -> None:
    base = gcfg.compliance.model_dump(exclude={"sandbox_postal_address"})
    assert ComplianceConfig(**base).sandbox_postal_address == "Sandbox test, not a real send"
    for bad in ("{{postal}}", "Sandbox \u2014 test", "Sandbox \u2013 test", "   "):
        with pytest.raises(ValueError, match=r"sandbox_postal_address|dash|at least 1"):
            ComplianceConfig(**base, sandbox_postal_address=bad)


def test_sandbox_resend_after_restore_uses_a_new_idempotency_key(gcfg: GuardrailsConfig) -> None:
    """AgentMail replays the first message for a repeated key within 24 hours, so a resend
    after cleanup restored the draft must carry a different key."""
    store, (did,) = setup(gcfg)
    inner = InnerMailer()
    sender = sandbox_sender(store, gcfg, SandboxMailer(inner, TARGET))
    assert sender.run().sent == [did]
    d = store.get_draft(did)
    store.update_draft(d.model_copy(update={"sent_at": None, "sent_from": None,
                                            "message_id": None, "send_key": None,
                                            "send_attempt_at": None}))  # fmt: skip
    assert sender.run().sent == [did]
    first, second = inner.sent
    assert first["idempotency_key"] != second["idempotency_key"]
    assert first["idempotency_key"].startswith(f"{did}.send")
