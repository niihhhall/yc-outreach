"""Domain records. Field names equal Airtable field names (except Event.reply_class <-> `class`)."""

from __future__ import annotations

import contextlib
from collections.abc import Iterable
from typing import Any, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from outreach.domain.enums import (
    Channel,
    Confidence,
    EmailSource,
    EmailStatus,
    EventType,
    FactKind,
    GateResult,
    ReviewStatus,
    RunStatus,
    Stage,
    SuppressionReason,
)
from outreach.domain.stages import (
    identity_sha256,
    normalize_email,
    normalize_linkedin,
    normalize_x,
)

YC_URL_PATTERN = r"^https://www\.ycombinator\.com/companies/[a-z0-9-]+$"
SHA256_PATTERN = r"^[0-9a-f]{64}$"


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    id: str | None = None  # Airtable record id (rec...), None before create


class Fact(BaseModel):
    """One sourced fact about a company. Briefs and drafts may only use these."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^f[0-9]{1,2}$")  # f1..f8, cited by brief/draft
    kind: FactKind
    text: str = Field(min_length=1, max_length=400)
    source_url: str = Field(pattern=r"^https://")


class Company(Record):
    name: str = Field(min_length=1, max_length=200)
    yc_url: str = Field(pattern=YC_URL_PATTERN)
    website: str | None = None
    batch: str | None = None
    summary: str | None = None
    brief: str | None = None
    founder_count: int | None = Field(default=None, ge=0)
    stage: Stage | None = None
    cost_usd: float = Field(default=0.0, ge=0.0)
    facts: list[Fact] = Field(default_factory=list, max_length=8)  # Airtable: JSON in long text
    gift_url: str | None = None  # work done for this company (operator, optional)


def _check_email(value: str) -> str:
    email = normalize_email(value)
    local, sep, domain = email.partition("@")
    if not sep or not local or not domain or "@" in domain or " " in email:
        raise ValueError("invalid email address")
    return email


class Founder(Record):
    company_id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=200)
    title: str | None = None
    linkedin_url: str | None = None
    x_handle: str | None = None
    email: str | None = None
    email_source: EmailSource | None = None
    email_status: EmailStatus | None = None
    confidence: Confidence | None = None
    pitch_rank: int | None = Field(default=None, ge=1)
    stage: Stage | None = None
    # Operator overrides (Airtable). Empty = use the company / role playbook.
    offer: str | None = None
    proof: str | None = None
    gift_url: str | None = None

    @field_validator("email")
    @classmethod
    def _email(cls, value: str | None) -> str | None:
        return None if value is None else _check_email(value)


class Draft(Record):
    founder_id: str = Field(min_length=1)
    channel: Channel
    subject: str | None = None  # email only
    body: str  # footer-free; compose_email_body() adds the compliance footer
    gate_result: GateResult | None = None
    approved: bool = False
    sent_at: AwareDatetime | None = None
    sent_from: str | None = None  # sender address that sent it
    message_id: str | None = None
    gate_notes: str | None = None  # failed gate checks, for the operator (Airtable long text)
    copy_source: str | None = None  # where offer/proof/gift came from, e.g. "offer:role:ceo"
    # Durable claim written BEFORE the mailer is called. send_attempt_at set and sent_at None
    # = unresolved: never sent automatically again until the operator resolves it.
    send_key: str | None = None  # idempotency key `record_id:send`
    send_attempt_at: AwareDatetime | None = None
    # Operator review (Slack). reviewed_by is a Slack member id and is never logged.
    review_status: ReviewStatus | None = None
    review_note: str | None = Field(default=None, max_length=2000)
    reviewed_by: str | None = Field(default=None, max_length=64)
    reviewed_at: AwareDatetime | None = None
    review_round: int = Field(default=0, ge=0, le=20)

    @model_validator(mode="after")
    def _rules(self) -> Self:
        if self.subject is not None and self.channel is not Channel.EMAIL:
            raise ValueError("subject is only allowed on email drafts")
        if self.sent_at is not None and not self.sent_from:
            raise ValueError("sent_at requires sent_from")
        self._review_rules()
        return self

    def _review_rules(self) -> None:
        status = self.review_status
        if status is None or status is ReviewStatus.PENDING:
            return
        if not self.reviewed_by:
            raise ValueError("a review decision requires reviewed_by")
        if self.reviewed_at is None:
            raise ValueError("a review decision requires reviewed_at")
        if status is ReviewStatus.APPROVED:
            if not self.approved:
                raise ValueError("approved must be true when approved")
            return
        if not (self.review_note or "").strip():
            raise ValueError(f"review_note is required when {status.value}")
        if self.approved:
            raise ValueError(f"approved must be false when {status.value}")


class RunRecord(Record):
    """One stage run (Airtable `runs`, MARKEYE-91). Ids and short codes only: never names,
    emails or message text (`domain.runs.short_reason` cleans the reason)."""

    run_key: str = Field(min_length=1, max_length=200)  # record_id:stage:time
    stage: str = Field(min_length=1, max_length=40)
    company_id: str | None = None
    founder_id: str | None = None
    status: RunStatus
    error_class: str | None = Field(default=None, max_length=80)
    reason: str | None = Field(default=None, max_length=200)  # = domain.runs.REASON_MAX
    attempts: int = Field(default=1, ge=1)
    duration_ms: int = Field(default=0, ge=0)
    workflow_id: str | None = None
    at: AwareDatetime


class Event(Record):
    founder_id: str | None = None
    type: EventType
    reply_class: str | None = None  # Airtable field `class`
    payload_ref: str | None = None
    sent_message_id: str | None = None  # our outbound message id this event belongs to
    at: AwareDatetime


class Suppression(Record):
    """Opt-out that outlives founder records. Stores pseudonymized identifiers only."""

    email_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)
    linkedin_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)
    x_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)
    founder_id: str | None = None
    reason: SuppressionReason
    at: AwareDatetime

    @model_validator(mode="after")
    def _one_identifier(self) -> Self:
        if not (self.email_sha256 or self.linkedin_sha256 or self.x_sha256 or self.founder_id):
            raise ValueError("suppression needs at least one identifier")
        return self


class StageResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    cost: float = Field(default=0.0, ge=0.0)  # USD
    error: str | None = None

    @model_validator(mode="after")
    def _error_on_fail(self) -> Self:
        if not self.ok and not self.error:
            raise ValueError("a failed StageResult needs an error")
        return self


def identity_hashes(
    *, email: str | None = None, linkedin_url: str | None = None, x_handle: str | None = None
) -> dict[str, str]:
    """Hash every identifier that normalizes; ones that fail normalization are skipped."""
    out: dict[str, str] = {}
    candidates = (
        ("email_sha256", email, _check_email),
        ("linkedin_sha256", linkedin_url, normalize_linkedin),
        ("x_sha256", x_handle, normalize_x),
    )
    for key, value, normalize in candidates:
        if value:
            with contextlib.suppress(ValueError):
                out[key] = identity_sha256(normalize(value))
    return out


def matches_suppression(
    suppressions: Iterable[Suppression],
    *,
    email: str | None,
    founder_id: str | None,
    linkedin_url: str | None = None,
    x_handle: str | None = None,
) -> bool:
    """Same rule as Store.is_suppressed, over suppressions already read (batch checks)."""
    hashes = identity_hashes(email=email, linkedin_url=linkedin_url, x_handle=x_handle)
    for s in suppressions:
        if founder_id and s.founder_id == founder_id:
            return True
        if any(getattr(s, key) == value for key, value in hashes.items()):
            return True
    return False


def suppression_for(founder: Founder, reason: SuppressionReason, at: AwareDatetime) -> Suppression:
    """Suppression that records every identity of `founder` at once."""
    hashes = identity_hashes(
        email=founder.email, linkedin_url=founder.linkedin_url, x_handle=founder.x_handle
    )
    return Suppression(founder_id=founder.id, reason=reason, at=at, **hashes)
