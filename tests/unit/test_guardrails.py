from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from outreach.config import GuardrailsConfig
from outreach.domain import (
    Channel,
    Confidence,
    EmailStatus,
    GateResult,
    ReviewStatus,
    SocialAction,
)
from outreach.errors import GuardrailError
from outreach.guardrails import (
    EmailCounters,
    SocialCounters,
    build_email_counters,
    can_send_email,
    can_social_action,
    check_email_compliance,
    compose_email_body,
    find_placeholders,
    in_active_hours,
    list_unsubscribe_headers,
    local_day,
    next_social_gap,
    reply_policy,
    require_send_email,
)
from tests.conftest import SENDER, make_draft, make_founder

NOW = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)  # 13:30 IST


def _counters(cfg: GuardrailsConfig, **kw: Any) -> EmailCounters:
    return EmailCounters(day=local_day(NOW, cfg), **kw)


def _send(
    cfg: GuardrailsConfig,
    *,
    draft: Any = None,
    founder: Any = None,
    counters: Any = None,
    sender: str = SENDER,
    suppressed: bool = False,
    now: datetime = NOW,
) -> tuple[str, ...]:
    decision = can_send_email(
        draft or make_draft(),
        founder or make_founder(),
        counters or _counters(cfg),
        now,
        cfg=cfg,
        sender_address=sender,
        suppressed=suppressed,
    )
    assert decision.allowed is (not decision.reasons)
    return decision.reasons


def test_happy_path(gcfg: GuardrailsConfig) -> None:
    assert _send(gcfg) == ()


def _tick_over(status: ReviewStatus) -> Any:
    """A rejected draft that someone then ticked `approved` on in Airtable (set after build)."""
    draft = make_draft(
        approved=False,
        review_status=status,
        review_note="not this one",
        reviewed_by="U0123ABCD",
        reviewed_at=NOW,
    )
    return draft.model_copy(update={"approved": True})  # copy skips validation


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"draft": make_draft(channel=Channel.X_DM, subject=None)}, "channel_not_email"),
        ({"draft": make_draft(founder_id="recOTHER000000001")}, "founder_mismatch"),
        ({"draft": make_draft(approved=False)}, "not_approved"),
        ({"draft": make_draft(message_id="m1")}, "already_sent"),
        ({"draft": _tick_over(ReviewStatus.REJECTED)}, "review_not_cleared"),
        ({"draft": _tick_over(ReviewStatus.CHANGES_REQUESTED)}, "review_not_cleared"),
        ({"draft": make_draft(gate_result=None)}, "not_gated"),
        ({"draft": make_draft(subject="  ")}, "empty_subject"),
        ({"draft": make_draft(body="Proof: {{proof}}")}, "placeholder"),
        ({"draft": make_draft(body="See [link]")}, "placeholder"),
        ({"draft": make_draft(subject="TBD")}, "placeholder"),
        ({"founder": make_founder(email=None)}, "no_email"),
        ({"founder": make_founder(email_status=EmailStatus.INVALID)}, "email_invalid"),
        ({"founder": make_founder(confidence=Confidence.LOW)}, "confidence_low"),
        ({"founder": make_founder(confidence=None)}, "confidence_low"),
        ({"suppressed": True}, "suppressed"),
        ({"sender": "ada@agentmail.to"}, "agentmail_domain"),
        ({"sender": "ada@x.agentmail.to"}, "agentmail_domain"),
        ({"sender": "ada@cold.example.org"}, "domain_not_warmed"),
        ({"sender": "no-at-sign"}, "bad_sender_address"),
    ],
)
def test_each_rule(gcfg: GuardrailsConfig, kwargs: dict[str, Any], reason: str) -> None:
    assert reason in _send(gcfg, **kwargs)


@pytest.mark.parametrize("status", [ReviewStatus.PENDING, ReviewStatus.APPROVED, None])
def test_review_cleared_states_do_not_block(
    gcfg: GuardrailsConfig, status: ReviewStatus | None
) -> None:
    draft = make_draft(
        review_status=status,
        reviewed_by="U0123ABCD" if status is ReviewStatus.APPROVED else None,
        reviewed_at=NOW if status is ReviewStatus.APPROVED else None,
    )
    assert "review_not_cleared" not in _send(gcfg, draft=draft)


def test_unresolved_send_attempt_blocks(gcfg: GuardrailsConfig) -> None:
    pending = make_draft(send_key="recDRAFT000000001:send", send_attempt_at=NOW)
    assert _send(gcfg, draft=pending) == ("send_attempt_unresolved",)
    done = make_draft(send_attempt_at=NOW, sent_at=NOW, sent_from=SENDER, message_id="m1")
    assert "send_attempt_unresolved" not in _send(gcfg, draft=done)
    assert "already_sent" in _send(gcfg, draft=done)


def test_domain_cap(gcfg: GuardrailsConfig) -> None:
    full = _counters(gcfg, by_sending_domain={"send.example.com": 20})
    assert "domain_cap" in _send(gcfg, counters=full)
    almost = _counters(gcfg, by_sending_domain={"send.example.com": 19})
    assert _send(gcfg, counters=almost) == ()


def test_one_founder_per_company_per_day(gcfg: GuardrailsConfig) -> None:
    c = _counters(gcfg, companies_emailed=frozenset({"recCOMPANY0000001"}))
    assert "company_already_emailed_today" in _send(gcfg, counters=c)


def test_stale_counters(gcfg: GuardrailsConfig) -> None:
    old = EmailCounters(day=local_day(NOW, gcfg) - timedelta(days=1))
    assert "stale_counters" in _send(gcfg, counters=old)


def test_human_gate_sendable_after_approval_but_placeholders_block(gcfg: GuardrailsConfig) -> None:
    assert _send(gcfg, draft=make_draft(gate_result=GateResult.HUMAN)) == ()
    bad = make_draft(gate_result=GateResult.HUMAN, body="Result: {{proof}}")
    assert "placeholder" in _send(gcfg, draft=bad)


def test_tbd_is_case_sensitive() -> None:
    assert find_placeholders("tbd later") == []
    assert find_placeholders("TBD") == ["TBD"]


def test_placeholder_postal_address_blocks(config_dir: Any) -> None:
    from outreach.config import load_config
    from tests.conftest import edit_yaml

    edit_yaml(config_dir / "guardrails.yaml", **{"email.warmed_domains": ["send.example.com"]})
    cfg = load_config(config_dir).guardrails
    reasons = _send(cfg)
    assert "postal_address_placeholder" in reasons
    assert "placeholder" in reasons  # composed body contains {{


def test_empty_warmed_domains_blocks_everything(config_dir: Any) -> None:
    from outreach.config import load_config

    cfg = load_config(config_dir).guardrails
    assert "domain_not_warmed" in _send(cfg)


def test_compliance_on_composed_body(gcfg: GuardrailsConfig) -> None:
    body = "Hi Ada. 15 min Thu?"
    assert set(check_email_compliance(body, gcfg.compliance)) == {
        "missing_unsubscribe",
        "missing_postal_address",
    }
    composed = compose_email_body(body + "\n\n", gcfg.compliance)
    assert check_email_compliance(composed, gcfg.compliance) == []
    assert composed.startswith("Hi Ada. 15 min Thu?\n\nNot interested?")


def test_list_unsubscribe_header(gcfg: GuardrailsConfig) -> None:
    assert list_unsubscribe_headers(gcfg.compliance, SENDER) == {
        "List-Unsubscribe": "<mailto:ada@send.example.com?subject=unsubscribe>"
    }
    off = gcfg.compliance.model_copy(update={"list_unsubscribe": False})
    assert list_unsubscribe_headers(off, SENDER) == {}


def test_require_send_email_raises(gcfg: GuardrailsConfig) -> None:
    with pytest.raises(GuardrailError) as info:
        require_send_email(
            make_draft(approved=False), make_founder(), _counters(gcfg), NOW,
            cfg=gcfg, sender_address=SENDER, suppressed=True,
        )  # fmt: skip
    assert info.value.reasons == ("not_approved", "suppressed")
    assert info.value.retryable is False


def test_naive_now_rejected(gcfg: GuardrailsConfig) -> None:
    with pytest.raises(ValueError, match="naive"):
        _send(gcfg, now=datetime(2026, 10, 21, 8))  # noqa: DTZ001


def test_build_email_counters_ist_midnight(gcfg: GuardrailsConfig) -> None:
    founders = {"recFOUNDER0000001": make_founder()}
    # 18:29 UTC = 23:59 IST (Oct 21); 18:30 UTC = 00:00 IST (Oct 22)
    before = make_draft(sent_at=datetime(2026, 10, 21, 18, 29, tzinfo=UTC), sent_from=SENDER)
    after = make_draft(sent_at=datetime(2026, 10, 21, 18, 30, tzinfo=UTC), sent_from=SENDER)
    other = make_draft(
        founder_id="recGONE0000000001",
        sent_at=datetime(2026, 10, 21, 18, 31, tzinfo=UTC),
        sent_from="bob@two.example.com",
    )
    li = make_draft(channel=Channel.LI_NOTE, subject=None)
    now = datetime(2026, 10, 21, 19, 0, tzinfo=UTC)  # 00:30 IST Oct 22
    c = build_email_counters([before, after, other, li], founders, now, gcfg)
    assert c.day.isoformat() == "2026-10-22"
    assert dict(c.by_sending_domain) == {"send.example.com": 1, "two.example.com": 1}
    assert c.companies_emailed == frozenset({"recCOMPANY0000001", "?unknown"})


# ---------- social ----------


def _social(cfg: GuardrailsConfig, action: SocialAction = SocialAction.LI_INVITE, *,
            now: datetime = NOW, counters: SocialCounters | None = None,
            **kw: Any) -> tuple[str, ...]:  # fmt: skip
    opts: dict[str, Any] = {
        "social_enabled": True, "checkpoint_tripped": False, "suppressed": False,
    }  # fmt: skip
    opts.update(kw)
    counters = counters or SocialCounters(day=local_day(now, cfg))
    return can_social_action(action, counters, now, cfg=cfg, **opts).reasons


def test_social_happy(gcfg: GuardrailsConfig) -> None:
    assert _social(gcfg) == ()
    assert _social(gcfg, SocialAction.LI_DM, invite_accepted=True) == ()


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"social_enabled": False}, "social_disabled"),
        ({"checkpoint_tripped": True}, "checkpoint_tripped"),
        ({"suppressed": True}, "suppressed"),
    ],
)
def test_social_flags(gcfg: GuardrailsConfig, kw: dict[str, Any], reason: str) -> None:
    assert reason in _social(gcfg, **kw)


def test_social_caps_and_accept(gcfg: GuardrailsConfig) -> None:
    day = local_day(NOW, gcfg)
    assert "li_invite_cap" in _social(gcfg, counters=SocialCounters(day=day, linkedin_invites=15))
    assert "x_dm_cap" in _social(
        gcfg, SocialAction.X_DM, counters=SocialCounters(day=day, x_dms=10)
    )
    assert "dm_before_accept" in _social(gcfg, SocialAction.LI_DM)


def test_social_gap(gcfg: GuardrailsConfig) -> None:
    day = local_day(NOW, gcfg)
    recent = SocialCounters(day=day, last_action_at=NOW - timedelta(minutes=2, seconds=59))
    assert "gap_too_short" in _social(gcfg, counters=recent)
    ok = SocialCounters(day=day, last_action_at=NOW - timedelta(minutes=3))
    assert _social(gcfg, counters=ok) == ()


def test_active_hours_edges(gcfg: GuardrailsConfig) -> None:
    ist_10 = datetime(2026, 10, 21, 4, 30, tzinfo=UTC)
    ist_20 = datetime(2026, 10, 21, 14, 30, tzinfo=UTC)
    assert in_active_hours(ist_10, gcfg) is True
    assert in_active_hours(ist_10 - timedelta(seconds=1), gcfg) is False
    assert in_active_hours(ist_20, gcfg) is False
    assert "outside_active_hours" in _social(gcfg, now=ist_20)


def test_next_social_gap_bounds(gcfg: GuardrailsConfig) -> None:
    rng = random.Random(7)
    for _ in range(200):
        gap = next_social_gap(rng, gcfg).total_seconds()
        assert 180 <= gap <= 600


def test_reply_policy(gcfg: GuardrailsConfig) -> None:
    assert reply_policy("unsubscribe", gcfg) == "stop"
    assert reply_policy("not_interested", gcfg) == "stop"
    assert reply_policy("not_now", gcfg) == "pause"
    assert reply_policy("interested", gcfg) == "continue"
