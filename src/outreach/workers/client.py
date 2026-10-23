"""Temporal Cloud client: API key auth over TLS. The key is never logged or printed."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import SecretStr
from temporalio.client import Client, RPCTimeoutOrCancelledError
from temporalio.service import RPCError

from outreach.config import EnvSettings

TEMPORAL_ENV = ("TEMPORAL_ADDRESS", "TEMPORAL_NAMESPACE", "TEMPORAL_API_KEY")


class TemporalConnectError(Exception):
    """Client.connect failed (temporalio raises a bare RuntimeError). Message: address only."""


# What the CLI reports as "failed: <type>" (exit 1). Anything else is a bug and propagates.
TEMPORAL_CLIENT_ERRORS: tuple[type[Exception], ...] = (
    TemporalConnectError,
    RPCError,
    RPCTimeoutOrCancelledError,
)


@dataclass(frozen=True)
class TemporalSettings:
    address: str  # <namespace>.<account>.tmprl.cloud:7233
    namespace: str  # <namespace>.<account>
    api_key: SecretStr

    @classmethod
    def from_env(cls, env: EnvSettings) -> TemporalSettings:
        """ConfigError naming every missing variable (names only, never values)."""
        env.require(*TEMPORAL_ENV)
        return cls(
            address=env.value("TEMPORAL_ADDRESS") or "",
            namespace=env.value("TEMPORAL_NAMESPACE") or "",
            api_key=SecretStr(env.value("TEMPORAL_API_KEY") or ""),
        )

    def __repr__(self) -> str:
        return f"TemporalSettings(address={self.address!r}, namespace={self.namespace!r})"

    __str__ = __repr__


async def connect(settings: TemporalSettings) -> Client:
    """TemporalConnectError when the server cannot be reached (the bridge's RuntimeError is
    dropped, not chained, so no tonic detail ends up in a traceback)."""
    try:
        return await Client.connect(
            settings.address,
            namespace=settings.namespace,
            api_key=settings.api_key.get_secret_value(),
            tls=True,
        )
    except RuntimeError:
        raise TemporalConnectError(f"cannot connect to {settings.address}") from None
