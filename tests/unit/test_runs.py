"""Run record (MARKEYE-91 PR 2): one row per stage run, ids and short codes only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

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


def test_short_reason_strips_dashes() -> None:
    out = short_reason("a \u2014 b \u2013 c")
    assert out is not None
    assert find_dashes(out) == []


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
