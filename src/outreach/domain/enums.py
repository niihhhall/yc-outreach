"""Domain enums. Values equal the Airtable single-select option names."""

from __future__ import annotations

from enum import StrEnum


class Stage(StrEnum):
    INTAKE = "intake"
    RESEARCH = "research"
    EMAIL_FIND = "email_find"
    VERIFY = "verify"
    BRIEF = "brief"
    PLAN = "plan"
    DRAFT = "draft"
    GATE = "gate"
    SEND = "send"
    TRIAGE = "triage"


class Channel(StrEnum):
    EMAIL = "email"
    LI_NOTE = "li_note"
    LI_DM = "li_dm"
    X_DM = "x_dm"


class EmailSource(StrEnum):
    PUBLISHED = "published"
    PATTERN = "pattern"
    FINDER = "finder"
    GUESS = "guess"


class EmailStatus(StrEnum):
    VALID = "valid"
    INVALID = "invalid"
    CATCH_ALL = "catch_all"
    UNKNOWN = "unknown"


class Confidence(StrEnum):
    CONFIRMED = "confirmed"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class GateResult(StrEnum):
    PASS = "pass"  # noqa: S105 - enum value, not a password
    HUMAN = "human"
    UNCHECKED = "unchecked"


class ReviewStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    REJECTED = "rejected"


class RunStatus(StrEnum):
    """One stage run (Airtable `runs.status`)."""

    OK = "ok"
    SKIPPED = "skipped"
    FAILED = "failed"


class EventType(StrEnum):
    REPLY = "reply"
    BOUNCE = "bounce"
    ACCEPT = "accept"
    CHECKPOINT = "checkpoint"
    ERROR = "error"


class SuppressionReason(StrEnum):
    UNSUBSCRIBE = "unsubscribe"
    NOT_INTERESTED = "not_interested"
    BOUNCE = "bounce"
    MANUAL = "manual"


class ModelRole(StrEnum):
    BRAIN_FAST = "brain-fast"
    BRAIN_CHEAP = "brain-cheap"
    BRAIN_VISION = "brain-vision"
    BRAIN_WRITER = "brain-writer"


class RecordKind(StrEnum):
    """Record types that carry a `stage` field."""

    COMPANY = "company"
    FOUNDER = "founder"


class FactKind(StrEnum):
    PRODUCT = "product"
    ICP = "icp"
    GTM = "gtm"
    PRICING = "pricing"
    STAGE = "stage"  # batch, team size, founding year
    SIGNAL = "signal"  # hiring, launch, funding, news
    OTHER = "other"


class SocialAction(StrEnum):
    LI_INVITE = "li_invite"
    LI_DM = "li_dm"
    X_DM = "x_dm"
