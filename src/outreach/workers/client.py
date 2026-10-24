"""Temporal client. Temporal Cloud: API key auth over TLS (the key is never logged or
printed). A local dev server (`temporal server start-dev`, host exactly localhost, 127.0.0.1
or ::1) needs no key and uses no TLS. Sandbox mode refuses any address that is not local, so
a sandbox run can never be picked up by the production worker, unless the operator sets
SANDBOX_ALLOW_CLOUD=true to say every process of the namespace runs in sandbox mode."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import SecretStr
from temporalio.client import Client, RPCTimeoutOrCancelledError
from temporalio.service import RPCError

from outreach.config import EnvSettings
from outreach.errors import ConfigError
from outreach.sandbox.policy import is_local_address, sandbox_allows_cloud, sandbox_target

TEMPORAL_ENV = ("TEMPORAL_ADDRESS", "TEMPORAL_NAMESPACE", "TEMPORAL_API_KEY")
LOCAL_NAMESPACE = "default"


class TemporalConnectError(Exception):
    """Client.connect failed (temporalio raises a bare RuntimeError). Message: address only."""


# What the CLI reports as "failed: <type>" (exit 1). Anything else is a bug and propagates.
TEMPORAL_CLIENT_ERRORS: tuple[type[Exception], ...] = (
    TemporalConnectError,
    RPCError,
    RPCTimeoutOrCancelledError,
)


def required_temporal_env(env: EnvSettings | None) -> tuple[str, ...]:
    """TEMPORAL_ADDRESS only for a local dev server, else every TEMPORAL_* name."""
    address = env.value("TEMPORAL_ADDRESS") if env is not None else None
    if address and is_local_address(address):
        return ("TEMPORAL_ADDRESS",)
    return TEMPORAL_ENV


@dataclass(frozen=True)
class TemporalSettings:
    address: str  # <namespace>.<account>.tmprl.cloud:7233, or localhost:7233 (dev server)
    namespace: str  # <namespace>.<account>, or default (dev server)
    api_key: SecretStr | None = None  # None only for a local address

    @property
    def tls(self) -> bool:
        return not is_local_address(self.address)

    @classmethod
    def from_env(cls, env: EnvSettings) -> TemporalSettings:
        """ConfigError naming every missing variable (names only, never values)."""
        address = (env.value("TEMPORAL_ADDRESS") or "").strip()
        if address and is_local_address(address):
            # a TEMPORAL_API_KEY in env is ignored: never sent without TLS
            return cls(address=address,
                       namespace=env.value("TEMPORAL_NAMESPACE") or LOCAL_NAMESPACE)  # fmt: skip
        if sandbox_target(env) is not None and not sandbox_allows_cloud(env):
            raise ConfigError("sandbox mode requires a local Temporal address "
                              "(TEMPORAL_ADDRESS=localhost:7233, docs/sandbox.md)")  # fmt: skip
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
        if not settings.tls:  # local dev server: no key, no TLS
            return await Client.connect(settings.address, namespace=settings.namespace)
        if settings.api_key is None:
            raise ConfigError("TEMPORAL_API_KEY is required for a remote Temporal address")
        return await Client.connect(
            settings.address,
            namespace=settings.namespace,
            api_key=settings.api_key.get_secret_value(),
            tls=True,
        )
    except RuntimeError:
        raise TemporalConnectError(f"cannot connect to {settings.address}") from None
