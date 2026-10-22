"""Idempotent stage wrapper: key = record_id:stage; a finished stage is skipped on re-run."""

from __future__ import annotations

import logging
from collections.abc import Callable

from outreach.adapters.store import Store
from outreach.domain.enums import RecordKind, Stage
from outreach.domain.models import StageResult
from outreach.domain.stages import check_stage_kind, idempotency_key, is_done
from outreach.log import log_context

log = logging.getLogger(__name__)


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
    ctx = {
        "stage": stage.value,
        "company_id": record_id if kind is RecordKind.COMPANY else company_id,
        "founder_id": record_id if kind is RecordKind.FOUNDER else None,
    }
    with log_context(**ctx):
        key = idempotency_key(record_id, stage)
        if is_done(store.get_stage(kind, record_id), stage):
            log.info("stage_skipped", extra={"idempotency_key": key})
            return StageResult(ok=True, data={"skipped": True})
        result = fn()
        if result.ok:
            store.mark_stage(kind, record_id, stage)
            log.info("stage_done", extra={"idempotency_key": key, "cost_usd": result.cost})
        else:
            log.error("stage_failed", extra={"idempotency_key": key, "error": result.error})
        return result
