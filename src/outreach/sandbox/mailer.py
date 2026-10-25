"""Sandbox recipient override at the lowest layer, and the `[SANDBOX]` notifier prefix.

SandboxMailer always sends to the sandbox address: the caller's `to` is never used, never
logged. cc/bcc to any other address and recipient headers raise GuardrailError before the
inner mailer is called. The factory is the only place that builds it (and the only place
that builds the inner AgentMail client, itself locked to the same address).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from outreach.adapters.mailer import (
    ApprovalNotifier,
    DraftReview,
    DraftReviewNotifier,
    Mailer,
    Notifier,
    SentMessage,
)
from outreach.domain.review import revise_failed_text
from outreach.domain.sandbox import (
    SANDBOX_PREFIX,
    intent_line,
    parse_sandbox_email,
    prefixed_subject,
)
from outreach.errors import ConfigError, GuardrailError

FORBIDDEN_HEADERS: Final = frozenset(
    {"to", "cc", "bcc", "reply-to", "from", "sender", "return-path"}
)


@dataclass(frozen=True)
class SandboxIntent:
    """Who the email was meant for: record id and name only (never the address)."""

    founder_id: str | None
    name: str | None


class SandboxMailer:
    def __init__(self, inner: Mailer, target: str) -> None:
        try:
            parsed = parse_sandbox_email(target)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if parsed is None:
            raise ConfigError("SandboxMailer needs the sandbox address")
        self.__inner = inner
        self._target = parsed

    @property
    def sender_address(self) -> str:
        return self.__inner.sender_address

    @property
    def sandbox_email(self) -> str:
        return self._target

    def send(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        headers: Mapping[str, str],
        labels: list[str],
        idempotency_key: str | None = None,
        cc: Sequence[str] = (),
        bcc: Sequence[str] = (),
        intended: SandboxIntent | None = None,
    ) -> SentMessage:
        del to  # never used: every sandbox email goes to the sandbox address
        for field, values in (("cc", cc), ("bcc", bcc)):
            if isinstance(values, str):
                values = [values]
            if any(v.strip().lower() != self._target for v in values):
                raise GuardrailError((f"sandbox_{field}_blocked",))
        if any(name.strip().lower() in FORBIDDEN_HEADERS for name in headers):
            raise GuardrailError(("sandbox_recipient_header_blocked",))
        line = intent_line(intended.founder_id if intended else None,
                           intended.name if intended else None)  # fmt: skip
        return self.__inner.send(
            to=self._target, subject=prefixed_subject(subject), text=f"{line}\n\n{text}",
            headers=headers, labels=labels, idempotency_key=idempotency_key,
        )  # fmt: skip


class SandboxNotifier:
    """Every Slack / stdout post starts with `[SANDBOX] `."""

    def __init__(self, inner: Notifier) -> None:
        self._inner = inner

    def post(self, text: str) -> None:
        self._inner.post(_prefixed(text))

    def post_approval(self, text: str, company_id: str) -> None:
        if isinstance(self._inner, ApprovalNotifier):
            self._inner.post_approval(_prefixed(text), company_id)
        else:
            self._inner.post(_prefixed(text))

    def post_draft_review(self, review: DraftReview) -> None:
        if isinstance(self._inner, DraftReviewNotifier):
            banner = review.banner or SANDBOX_PREFIX
            self._inner.post_draft_review(replace(review, banner=banner))
        else:
            self._inner.post(
                _prefixed(f"[review] company {review.company_id} draft {review.draft_id}")
            )

    def post_revise_failed(self, company_id: str, draft_id: str, value: str, can_retry: bool,
                           *, banner: str = "") -> None:  # fmt: skip
        if isinstance(self._inner, DraftReviewNotifier):
            self._inner.post_revise_failed(company_id, draft_id, value, can_retry,
                                           banner=banner or SANDBOX_PREFIX)  # fmt: skip
        else:
            self._inner.post(_prefixed(revise_failed_text(company_id, draft_id)))


def _prefixed(text: str) -> str:
    return text if text.startswith(SANDBOX_PREFIX) else SANDBOX_PREFIX + text
