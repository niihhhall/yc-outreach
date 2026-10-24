"""Shared helpers for the sandbox tests (not a test module). Synthetic data only."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from outreach.actions.send import Sender
from outreach.adapters.email import Verification
from outreach.adapters.mailer import SentMessage
from outreach.config import EnvSettings, GuardrailsConfig
from outreach.domain import EmailStatus
from outreach.errors import OutreachError
from outreach.sandbox.ledger import SandboxLedger
from outreach.sandbox.mailer import SandboxMailer
from outreach.sandbox.recording import RecordingStore
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore

NOW = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)


class FakeLock:
    """RunLock that records the names it was asked to hold."""

    def __init__(self) -> None:
        self.held: list[str] = []

    @contextmanager
    def hold(self, name: str) -> Iterator[None]:
        self.held.append(name)
        yield


class FakeVerifier:
    def __init__(self, status: EmailStatus = EmailStatus.VALID, skipped: bool = False) -> None:
        self.status = status
        self.skipped = skipped
        self.calls: list[str] = []

    def verify(self, email: str) -> Verification:
        self.calls.append(email)
        return Verification(self.status, "fake", skipped=self.skipped)


TARGET = "founder@sandbox.example.com"
AM_INBOX = "tester@agentmail.to"
AM_KEY = "am-synthetic-key"


def clean_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> EnvSettings:
    """EnvSettings from `values` only (no .env file, no inherited env)."""
    for name in EnvSettings.model_fields:
        monkeypatch.delenv(name, raising=False)
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    return EnvSettings(_env_file=None)  # type: ignore[call-arg]


def sandbox_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> EnvSettings:
    base = {"SANDBOX_EMAIL": TARGET, "AGENTMAIL_API_KEY": AM_KEY, "AGENTMAIL_INBOX": AM_INBOX}
    return clean_env(monkeypatch, **{**base, **values})


class InnerMailer:
    """What the SandboxMailer wraps: records exactly what reaches the real mailer."""

    def __init__(self, address: str = AM_INBOX, fail: bool = False) -> None:
        self.address = address
        self.sent: list[dict[str, Any]] = []
        self.fail = fail

    @property
    def sender_address(self) -> str:
        return self.address

    def send(self, *, to: str, subject: str, text: str, headers: Mapping[str, str],
             labels: list[str], idempotency_key: str | None = None) -> SentMessage:  # fmt: skip
        if self.fail:
            raise OutreachError("synthetic mailer failure")
        self.sent.append({"to": to, "subject": subject, "text": text, "headers": dict(headers),
                          "labels": list(labels), "idempotency_key": idempotency_key})  # fmt: skip
        return SentMessage(message_id=f"sbx-{len(self.sent)}")


def sandbox_mailer(inner: InnerMailer | None = None) -> tuple[SandboxMailer, InnerMailer]:
    inner = inner or InnerMailer()
    return SandboxMailer(inner, TARGET), inner


Recording = tuple[RecordingStore, InMemoryStore, SandboxLedger, InMemoryStateStore]


def recording(inner: InMemoryStore | None = None) -> Recording:
    raw = inner if inner is not None else InMemoryStore()
    state = InMemoryStateStore()
    ledger = SandboxLedger(state)
    return RecordingStore(raw, ledger), raw, ledger, state


def sandbox_sender(store: Any, gcfg: GuardrailsConfig, mailer: Any = None, verifier: Any = ...,
                   lock: Any = None,
                   now: Callable[[], datetime] = lambda: NOW) -> Sender:  # fmt: skip
    """DNS is None on purpose: sandbox skips the DNS check (a real run would block on it)."""
    if mailer is None:
        mailer, _ = sandbox_mailer()
    return Sender(store, mailer, gcfg, sender_name="Sam Sender",
                  verifier=FakeVerifier() if verifier is ... else verifier, dns=None,
                  lock=lock or FakeLock(), now=now)  # fmt: skip
