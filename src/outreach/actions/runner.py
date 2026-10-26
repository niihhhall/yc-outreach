"""Idempotent stage wrapper: key = record_id:stage; a finished stage is skipped on re-run.

Every call also writes one run record (Store `add_run`, MARKEYE-91): stage, ids, ok, skipped
or failed, error class (never free text), attempt, duration and workflow id. Writing it is
best-effort: a failed run write is logged and never changes the stage result.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

from outreach.adapters.store import Store
from outreach.domain.enums import RecordKind, RunStatus, Stage
from outreach.domain.models import RunRecord, StageResult
from outreach.domain.runs import error_class_of, make_run_key
from outreach.domain.stages import check_stage_kind, idempotency_key, is_done
from outreach.log import current_attempt, current_context, log_context

log = logging.getLogger(__name__)


def _record(
    store: Store,
    record_id: str,
    stage: Stage,
    ids: dict[str, str | None],
    started: float,
    status: RunStatus,
    *,
    error_class: str | None = None,
) -> None:
    at = datetime.now(UTC)
    try:
        company_id = ids["company_id"]
        if company_id is None and ids["founder_id"]:  # a caller without the company id
            company_id = store.get_founder(ids["founder_id"]).company_id
        store.add_run(RunRecord(
            run_key=make_run_key(record_id, stage, at), stage=stage,
            company_id=company_id, founder_id=ids["founder_id"], status=status,
            error_class=error_class, attempts=current_attempt(),
            duration_ms=max(0, round((time.monotonic() - started) * 1000)),
            workflow_id=current_context()["workflow_id"], at=at,
        ))  # fmt: skip
    except Exception as exc:  # never breaks the stage
        log.warning("run_record_failed", extra={"error": type(exc).__name__})


def run_stage(
    store: Store,
    kind: RecordKind,
    record_id: str,
    stage: Stage,
    fn: Callable[[], StageResult],
    *,
    company_id: str | None = None,
) -> StageResult:
    """Run `fn` unless the record already passed `stage`. Exceptions propagate to the caller."""
    check_stage_kind(kind, stage)
    if kind is RecordKind.COMPANY:
        company_id = record_id
    else:  # keep an enclosing context's company (activities set it) when none is passed
        company_id = company_id or current_context()["company_id"]
    ctx = {
        "stage": stage.value,
        "company_id": company_id,
        "founder_id": record_id if kind is RecordKind.FOUNDER else None,
    }
    ids = {"company_id": ctx["company_id"], "founder_id": ctx["founder_id"]}
    started = time.monotonic()
    with log_context(**ctx):
        key = idempotency_key(record_id, stage)
        try:  # the stage lookup, the work and the stage write all count as the run
            done = is_done(store.get_stage(kind, record_id), stage)
            if done:
                result = StageResult(ok=True, data={"skipped": True})
            else:
                result = fn()
                if result.ok:
                    store.mark_stage(kind, record_id, stage)
        except Exception as exc:  # class only: exception text comes from vendors and models
            _record(store, record_id, stage, ids, started, RunStatus.FAILED,
                    error_class=type(exc).__name__)  # fmt: skip
            raise
        if done:
            log.info("stage_skipped", extra={"idempotency_key": key})
            _record(store, record_id, stage, ids, started, RunStatus.SKIPPED)
            return result
        if result.ok:
            log.info("stage_done", extra={"idempotency_key": key, "cost_usd": result.cost})
            _record(store, record_id, stage, ids, started, RunStatus.OK)
        else:
            log.error("stage_failed", extra={"idempotency_key": key, "error": result.error})
            # Class only (operator, 2026-10-26): no free text reaches Airtable.
            _record(store, record_id, stage, ids, started, RunStatus.FAILED,
                    error_class=error_class_of(result.error))  # fmt: skip
        return result
