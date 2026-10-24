"""Companies the operator types by hand because they have no YC page (their own company, a
test company). Pure.

A company record needs a URL of the form https://www.ycombinator.com/companies/<slug>. A manual
company gets a synthetic one and the batch `manual`; that batch is the marker that tells
research to skip the YC page and read the company's own website only.

The synthetic URL is the company's identity, so it must tell companies apart: it is built from
the readable slug of the name PLUS a short hash of the full normalized name and the website
host. `A+B` and `A B` slug alike, and a 60 character cut can hide a difference; the hash cannot.
The same company typed twice (case, spaces, `www.`, a trailing slash) is still one company.
"""

from __future__ import annotations

import hashlib
import re
from typing import Final
from urllib.parse import urlsplit

from outreach.domain.models import Company

MANUAL_BATCH: Final = "manual"
_YC_PREFIX: Final = "https://www.ycombinator.com/companies/"
_MAX_SLUG: Final = 60
_HASH_LEN: Final = 10


def manual_slug(name: str) -> str:
    """`Operator Co!` -> `operator-co`. ValueError when nothing usable is left."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:_MAX_SLUG].strip("-")
    if not slug:
        raise ValueError("company name needs letters or digits")
    return slug


def _identity(name: str, website: str) -> str:
    host = (urlsplit(website.strip()).hostname or "").casefold().removeprefix("www.")
    return " ".join(name.split()).casefold() + "|" + host


def manual_yc_url(name: str, website: str) -> str:
    """Stable per (name, website host): the dedupe key of a manual company."""
    digest = hashlib.sha256(_identity(name, website).encode("utf-8")).hexdigest()[:_HASH_LEN]
    return f"{_YC_PREFIX}manual-{manual_slug(name)}-{digest}"


def is_manual(company: Company) -> bool:
    return company.batch == MANUAL_BATCH
