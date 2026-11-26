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
    """`probabilities`: question id -> the raw answer, whose meaning depends on the id.
    For ids in `outreach.domain.gate.JEV_PROBLEM_QUESTIONS` (`no_placeholder`,
    `claims_supported`) it is P(the problem is there): high is BAD. For every other id it is
    P(the check passes): high is good. Never compare these numbers yourself; call
    `outreach.domain.gate.decide_jev`, which applies the right direction and the
    `jev.gate_threshold` switch (MARKEYE-88)."""

    probabilities: dict[str, float]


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
