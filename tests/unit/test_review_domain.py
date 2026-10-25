"""Pure review rules: content hash, button value, who needs review, click refusals."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from outreach.domain import Channel, Draft, GateResult, ReviewStatus
from outreach.domain.review import (
    approved_update,
    content_hash,
    draft_value,
    needs_review,
    parse_draft_value,
    refusal,
    rejected_update,
)
from tests.conftest import make_draft, make_founder

NOW = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)
CO = "recCOMPANY0000001"


def draft(**kw: object) -> Draft:
    base: dict[str, object] = {"approved": False}
    base.update(kw)
    return make_draft(**base)


def ref_for(d: Draft, company: str = CO) -> object:
    assert d.id is not None
    return parse_draft_value(draft_value(company, d.id, content_hash(d)))


def test_content_hash_is_stable_short_hex_and_tracks_content() -> None:
    d = draft()
    h = content_hash(d)
    assert h == content_hash(draft())
    assert len(h) == 12
    assert int(h, 16) >= 0
    assert content_hash(draft(body="other")) != h
    assert content_hash(draft(subject="other")) != h
    assert content_hash(draft(channel=Channel.LI_DM, subject=None)) != h


def test_parse_draft_value_roundtrip_and_rejections() -> None:
    ref = parse_draft_value(f"{CO}|recDRAFT000000001|abcdef012345")
    assert ref is not None
    assert (ref.company_id, ref.draft_id, ref.content_hash) == (CO, "recDRAFT000000001",
                                                                 "abcdef012345")  # fmt: skip
    for bad in (
        None, 5, "", "a|b", f"{CO}|rec1|abcdef012345|x", f"{CO}|rec 1|abcdef012345",
        f"{CO}|rec1|ABCDEF012345", f"{CO}|rec1|abcdef01234", f"{CO}|rec1|zzzzzzzzzzzz",
        "|rec1|abcdef012345",
    ):  # fmt: skip
        assert parse_draft_value(bad) is None


def test_needs_review_rules() -> None:
    assert needs_review(draft(), suppressed=False)
    assert needs_review(draft(gate_result=GateResult.HUMAN), suppressed=False)
    assert needs_review(draft(review_status=ReviewStatus.PENDING), suppressed=False)
    assert not needs_review(draft(), suppressed=True)
    assert not needs_review(draft(gate_result=None), suppressed=False)
    assert not needs_review(draft(gate_result=GateResult.UNCHECKED), suppressed=False)
    assert not needs_review(draft(sent_at=NOW, sent_from="a@b.co"), suppressed=False)
    for status in (ReviewStatus.APPROVED, ReviewStatus.REJECTED, ReviewStatus.CHANGES_REQUESTED):
        d = draft(review_status=status, review_note="x", reviewed_by="U1AAA", reviewed_at=NOW,
                  approved=status is ReviewStatus.APPROVED)  # fmt: skip
        assert not needs_review(d, suppressed=False)


def test_refusal_codes() -> None:
    d = draft()
    f = make_founder()
    ref = ref_for(d)
    assert refusal(d, f, ref, suppressed=False) is None  # type: ignore[arg-type]
    assert refusal(None, f, ref, suppressed=False) == "missing"  # type: ignore[arg-type]
    assert refusal(d, None, ref, suppressed=False) == "missing"  # type: ignore[arg-type]
    other = make_founder(company_id="recOTHER000000001")
    assert refusal(d, other, ref, suppressed=False) == "wrong_company"  # type: ignore[arg-type]
    sent = draft(sent_at=NOW, sent_from="a@b.co")
    assert refusal(sent, f, ref, suppressed=False) == "sent"  # type: ignore[arg-type]
    assert refusal(d, f, ref, suppressed=True) == "suppressed"  # type: ignore[arg-type]
    assert refusal(draft(gate_result=None), f, ref, suppressed=False) == "ungated"  # type: ignore[arg-type]
    unchecked = draft(gate_result=GateResult.UNCHECKED)
    assert refusal(unchecked, f, ref, suppressed=False) == "ungated"  # type: ignore[arg-type]
    rej = rejected_update(d, "U1AAA", NOW, "no")
    assert refusal(rej, f, ref, suppressed=False) == "rejected"  # type: ignore[arg-type]
    stale = draft(body="changed after the message was posted")
    assert refusal(stale, f, ref, suppressed=False) == "stale"  # type: ignore[arg-type]


def test_refusal_changes_requested() -> None:
    d = draft(review_status=ReviewStatus.CHANGES_REQUESTED, review_note="n",
              reviewed_by="U1AAA", reviewed_at=NOW)  # fmt: skip
    assert refusal(d, make_founder(), ref_for(d), suppressed=False) == "changes_requested"  # type: ignore[arg-type]


def test_reject_refuses_an_approved_draft() -> None:
    d = approved_update(draft(), "U1AAA", NOW)
    ref = ref_for(d)
    assert refusal(d, make_founder(), ref, suppressed=False) is None  # type: ignore[arg-type]
    assert (refusal(d, make_founder(), ref, suppressed=False,  # type: ignore[arg-type]
                    reject=True) == "already_reviewed")  # fmt: skip


def test_updates_are_valid_and_keep_the_round() -> None:
    d = draft(review_round=2)
    a = approved_update(d, "U1AAA", NOW)
    assert (a.approved, a.review_status, a.reviewed_by, a.reviewed_at, a.review_round) == (
        True, ReviewStatus.APPROVED, "U1AAA", NOW, 2)  # fmt: skip
    r = rejected_update(d, "U1AAA", NOW, "  too pushy \n")
    assert (r.approved, r.review_status, r.review_note, r.review_round) == (
        False, ReviewStatus.REJECTED, "too pushy", 2)  # fmt: skip
    rr = rejected_update(make_draft(approved=True), "U1AAA", NOW, "x")
    assert rr.approved is False
    with pytest.raises(ValidationError):
        rejected_update(d, "U1AAA", NOW, "   ")
