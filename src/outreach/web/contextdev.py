"""POST /webhooks/contextdev: Context.dev monitor events, verified with WEBHOOK_SECRET.

Minimal until T19: the event id, event name and arrival time are appended to the state key
`contextdev_events` (newest MAX_EVENTS kept). The body is never stored or logged, and no
workflow is signalled yet.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Final

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from outreach.errors import StateError
from outreach.web.body import read_limited_body
from outreach.web.deps import WebDeps, get_deps
from outreach.web.responses import reply
from outreach.web.settings import BODY_LIMITS
from outreach.web.signing import verify_context

log = logging.getLogger(__name__)
router = APIRouter()

EVENTS_KEY: Final = "contextdev_events"
MAX_EVENTS: Final = 500
_EVENT_ID: Final = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_EVENT_NAME: Final = re.compile(r"[^a-z0-9._-]")


def _record(deps: WebDeps, event_id: str, event: str) -> None:
    raw = deps.state.get(EVENTS_KEY)
    try:
        events = json.loads(raw) if raw else []
    except ValueError:
        events = []
    if not isinstance(events, list):
        events = []
    if any(isinstance(e, dict) and e.get("id") == event_id for e in events):
        return  # already recorded (dedupe state was lost or a parallel delivery won)
    events.append({"id": event_id, "event": event, "at": deps.now().isoformat()})
    deps.state.put(EVENTS_KEY, json.dumps(events[-MAX_EVENTS:]))


@router.post("/webhooks/contextdev")
async def contextdev_webhook(request: Request) -> JSONResponse:
    deps = get_deps(request)
    body = await read_limited_body(request, BODY_LIMITS["contextdev"])
    h = request.headers
    if not verify_context(deps.settings.contextdev_secret.get_secret_value(),
                          h.get("x-context-signature"), body, deps.unix()):  # fmt: skip
        log.warning("webhook_rejected", extra={"source": "contextdev"})
        return reply(401)
    event_id = h.get("x-context-id") or ""
    if not _EVENT_ID.match(event_id):
        log.warning("webhook_bad_payload", extra={"source": "contextdev"})
        return reply(400)
    event = _EVENT_NAME.sub("", (h.get("x-context-event") or "").lower())[:64] or "unknown"
    dedupe = deps.dedupe_contextdev  # blocking StateStore: always in a worker thread
    # one delivery at a time: _record's read-modify-write of EVENTS_KEY never interleaves
    async with deps.contextdev_lock:
        if await run_in_threadpool(dedupe.seen, event_id):
            log.info("webhook_duplicate", extra={"source": "contextdev"})
            return reply(200)
        try:
            await run_in_threadpool(_record, deps, event_id, event)
        except StateError:  # not recorded: Context.dev retries a 5xx
            log.error("contextdev_record_failed", extra={"source": "contextdev"})
            return reply(503)
        await run_in_threadpool(dedupe.mark, event_id)
    log.info("contextdev_event", extra={"event": event})
    return reply(200)
