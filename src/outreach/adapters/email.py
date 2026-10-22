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


@dataclass(frozen=True)
class FinderQuery:
    full_name: str
    domain: str
    company_name: str | None = None
    linkedin_url: str | None = None


@dataclass(frozen=True)
class FinderHit:
    email: str
    vendor: str
    published_url: str | None = None  # a public page on the company's own domain showing it


class EmailFinder(Protocol):
    """Third-party people-data lookup (Prospeo, Hunter, GetProspect, GetProspect CSV)."""

    name: str

    def find(self, query: FinderQuery) -> FinderHit | None: ...
