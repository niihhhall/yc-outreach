"""workers/client.py: typed connect errors, the key is never in a message."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import SecretStr
from temporalio.client import Client, RPCTimeoutOrCancelledError
from temporalio.service import RPCError

from outreach.workers.client import (
    TEMPORAL_CLIENT_ERRORS,
    TemporalConnectError,
    TemporalSettings,
    connect,
)

KEY = "tmprl-fake-key"
SETTINGS = TemporalSettings("ns.acct.tmprl.cloud:7233", "ns.acct", SecretStr(KEY))


def test_connect_wraps_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a: Any, **_k: Any) -> Client:
        raise RuntimeError(f"Failed client connect: Server connection error {KEY}")

    monkeypatch.setattr(Client, "connect", boom)
    with pytest.raises(TemporalConnectError) as info:
        asyncio.run(connect(SETTINGS))
    assert "ns.acct.tmprl.cloud:7233" in str(info.value)
    assert KEY not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True


def test_connect_lets_other_errors_through(monkeypatch: pytest.MonkeyPatch) -> None:
    async def bug(*_a: Any, **_k: Any) -> Client:
        raise TypeError("bug")

    monkeypatch.setattr(Client, "connect", bug)
    with pytest.raises(TypeError):
        asyncio.run(connect(SETTINGS))


def test_client_errors_tuple() -> None:
    expected = (TemporalConnectError, RPCError, RPCTimeoutOrCancelledError)
    assert expected == TEMPORAL_CLIENT_ERRORS
