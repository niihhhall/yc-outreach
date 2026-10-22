"""Verifier + finder Protocols for the email waterfall."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from outreach.domain.enums import EmailStatus


@dataclass(frozen=True)
class Verification:
    status: EmailStatus
    vendor: str
    skipped: bool = False  # not checked (daily budget used up / not configured)


class Verifier(Protocol):
    def verify(self, email: str) -> Verification: ...


class EmailFinder(Protocol):
    """Third-party finder results (P1: GetProspect CSV the operator exports by hand)."""

    def find(self, full_name: str, domain: str) -> str | None: ...
