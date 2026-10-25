"""Operator review of one draft (Slack Approve / Reject): pure rules, no I/O.

The Slack button value is `<company_id>|<draft_id>|<content_hash>`. The hash covers channel,
subject, body and the gate line, so a button for text or gate codes that changed afterwards is
refused (stale).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from outreach.domain.enums import Channel, GateResult, ReviewStatus
from outreach.domain.models import Draft, Founder

RECORD_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
HASH_PATTERN: Final = re.compile(r"^[0-9a-f]{12}$")
HASH_LENGTH: Final = 12
GATED: Final = (GateResult.PASS, GateResult.HUMAN)
MAX_CHANGE_ROUNDS: Final = 3  # change rounds redrafted per draft; then the human queue
REVISE_FAILED: Final = "revise_failed"  # gate_notes marker: the last redraft failed
# Gate codes that void an approval when the re-check before sending finds them new: claims,
# numbers, caps, subject, placeholders, dashes and banned phrases. Quality-only codes
# (no_fact, cta_count, cta_not_last) do not: the operator read and approved the text.
RECHECK_BLOCKING: Final = frozenset(
    {"unsupported_claim", "invented_number", "placeholder", "dash", "over_cap", "no_subject",
     "banned_phrase"}
)  # fmt: skip
ReviewAction = Literal["approve", "reject", "changes", "redraft", "retry"]


@dataclass(frozen=True)
class DraftRef:
    company_id: str
    draft_id: str
    content_hash: str


def content_hash(draft: Draft) -> str:
    """First 12 hex chars of sha256 over channel, subject, body and the gate line (result and
    notes): the gate line is part of what the operator approves in Slack."""
    gate = draft.gate_result.value if draft.gate_result is not None else None
    raw = json.dumps([draft.channel.value, draft.subject, draft.body, gate, draft.gate_notes],
                     ensure_ascii=True)  # fmt: skip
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


def is_sent(draft: Draft) -> bool:
    """Sent, or an unresolved send claim (send_attempt_at without sent_at)."""
    return draft.sent_at is not None or draft.send_attempt_at is not None


def needs_review(draft: Draft, *, suppressed: bool) -> bool:
    """Unsent, gated (pass or human), not yet reviewed, founder not suppressed."""
    return (
        not suppressed
        and not is_sent(draft)
        and draft.gate_result in GATED
        and draft.review_status in (None, ReviewStatus.PENDING)
    )


def _status_refusal(draft: Draft, action: ReviewAction) -> str | None:
    """The refusal of the click mode for the draft's review status (None: allowed)."""
    status = draft.review_status
    if action == "retry":
        ok = status is ReviewStatus.CHANGES_REQUESTED and draft.review_round < MAX_CHANGE_ROUNDS
        return None if ok else "nothing_to_retry"
    if action == "redraft":
        if status is ReviewStatus.CHANGES_REQUESTED:
            return "changes_requested"
        if status is ReviewStatus.APPROVED:
            return "already_reviewed"
        if status is not ReviewStatus.REJECTED:
            return "not_rejected"
        return "round_limit" if draft.review_round >= MAX_CHANGE_ROUNDS else None
    if status is ReviewStatus.REJECTED:
        return "rejected"
    if status is ReviewStatus.CHANGES_REQUESTED:
        return "changes_requested"
    if action == "changes" and status is ReviewStatus.APPROVED:
        return "already_reviewed"
    return None


def refusal(
    draft: Draft | None,
    founder: Founder | None,
    ref: DraftRef,
    *,
    suppressed: bool,
    action: ReviewAction = "approve",
) -> str | None:
    """A reason code when the click must be refused, else None. Shared by every review click:
    Approve, Reject, Request changes, Redraft with a note and Retry redraft."""
    if draft is None or founder is None:
        return "missing"
    if founder.company_id != ref.company_id:
        return "wrong_company"
    if is_sent(draft):
        return "sent"
    if suppressed:
        return "suppressed"
    if draft.gate_result not in GATED:
        return "ungated"
    code = _status_refusal(draft, action)
    if code is not None:
        return code
    if not hmac.compare_digest(content_hash(draft), ref.content_hash):
        return "stale"
    if action == "reject" and draft.review_status is ReviewStatus.APPROVED:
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


def changes_requested_update(draft: Draft, user_id: str, at: datetime, note: str) -> Draft:
    """The operator asked for changes: the note is stored, approval stays false."""
    return _changed(draft, approved=False, review_status=ReviewStatus.CHANGES_REQUESTED,
                    review_note=note.strip(), reviewed_by=user_id, reviewed_at=at)  # fmt: skip


def revised_update(draft: Draft, subject: str | None, body: str) -> Draft:
    """The redraft of one change round: new text, round + 1, back to pending review.
    A subject is applied only to an email draft and only when it is not empty. The gate
    fields are cleared; the gate sets them again on the same write."""
    new_subject = draft.subject
    if draft.channel is Channel.EMAIL and subject and subject.strip():
        new_subject = subject.strip()
    return _changed(draft, subject=new_subject, body=body, review_round=draft.review_round + 1,
                    review_status=ReviewStatus.PENDING, review_note=None, reviewed_by=None,
                    reviewed_at=None, approved=False, gate_result=None,
                    gate_notes=None)  # fmt: skip


def retry_update(draft: Draft) -> Draft:
    """A new redraft attempt: the revise_failed marker is removed, everything else stays."""
    notes = ", ".join(x for x in gate_codes(draft) if x != REVISE_FAILED)
    return _changed(draft, gate_notes=notes or None)


def revise_failed_text(company_id: str, draft_id: str) -> str:
    """The Slack Redraft failed message: ids only, no draft text."""
    return (f"Redraft failed for draft {draft_id} (company {company_id}). It is in the human "
            "queue: retry, or edit it in Airtable.")  # fmt: skip


def in_human_queue(draft: Draft) -> bool:
    """Changes requested and no redraft will come: the round limit, or a failed redraft."""
    return draft.review_status is ReviewStatus.CHANGES_REQUESTED and (
        draft.review_round >= MAX_CHANGE_ROUNDS or REVISE_FAILED in (draft.gate_notes or "")
    )


def gate_codes(draft: Draft) -> list[str]:
    """The codes and markers in gate_notes, in order."""
    return [x.strip() for x in (draft.gate_notes or "").split(",") if x.strip()]


def recheck_update(draft: Draft, reasons: Iterable[str]) -> Draft:
    """An approval voided by the re-check before sending: human gate with the old and the new
    codes, not approved, review status cleared (so it is under review again). The note and
    the round stay."""
    notes = ", ".join(dict.fromkeys([*gate_codes(draft), *reasons]))
    return _changed(draft, gate_result=GateResult.HUMAN, gate_notes=notes or None,
                    approved=False, review_status=None, reviewed_by=None,
                    reviewed_at=None)  # fmt: skip


def founder_readiness(
    drafts: Iterable[Draft], *, suppressed: bool, email_expected: bool
) -> tuple[str, str]:
    """(state, rule) of one founder from its email drafts: `ready` (an approved email draft),
    `waiting` (still under review) or `closed` (nothing will be sent or reviewed). The rules
    apply in order; a rule matches when any unsent email draft matches it."""
    emails = [d for d in drafts if d.channel is Channel.EMAIL]
    if suppressed:
        return "closed", "suppressed"
    if any(is_sent(d) for d in emails):
        return "closed", "sent"
    if not email_expected:
        return "closed", "no_email_channel"
    unsent = [d for d in emails if not is_sent(d)]
    if not unsent:
        return "waiting", "no_draft"
    open_status = (None, ReviewStatus.PENDING, ReviewStatus.APPROVED)
    if any(d.approved is True and d.review_status in open_status for d in unsent):
        return "ready", "approved"
    if any(d.review_status is ReviewStatus.REJECTED and d.review_round >= MAX_CHANGE_ROUNDS
           for d in unsent):  # fmt: skip
        return "closed", "rejected_final"
    if any(d.gate_result not in GATED and d.review_status in (None, ReviewStatus.PENDING)
           for d in unsent):  # fmt: skip
        return "closed", "not_posted"
    return "waiting", "in_review"
