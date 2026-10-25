"""Pure review rules: content hash, button value, who needs review, click refusals."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from outreach.domain import Channel, Draft, GateResult, ReviewStatus
from outreach.domain.review import (
    MAX_CHANGE_ROUNDS,
    RECHECK_BLOCKING,
    approved_update,
    changes_requested_update,
    content_hash,
    draft_value,
    founder_readiness,
    in_human_queue,
    is_sent,
    needs_review,
    parse_draft_value,
    recheck_update,
    refusal,
    rejected_update,
    revised_update,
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


def test_content_hash_changes_with_gate_line() -> None:
    human = GateResult.HUMAN
    d = draft(gate_result=human, gate_notes="no_fact")
    assert content_hash(d) != content_hash(draft(gate_result=human, gate_notes="no_fact, dash"))
    assert content_hash(d) != content_hash(draft(gate_result=GateResult.PASS, gate_notes="no_fact"))
    assert content_hash(d) == content_hash(draft(gate_result=human, gate_notes="no_fact"))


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
                    action="reject") == "already_reviewed")  # fmt: skip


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


# ---------- slice C: change rounds, human queue, readiness, re-check ----------


def changes(**kw: object) -> Draft:
    base: dict[str, object] = {"review_status": ReviewStatus.CHANGES_REQUESTED,
                               "review_note": "shorter please", "reviewed_by": "U1AAA",
                               "reviewed_at": NOW}  # fmt: skip
    base.update(kw)
    return draft(**base)


def rejected(**kw: object) -> Draft:
    return changes(review_status=ReviewStatus.REJECTED, **kw)


def test_changes_requested_update_rules() -> None:
    d = approved_update(draft(review_round=1), "U1AAA", NOW)
    c = changes_requested_update(d, "U2BBB", NOW, "  make it shorter \n")
    assert (c.review_status, c.review_note, c.reviewed_by, c.reviewed_at, c.approved) == (
        ReviewStatus.CHANGES_REQUESTED, "make it shorter", "U2BBB", NOW, False)  # fmt: skip
    assert c.review_round == 1
    with pytest.raises(ValidationError):
        changes_requested_update(d, "U2BBB", NOW, "   ")


def test_revised_update_rules() -> None:
    c = changes(review_round=1, gate_result=GateResult.HUMAN, gate_notes="no_fact")
    r = revised_update(c, "New subject", "New body")
    assert (r.subject, r.body, r.review_round) == ("New subject", "New body", 2)
    assert (r.review_status, r.review_note, r.reviewed_by, r.reviewed_at) == (
        ReviewStatus.PENDING, None, None, None)  # fmt: skip
    assert (r.approved, r.gate_result, r.gate_notes) == (False, None, None)
    assert revised_update(c, "", "Body").subject == c.subject  # empty subject keeps the old one
    assert revised_update(c, None, "Body").subject == c.subject
    dm = changes(channel=Channel.LI_DM, subject=None)
    assert revised_update(dm, "A subject the LLM made up", "Body").subject is None


def test_in_human_queue() -> None:
    assert in_human_queue(changes(review_round=MAX_CHANGE_ROUNDS))
    assert in_human_queue(changes(review_round=1, gate_notes="unsupported_claim, revise_failed"))
    assert not in_human_queue(changes(review_round=2))
    assert not in_human_queue(draft(review_round=3))
    assert not in_human_queue(rejected(review_round=3))
    assert MAX_CHANGE_ROUNDS == 3


def test_is_sent() -> None:
    assert is_sent(draft(sent_at=NOW, sent_from="a@b.co"))
    assert is_sent(draft(send_attempt_at=NOW))
    assert not is_sent(draft())


def _code(d: Draft, action: str, **kw: object) -> str | None:
    f = make_founder()
    ref = kw.pop("ref", None) or ref_for(d)
    return refusal(d, f, ref, suppressed=False, action=action)  # type: ignore[arg-type]


def test_refusal_changes_mode() -> None:
    assert _code(draft(), "changes") is None
    assert _code(draft(review_status=ReviewStatus.PENDING), "changes") is None
    assert _code(rejected(), "changes") == "rejected"
    assert _code(changes(), "changes") == "changes_requested"
    assert _code(approved_update(draft(), "U1AAA", NOW), "changes") == "already_reviewed"
    assert _code(draft(review_round=3), "changes") is None  # the submit sends it to the queue
    assert _code(draft(), "changes", ref=ref_for(draft(body="other"))) == "stale"
    assert _code(draft(), "changes", ref=ref_for(draft(), "recOTHER000000001")) == (
        "wrong_company")  # fmt: skip


def test_refusal_redraft_mode() -> None:
    assert _code(rejected(), "redraft") is None
    assert _code(rejected(review_round=2), "redraft") is None
    assert _code(rejected(review_round=3), "redraft") == "round_limit"
    assert _code(draft(), "redraft") == "not_rejected"
    assert _code(draft(review_status=ReviewStatus.PENDING), "redraft") == "not_rejected"
    assert _code(changes(), "redraft") == "changes_requested"
    assert _code(approved_update(draft(), "U1AAA", NOW), "redraft") == "already_reviewed"
    r = rejected()
    assert _code(r, "redraft", ref=ref_for(rejected(body="other"))) == "stale"


def test_refusal_retry_mode() -> None:
    assert _code(changes(), "retry") is None
    assert _code(changes(review_round=2), "retry") is None
    assert _code(changes(review_round=3), "retry") == "nothing_to_retry"
    for d in (draft(), rejected(), approved_update(draft(), "U1AAA", NOW)):
        assert _code(d, "retry") == "nothing_to_retry"
    assert _code(changes(), "retry", ref=ref_for(changes(body="other"))) == "stale"


def test_refusal_approve_and_reject_modes_unchanged() -> None:
    a = approved_update(draft(), "U1AAA", NOW)
    assert _code(a, "approve") is None
    assert _code(a, "reject") == "already_reviewed"
    assert _code(rejected(), "approve") == "rejected"
    assert _code(changes(), "reject") == "changes_requested"


def test_every_refusal_code_has_a_note() -> None:
    from outreach.web.slack_review import NOTES

    codes = {"missing", "wrong_company", "sent", "suppressed", "ungated", "rejected",
             "changes_requested", "stale", "already_reviewed", "not_rejected", "round_limit",
             "nothing_to_retry"}  # fmt: skip
    assert codes <= NOTES.keys()
    assert "approved" in NOTES["already_reviewed"]
    assert "rejected" in NOTES["rejected"]


def test_recheck_update_rules() -> None:
    d = approved_update(draft(gate_result=GateResult.HUMAN, gate_notes="no_fact, revise_failed",
                              review_note=None, review_round=2), "U1AAA", NOW)  # fmt: skip
    v = recheck_update(d, ("no_fact", "invented_number", "unsupported_claim", "invented_number"))
    assert v.gate_result is GateResult.HUMAN
    assert v.gate_notes == "no_fact, revise_failed, invented_number, unsupported_claim"
    assert (v.approved, v.review_status, v.reviewed_by, v.reviewed_at) == (
        False, None, None, None)  # fmt: skip
    assert v.review_round == 2
    assert needs_review(v, suppressed=False)
    assert "invented_number" in RECHECK_BLOCKING
    assert "cta_count" not in RECHECK_BLOCKING


E = {"suppressed": False, "email_expected": True}
SENT = {"sent_at": NOW, "sent_from": "a@b.co"}


@pytest.mark.parametrize(
    ("drafts", "kw", "expected"),
    [
        ([approved_update(draft(), "U1AAA", NOW)], E, ("ready", "approved")),
        ([draft(approved=True)], E, ("ready", "approved")),
        ([draft(approved=True, review_status=ReviewStatus.PENDING, review_round=1)], E,
         ("ready", "approved")),
        ([draft()], E, ("waiting", "in_review")),
        ([changes()], E, ("waiting", "in_review")),
        ([changes(review_round=3)], E, ("waiting", "in_review")),
        ([changes(gate_notes="revise_failed")], E, ("waiting", "in_review")),
        ([rejected(review_round=2)], E, ("waiting", "in_review")),
        ([rejected(review_round=3)], E, ("closed", "rejected_final")),
        ([draft(gate_result=GateResult.UNCHECKED)], E, ("closed", "not_posted")),
        ([approved_update(draft(), "U1AAA", NOW)], {**E, "suppressed": True},
         ("closed", "suppressed")),
        ([draft(**SENT)], E, ("closed", "sent")),
        ([draft()], {**E, "email_expected": False}, ("closed", "no_email_channel")),
        ([], E, ("waiting", "no_draft")),
        ([draft(id="recDRAFT000000002"), draft(approved=True)], E, ("ready", "approved")),
        ([draft(approved=True, send_attempt_at=NOW)], E, ("closed", "sent")),
    ],
)  # fmt: skip
def test_founder_readiness(
    drafts: list[Draft], kw: dict[str, bool], expected: tuple[str, str]
) -> None:
    assert founder_readiness(drafts, **kw) == expected
