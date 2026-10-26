"""Shared helpers for the web tests (not a test module). Synthetic secrets only."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from outreach.adapters.mailer import InboxMessageBody
from outreach.config import AppConfig, EnvSettings
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore
from outreach.web import create_app
from outreach.web.signals import SignalError, SignalResult
from tests.conftest import SENDER

NOW = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)  # 13:30 IST
UNIX = int(NOW.timestamp())
SVIX_KEY = b"synthetic-svix-key-0123456789ab"
SVIX_SECRET = "whsec_" + base64.b64encode(SVIX_KEY).decode()
SLACK_SECRET = "synthetic-slack-signing-secret-01"
CONTEXT_SECRET = "synthetic-context-dev-secret-01"
DASH_USER = "operator"
DASH_PASSWORD = "synthetic-dashboard-pass-01"
APPROVER = "U0123ABCD"
TEMPORAL_KEY = "tmprl-synthetic-key"
WEB_VALUES: dict[str, str] = {
    "AGENTMAIL_WEBHOOK_SECRET": SVIX_SECRET,
    "SLACK_SIGNING_SECRET": SLACK_SECRET,
    "SLACK_APPROVER_IDS": f"{APPROVER}, W0999ZZZZ",
    "WEBHOOK_SECRET": CONTEXT_SECRET,
    "DASHBOARD_USER": DASH_USER,
    "DASHBOARD_PASSWORD": DASH_PASSWORD,
    "AGENTMAIL_API_KEY": "am-synthetic-key",
    "AGENTMAIL_INBOX": SENDER,
    "TEMPORAL_ADDRESS": "ns.acct.tmprl.cloud:7233",
    "TEMPORAL_NAMESPACE": "ns.acct",
    "TEMPORAL_API_KEY": TEMPORAL_KEY,
}
SECRET_VALUES = (SVIX_SECRET, SLACK_SECRET, CONTEXT_SECRET, DASH_PASSWORD, TEMPORAL_KEY,
                 "am-synthetic-key")  # fmt: skip


def web_env(monkeypatch: pytest.MonkeyPatch, **overrides: str | None) -> EnvSettings:
    """EnvSettings from os.environ only (no .env file). An override of None unsets it."""
    for name in EnvSettings.model_fields:
        monkeypatch.delenv(name, raising=False)
    values: dict[str, str | None] = {**WEB_VALUES, **overrides}
    for k, v in values.items():
        if v is not None:
            monkeypatch.setenv(k, v)
    return EnvSettings(_env_file=None)  # type: ignore[call-arg]


class FakeSignaler:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.error: SignalError | None = None
        self.result = SignalResult.SENT
        self.timeouts: list[float] = []

    async def signal(
        self, workflow_id: str, name: str, arg: str | None, *, timeout: float
    ) -> SignalResult:
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        self.calls.append((workflow_id, name, arg))
        return self.result


class FakeSlackUpdate:
    """Records the message edits the Slack route asks for (url, body); can be made to fail."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None

    async def __call__(self, url: str, body: dict[str, Any]) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append((url, body))


class FakeSlackViews:
    """Records modals and message edits the Slack route asks for; answers are settable."""

    def __init__(self) -> None:
        self.modals: list[tuple[str, dict[str, Any]]] = []
        self.updates: list[tuple[str, str, str, list[dict[str, Any]]]] = []
        self.open_ok = True
        self.closed = False
        self.update_ok = True
        self.ephemerals: list[tuple[str, str, str]] = []
        self.order: list[str] = []  # call order, shared with tests that also log store calls

    async def aclose(self) -> None:
        self.closed = True

    async def open_modal(self, trigger_id: str, view: dict[str, Any]) -> bool:
        self.order.append("open_modal")
        self.modals.append((trigger_id, view))
        return self.open_ok

    async def update_message(
        self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
    ) -> bool:
        self.updates.append((channel, ts, text, blocks))
        return self.update_ok

    async def post_ephemeral(self, channel: str, user: str, text: str) -> bool:
        self.ephemerals.append((channel, user, text))
        return True


class FakeInbox:
    """InboxReader for the webhook: get_message only (bodies by message id)."""

    def __init__(self, bodies: dict[str, str] | None = None) -> None:
        self.bodies = bodies or {}
        self.fetched: list[str] = []

    def list_messages(self, *, after: datetime | None) -> Any:
        raise AssertionError("the webhook never lists the inbox")

    def get_message(self, message_id: str) -> InboxMessageBody:
        self.fetched.append(message_id)
        return InboxMessageBody(text=self.bodies.get(message_id, ""), content_type="text/plain",
                                references=())  # fmt: skip


class LoopCheckingState(InMemoryStateStore):
    """Records every key read or written while an event loop runs in the calling thread
    (a blocking StateStore call made on the event loop instead of a worker thread)."""

    def __init__(self) -> None:
        super().__init__()
        self.on_loop: list[str] = []

    def _check(self, key: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self.on_loop.append(key)

    def get(self, key: str) -> str | None:
        self._check(key)
        return super().get(key)

    def put(self, key: str, value: str) -> None:
        self._check(key)
        super().put(key, value)


class _Draining:
    """ASGI wrapper for tests: after each request, wait for the background review tasks that
    the request spawned (the TestClient loop would otherwise cancel them when it closes)."""

    def __init__(self, app: Any) -> None:
        self._app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await self._app(scope, receive, send)
        finally:  # also on the error path: a raising request may have spawned tasks
            if scope["type"] == "http":
                await self._app.state.deps.tasks.drain()


class Web:
    """A TestClient plus the fakes behind it."""

    def __init__(
        self,
        cfg: AppConfig,
        env: EnvSettings,
        *,
        store: InMemoryStore | None = None,
        state: InMemoryStateStore | None = None,
        now: Callable[[], datetime] = lambda: NOW,
        crm: Any = None,
    ) -> None:
        self.store = store or InMemoryStore()
        self.state = state or InMemoryStateStore()
        self.signaler = FakeSignaler()
        self.inbox = FakeInbox()
        self.slack_update = FakeSlackUpdate()
        self.slack_views = FakeSlackViews()
        self.app = create_app(cfg, env, store=self.store, signaler=self.signaler,
                              inbox=self.inbox, state=self.state, now=now,
                              slack_update=self.slack_update,
                              slack_views=self.slack_views, crm=crm)  # fmt: skip
        self.client = TestClient(_Draining(self.app), raise_server_exceptions=False)


def sign_svix(msg_id: str, ts: int, body: bytes, key: bytes = SVIX_KEY) -> str:
    mac = hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


def sign_slack(ts: int, body: bytes, secret: str = SLACK_SECRET) -> str:
    base = f"v0:{ts}:".encode() + body
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


def sign_context(ts: int, body: bytes, secret: str = CONTEXT_SECRET) -> str:
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
