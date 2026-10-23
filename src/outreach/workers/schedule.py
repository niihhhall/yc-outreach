"""The daily_batch Schedule. Created or updated only by `outreach schedule apply`."""

from __future__ import annotations

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleCalendarSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleRange,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)

from outreach.config import AppConfig
from outreach.workflows.contract import (
    DAILY_BATCH_WORKFLOW_ID,
    PIPELINE_QUEUE,
    SCHEDULE_ID,
    WORKFLOW_DAILY_BATCH,
    DailyBatchInput,
)


def build_daily_batch_schedule(cfg: AppConfig) -> Schedule:
    """Every day at sequence.schedule_time in guardrails.timezone; a run still going skips."""
    hour, minute = (int(x) for x in cfg.settings.sequence.schedule_time.split(":"))
    return Schedule(
        action=ScheduleActionStartWorkflow(
            WORKFLOW_DAILY_BATCH,
            DailyBatchInput(),
            id=DAILY_BATCH_WORKFLOW_ID,
            task_queue=PIPELINE_QUEUE,
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(hour=[ScheduleRange(hour)], minute=[ScheduleRange(minute)])
            ],
            time_zone_name=cfg.guardrails.timezone,
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def apply_schedule(client: Client, cfg: AppConfig) -> str:
    """Create the schedule, or update it in place when it exists. Returns created|updated."""
    schedule = build_daily_batch_schedule(cfg)
    try:
        await client.create_schedule(SCHEDULE_ID, schedule)
    except ScheduleAlreadyRunningError:

        def _update(_: ScheduleUpdateInput) -> ScheduleUpdate:
            return ScheduleUpdate(schedule=schedule)

        await client.get_schedule_handle(SCHEDULE_ID).update(_update)
        return "updated"
    return "created"
