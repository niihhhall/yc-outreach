"""Pure guardrail policy. Every function fails closed and reports every failed rule.

Values come from config/guardrails.yaml; bounds are enforced by the config loader.
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Final, Literal

from outreach.config import ComplianceConfig, GuardrailsConfig
from outreach.domain.enums import (
    Channel,
    Confidence,
    EmailStatus,
    ReviewStatus,
    SocialAction,
)
from outreach.domain.gate import PLACEHOLDER_PATTERNS  # shared with the gate; TBD case-sensitive
from outreach.domain.models import Draft, Founder
from outreach.domain.text import find_dashes
from outreach.errors import GuardrailError

UNKNOWN_COMPANY: Final = "?unknown"


@dataclass(frozen=True)
class EmailCounters:
    day: date  # guardrails.timezone date these counts are for
    by_sending_domain: Mapping[str, int] = field(default_factory=dict)
    companies_emailed: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SocialCounters:
    day: date
    linkedin_invites: int = 0
    x_dms: int = 0
    last_action_at: datetime | None = None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reasons: tuple[str, ...] = ()


def _aware(now: datetime) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("naive datetime; pass a timezone-aware value")


def _decide(reasons: list[str]) -> Decision:
    return Decision(allowed=not reasons, reasons=tuple(reasons))


def local_day(now: datetime, cfg: GuardrailsConfig) -> date:
    _aware(now)
    return now.astimezone(cfg.tz).date()


def sending_domain(sender_address: str) -> str:
    _, sep, domain = sender_address.strip().lower().rpartition("@")
    if not sep or not domain:
        raise ValueError("sender address has no domain")
    return domain


def is_agentmail(domain: str) -> bool:
    return domain == "agentmail.to" or domain.endswith(".agentmail.to")


def build_email_counters(
    sent_drafts: Iterable[Draft],
    founders_by_id: Mapping[str, Founder],
    now: datetime,
    cfg: GuardrailsConfig,
) -> EmailCounters:
    """Count today's (guardrails tz) sent emails by sending domain and company."""
    today = local_day(now, cfg)
    by_domain: dict[str, int] = {}
    companies: set[str] = set()
    for d in sent_drafts:
        if d.channel is not Channel.EMAIL or d.sent_at is None or not d.sent_from:
            continue
        if local_day(d.sent_at, cfg) != today:
            continue
        dom = sending_domain(d.sent_from)
        by_domain[dom] = by_domain.get(dom, 0) + 1
        founder = founders_by_id.get(d.founder_id)
        companies.add(founder.company_id if founder else UNKNOWN_COMPANY)
    return EmailCounters(
        day=today, by_sending_domain=by_domain, companies_emailed=frozenset(companies)
    )


def find_placeholders(text: str) -> list[str]:
    return [p for p in PLACEHOLDER_PATTERNS if p in text]


def compose_email_body(body: str, cfg: ComplianceConfig) -> str:
    """Exactly what the mailer sends: footer-free body + unsubscribe line + postal address."""
    return f"{body.rstrip()}\n\n{cfg.unsubscribe_text}\n{cfg.postal_address}"


def check_email_compliance(composed: str, cfg: ComplianceConfig) -> list[str]:
    reasons: list[str] = []
    if cfg.unsubscribe_text.lower() not in composed.lower():
        reasons.append("missing_unsubscribe")
    if cfg.postal_address not in composed:
        reasons.append("missing_postal_address")
    if "{{" in cfg.postal_address:
        reasons.append("postal_address_placeholder")
    return reasons


def list_unsubscribe_headers(cfg: ComplianceConfig, sender_address: str) -> dict[str, str]:
    if not cfg.list_unsubscribe:
        return {}
    return {"List-Unsubscribe": f"<mailto:{sender_address.strip()}?subject=unsubscribe>"}


def sandbox_guardrails(cfg: GuardrailsConfig) -> GuardrailsConfig:
    """Sandbox mode only: the footer carries compliance.sandbox_postal_address instead of
    the postal address. Every other value is unchanged."""
    compliance = cfg.compliance.model_copy(
        update={"postal_address": cfg.compliance.sandbox_postal_address}
    )
    return cfg.model_copy(update={"compliance": compliance})


def can_send_email(
    draft: Draft,
    founder: Founder,
    counters: EmailCounters,
    now: datetime,
    *,
    cfg: GuardrailsConfig,
    sender_address: str,
    suppressed: bool,
    sandbox: bool = False,
) -> Decision:
    """Every failed rule. `sandbox` (SandboxMailer only) skips agentmail_domain and
    domain_not_warmed; every other rule still applies."""
    _aware(now)
    reasons: list[str] = []
    # 1. right record
    if draft.channel is not Channel.EMAIL:
        reasons.append("channel_not_email")
    if founder.id is None or draft.founder_id != founder.id:
        reasons.append("founder_mismatch")
    # 2-4. approval and lifecycle
    if not draft.approved:
        reasons.append("not_approved")
    if draft.review_status in (ReviewStatus.REJECTED, ReviewStatus.CHANGES_REQUESTED):
        # Defense in depth: a tick in Airtable must not send a draft the operator turned down.
        reasons.append("review_not_cleared")
    if draft.sent_at is not None or draft.message_id:
        reasons.append("already_sent")
    elif draft.send_attempt_at is not None:
        # an earlier send may have reached the mailer: the operator must resolve it first
        reasons.append("send_attempt_unresolved")
    if draft.gate_result is None:
        reasons.append("not_gated")
    # 5-6. content
    if not (draft.subject and draft.subject.strip()):
        reasons.append("empty_subject")
    composed = compose_email_body(draft.body, cfg.compliance)
    if find_placeholders(f"{draft.subject or ''}\n{composed}"):
        reasons.append("placeholder")
    if find_dashes(f"{draft.subject or ''}\n{composed}"):
        reasons.append("dash")  # strict operator rule: no em/en dash, ever
    # 7. recipient
    if not founder.email:
        reasons.append("no_email")
    if founder.email_status is EmailStatus.INVALID:
        reasons.append("email_invalid")
    if founder.confidence is None or founder.confidence is Confidence.LOW:
        reasons.append("confidence_low")
    # 8. suppression
    if suppressed:
        reasons.append("suppressed")
    # 9-10. sending domain
    try:
        domain: str | None = sending_domain(sender_address)
    except ValueError:
        domain = None
        reasons.append("bad_sender_address")
    if domain is not None:
        if is_agentmail(domain) and not sandbox:
            reasons.append("agentmail_domain")
        if domain not in cfg.email.warmed_domains and not sandbox:
            reasons.append("domain_not_warmed")
        if counters.by_sending_domain.get(domain, 0) >= cfg.email.max_per_domain_per_day:
            reasons.append("domain_cap")
    # 11. multi-thread pacing
    if (
        cfg.email.one_founder_per_company_per_day
        and founder.company_id in counters.companies_emailed
    ):
        reasons.append("company_already_emailed_today")
    # 12. counters must be for today
    if counters.day != local_day(now, cfg):
        reasons.append("stale_counters")
    # 13. compliance footer
    reasons.extend(check_email_compliance(composed, cfg.compliance))
    return _decide(reasons)


def require_send_email(
    draft: Draft,
    founder: Founder,
    counters: EmailCounters,
    now: datetime,
    *,
    cfg: GuardrailsConfig,
    sender_address: str,
    suppressed: bool,
    sandbox: bool = False,
) -> None:
    decision = can_send_email(
        draft, founder, counters, now, cfg=cfg, sender_address=sender_address,
        suppressed=suppressed, sandbox=sandbox,
    )  # fmt: skip
    if not decision.allowed:
        raise GuardrailError(decision.reasons)


def _parse_hhmm(value: str) -> time:
    h, m = value.split(":")
    return time(int(h), int(m))


def in_active_hours(now: datetime, cfg: GuardrailsConfig) -> bool:
    """start <= local time < end, in guardrails.timezone."""
    _aware(now)
    local = now.astimezone(cfg.tz).time()
    start, end = (_parse_hhmm(t) for t in cfg.social.active_hours)
    return start <= local < end


def next_social_gap(rng: random.Random, cfg: GuardrailsConfig) -> timedelta:
    """Uniform gap in [a, b] minutes. Production passes random.SystemRandom()."""
    a, b = cfg.social.gap_minutes
    return timedelta(seconds=rng.uniform(a * 60, b * 60))


def can_social_action(
    action: SocialAction,
    counters: SocialCounters,
    now: datetime,
    *,
    cfg: GuardrailsConfig,
    social_enabled: bool,
    checkpoint_tripped: bool,
    suppressed: bool,
    invite_accepted: bool = False,
) -> Decision:
    _aware(now)
    reasons: list[str] = []
    if not social_enabled:
        reasons.append("social_disabled")
    if checkpoint_tripped:
        reasons.append("checkpoint_tripped")
    if suppressed:
        reasons.append("suppressed")
    if not in_active_hours(now, cfg):
        reasons.append("outside_active_hours")
    if (
        action is SocialAction.LI_INVITE
        and counters.linkedin_invites >= cfg.linkedin.max_invites_per_day
    ):
        reasons.append("li_invite_cap")
    if action is SocialAction.X_DM and counters.x_dms >= cfg.x.max_dms_per_day:
        reasons.append("x_dm_cap")
    if action is SocialAction.LI_DM and not invite_accepted:
        reasons.append("dm_before_accept")
    if counters.last_action_at is not None:
        _aware(counters.last_action_at)
        if now - counters.last_action_at < timedelta(minutes=cfg.social.gap_minutes[0]):
            reasons.append("gap_too_short")
    if counters.day != local_day(now, cfg):
        reasons.append("stale_counters")
    return _decide(reasons)


def reply_policy(reply_class: str, cfg: GuardrailsConfig) -> Literal["stop", "pause", "continue"]:
    if reply_class in cfg.stop_contact_on_reply:
        return "stop"
    if reply_class in cfg.pause_on_reply:
        return "pause"
    return "continue"
