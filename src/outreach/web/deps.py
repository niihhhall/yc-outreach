"""Everything the routes need, built once by create_app (tests inject fakes)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from starlette.requests import Request

from outreach.actions.track import Tracker
from outreach.adapters.mailer import InboxReader
from outreach.adapters.state import StateStore
from outreach.adapters.store import Store
from outreach.config import AppConfig
from outreach.web.dedupe import ProcessedEvents
from outreach.web.settings import WebSettings
from outreach.web.signals import Signaler
from outreach.web.slack_api import SlackViews
from outreach.web.slack_update import SlackUpdate

log = logging.getLogger(__name__)


class TaskRegistry:
    """Background tasks of the Slack review clicks, kept referenced until they finish.

    The event loop holds only a weak reference to a task, so an unreferenced task can be
    garbage collected mid-flight. A failed task is logged with its exception type only.
    Shutdown calls `drain` so a click that was answered 200 still gets its work done.
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def pending(self) -> int:
        return len(self._tasks)

    def spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("review_task_failed", extra={"error": type(exc).__name__})

    async def drain(self, timeout: float | None = None) -> None:
        """Wait for every pending task (also ones spawned meanwhile). After `timeout`
        seconds the rest are cancelled."""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while self._tasks:
            left = None if deadline is None else max(0.0, deadline - loop.time())
            await asyncio.wait(set(self._tasks), timeout=left)
            if deadline is not None and loop.time() >= deadline:
                break
        leftover = list(self._tasks)
        for task in leftover:
            task.cancel()
        if leftover:
            log.warning("review_tasks_cancelled", extra={"count": len(leftover)})
            await asyncio.gather(*leftover, return_exceptions=True)


class ReviewLocks:
    """One asyncio.Lock per draft id: Approve, Reject and the reject form never interleave.

    The web service runs one process, so an in-process lock serializes every review mutation
    made here. A lock exists only while someone holds or awaits it (no growth, and it never
    outlives the event loop it was created on). The Slice C redraft runs in the worker process
    and needs its own guard: this lock cannot see it.
    """

    def __init__(self) -> None:
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    @asynccontextmanager
    async def hold(self, draft_id: str) -> AsyncIterator[None]:
        lock, users = self._locks.get(draft_id) or (asyncio.Lock(), 0)
        self._locks[draft_id] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._locks[draft_id]
            if users <= 1:
                del self._locks[draft_id]
            else:
                self._locks[draft_id] = (lock, users - 1)


@dataclass
class WebDeps:
    settings: WebSettings
    cfg: AppConfig
    store: Store
    inbox: InboxReader
    signaler: Signaler
    state: StateStore
    now: Callable[[], datetime]
    tracker: Tracker
    dedupe_agentmail: ProcessedEvents
    dedupe_contextdev: ProcessedEvents
    slack_update: SlackUpdate  # edits the alert after a click (best-effort)
    slack_views: SlackViews | None = None  # None: SLACK_BOT_TOKEN is not set
    # one AgentMail event at a time: org- and inbox-level deliveries of one event never race
    agentmail_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # one Context.dev delivery at a time: the events list is read and rewritten whole
    contextdev_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # one review mutation per draft at a time (Approve, Reject, reject form)
    review_locks: ReviewLocks = field(default_factory=ReviewLocks)
    # background work of the Slack clicks (answered 200 first, store and Temporal work after)
    tasks: TaskRegistry = field(default_factory=TaskRegistry)
    # drafts whose approve signal went out in this process (a repeat click skips the signal)
    signalled: dict[str, None] = field(default_factory=dict)

    def unix(self) -> float:
        return self.now().timestamp()


def get_deps(request: Request) -> WebDeps:
    deps: WebDeps = request.app.state.deps
    return deps
