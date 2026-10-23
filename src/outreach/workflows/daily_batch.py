"""daily_batch: started by the Schedule (19:00 Asia/Kolkata); one founder_sequence per company.

The child workflow id is derived from the company id, with REJECT_DUPLICATE, so a second
start for the same company is refused by the server (counted as already_started). Refused
starts do not count against the quota: candidates are walked in order until `plan.limit`
new sequences started, so companies left at intake by a failed sequence never block later
batches. Children are ABANDONed: they keep running for days after this batch completes.
"""

from __future__ import annotations

from temporalio import workflow
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.workflow import ParentClosePolicy

from outreach.workflows.contract import (
    ACT_SELECT_BATCH,
    ACTIVITY_TIMEOUT,
    RETRY_POLICY,
    WORKFLOW_DAILY_BATCH,
    WORKFLOW_FOUNDER_SEQUENCE,
    BatchPlan,
    BatchResult,
    DailyBatchInput,
    FounderSequenceInput,
    founder_sequence_id,
)


@workflow.defn(name=WORKFLOW_DAILY_BATCH)
class DailyBatch:
    @workflow.run
    async def run(self, inp: DailyBatchInput) -> BatchResult:
        plan: BatchPlan = await workflow.execute_activity(
            ACT_SELECT_BATCH,
            args=[inp.limit],
            result_type=BatchPlan,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RETRY_POLICY,
        )
        result = BatchResult()
        seen: set[str] = set()
        for company_id in plan.company_ids:
            if len(result.started) >= plan.limit:
                break  # a refused start does not use up the quota
            if company_id in seen:
                continue
            seen.add(company_id)
            try:
                await workflow.start_child_workflow(
                    WORKFLOW_FOUNDER_SEQUENCE,
                    FounderSequenceInput(company_id, plan.settings),
                    id=founder_sequence_id(company_id),
                    task_queue=workflow.info().task_queue,  # the Schedule starts it on pipeline
                    parent_close_policy=ParentClosePolicy.ABANDON,
                    id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                )
            except WorkflowAlreadyStartedError:
                result.already_started.append(company_id)
                continue
            result.started.append(company_id)
        workflow.logger.info("batch_started", extra={
            "company_id": None, "founder_id": None, "stage": "daily_batch",
            "workflow_id": workflow.info().workflow_id,
            "started": len(result.started), "already_started": len(result.already_started),
        })  # fmt: skip
        return result
