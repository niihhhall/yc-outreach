"""Run record (MARKEYE-91 PR 2): one row per stage run, ids and short codes only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from outreach.domain.enums import RunStatus, Stage
from outreach.domain.models import RunRecord
from outreach.domain.runs import (
    REASON_MAX,
    error_class_of,
    failure_report,
    make_run_key,
    short_reason,
)
from outreach.domain.text import find_dashes

AT = datetime(2026, 10, 26, 9, 30, 15, 123000, tzinfo=UTC)


def run(stage: str, status: RunStatus, error_class: str | None = None, **kw: object) -> RunRecord:
    return RunRecord(run_key=make_run_key("recF", Stage(stage), AT), stage=stage,
                     status=status, error_class=error_class, at=AT, **kw)  # type: ignore[arg-type]  # fmt: skip


def test_run_key_is_record_stage_and_time() -> None:
    assert make_run_key("recF", Stage.DRAFT, AT) == "recF:draft:2026-10-26T09:30:15.123Z"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("VendorError: llm 503", "VendorError"),
        ("LLMParseError", "LLMParseError"),
        ("summary missing a cited fact: human review", "StageFailed"),
        ("", "StageFailed"),
        (None, "StageFailed"),
        ("draft failed for recX (AuthError)", "AuthError"),
    ],
)
def test_error_class_of(error: str | None, expected: str) -> None:
    assert error_class_of(error) == expected


def test_short_reason_masks_emails_and_caps_length() -> None:
    assert short_reason("bad to ada@example.com") == "bad to [email]"
    long = "x" * 500
    out = short_reason(long)
    assert out is not None
    assert len(out) == REASON_MAX
    assert short_reason(None) is None
    assert short_reason("  ") is None


def test_short_reason_masks_dotless_emails() -> None:
    """Alex P1 on PR 29: user@localhost style addresses are masked too."""
    assert short_reason("to svc@internal and root@localhost") == "to [email] and [email]"


def test_short_reason_masks_quoted_text_and_urls() -> None:
    """CodeRabbit on PR 29: free text inside quotes and URLs never reach Airtable."""
    out = short_reason("bad input 'Hi Ada, quick note' at https://x.example/p?q=1 \"Ada\"")
    assert out == "bad input [text]"
    assert short_reason("timeout at https://x.example/p?q=1 for ada@example.com") == (
        "timeout at [url] for [email]")  # fmt: skip


def test_short_reason_keeps_contractions_and_possessives() -> None:
    """Alex P1 on PR 29: apostrophes inside words are not quotes."""
    assert short_reason("couldn't find the vendor's record") == "couldn't find the vendor's record"
    assert short_reason("it's 'Hi Ada' here") == "it's [text]"


def test_short_reason_masks_quotes_that_hold_a_url() -> None:
    """Alex P1 on PR 29: a URL inside quotes must not hide the closing quote."""
    assert short_reason("'Hi Ada, see https://x.example/path'") == "[text]"
    assert short_reason('got "Ada at https://x.example/p" back') == "got [text]"


def test_short_reason_masks_single_quotes_holding_an_apostrophe() -> None:
    """CodeRabbit on PR 29: 'Please don't send this' is one quoted span."""
    assert short_reason("got 'Please don't send this draft' back") == "got [text]"
    assert short_reason("couldn't find it") == "couldn't find it"


@pytest.mark.parametrize(
    "text",
    ["x 'vendors' draft' tail", "x 'a' b 'c' d", 'x "unclosed draft text', "x 'unclosed"],
)
def test_nothing_after_an_opening_quote_survives(text: str) -> None:
    """CodeRabbit on PR 29 (plural possessive ends a span early): everything from the first
    opening quote is masked, so no quote shape can leak text."""
    assert short_reason(text) == "x [text]"


def test_reason_model_limit_matches_the_cap() -> None:
    """Alex P2 on PR 29: the model bound and the domain cap are one number."""
    assert RunRecord.model_fields["reason"].metadata[0].max_length == REASON_MAX


def test_error_class_is_capped_to_the_model_limit() -> None:
    """Alex P2 on PR 29: a huge leading token never breaks the run write."""
    cls = error_class_of("A" + "b" * 200 + "Error: x")
    assert len(cls) <= 80


def test_short_reason_strips_dashes() -> None:
    out = short_reason("a \u2014 b \u2013 c")
    assert out is not None
    assert find_dashes(out) == []


def test_run_record_stage_must_be_a_known_stage() -> None:
    """Alex P2 on PR 29: stage is validated like every other stage field."""
    assert run("draft", RunStatus.OK).stage is Stage.DRAFT
    with pytest.raises(ValueError, match="stage"):
        RunRecord(run_key="k", stage="nonsense", status=RunStatus.OK, at=AT)  # type: ignore[arg-type]


def test_run_record_rejects_negative_numbers() -> None:
    with pytest.raises(ValueError, match="attempts"):
        run("draft", RunStatus.OK, attempts=0)
    with pytest.raises(ValueError, match="duration_ms"):
        run("draft", RunStatus.OK, duration_ms=-1)


def test_failure_report_groups_by_stage_and_class() -> None:
    runs = [
        run("draft", RunStatus.FAILED, "VendorError", company_id="recC1"),
        run("draft", RunStatus.FAILED, "VendorError", company_id="recC2"),
        run("draft", RunStatus.FAILED, "LLMParseError", company_id="recC1"),
        run("research", RunStatus.FAILED, "AuthError", company_id="recC3"),
        run("draft", RunStatus.OK),
        run("gate", RunStatus.SKIPPED),
    ]
    rows = failure_report(runs)
    assert [(r.stage, r.error_class, r.count, r.companies) for r in rows] == [
        ("draft", "VendorError", 2, ["recC1", "recC2"]),
        ("draft", "LLMParseError", 1, ["recC1"]),
        ("research", "AuthError", 1, ["recC3"]),
    ]
    assert rows[0].last_at == AT
    assert rows[0].fix is not None


def test_failure_report_empty() -> None:
    assert failure_report([run("draft", RunStatus.OK)]) == []


def test_since_window_is_aware() -> None:
    assert (AT - timedelta(days=1)).tzinfo is UTC


# ---------- stores ----------


def test_memory_store_lists_runs_after_since() -> None:
    from outreach.services.memory_store import InMemoryStore

    store = InMemoryStore()
    old = store.add_run(
        run("draft", RunStatus.OK).model_copy(update={"at": AT - timedelta(days=2)})
    )
    new = store.add_run(run("draft", RunStatus.FAILED, "VendorError"))
    assert [r.id for r in store.list_runs(AT - timedelta(days=1))] == [new.id]
    assert old.id is not None
    with pytest.raises(ValueError, match="timezone"):
        store.list_runs(datetime(2026, 10, 26))  # noqa: DTZ001
    store.delete_run(new.id or "")
    assert store.list_runs(AT - timedelta(days=3)) == [old]


def test_sandbox_ledger_records_run_creates_and_cleanup_deletes_them() -> None:
    from outreach.sandbox.cleanup import run_cleanup
    from outreach.sandbox.ledger import SandboxLedger
    from outreach.sandbox.recording import RecordingStore
    from outreach.services.memory_store import InMemoryStateStore, InMemoryStore

    raw = InMemoryStore()
    ledger = SandboxLedger(InMemoryStateStore())
    store = RecordingStore(raw, ledger)
    saved = store.add_run(run("draft", RunStatus.OK))
    assert ledger.counts()["runs"]["created"] == 1
    assert ledger.created("runs", saved.id or "")
    report = run_cleanup(raw, ledger, dry_run=False)
    assert report.ok
    assert raw.list_runs(AT - timedelta(days=1)) == []


# ---------- run_stage writes one run row per call ----------


def _founder_store() -> tuple[object, str, str]:
    from outreach.services.memory_store import InMemoryStore
    from tests.conftest import make_company, make_founder

    store = InMemoryStore()
    c = store.create_company(make_company())
    f = store.create_founder(make_founder(id=None, company_id=c.id, stage=Stage.VERIFY))
    return store, c.id or "", f.id or ""


def _rows(store: object) -> list[RunRecord]:
    return store.list_runs(datetime(2000, 1, 1, tzinfo=UTC))  # type: ignore[attr-defined, no-any-return]


def test_run_stage_records_ok_with_ids_attempt_and_workflow() -> None:
    from outreach.actions.runner import run_stage
    from outreach.domain.enums import RecordKind
    from outreach.domain.models import StageResult
    from outreach.log import attempt_context, log_context

    store, cid, fid = _founder_store()
    with log_context(workflow_id="founder-sequence-x"), attempt_context(2):
        run_stage(store, RecordKind.FOUNDER, fid, Stage.DRAFT,  # type: ignore[arg-type]
                  lambda: StageResult(ok=True), company_id=cid)  # fmt: skip
    (r,) = _rows(store)
    assert (r.stage, r.status, r.company_id, r.founder_id) == ("draft", RunStatus.OK, cid, fid)
    assert (r.attempts, r.workflow_id, r.error_class, r.reason) == (
        2, "founder-sequence-x", None, None)  # fmt: skip
    assert r.run_key.startswith(f"{fid}:draft:")
    assert r.duration_ms >= 0


def test_run_stage_records_skip() -> None:
    from outreach.actions.runner import run_stage
    from outreach.domain.enums import RecordKind
    from outreach.domain.models import StageResult

    store, cid, fid = _founder_store()
    run_stage(store, RecordKind.FOUNDER, fid, Stage.VERIFY,  # type: ignore[arg-type]
              lambda: StageResult(ok=True), company_id=cid)  # fmt: skip
    (r,) = _rows(store)
    assert r.status is RunStatus.SKIPPED
    assert r.attempts == 1  # outside an activity


def test_run_stage_records_a_failed_result_with_class_and_clean_reason() -> None:
    from outreach.actions.runner import run_stage
    from outreach.domain.enums import RecordKind
    from outreach.domain.models import StageResult

    store, cid, fid = _founder_store()
    res = run_stage(store, RecordKind.FOUNDER, fid, Stage.DRAFT,  # type: ignore[arg-type]
                    lambda: StageResult(ok=False, error="VendorError: 400 for ada@example.com"),
                    company_id=cid)  # fmt: skip
    assert not res.ok
    (r,) = _rows(store)
    # Operator decision 2026-10-26: no free text in runs.reason, the class is enough.
    assert (r.status, r.error_class, r.reason) == (RunStatus.FAILED, "VendorError", None)


def test_a_none_result_is_a_failure_not_a_skip() -> None:
    """Alex P2 on PR 29: fn() returning None is never recorded as a successful skip."""
    from outreach.actions.runner import run_stage
    from outreach.domain.enums import RecordKind

    store, cid, fid = _founder_store()
    with pytest.raises(AttributeError):
        run_stage(store, RecordKind.FOUNDER, fid, Stage.DRAFT,  # type: ignore[arg-type]
                  lambda: None, company_id=cid)  # type: ignore[arg-type, return-value]  # fmt: skip
    (r,) = _rows(store)
    assert r.status is RunStatus.FAILED


def test_founder_run_without_company_id_finds_the_company() -> None:
    """Macroscope High on PR 29: founder stages called without company_id still record it,
    and an enclosing log context company is not overwritten."""
    from outreach.actions.runner import run_stage
    from outreach.domain.enums import RecordKind
    from outreach.domain.models import StageResult
    from outreach.log import current_context, log_context

    store, cid, fid = _founder_store()
    run_stage(store, RecordKind.FOUNDER, fid, Stage.DRAFT,  # type: ignore[arg-type]
              lambda: StageResult(ok=True))  # fmt: skip
    seen: list[str | None] = []

    def work() -> StageResult:
        seen.append(current_context()["company_id"])
        return StageResult(ok=False, error="x")

    with log_context(company_id="recFROMCONTEXT001"):
        run_stage(store, RecordKind.FOUNDER, fid, Stage.GATE, work)  # type: ignore[arg-type]
    first, second = sorted(_rows(store), key=lambda r: r.stage)
    assert first.company_id == cid  # looked up from the founder
    assert second.company_id == "recFROMCONTEXT001"
    assert seen == ["recFROMCONTEXT001"]


def test_failure_report_lists_founders() -> None:
    runs = [run("draft", RunStatus.FAILED, "VendorError", founder_id="recF1", company_id="recC"),
            run("draft", RunStatus.FAILED, "VendorError", founder_id="recF1", company_id="recC"),
            run("draft", RunStatus.FAILED, "VendorError", founder_id="recF2")]  # fmt: skip
    (row,) = failure_report(runs)
    assert row.founders == ["recF1", "recF2"]
    assert row.companies == ["recC"]


def test_run_stage_records_a_store_failure_around_the_stage() -> None:
    """Macroscope High on PR 29: a failing get_stage or mark_stage is recorded too."""
    from outreach.actions.runner import run_stage
    from outreach.domain.enums import RecordKind
    from outreach.domain.models import StageResult
    from outreach.errors import VendorError

    store, cid, fid = _founder_store()

    def down(*_a: Any) -> None:
        raise VendorError("airtable", 503, "down", retryable=True)

    store.mark_stage = down  # type: ignore[attr-defined]
    with pytest.raises(VendorError):
        run_stage(store, RecordKind.FOUNDER, fid, Stage.DRAFT,  # type: ignore[arg-type]
                  lambda: StageResult(ok=True), company_id=cid)  # fmt: skip
    (r,) = _rows(store)
    assert (r.status, r.error_class) == (RunStatus.FAILED, "VendorError")

    store2, cid2, fid2 = _founder_store()
    store2.get_stage = down  # type: ignore[attr-defined]
    with pytest.raises(VendorError):
        run_stage(store2, RecordKind.FOUNDER, fid2, Stage.DRAFT,  # type: ignore[arg-type]
                  lambda: StageResult(ok=True), company_id=cid2)  # fmt: skip
    (r2,) = _rows(store2)
    assert r2.status is RunStatus.FAILED


def test_run_stage_records_an_exception_and_reraises() -> None:
    from outreach.actions.runner import run_stage
    from outreach.domain.enums import RecordKind
    from outreach.errors import AuthError

    store, cid, fid = _founder_store()

    def boom() -> Any:
        raise AuthError("hunter 401")

    with pytest.raises(AuthError):
        run_stage(store, RecordKind.FOUNDER, fid, Stage.DRAFT, boom, company_id=cid)  # type: ignore[arg-type]
    (r,) = _rows(store)
    # An exception's text comes from vendors and models: only its class is kept (CodeRabbit).
    assert (r.status, r.error_class, r.reason) == (RunStatus.FAILED, "AuthError", None)


def test_a_failing_run_write_never_breaks_the_stage(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from outreach.actions.runner import run_stage
    from outreach.domain.enums import RecordKind
    from outreach.domain.models import StageResult

    store, cid, fid = _founder_store()

    def broken(_r: RunRecord) -> RunRecord:
        raise RuntimeError("airtable down")

    store.add_run = broken  # type: ignore[attr-defined]
    with caplog.at_level(logging.WARNING):
        res = run_stage(store, RecordKind.FOUNDER, fid, Stage.DRAFT,  # type: ignore[arg-type]
                        lambda: StageResult(ok=True), company_id=cid)  # fmt: skip
    assert res.ok
    assert any(rec.getMessage() == "run_record_failed" for rec in caplog.records)


# ---------- outreach failures --since ----------


@pytest.mark.parametrize(
    ("text", "delta"),
    [("1d", timedelta(days=1)), ("12h", timedelta(hours=12)), ("30m", timedelta(minutes=30)),
     ("2w", timedelta(weeks=2)), (" 3D ", timedelta(days=3))],
)  # fmt: skip
def test_parse_since(text: str, delta: timedelta) -> None:
    from outreach.domain.runs import parse_since

    assert parse_since(text) == delta


@pytest.mark.parametrize("text", ["", "d", "1", "0d", "-1d", "1y", "99999d"])
def test_parse_since_rejects(text: str) -> None:
    from outreach.domain.runs import parse_since

    with pytest.raises(ValueError, match="since"):
        parse_since(text)
