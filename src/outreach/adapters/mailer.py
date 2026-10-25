"""Mailer, DNS and Notifier Protocols used by the send stage."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol, runtime_checkable

from outreach.domain.enums import Channel, GateResult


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


@dataclass(frozen=True)
class DraftReview:
    """One draft shown to the operator in Slack (private channel only; never logged)."""

    company_id: str
    company_name: str
    founder_first_name: str
    draft_id: str
    channel: Channel
    subject: str | None
    body: str
    gate_result: GateResult | None
    gate_notes: str | None
    content_hash: str
    banner: str = ""  # e.g. "[SANDBOX] ", set by the sandbox notifier
    round: int = 0  # change rounds already redrafted (review_round); 0 = first draft


# Slack buttons on a per-draft review message; outreach.web handles the clicks.
APPROVE_DRAFT_ACTION_ID: Final = "approve_draft"
REJECT_DRAFT_ACTION_ID: Final = "reject_draft"
REQUEST_CHANGES_ACTION_ID: Final = "request_changes_draft"
REDRAFT_ACTION_ID: Final = "redraft_draft"  # on a rejected message
RETRY_REDRAFT_ACTION_ID: Final = "retry_redraft"  # after a redraft that could not run


@runtime_checkable
class DraftReviewNotifier(Notifier, Protocol):
    """A notifier that can post one message per draft (Approve, Request changes, Reject) and
    the Redraft failed message (with Retry redraft while rounds are left)."""

    def post_draft_review(self, review: DraftReview) -> None: ...

    def post_revise_failed(
        self, company_id: str, draft_id: str, value: str, can_retry: bool, *, banner: str = ""
    ) -> None: ...
