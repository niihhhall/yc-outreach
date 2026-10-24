"""Worker entrypoint (`outreach worker --queue pipeline|social`). Render: docs/render.md.

SIGTERM (Render deploy / stop) and SIGINT (Ctrl+C) start a graceful shutdown: the worker stops
polling, running activities get GRACEFUL_SHUTDOWN to finish, then the process exits 0.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import Iterator, Sequence
from concurrent.futures import Executor, ThreadPoolExecutor
from typing import Any, Final, Protocol

from temporalio.client import Client
from temporalio.worker import Worker

from outreach.config import AppConfig, EnvSettings
from outreach.log import log_context
from outreach.sandbox.policy import sandbox_target
from outreach.workers.activities import PipelineActivities, SocialActivities
from outreach.workflows.contract import ACTIVITY_TIMEOUT, PIPELINE_QUEUE, SOCIAL_QUEUE
from outreach.workflows.daily_batch import DailyBatch
from outreach.workflows.founder_sequence import FounderSequence

log = logging.getLogger(__name__)

QUEUES = (PIPELINE_QUEUE, SOCIAL_QUEUE)
# Our activities are sync (thread pool) and cannot be interrupted, so shutdown waits up to
# their own timeout. render.yaml maxShutdownDelaySeconds must stay above this (tested).
GRACEFUL_SHUTDOWN: Final = ACTIVITY_TIMEOUT
STOP_SIGNALS: Final = (signal.SIGTERM, signal.SIGINT)


class Runnable(Protocol):
    async def run(self) -> None: ...

    async def shutdown(self) -> None: ...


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
                      activities=acts.all(), activity_executor=executor,
                      graceful_shutdown_timeout=GRACEFUL_SHUTDOWN)  # fmt: skip
    if queue == SOCIAL_QUEUE:
        return Worker(client, task_queue=queue, activities=SocialActivities().all(),
                      activity_executor=executor,
                      graceful_shutdown_timeout=GRACEFUL_SHUTDOWN)  # fmt: skip
    raise ValueError(f"unknown queue {queue!r}: use one of {', '.join(QUEUES)}")


@contextlib.contextmanager
def shutdown_signals(stop: asyncio.Event, loop: asyncio.AbstractEventLoop) -> Iterator[list[str]]:
    """While inside, SIGTERM / SIGINT set `stop`; yields the names of received signals.
    Unix: loop.add_signal_handler (wakes the loop even if another thread got the signal).
    Windows: signal.signal fallback. Previous handlers are restored on exit."""
    received: list[str] = []
    previous: dict[signal.Signals, Any] = {}

    def on_signal(sig: signal.Signals) -> None:
        received.append(sig.name)
        loop.call_soon_threadsafe(stop.set)

    try:
        for sig in STOP_SIGNALS:
            previous[sig] = signal.getsignal(sig)
            try:
                loop.add_signal_handler(sig, on_signal, sig)
            except NotImplementedError:  # Windows event loops
                signal.signal(sig, lambda signum, _frame: on_signal(signal.Signals(signum)))
        yield received
    finally:
        for sig, prev in previous.items():
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
            signal.signal(sig, prev if prev is not None else signal.SIG_DFL)


async def serve(worker: Runnable, stop: asyncio.Event, received: Sequence[str] = ()) -> None:
    """Run until the worker ends or `stop` is set, then shut down gracefully. A fatal worker
    error is re-raised."""
    run_task = asyncio.ensure_future(worker.run())
    stop_task = asyncio.ensure_future(stop.wait())
    try:
        done, _ = await asyncio.wait({run_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        # Cancelling worker.run() makes the SDK shut the worker down; wait for that and
        # consume its outcome so nothing is left pending, then re-raise the original.
        run_task.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await run_task
        raise
    finally:
        stop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_task
    if run_task in done:
        run_task.result()  # re-raises a fatal worker error
        return
    log.info("worker_stopping", extra={"signal": received[-1] if received else None})
    await worker.shutdown()
    await run_task  # returns once shutdown completed; re-raises a fatal error


async def run_worker(
    client: Client,
    queue: str,
    cfg: AppConfig,
    env: EnvSettings,
    *,
    stop: asyncio.Event | None = None,
) -> None:
    """Poll until SIGTERM / SIGINT (or `stop` is set), then shut down gracefully."""
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=4) as executor:
        worker = build_worker(client, queue, cfg, env, executor=executor)
        with log_context(stage="worker"), shutdown_signals(stop, loop) as received:
            log.info(
                "worker_started",
                extra={
                    "queue": queue,
                    "namespace": client.namespace,
                    "sandbox": sandbox_target(env) is not None,
                },
            )
            await serve(worker, stop, received)
            log.info("worker_stopped", extra={"queue": queue})
