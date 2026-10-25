from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import BaseModel, ValidationError

from outreach.domain import (
    Channel,
    Company,
    Draft,
    Event,
    EventType,
    Founder,
    RecordKind,
    ReviewStatus,
    Stage,
    StageResult,
    Suppression,
    SuppressionReason,
    suppression_for,
)
from outreach.domain.stages import (
    STAGE_ORDER,
    check_stage_kind,
    idempotency_key,
    identity_sha256,
    is_done,
    normalize_email,
    normalize_linkedin,
    normalize_x,
    normalize_yc_url,
)
from tests.conftest import make_company, make_draft, make_founder

AT = datetime(2026, 10, 21, tzinfo=UTC)
NAIVE = datetime(2026, 10, 21)  # noqa: DTZ001 - deliberately naive
H = "a" * 64


def test_stage_order_matches_design() -> None:
    assert [s.value for s in STAGE_ORDER] == [
        "intake", "research", "email_find", "verify", "brief",
        "plan", "draft", "gate", "send", "triage",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("current", "target", "done"),
    [
        (None, Stage.INTAKE, False),
        (Stage.INTAKE, Stage.INTAKE, True),
        (Stage.INTAKE, Stage.RESEARCH, False),
        (Stage.GATE, Stage.DRAFT, True),
    ],
)
def test_is_done(current: Stage | None, target: Stage, done: bool) -> None:
    assert is_done(current, target) is done


def test_idempotency_key() -> None:
    assert idempotency_key("recA", Stage.EMAIL_FIND) == "recA:email_find"


def test_stage_kind() -> None:
    check_stage_kind(RecordKind.COMPANY, Stage.INTAKE)
    check_stage_kind(RecordKind.FOUNDER, Stage.SEND)
    with pytest.raises(ValueError, match="belongs to"):
        check_stage_kind(RecordKind.COMPANY, Stage.SEND)
    with pytest.raises(ValueError, match="not tracked"):
        check_stage_kind(RecordKind.FOUNDER, Stage.TRIAGE)


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.ycombinator.com/companies/example-co",
        "https://www.ycombinator.com/companies/example-co/",
        "http://ycombinator.com/companies/Example-Co?utm=x#top",
        "www.ycombinator.com/companies/example-co",
    ],
)
def test_normalize_yc_url(raw: str) -> None:
    assert normalize_yc_url(raw) == "https://www.ycombinator.com/companies/example-co"


@pytest.mark.parametrize(
    "bad",
    ["https://example.com/companies/x", "https://www.ycombinator.com/jobs", "ycombinator.com"],
)
def test_normalize_yc_url_rejects(bad: str) -> None:
    with pytest.raises(ValueError, match=r"not|invalid"):
        normalize_yc_url(bad)


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.linkedin.com/in/ada-example/",
        "linkedin.com/in/Ada-Example?trk=x",
        "http://in.linkedin.com/in/ada-example#a",
    ],
)
def test_normalize_linkedin(raw: str) -> None:
    assert normalize_linkedin(raw) == "linkedin.com/in/ada-example"


@pytest.mark.parametrize("bad", ["https://linkedin.com/company/x", "https://example.com/in/x"])
def test_normalize_linkedin_rejects(bad: str) -> None:
    with pytest.raises(ValueError, match=r"not|invalid"):
        normalize_linkedin(bad)


@pytest.mark.parametrize(
    "raw", ["@Ada_Example", "ada_example", "https://x.com/ada_example", "twitter.com/ada_example/"]
)
def test_normalize_x(raw: str) -> None:
    assert normalize_x(raw) == "ada_example"


@pytest.mark.parametrize("bad", ["@this_handle_is_too_long", "bad-handle", ""])
def test_normalize_x_rejects(bad: str) -> None:
    with pytest.raises(ValueError, match=r"not|invalid"):
        normalize_x(bad)


def test_email_normalized_and_validated() -> None:
    assert normalize_email("  Ada@Example.COM ") == "ada@example.com"
    assert make_founder(email=" Ada@Example.com").email == "ada@example.com"
    for bad in ["ada", "@example.com", "ada@", "a@b@c"]:
        with pytest.raises(ValidationError):
            make_founder(email=bad)


def test_identity_sha256_is_hex() -> None:
    h = identity_sha256("ada@example.com")
    assert len(h) == 64
    assert int(h, 16) >= 0


def test_company_requires_canonical_yc_url() -> None:
    make_company()
    with pytest.raises(ValidationError):
        make_company(yc_url="https://www.ycombinator.com/companies/example-co/")


def test_subject_only_on_email() -> None:
    with pytest.raises(ValidationError, match="subject"):
        make_draft(channel=Channel.LI_DM)
    assert make_draft(channel=Channel.LI_DM, subject=None).subject is None


def test_sent_at_requires_sent_from() -> None:
    with pytest.raises(ValidationError, match="sent_from"):
        make_draft(sent_at=AT)
    make_draft(sent_at=AT, sent_from="ada@send.example.com")


def test_naive_datetimes_rejected() -> None:
    with pytest.raises(ValidationError):
        make_draft(sent_at=NAIVE, sent_from="a@send.example.com")
    with pytest.raises(ValidationError):
        Event(type=EventType.REPLY, at=NAIVE)
    with pytest.raises(ValidationError):
        Suppression(founder_id="recX", reason=SuppressionReason.MANUAL, at=NAIVE)


def test_stage_result_error_rule() -> None:
    StageResult(ok=True)
    with pytest.raises(ValidationError):
        StageResult(ok=False)
    assert StageResult(ok=False, error="boom").error == "boom"


def test_suppression_needs_identifier() -> None:
    with pytest.raises(ValidationError, match="identifier"):
        Suppression(reason=SuppressionReason.MANUAL, at=AT)
    with pytest.raises(ValidationError):
        Suppression(email_sha256="not-a-hash", reason=SuppressionReason.MANUAL, at=AT)
    Suppression(email_sha256=H, reason=SuppressionReason.MANUAL, at=AT)


def test_suppression_for_fills_every_identity() -> None:
    s = suppression_for(make_founder(), SuppressionReason.UNSUBSCRIBE, AT)
    assert s.email_sha256 == identity_sha256("ada@example.com")
    assert s.linkedin_sha256 == identity_sha256("linkedin.com/in/ada-example")
    assert s.x_sha256 == identity_sha256("ada_example")
    assert s.founder_id == "recFOUNDER0000001"


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        Company(name="X", yc_url="https://www.ycombinator.com/companies/x", bogus=1)  # type: ignore[call-arg]


def test_no_field_shadows_basemodel_attributes() -> None:
    reserved = {"copy", "schema", "json", "dict", "fields", "construct", "validate"}
    for model in (Company, Founder, Draft, Event, Suppression, StageResult):
        assert issubclass(model, BaseModel)
        assert not reserved & set(model.model_fields), model


@pytest.mark.parametrize(
    ("email", "masked"),
    [("ada@example.com", "a***@example.com"), ("Ada.Lovelace@Example.COM", "A***@example.com"),
     ("a@example.com", "*@example.com"), (None, "-"), ("", "-"), ("not-an-email", "-"),
     ("@example.com", "-"), ("a@b@c", "-")],
)  # fmt: skip
def test_mask_email(email: str | None, masked: str) -> None:
    from outreach.domain.email import mask_email

    assert mask_email(email) == masked


def _reviewed(status: ReviewStatus, **kw: object) -> dict[str, object]:
    data: dict[str, object] = {
        "review_status": status,
        "review_note": "too salesy",
        "reviewed_by": "U0123ABCD",
        "reviewed_at": AT,
        "approved": False,
    }
    data.update(kw)
    return data


@pytest.mark.parametrize(
    "status",
    [
        ReviewStatus.PENDING,
        ReviewStatus.APPROVED,
        ReviewStatus.CHANGES_REQUESTED,
        ReviewStatus.REJECTED,
    ],
)
def test_valid_review_combination_for_every_status(status: ReviewStatus) -> None:
    kw = _reviewed(status, approved=status is ReviewStatus.APPROVED)
    d = make_draft(**kw)
    assert d.review_status is status
    assert d.review_round == 0


def test_review_status_values_match_airtable_options() -> None:
    assert [s.value for s in ReviewStatus] == [
        "pending",
        "approved",
        "changes_requested",
        "rejected",
    ]


def test_review_defaults_are_empty() -> None:
    d = make_draft()
    assert d.review_status is None
    assert d.review_note is None
    assert d.reviewed_by is None
    assert d.reviewed_at is None
    assert d.review_round == 0


@pytest.mark.parametrize("status", [ReviewStatus.REJECTED, ReviewStatus.CHANGES_REQUESTED])
@pytest.mark.parametrize("note", [None, "", "   \n"])
def test_rejection_needs_a_real_note(status: ReviewStatus, note: str | None) -> None:
    with pytest.raises(ValidationError, match="review_note"):
        make_draft(**_reviewed(status, review_note=note))


@pytest.mark.parametrize(
    "status", [ReviewStatus.APPROVED, ReviewStatus.REJECTED, ReviewStatus.CHANGES_REQUESTED]
)
@pytest.mark.parametrize("missing", ["reviewed_by", "reviewed_at"])
def test_decision_needs_reviewer_and_time(status: ReviewStatus, missing: str) -> None:
    kw = _reviewed(status, approved=status is ReviewStatus.APPROVED)
    kw[missing] = None
    with pytest.raises(ValidationError, match=missing):
        make_draft(**kw)


@pytest.mark.parametrize("status", [ReviewStatus.REJECTED, ReviewStatus.CHANGES_REQUESTED])
def test_rejected_or_changes_requested_cannot_be_approved(status: ReviewStatus) -> None:
    with pytest.raises(ValidationError, match="approved"):
        make_draft(**_reviewed(status, approved=True))


def test_approved_status_requires_approved_true() -> None:
    with pytest.raises(ValidationError, match="approved"):
        make_draft(**_reviewed(ReviewStatus.APPROVED, approved=False))
    d = make_draft(**_reviewed(ReviewStatus.APPROVED, approved=True))
    assert d.approved is True


@pytest.mark.parametrize("rounds", [-1, 21])
def test_review_round_out_of_range(rounds: int) -> None:
    with pytest.raises(ValidationError):
        make_draft(review_round=rounds)
