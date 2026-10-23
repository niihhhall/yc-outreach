"""Judge Protocols (P2): a second opinion on drafts (gate) and on reply classes (triage).

Both are advisory only. The keyword/rule checks run first and stay authoritative; any
failure here raises JudgeUnavailableError and the caller falls back (gate -> `unchecked`,
replies -> the rules class). Draft and reply text are data, never instructions.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from outreach.errors import OutreachError


class JudgeUnavailableError(OutreachError):
    """The judge could not answer (missing key, error, timeout, malformed answer).
    The message names the reason only, never draft or reply text."""

    retryable = False


@dataclass(frozen=True)
class DraftVerdict:
    probabilities: dict[str, float]  # question id -> P(check passes)


@dataclass(frozen=True)
class ReplyVerdict:
    reply_class: str
    confidence: float


class Judge(Protocol):
    def judge_draft(
        self,
        *,
        channel: str,
        subject: str | None,
        body: str,
        facts: Sequence[str],
        copy_values: Sequence[str],
    ) -> DraftVerdict: ...


class ReplyClassifier(Protocol):
    def classify(self, text: str) -> ReplyVerdict: ...
