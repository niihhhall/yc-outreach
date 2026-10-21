"""Domain layer: enums, records and pure helpers. Imports only stdlib and pydantic."""

from outreach.domain.enums import (
    Channel,
    Confidence,
    EmailSource,
    EmailStatus,
    EventType,
    GateResult,
    ModelRole,
    RecordKind,
    SocialAction,
    Stage,
    SuppressionReason,
)
from outreach.domain.models import (
    Company,
    Draft,
    Event,
    Founder,
    StageResult,
    Suppression,
    identity_hashes,
    suppression_for,
)

__all__ = [
    "Channel",
    "Company",
    "Confidence",
    "Draft",
    "EmailSource",
    "EmailStatus",
    "Event",
    "EventType",
    "Founder",
    "GateResult",
    "ModelRole",
    "RecordKind",
    "SocialAction",
    "Stage",
    "StageResult",
    "Suppression",
    "SuppressionReason",
    "identity_hashes",
    "suppression_for",
]
