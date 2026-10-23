"""POST /webhooks/agentmail: replies and bounces pushed by AgentMail (Svix-signed).

Order: size limit -> signature (401) -> parse (400) -> dedupe by payload event_id -> under
one lock: Tracker.ingest / ingest_bounce (opt-out suppression on every identity happens
here, before any signal) -> `reply(class)` signal to the company's founder_sequence ->
mark the event id processed -> 200. A failed signal or store call answers 503 without
marking, so AgentMail retries; the retry finds the event row (payload_ref), re-applies
the suppression and re-sends the signal. A bounce that arrives before the Sender has
recorded the message id (Triage `pending`, a recent unresolved claim) is also 503, not
marked, so the redelivery applies it. StateStore calls run in a worker thread. Reply
text is data: classified in memory by the P1 rules, never stored, never logged, never
followed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, Final

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from outreach.actions.track import Triage
from outreach.adapters.mailer import InboxMessageBody
from outreach.errors import OutreachError
from outreach.log import log_context
from outreach.services.agentmail import has_body, parse_inbox_message, parse_message_body
from outreach.web.body import read_limited_body
from outreach.web.deps import WebDeps, get_deps
from outreach.web.responses import reply
from outreach.web.settings import BODY_LIMITS, SIGNAL_TIMEOUT
from outreach.web.signals import SignalError, SignalResult
from outreach.web.signing import verify_svix
from outreach.workflows.contract import SIGNAL_REPLY, founder_sequence_id

log = logging.getLogger(__name__)
router = APIRouter()

RECEIVED: Final = "message.received"
BOUNCED: Final = "message.bounced"
NO_SIGNAL_CLASSES: Final = frozenset({"auto_reply"})  # out of office: the sequence goes on


class AgentMailEvent(BaseModel):
    """https://docs.agentmail.to/api-reference/webhooks/events/message-received and
    .../message-bounced. Unknown fields are ignored."""

    model_config = ConfigDict(extra="ignore")

    event_type: str = Field(min_length=1, max_length=64)
    event_id: str = Field(min_length=1, max_length=256)
    message: dict[str, Any] | None = None
    bounce: dict[str, Any] | None = None


class BadPayloadError(Exception):
    """Signed, but not a usable event (answered 400)."""


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _for_us(deps: WebDeps, obj: dict[str, Any]) -> bool:
    inbox = obj.get("inbox_id")
    return isinstance(inbox, str) and inbox.strip().lower() == deps.settings.inbox


def _triage(deps: WebDeps, event: AgentMailEvent) -> Triage | None:
    """Runs in a worker thread (blocking Store calls). None: not for this inbox."""
    if event.event_type == RECEIVED:
        raw = event.message
        if raw is None:
            raise BadPayloadError
        if not _for_us(deps, raw):
            return None
        m = parse_inbox_message(raw)
        if m is None:
            raise BadPayloadError
        get_body: Callable[[str], InboxMessageBody]
        if has_body(raw):
            body = parse_message_body(raw)
            get_body = lambda _mid: body  # noqa: E731
        else:
            get_body = deps.inbox.get_message
        return deps.tracker.ingest(m, get_body)
    raw = event.bounce
    if raw is None:
        raise BadPayloadError
    if not _for_us(deps, raw):
        return None
    sent_id = raw.get("message_id")
    if not isinstance(sent_id, str) or not sent_id.strip():
        raise BadPayloadError
    recipients = raw.get("recipients")
    if not isinstance(recipients, list):
        recipients = []
    addresses = [r["address"] for r in recipients
                 if isinstance(r, dict) and isinstance(r.get("address"), str)]  # fmt: skip
    return deps.tracker.ingest_bounce(event.event_id, sent_id, addresses,
                                      _parse_time(raw.get("timestamp")))  # fmt: skip


def _should_signal(t: Triage) -> bool:
    return (t.kind in ("reply", "seen") and t.company_id is not None
            and t.reply_class is not None and t.reply_class not in NO_SIGNAL_CLASSES)  # fmt: skip


@router.post("/webhooks/agentmail")
async def agentmail_webhook(request: Request) -> JSONResponse:
    deps = get_deps(request)
    body = await read_limited_body(request, BODY_LIMITS["agentmail"])
    h = request.headers
    if not verify_svix(deps.settings.agentmail_key_bytes, h.get("svix-id"),
                       h.get("svix-timestamp"), h.get("svix-signature"), body,
                       deps.unix()):  # fmt: skip
        log.warning("webhook_rejected", extra={"source": "agentmail"})
        return reply(401)
    try:
        event = AgentMailEvent.model_validate_json(body)
    except ValidationError:
        log.warning("webhook_bad_payload", extra={"source": "agentmail"})
        return reply(400)
    if event.event_type not in (RECEIVED, BOUNCED):
        log.info("webhook_ignored", extra={"source": "agentmail", "event_type": event.event_type})
        return reply(200)
    dedupe = deps.dedupe_agentmail  # blocking StateStore: always in a worker thread
    if await run_in_threadpool(dedupe.seen, event.event_id):
        log.info("webhook_duplicate", extra={"source": "agentmail"})
        return reply(200)
    async with deps.agentmail_lock:
        if await run_in_threadpool(dedupe.seen, event.event_id):  # a parallel one finished
            log.info("webhook_duplicate", extra={"source": "agentmail"})
            return reply(200)
        try:
            triage = await run_in_threadpool(_triage, deps, event)
        except BadPayloadError:
            log.warning("webhook_bad_payload", extra={"source": "agentmail"})
            return reply(400)
        except OutreachError as exc:  # store / inbox down: AgentMail retries
            log.error("webhook_processing_failed",
                      extra={"source": "agentmail", "error": type(exc).__name__})  # fmt: skip
            return reply(503)
        if triage is None:
            log.info("webhook_ignored", extra={"source": "agentmail", "event_type": "other_inbox"})
            await run_in_threadpool(dedupe.mark, event.event_id)
            return reply(200)
        if triage.kind == "pending":  # the send is not recorded yet: AgentMail redelivers
            log.warning("webhook_bounce_pending", extra={"source": "agentmail"})
            return reply(503)
        company_id = triage.company_id
        workflow_id = founder_sequence_id(company_id) if company_id else None
        with log_context(company_id=company_id, founder_id=triage.founder_id, stage="triage",
                         workflow_id=workflow_id):  # fmt: skip
            log.info("webhook_triaged", extra={"kind": triage.kind,
                                               "reply_class": triage.reply_class,
                                               "stop": triage.stop})  # fmt: skip
            if workflow_id is not None and _should_signal(triage):
                try:
                    result = await deps.signaler.signal(workflow_id, SIGNAL_REPLY,
                                                        triage.reply_class,
                                                        timeout=SIGNAL_TIMEOUT)  # fmt: skip
                except SignalError as exc:
                    log.error("signal_failed", extra={"signal": SIGNAL_REPLY, "error": str(exc)})
                    return reply(503)  # suppression (if any) is already applied
                if result is SignalResult.NO_WORKFLOW:
                    log.warning("sequence_not_found", extra={"signal": SIGNAL_REPLY})
                else:
                    log.info("signal_sent", extra={"signal": SIGNAL_REPLY})
        await run_in_threadpool(dedupe.mark, event.event_id)
    return reply(200)
