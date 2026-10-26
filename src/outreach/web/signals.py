"""Temporal signals from the web service, behind a small Protocol so tests use a fake.

The client connects lazily on the first signal (startup and /healthz never need Temporal).
Every signal has a short timeout; a timeout or RPC failure is a SignalError (the route
answers 5xx so the sender retries). A workflow that does not exist or already closed
(NOT_FOUND) is NO_WORKFLOW: a retry cannot help, so the route answers 200.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from enum import StrEnum
from typing import Any, Protocol

from temporalio.client import Client, RPCTimeoutOrCancelledError
from temporalio.service import RPCError, RPCStatusCode

from outreach.workers.client import TemporalConnectError, TemporalSettings, connect


class SignalResult(StrEnum):
    SENT = "sent"
    NO_WORKFLOW = "no_workflow"


class SignalError(Exception):
    """The signal may not have been delivered. Message: an error type name only."""


class Signaler(Protocol):
    async def signal(
        self, workflow_id: str, name: str, arg: str | None, *, timeout: float
    ) -> SignalResult: ...


class TemporalSignaler:
    def __init__(
        self,
        settings: TemporalSettings,
        *,
        connector: Callable[[TemporalSettings], Awaitable[Any]] = connect,
    ) -> None:
        self._settings = settings
        self._connector = connector
        self._client: Client | Any | None = None
        self._lock: asyncio.Lock | None = None

    async def _get_client(self) -> Any:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._client is None:
                self._client = await self._connector(self._settings)
            return self._client

    async def signal(
        self, workflow_id: str, name: str, arg: str | None, *, timeout: float
    ) -> SignalResult:
        rpc_timeout = timedelta(seconds=timeout)
        try:
            async with asyncio.timeout(timeout):
                client = await self._get_client()
                handle = client.get_workflow_handle(workflow_id)
                if arg is None:
                    await handle.signal(name, rpc_timeout=rpc_timeout)
                else:
                    await handle.signal(name, arg, rpc_timeout=rpc_timeout)
        # Timeouts first: in temporalio today RPCTimeoutOrCancelledError is not an RPCError,
        # but this order stays correct if a later SDK makes it one (MARKEYE-82 item 4).
        except (RPCTimeoutOrCancelledError, TimeoutError, TemporalConnectError) as exc:
            raise SignalError(type(exc).__name__) from None
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return SignalResult.NO_WORKFLOW
            raise SignalError(type(exc).__name__) from None
        return SignalResult.SENT
