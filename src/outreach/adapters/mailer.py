"""Mailer, DNS and Notifier Protocols used by the send stage."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol, runtime_checkable


@dataclass(frozen=True)
class SentMessage:
    message_id: str
    thread_id: str | None = None


class Mailer(Protocol):
    def send(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        headers: Mapping[str, str],
        labels: list[str],
        idempotency_key: str | None = None,
    ) -> SentMessage: ...

    @property
    def sender_address(self) -> str: ...


class DnsResolver(Protocol):
    def txt(self, name: str) -> list[str]: ...


class Notifier(Protocol):
    def post(self, text: str) -> None: ...


# Slack button on the approval alert; outreach.web sends the `approve` signal on a click.
APPROVE_ACTION_ID: Final = "approve_sequence"


@runtime_checkable
class ApprovalNotifier(Notifier, Protocol):
    """A notifier that can post the approval alert with an Approve button."""

    def post_approval(self, text: str, company_id: str) -> None: ...


@dataclass(frozen=True)
class InboxMessage:
    message_id: str
    thread_id: str | None
    sender: str  # raw From header
    subject: str | None
    preview: str  # short text preview (never stored)
    in_reply_to: str | None
    timestamp: str | None
    references: tuple[str, ...] = ()  # ids of earlier messages in the thread


@dataclass(frozen=True)
class InboxMessageBody:
    """Full message, held in memory only: never stored or logged."""

    text: str  # new text of the reply when the vendor extracts it, else the plain body
    content_type: str | None
    references: tuple[str, ...]
    # whole plain body (DSN parts included): searched for cited message ids, never
    # classified. Empty = same as `text`.
    full_text: str = ""


@dataclass(frozen=True)
class InboxScan:
    messages: list[InboxMessage]
    complete: bool  # False when the scan stopped early (page cap) with messages left


class InboxReader(Protocol):
    def list_messages(self, *, after: datetime | None) -> InboxScan:
        """Messages newer than `after`, oldest first (the tracker cursor relies on it)."""
        ...

    def get_message(self, message_id: str) -> InboxMessageBody: ...
