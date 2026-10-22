"""Pitch order (R6): GTM owner -> CEO -> President/COO -> CTO -> others.
Tie -> the founder with a published email first, then higher email confidence, then name.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from outreach.domain.enums import Confidence, EmailSource
from outreach.domain.models import Founder

_GTM = re.compile(
    r"\b(gtm|go[- ]to[- ]market|growth|sales|revenue|marketing|commercial|business development"
    r"|bd|cro|cmo|partnerships?)\b",
    re.IGNORECASE,
)
_CEO = re.compile(r"\b(ceo|chief executive)\b", re.IGNORECASE)
_PRES_COO = re.compile(r"\b(president|coo|chief operating)\b", re.IGNORECASE)
_CTO = re.compile(r"\b(cto|chief technology|chief technical)\b", re.IGNORECASE)

ROLE_GROUPS: Final = ("gtm", "ceo", "president_coo", "cto", "other")
_CONF_ORDER: Final = {Confidence.CONFIRMED: 0, Confidence.HIGH: 1, Confidence.MEDIUM: 2,
                      Confidence.LOW: 3, None: 4}  # fmt: skip


def role_group(title: str | None) -> str:
    """The pitch bucket for a title as written on the YC page (first match in pitch order)."""
    text = title or ""
    for name, rx in (("gtm", _GTM), ("ceo", _CEO), ("president_coo", _PRES_COO), ("cto", _CTO)):
        if rx.search(text):
            return name
    return "other"


def pitch_order(founders: Sequence[Founder]) -> list[Founder]:
    def key(f: Founder) -> tuple[int, int, int, str]:
        return (
            ROLE_GROUPS.index(role_group(f.title)),
            0 if f.email_source is EmailSource.PUBLISHED else 1,
            _CONF_ORDER.get(f.confidence, 4),
            f.name.casefold(),
        )

    return sorted(founders, key=key)
