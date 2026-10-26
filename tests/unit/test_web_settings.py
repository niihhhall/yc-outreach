"""WebSettings fail fast (names only), Temporal signaler mapping, webhook dedupe store."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from temporalio.client import RPCTimeoutOrCancelledError
from temporalio.service import RPCError, RPCStatusCode

from outreach.errors import ConfigError, StateError
from outreach.services.memory_store import InMemoryStateStore
from outreach.web.dedupe import ProcessedEvents
from outreach.web.settings import WEB_ENV, WebSettings
from outreach.web.signals import SignalError, SignalResult, TemporalSignaler
from outreach.workers.client import TemporalConnectError, TemporalSettings
from tests.unit.web_helpers import SECRET_VALUES, WEB_VALUES, web_env

# ---------- settings ----------


@pytest.mark.parametrize("name", WEB_ENV)
def test_missing_secret_is_named(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    env = web_env(monkeypatch, **{name: None})
    with pytest.raises(ConfigError, match=name) as info:
        WebSettings.from_env(env)
    assert not any(v in str(info.value) for v in SECRET_VALUES)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("AGENTMAIL_WEBHOOK_SECRET", "not-a-whsec-secret-value"),
        ("AGENTMAIL_WEBHOOK_SECRET", "whsec_***not base64***"),
        ("DASHBOARD_PASSWORD", "short-pass"),
        ("SLACK_SIGNING_SECRET", "short"),
        ("WEBHOOK_SECRET", "short"),
        ("SLACK_APPROVER_IDS", "alice, U0123"),
        ("SLACK_APPROVER_IDS", " , "),
    ],
)
def test_bad_secret_is_named_never_echoed(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    env = web_env(monkeypatch, **{name: value})
    with pytest.raises(ConfigError, match=name) as info:
        WebSettings.from_env(env)
    assert value.strip(" ,") == "" or value not in str(info.value)
    assert not any(v in str(info.value) for v in SECRET_VALUES)


def test_settings_repr_hides_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    s = WebSettings.from_env(web_env(monkeypatch))
    assert s.approver_ids == frozenset({"U0123ABCD", "W0999ZZZZ"})
    assert s.inbox == WEB_VALUES["AGENTMAIL_INBOX"]
    for text in (repr(s), str(s)):
        assert not any(v in text for v in SECRET_VALUES)
        assert "synthetic" not in text


# ---------- signals ----------


class FakeHandle:
    def __init__(self, error: BaseException | None, calls: list[Any]) -> None:
        self.error = error
        self.calls = calls

    async def signal(self, name: str, *args: Any, rpc_timeout: timedelta) -> None:
        self.calls.append((name, args, rpc_timeout))
        if self.error is not None:
            raise self.error


class FakeClient:
    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.calls: list[Any] = []
        self.handles: list[str] = []

    def get_workflow_handle(self, workflow_id: str) -> FakeHandle:
        self.handles.append(workflow_id)
        return FakeHandle(self.error, self.calls)


TS = TemporalSettings(address="ns.acct.tmprl.cloud:7233", namespace="ns.acct",
                      api_key=SecretStr("k"))  # fmt: skip


def signaler(client: FakeClient, connects: list[int]) -> TemporalSignaler:
    async def connector(_s: TemporalSettings) -> FakeClient:
        connects.append(1)
        return client

    return TemporalSignaler(TS, connector=connector)


def test_signal_sent_connects_once() -> None:
    client, connects = FakeClient(), []
    s = signaler(client, connects)

    async def go() -> list[SignalResult]:
        return [await s.signal("wf-1", "reply", "interested", timeout=1.0),
                await s.signal("wf-1", "approve", None, timeout=1.0)]  # fmt: skip

    assert asyncio.run(go()) == [SignalResult.SENT, SignalResult.SENT]
    assert connects == [1]
    assert client.handles == ["wf-1", "wf-1"]
    assert client.calls[0][:2] == ("reply", ("interested",))
    assert client.calls[1][:2] == ("approve", ())  # no argument at all for approve
    assert client.calls[0][2] == timedelta(seconds=1.0)


def test_signal_not_found_is_no_workflow() -> None:
    s = signaler(FakeClient(RPCError("gone", RPCStatusCode.NOT_FOUND, b"")), [])
    assert asyncio.run(s.signal("wf", "reply", "x", timeout=1.0)) is SignalResult.NO_WORKFLOW


@pytest.mark.parametrize(
    "error",
    [
        RPCError("down", RPCStatusCode.UNAVAILABLE, b""),
        RPCTimeoutOrCancelledError("timeout"),
        TimeoutError(),
        TemporalConnectError("cannot connect"),
    ],
)
def test_signal_failures_raise_signal_error(error: BaseException) -> None:
    s = signaler(FakeClient(error), [])
    with pytest.raises(SignalError) as info:
        asyncio.run(s.signal("wf", "reply", "x", timeout=1.0))
    assert str(info.value) == type(error).__name__


def test_rpc_timeout_is_handled_by_its_own_clause() -> None:
    """MARKEYE-82 item 4: a timeout or cancel is never read as a missing workflow, even if a
    later SDK makes it an RPCError with status NOT_FOUND."""

    class FutureTimeoutError(RPCTimeoutOrCancelledError, RPCError):  # type: ignore[misc]
        def __init__(self) -> None:
            RPCError.__init__(self, "timeout", RPCStatusCode.NOT_FOUND, b"")

    assert not issubclass(RPCTimeoutOrCancelledError, RPCError)  # today: not a subclass
    s = signaler(FakeClient(FutureTimeoutError()), [])
    with pytest.raises(SignalError, match="FutureTimeoutError"):
        asyncio.run(s.signal("wf", "reply", "x", timeout=1.0))


def test_signal_times_out() -> None:
    class Slow(FakeClient):
        def get_workflow_handle(self, workflow_id: str) -> Any:
            class H:
                async def signal(self, *_a: Any, **_k: Any) -> None:
                    await asyncio.sleep(5)

            return H()

    s = signaler(Slow(), [])
    with pytest.raises(SignalError, match="TimeoutError"):
        asyncio.run(s.signal("wf", "reply", "x", timeout=0.05))


# ---------- dedupe ----------


def test_dedupe_seen_mark_ttl_and_cap() -> None:
    state, clock = InMemoryStateStore(), [1000.0]
    d = ProcessedEvents(state, "k", lambda: clock[0], ttl=timedelta(seconds=100), cap=2)
    assert not d.seen("ev-raw-id-1")
    d.mark("ev-raw-id-1")
    assert d.seen("ev-raw-id-1")
    assert "ev-raw-id-1" not in state.values["k"]  # stored hashed
    clock[0] += 101
    assert not d.seen("ev-raw-id-1")  # expired
    for i, t in enumerate((1200.0, 1201.0, 1202.0)):
        clock[0] = t
        d.mark(f"e{i}")
    assert not d.seen("e0")  # oldest evicted by the cap
    assert d.seen("e1")
    assert d.seen("e2")
    assert len(json.loads(state.values["k"])["ids"]) == 2


class BrokenState:
    def get(self, key: str) -> str | None:
        raise StateError("read")

    def put(self, key: str, value: str) -> None:
        raise StateError("write")


def test_dedupe_state_errors_never_raise(caplog: pytest.LogCaptureFixture) -> None:
    d = ProcessedEvents(BrokenState(), "k", lambda: 0.0)
    with caplog.at_level(logging.WARNING):
        assert d.seen("x") is False
        d.mark("x")
    assert [r.msg for r in caplog.records].count("webhook_dedupe_unavailable") == 2


def test_slack_bot_token_is_optional_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    assert WebSettings.from_env(web_env(monkeypatch)).slack_bot_token is None
    s = WebSettings.from_env(web_env(monkeypatch, SLACK_BOT_TOKEN="xoxb-synthetic-token"))
    assert isinstance(s.slack_bot_token, SecretStr)
    assert s.slack_bot_token.get_secret_value() == "xoxb-synthetic-token"
    assert "xoxb-synthetic-token" not in repr(s)
    assert "xoxb-synthetic-token" not in str(s)
