"""GetProspect finder via a CSV the operator exports by hand (P1: no API calls).

Default path inputs/getprospect.csv (git-ignored). Headers are matched loosely:
email; full name or first + last name; domain or website (optional).
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path

from outreach.adapters.email import FinderHit, FinderQuery
from outreach.domain.email import domain_of, name_parts

log = logging.getLogger(__name__)


def _pick(headers: list[str], *options: str) -> str | None:
    norm = {h.strip().lower().replace("_", " "): h for h in headers}
    for opt in options:
        if opt in norm:
            return norm[opt]
    return None


class GetProspectCsv:
    def __init__(self, path: Path = Path("inputs/getprospect.csv")) -> None:
        self._path = path
        self._rows: list[tuple[tuple[str, str], str | None, str]] | None = None

    def _load(self) -> list[tuple[tuple[str, str], str | None, str]]:
        if self._rows is not None:
            return self._rows
        rows: list[tuple[tuple[str, str], str | None, str]] = []
        if self._path.is_file():
            with self._path.open(encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                headers = list(reader.fieldnames or [])
                email_h = _pick(headers, "email", "email address", "work email")
                full_h = _pick(headers, "full name", "name")
                first_h = _pick(headers, "first name", "firstname")
                last_h = _pick(headers, "last name", "lastname")
                dom_h = _pick(headers, "domain", "company domain", "website", "company website")
                if email_h is None:
                    log.warning("getprospect_csv_no_email_column")
                for row in reader if email_h else []:
                    email = (row.get(email_h) or "").strip().lower()
                    if "@" not in email:
                        continue
                    name = (row.get(full_h) or "") if full_h else ""
                    if not name.strip() and first_h and last_h:
                        name = f"{row.get(first_h) or ''} {row.get(last_h) or ''}"
                    parts = name_parts(name)
                    if parts is None:
                        continue
                    dom = domain_of(row.get(dom_h)) if dom_h else None
                    rows.append((parts, dom, email))
        self._rows = rows
        return rows

    name = "getprospect_csv"

    def find(self, query: FinderQuery) -> FinderHit | None:
        parts = name_parts(query.full_name)
        if parts is None:
            return None
        for row_parts, _row_domain, email in self._load():
            # Only company-domain addresses: never a personal gmail etc.
            if row_parts == parts and email.endswith("@" + query.domain):
                return FinderHit(email=email, vendor=self.name)
        return None
