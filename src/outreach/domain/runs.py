"""Run record rules (MARKEYE-91 PR 2): keys, error classes, clean reasons, failure report.

Pure: no I/O. A reason never carries an email address or a dash, and is capped short.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final

from outreach.domain.enums import RunStatus, Stage
from outreach.domain.failures import FIX_HINTS, error_classes
from outreach.domain.models import RunRecord
from outreach.domain.text import sanitize_dashes

REASON_MAX: Final = 200
DEFAULT_CLASS: Final = "StageFailed"
EMAIL_MASK: Final = "[email]"
CLASS_MAX: Final = 80  # RunRecord.error_class max_length
# Any local@domain, dotless domains too (user@localhost).
_EMAIL = re.compile(r"[\w.+%-]+@[\w-]+(?:\.[\w-]+)*")
_URL = re.compile(r"\bhttps?://\S+", re.IGNORECASE)
# Quoted text can be draft or vendor content. Matching quote pairs is fragile (possessives,
# apostrophes inside, unclosed quotes), so everything from the first OPENING quote on is
# masked. An opening single quote has no letter before it, so couldn't and vendor's stay.
_OPEN_QUOTE = re.compile(r"(?<!\w)'|\"")
_LEADING_CLASS = re.compile(r"^([A-Z][A-Za-z]+(?:Error|Failed|Stopped))\b")


_SINCE = re.compile(r"^(\d{1,4})([mhdw])$")
_UNITS: Final = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
SINCE_MAX: Final = timedelta(days=366)


def parse_since(text: str) -> timedelta:
    """`30m`, `12h`, `1d`, `2w` -> timedelta (at most a year). ValueError names `since`."""
    m = _SINCE.match(text.strip().lower())
    delta = timedelta(**{_UNITS[m.group(2)]: int(m.group(1))}) if m else None
    if delta is None or delta <= timedelta(0) or delta > SINCE_MAX:
        raise ValueError(f"since must look like 30m, 12h, 1d or 2w (got {text!r})")
    return delta


def make_run_key(record_id: str, stage: Stage, at: datetime) -> str:
    stamp = at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return f"{record_id}:{stage.value}:{stamp}"


def error_class_of(error: str | None) -> str:
    """The error class a failed result names (`VendorError: ...`, `... (AuthError)`), else
    StageFailed."""
    text = (error or "").strip()
    lead = _LEADING_CLASS.match(text)
    if lead:
        return lead.group(1)[:CLASS_MAX]
    known = error_classes(text)
    return known[0] if known else DEFAULT_CLASS


def short_reason(text: str | None) -> str | None:
    """Cut at the first opening quote, URLs and email addresses masked, dashes replaced, one
    line, at most REASON_MAX characters. Only for reasons the pipeline wrote; exception text
    is never kept."""
    if text is None or not text.strip():
        return None
    clean = " ".join(text.split())
    quote = _OPEN_QUOTE.search(clean)
    if quote:
        clean = clean[: quote.start()] + "[text]"
    clean = _EMAIL.sub(EMAIL_MASK, _URL.sub("[url]", clean))
    return sanitize_dashes(clean)[:REASON_MAX]


@dataclass
class FailureRow:
    stage: str
    error_class: str
    count: int = 0
    companies: list[str] = field(default_factory=list)
    founders: list[str] = field(default_factory=list)
    last_at: datetime | None = None
    last_reason: str | None = None

    @property
    def fix(self) -> str | None:
        return FIX_HINTS.get(self.error_class)


def failure_report(runs: Iterable[RunRecord]) -> list[FailureRow]:
    """Failed runs grouped by (stage, error class), first seen first."""
    rows: dict[tuple[str, str], FailureRow] = {}
    seen: dict[tuple[str, str], tuple[dict[str, None], dict[str, None]]] = {}  # ordered sets
    for r in runs:
        if r.status is not RunStatus.FAILED:
            continue
        cls = r.error_class or DEFAULT_CLASS
        key = (r.stage.value, cls)
        row = rows.setdefault(key, FailureRow(r.stage.value, cls))
        companies, founders = seen.setdefault(key, ({}, {}))
        row.count += 1
        if r.company_id:
            companies[r.company_id] = None
        if r.founder_id:
            founders[r.founder_id] = None
        if row.last_at is None or r.at >= row.last_at:
            row.last_at, row.last_reason = r.at, r.reason
    for key, row in rows.items():
        row.companies, row.founders = list(seen[key][0]), list(seen[key][1])
    return list(rows.values())
