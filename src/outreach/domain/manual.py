"""Companies the operator types by hand because they have no YC page (their own company, a
test company). Pure.

A company record needs a URL of the form https://www.ycombinator.com/companies/<slug>. A manual
company gets a synthetic one (`manual-<slug>`) and the batch `manual`; that batch is the marker
that tells research to skip the YC page and read the company's own website only.
"""

from __future__ import annotations

import re
from typing import Final

from outreach.domain.models import Company

MANUAL_BATCH: Final = "manual"
_YC_PREFIX: Final = "https://www.ycombinator.com/companies/"
_MAX_SLUG: Final = 60


def manual_slug(name: str) -> str:
    """`Operator Co!` -> `operator-co`. ValueError when nothing usable is left."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:_MAX_SLUG].strip("-")
    if not slug:
        raise ValueError("company name needs letters or digits")
    return slug


def manual_yc_url(name: str) -> str:
    return f"{_YC_PREFIX}manual-{manual_slug(name)}"


def is_manual(company: Company) -> bool:
    return company.batch == MANUAL_BATCH
