"""Worker entrypoint (`outreach worker --queue pipeline|social`). T16 deploys it on Render."""

from __future__ import annotations

import logging
from concurrent.futures import Executor, ThreadPoolExecutor

from temporalio.client import Client
from temporalio.worker import Worker

from outreach.config import AppConfig, EnvSettings
from outreach.log import log_context
from outreach.workers.activities import PipelineActivities, SocialActivities
from outreach.workflows.contract import PIPELINE_QUEUE, SOCIAL_QUEUE
from outreach.workflows.daily_batch import DailyBatch
from outreach.workflows.founder_sequence import FounderSequence

log = logging.getLogger(__name__)

QUEUES = (PIPELINE_QUEUE, SOCIAL_QUEUE)


def build_worker(
    client: Client,
    queue: str,
    cfg: AppConfig,
    env: EnvSettings,
    *,
    executor: Executor,
    pipeline: PipelineActivities | None = None,
) -> Worker:
    """`pipeline`: both workflows + pipeline activities. `social`: the social activity only.
    Workflows run in the default sandbox (never unsandboxed)."""
    if queue == PIPELINE_QUEUE:
        acts = pipeline or PipelineActivities(cfg, env)
        return Worker(client, task_queue=queue, workflows=[FounderSequence, DailyBatch],
                      activities=acts.all(), activity_executor=executor)  # fmt: skip
    if queue == SOCIAL_QUEUE:
        return Worker(client, task_queue=queue, activities=SocialActivities().all(),
                      activity_executor=executor)  # fmt: skip
    raise ValueError(f"unknown queue {queue!r}: use one of {', '.join(QUEUES)}")


async def run_worker(client: Client, queue: str, cfg: AppConfig, env: EnvSettings) -> None:
    """Poll until cancelled (Ctrl+C / SIGTERM)."""
    with ThreadPoolExecutor(max_workers=4) as executor:
        worker = build_worker(client, queue, cfg, env, executor=executor)
        with log_context(stage="worker"):
            log.info("worker_started", extra={"queue": queue, "namespace": client.namespace})
        await worker.run()
