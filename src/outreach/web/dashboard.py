"""GET /dashboard: read-only HTML of today's drafts and their gate result, per company.

HTTP Basic (DASHBOARD_USER / DASHBOARD_PASSWORD, constant-time). "Today" = every unsent
draft (the approval queue) plus drafts sent since local midnight (guardrails.timezone).
Founder emails are masked, draft bodies and reply text are never rendered, and every value
goes through html.escape. Strict CSP, no caching, no framing.
"""

from __future__ import annotations

import html
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time
from typing import Final
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, Response

from outreach.adapters.store import Store
from outreach.domain.email import mask_email
from outreach.domain.models import Draft, Founder
from outreach.errors import NotFoundError, OutreachError
from outreach.web.auth import check_basic
from outreach.web.deps import get_deps

log = logging.getLogger(__name__)
router = APIRouter()

MAX_ROWS: Final = 300
SECURITY_HEADERS: Final = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}


_ADDRESS: Final = re.compile(r"[^\s<>\"'(),;:@]+@[^\s<>\"'(),;:@]+")


def _mask_all(text: str) -> str:
    """Free text the operator may have edited: any address in it is masked too."""
    return _ADDRESS.sub(lambda m: mask_email(m.group(0)), text)


@dataclass(frozen=True)
class Row:
    company: str
    founder: str
    email: str  # masked
    channel: str
    gate_result: str
    gate_notes: str
    approved: bool
    sent_at: str
    subject: str


def collect_rows(store: Store, tz: ZoneInfo, now: datetime) -> list[Row]:
    """Blocking Store reads (run in a worker thread). Orphan drafts are skipped."""
    midnight = datetime.combine(now.astimezone(tz).date(), time(0), tzinfo=tz)
    # Bounded reads (MARKEYE-82): the store stops at MAX_ROWS, companies are read one by one
    # for the founders shown, never the whole table.
    drafts: list[Draft] = store.list_drafts(sent=False, limit=MAX_ROWS)
    if len(drafts) < MAX_ROWS:
        drafts += store.list_drafts(sent=True, sent_since=midnight, limit=MAX_ROWS - len(drafts))
    names: dict[str, str] = {}
    founders: dict[str, Founder | None] = {}
    rows: list[Row] = []
    for d in drafts:
        if d.founder_id not in founders:
            try:
                founders[d.founder_id] = store.get_founder(d.founder_id)
            except NotFoundError:
                log.warning("dashboard_orphan_draft", extra={"founder_id": d.founder_id})
                founders[d.founder_id] = None
        f = founders[d.founder_id]
        if f is None:
            continue
        if f.company_id not in names:
            try:
                names[f.company_id] = store.get_company(f.company_id).name
            except (NotFoundError, ValueError) as exc:  # ValidationError is a ValueError
                # A missing, blank or malformed company row shows its id, never a 500.
                log.warning("dashboard_company_unreadable", extra={"error": type(exc).__name__})
                names[f.company_id] = f.company_id
        rows.append(Row(
            company=names.get(f.company_id, f.company_id), founder=f.name,
            email=mask_email(f.email), channel=d.channel.value,
            gate_result=d.gate_result.value if d.gate_result else "-",
            gate_notes=_mask_all(d.gate_notes or ""), approved=d.approved,
            sent_at=d.sent_at.astimezone(tz).strftime("%H:%M") if d.sent_at else "-",
            subject=_mask_all(d.subject or ""),
        ))  # fmt: skip
    return rows


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def render_html(rows: list[Row], day: str) -> str:
    by_company: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        by_company[r.company].append(r)
    head = ("<tr><th>Founder</th><th>Email</th><th>Channel</th><th>Gate</th>"
            "<th>Gate notes</th><th>Approved</th><th>Sent</th><th>Subject</th></tr>")  # fmt: skip
    parts = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>Outreach dashboard</title><style>",
        "body{font-family:system-ui,sans-serif;margin:2rem;color:#111}",
        "table{border-collapse:collapse;margin-bottom:2rem}",
        "th,td{border:1px solid #ccc;padding:.3rem .6rem;text-align:left;vertical-align:top}",
        "caption{text-align:left;font-weight:600;padding:.4rem 0}",
        "</style></head><body><main>",
        f"<h1>Drafts for {_e(day)}</h1>",
        f"<p>{len(rows)} draft(s), unsent plus sent today. Read only.</p>",
    ]
    if not rows:
        parts.append("<p>No drafts today.</p>")
    for company in sorted(by_company):
        parts.append(f"<table><caption>{_e(company)}</caption><thead>{head}</thead><tbody>")
        for r in by_company[company]:
            cells = (r.founder, r.email, r.channel, r.gate_result, r.gate_notes,
                     "yes" if r.approved else "no", r.sent_at, r.subject)  # fmt: skip
            parts.append("<tr>" + "".join(f"<td>{_e(c)}</td>" for c in cells) + "</tr>")
        parts.append("</tbody></table>")
    parts.append("</main></body></html>")
    return "".join(parts)


@router.get("/dashboard")
async def dashboard(request: Request) -> Response:
    deps = get_deps(request)
    s = deps.settings
    if not check_basic(request.headers.get("authorization"), s.dashboard_user,
                       s.dashboard_password):  # fmt: skip
        log.warning("dashboard_unauthorized")
        challenge = {"WWW-Authenticate": 'Basic realm="outreach", charset="UTF-8"'}
        return Response(status_code=401, headers={**challenge, **SECURITY_HEADERS})
    tz = deps.cfg.guardrails.tz
    now = deps.now()
    try:
        rows = await run_in_threadpool(collect_rows, deps.store, tz, now)
    except OutreachError as exc:
        log.error("dashboard_failed", extra={"error": type(exc).__name__})
        return Response(status_code=503, headers=SECURITY_HEADERS)
    day = now.astimezone(tz).date().isoformat()
    return HTMLResponse(render_html(rows, day), headers=SECURITY_HEADERS)
