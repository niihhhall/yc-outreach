"""CRM Protocol (MARKEYE-85): a write-only view of contacted founders (P2: Attio)."""

from __future__ import annotations

from typing import Protocol

from outreach.domain.crm import CrmUpdate
from outreach.domain.models import Company, Founder


class CRM(Protocol):
    def record(self, company: Company, founder: Founder, update: CrmUpdate) -> None:
        """Find or create the company, person and list entry; write only pipeline fields."""
        ...
