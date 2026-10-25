"""Everything the routes need, built once by create_app (tests inject fakes)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime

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

    def unix(self) -> float:
        return self.now().timestamp()


def get_deps(request: Request) -> WebDeps:
    deps: WebDeps = request.app.state.deps
    return deps
