"""Sandbox on/off. `sandbox_target` is the only reader of SANDBOX_EMAIL: cli, factory, web,
worker and activities all ask it."""

from __future__ import annotations

from typing import Final

from outreach.config import EnvSettings
from outreach.domain.sandbox import parse_sandbox_email
from outreach.errors import ConfigError

LOCAL_HOSTS: Final = frozenset({"localhost", "127.0.0.1", "::1"})


def sandbox_target(env: EnvSettings) -> str | None:
    """The sandbox inbox address (sandbox ON), or None (OFF). ConfigError when the value is
    not one plain address or equals the sending inbox."""
    try:
        target = parse_sandbox_email(env.value("SANDBOX_EMAIL"))
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    if target is not None and target == (env.value("AGENTMAIL_INBOX") or "").strip().lower():
        raise ConfigError("SANDBOX_EMAIL must not be the sending inbox (AGENTMAIL_INBOX)")
    return target


def sandbox_allows_cloud(env: EnvSettings) -> bool:
    """SANDBOX_ALLOW_CLOUD=true: the operator states that every worker and web process of the
    Temporal namespace runs with SANDBOX_EMAIL set, so a remote address is safe in sandbox."""
    return bool(env.SANDBOX_ALLOW_CLOUD)


def sandbox_ledger_on(env: EnvSettings) -> bool:
    """SANDBOX_LEDGER, default on. Off: the store is not wrapped by the undo ledger, so data
    stays and rows pasted in Airtable are read (the one-environment demo mode)."""
    return bool(env.SANDBOX_LEDGER)


def is_local_address(address: str) -> bool:
    """`host:port` (or `[::1]:port`) whose host is exactly localhost, 127.0.0.1 or ::1."""
    raw = address.strip().lower()
    if raw.startswith("["):
        host, sep, _ = raw[1:].partition("]")
        if not sep:
            return False
    else:
        host = raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw
    return host in LOCAL_HOSTS


def banner(target: str, *, ledger: bool = True) -> str:
    if not ledger:  # demo mode (SANDBOX_LEDGER=false): nothing is recorded, nothing is undone
        return (f"SANDBOX MODE: every email goes to {target}; data is kept "
                "(demo mode, no undo ledger).")  # fmt: skip
    return (f"SANDBOX MODE: every email goes to {target}, records are ledgered, "
            "undo with `outreach sandbox cleanup`.")  # fmt: skip
