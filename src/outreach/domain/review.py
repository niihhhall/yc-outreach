"""Operator review of one draft (Slack Approve / Reject): pure rules, no I/O.

The Slack button value is `<company_id>|<draft_id>|<content_hash>`. The hash covers channel,
subject and body, so a button for text that changed afterwards is refused (stale).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from outreach.domain.enums import GateResult, ReviewStatus
from outreach.domain.models import Draft, Founder

RECORD_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
HASH_PATTERN: Final = re.compile(r"^[0-9a-f]{12}$")
HASH_LENGTH: Final = 12
GATED: Final = (GateResult.PASS, GateResult.HUMAN)


@dataclass(frozen=True)
class DraftRef:
    company_id: str
    draft_id: str
    content_hash: str


def content_hash(draft: Draft) -> str:
    """First 12 hex chars of sha256 over channel, subject and body."""
    raw = json.dumps([draft.channel.value, draft.subject, draft.body], ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:HASH_LENGTH]


def draft_value(company_id: str, draft_id: str, digest: str) -> str:
    return f"{company_id}|{draft_id}|{digest}"


def parse_draft_value(value: object) -> DraftRef | None:
    """The three ids of a button value, or None when anything is malformed."""
    if not isinstance(value, str):
        return None
    parts = value.split("|")
    if len(parts) != 3:
        return None
    company_id, draft_id, digest = parts
    if not RECORD_ID.match(company_id) or not RECORD_ID.match(draft_id):
        return None
    if not HASH_PATTERN.match(digest):
        return None
    return DraftRef(company_id, draft_id, digest)


def _is_sent(draft: Draft) -> bool:
    return draft.sent_at is not None or draft.send_attempt_at is not None


def needs_review(draft: Draft, *, suppressed: bool) -> bool:
    """Unsent, gated (pass or human), not yet reviewed, founder not suppressed."""
    return (
        not suppressed
        and not _is_sent(draft)
        and draft.gate_result in GATED
        and draft.review_status in (None, ReviewStatus.PENDING)
    )


def refusal(
    draft: Draft | None,
    founder: Founder | None,
    ref: DraftRef,
    *,
    suppressed: bool,
    reject: bool = False,
) -> str | None:
    """A reason code when the click must be refused, else None. Shared by Approve and Reject."""
    if draft is None or founder is None:
        return "missing"
    if founder.company_id != ref.company_id:
        return "wrong_company"
    if _is_sent(draft):
        return "sent"
    if suppressed:
        return "suppressed"
    if draft.gate_result not in GATED:
        return "ungated"
    if draft.review_status is ReviewStatus.REJECTED:
        return "rejected"
    if draft.review_status is ReviewStatus.CHANGES_REQUESTED:
        return "changes_requested"
    if not hmac.compare_digest(content_hash(draft), ref.content_hash):
        return "stale"
    if reject and draft.review_status is ReviewStatus.APPROVED:
        return "already_reviewed"
    return None


def _changed(draft: Draft, **changes: object) -> Draft:
    return Draft.model_validate({**draft.model_dump(), **changes})


def approved_update(draft: Draft, user_id: str, at: datetime) -> Draft:
    return _changed(draft, approved=True, review_status=ReviewStatus.APPROVED,
                    reviewed_by=user_id, reviewed_at=at)  # fmt: skip


def rejected_update(draft: Draft, user_id: str, at: datetime, reason: str) -> Draft:
    return _changed(draft, approved=False, review_status=ReviewStatus.REJECTED,
                    review_note=reason.strip(), reviewed_by=user_id, reviewed_at=at)  # fmt: skip
