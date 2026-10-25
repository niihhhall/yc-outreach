"""Per-draft Approve and Reject from Slack (MARKEYE-92 slice B).

Called by `slack_webhook` after the signature and the approver allow-list have passed.
Approve ticks the draft in the store (approved, review fields) and wakes the sequence with the
idempotent `approve` signal. Reject opens a Slack form (views.open) that requires a reason; the
submission stores the rejection and never signals the workflow, never suppresses the founder and
never touches another draft. Every click re-checks the draft: it must exist, belong to the
company in the button, be unsent, gated, not suppressed, not rejected, and its content hash must
still match (a stale message is refused). Logs carry ids and booleans only: never draft text,
the reason, a Slack user id, the token or a response_url.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from starlette.background import BackgroundTask
from starlette.responses import JSONResponse

from outreach.domain.enums import ReviewStatus
from outreach.domain.models import Draft, Founder
from outreach.domain.review import (
    DraftRef,
    approved_update,
    content_hash,
    parse_draft_value,
    refusal,
    rejected_update,
)
from outreach.errors import NotFoundError, OutreachError
from outreach.log import log_context
from outreach.services.notify import CHANNEL_LABELS, reviewed_blocks, slack_when
from outreach.web.deps import WebDeps
from outreach.web.responses import reply
from outreach.web.settings import SLACK_SIGNAL_TIMEOUT
from outreach.web.signals import SignalError, SignalResult
from outreach.web.slack_update import is_slack_response_url
from outreach.workflows.contract import SIGNAL_APPROVE, founder_sequence_id

log = logging.getLogger(__name__)

REJECT_CALLBACK_ID: Final = "reject_draft_modal"
REASON_BLOCK: Final = "reason_block"
REASON_ACTION: Final = "reason"
REASON_MAX: Final = 2000
REASON_SHOWN: Final = 200
SLACK_ID: Final = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
NOTES: Final = {
    "missing": "That draft no longer exists. Nothing changed.",
    "wrong_company": "That button does not match its company. Nothing changed.",
    "sent": "That draft was already sent. Nothing changed.",
    "suppressed": "That founder is suppressed. Nothing changed.",
    "ungated": "That draft has not passed the gate yet. Nothing changed.",
    "rejected": "That draft was rejected. Nothing changed.",
    "changes_requested": "Changes were requested for that draft. Nothing changed.",
    "stale": "The draft changed after this message was posted. Use the newest message.",
    "already_reviewed": "That draft was already approved. Nothing changed.",
}
NO_BOT_NOTE: Final = "SLACK_BOT_TOKEN is not set on the web service, so the form cannot open."
FORM_FAILED_NOTE: Final = "The reject form could not be opened. Press Reject again."


@dataclass(frozen=True)
class Loaded:
    draft: Draft | None
    founder: Founder | None
    suppressed: bool


def _load(deps: WebDeps, ref: DraftRef) -> Loaded:
    """Blocking store reads; run in a worker thread. NotFoundError means missing."""
    try:
        draft = deps.store.get_draft(ref.draft_id)
        founder = deps.store.get_founder(draft.founder_id)
    except NotFoundError:
        return Loaded(None, None, False)
    suppressed = deps.store.is_suppressed(
        email=founder.email, founder_id=founder.id,
        linkedin_url=founder.linkedin_url, x_handle=founder.x_handle,
    )  # fmt: skip
    return Loaded(draft, founder, suppressed)


async def _check(deps: WebDeps, ref: DraftRef, *, reject: bool) -> tuple[Loaded, str | None] | None:
    """(loaded, refusal code) or None when the store could not be read (answer 503)."""
    try:
        loaded = await asyncio.to_thread(_load, deps, ref)
    except OutreachError as exc:
        log.error("review_load_failed", extra={"error": type(exc).__name__})
        return None
    code = refusal(loaded.draft, loaded.founder, ref, suppressed=loaded.suppressed,
                   reject=reject)  # fmt: skip
    return loaded, code


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def _post_to_response_url(deps: WebDeps, data: dict[str, Any], body: dict[str, Any]) -> None:
    """Best-effort POST to the click's response_url (only hooks.slack.com/actions/)."""
    url = data.get("response_url")
    if not is_slack_response_url(url):
        if url is not None:
            log.warning("slack_update_skipped", extra={"reason": "foreign_response_url"})
        return
    try:
        await deps.slack_update(str(url), body)
    except Exception as exc:  # never the URL, never a traceback
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})


def _header(data: dict[str, Any]) -> str:
    message = data.get("message")
    text = message.get("text") if isinstance(message, dict) else None
    return text if isinstance(text, str) and text else "Draft review"


async def _note_only(deps: WebDeps, data: dict[str, Any], note: str) -> None:
    """A private note to the clicker; the review message keeps its buttons."""
    await _post_to_response_url(deps, data, {"response_type": "ephemeral",
                                             "replace_original": False, "text": note})  # fmt: skip


def _answer(deps: WebDeps, data: dict[str, Any], note: str) -> JSONResponse:
    response = reply(200)
    response.background = BackgroundTask(_note_only, deps, data, note)
    return response


def user_id_of(data: dict[str, Any]) -> str:
    """Slack member id of the clicker ('' when absent). Shared with web/slack.py."""
    user = data.get("user")
    uid = user.get("id") if isinstance(user, dict) else None
    return uid if isinstance(uid, str) else ""


async def approve_draft(deps: WebDeps, data: dict[str, Any], value: object) -> JSONResponse:
    ref = parse_draft_value(value)
    if ref is None:
        log.warning("webhook_bad_payload", extra={"source": "slack"})
        return reply(400)
    # check, write and signal run under the draft's lock (see _fresh for the second layer)
    with log_context(company_id=ref.company_id, stage="review"):
        async with deps.review_locks.hold(ref.draft_id):
            return await _approve_locked(deps, data, ref)


async def _fresh(deps: WebDeps, ref: DraftRef, seen: Draft, *, reject: bool) -> str | None:
    """Second layer: re-read the draft right before the write and refuse when it is no longer
    what the first read saw. Airtable has no conditional update, so a change made outside this
    process (an edit, a gate re-run) between the read and the write can only be caught here.
    The Slice C redraft runs in the worker process and will need its own guard."""
    again = await _check(deps, ref, reject=reject)
    if again is None:
        return "unreadable"
    loaded, code = again
    if code is not None or loaded.draft is None:
        return code or "missing"
    now = loaded.draft
    if (now.review_status, now.approved, content_hash(now)) != (
        seen.review_status,
        seen.approved,
        content_hash(seen),
    ):
        return "stale"
    return None


async def _approve_locked(deps: WebDeps, data: dict[str, Any], ref: DraftRef) -> JSONResponse:
    checked = await _check(deps, ref, reject=False)
    if checked is None:
        return reply(503)
    loaded, code = checked
    if code is not None or loaded.draft is None:
        log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": code,
                                             "action": "approve"})  # fmt: skip
        return _answer(deps, data, NOTES.get(code or "missing", NOTES["missing"]))
    draft = loaded.draft
    user_id = user_id_of(data)
    if not (draft.review_status is ReviewStatus.APPROVED and draft.approved):
        changed = await _fresh(deps, ref, draft, reject=False)
        if changed == "unreadable":
            return reply(503)
        if changed is not None:
            log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": changed,
                                                 "action": "approve"})  # fmt: skip
            return _answer(deps, data, NOTES.get(changed, NOTES["stale"]))
        try:
            updated = approved_update(draft, user_id, deps.now())
            await asyncio.to_thread(deps.store.update_draft, updated)
        except (OutreachError, ValueError) as exc:
            log.error("review_write_failed", extra={"draft_id": ref.draft_id,
                                                    "error": type(exc).__name__})  # fmt: skip
            return reply(503)
        by, at = user_id, deps.now()
        log.info("draft_approved", extra={"draft_id": ref.draft_id})
    else:
        by, at = draft.reviewed_by or user_id, draft.reviewed_at or deps.now()
        log.info("draft_already_approved", extra={"draft_id": ref.draft_id})
    workflow_id = founder_sequence_id(ref.company_id)
    try:  # idempotent: also finishes a click whose first signal failed
        result = await deps.signaler.signal(workflow_id, SIGNAL_APPROVE, None,
                                            timeout=SLACK_SIGNAL_TIMEOUT)  # fmt: skip
    except SignalError as exc:
        log.error("signal_failed", extra={"signal": SIGNAL_APPROVE, "error": str(exc)})
        return reply(503)
    if result is SignalResult.NO_WORKFLOW:
        log.warning("sequence_not_found", extra={"signal": SIGNAL_APPROVE})
    response = reply(200)
    response.background = BackgroundTask(_show_approved, deps, data, by, at)
    return response


async def _show_approved(deps: WebDeps, data: dict[str, Any], by: str, at: datetime) -> None:
    try:
        header = _header(data)
        note = f"Approved by <@{by}> at {slack_when(at.timestamp())}"
        body = {"replace_original": True, "text": header,
                "blocks": reviewed_blocks(header, note)}  # fmt: skip
    except Exception as exc:  # best-effort
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})
        return
    await _post_to_response_url(deps, data, body)


def _slack_id(value: object) -> str:
    return value if isinstance(value, str) and SLACK_ID.match(value) else ""


def _where(data: dict[str, Any]) -> tuple[str, str]:
    """Channel id and message ts of the clicked review message ('' when absent)."""
    container = data.get("container")
    channel_obj = data.get("channel")
    message = data.get("message")
    channel = _slack_id(container.get("channel_id")) if isinstance(container, dict) else ""
    if not channel and isinstance(channel_obj, dict):
        channel = _slack_id(channel_obj.get("id"))
    ts = _slack_id(container.get("message_ts")) if isinstance(container, dict) else ""
    if not ts and isinstance(message, dict):
        ts = _slack_id(message.get("ts"))
    return channel, ts


def reject_view(ref: DraftRef, channel: str, ts: str) -> dict[str, Any]:
    meta = {"company_id": ref.company_id, "draft_id": ref.draft_id,
            "content_hash": ref.content_hash, "channel": channel, "ts": ts}  # fmt: skip
    return {
        "type": "modal",
        "callback_id": REJECT_CALLBACK_ID,
        "private_metadata": json.dumps(meta),
        "title": {"type": "plain_text", "text": "Reject draft"},
        "submit": {"type": "plain_text", "text": "Reject draft"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [{
            "type": "input", "block_id": REASON_BLOCK,
            "label": {"type": "plain_text", "text": "Why are you rejecting this draft?"},
            "element": {"type": "plain_text_input", "action_id": REASON_ACTION,
                        "multiline": True, "max_length": REASON_MAX},
        }],
    }  # fmt: skip


async def open_reject_form(deps: WebDeps, data: dict[str, Any], value: object) -> JSONResponse:
    ref = parse_draft_value(value)
    if ref is None:
        log.warning("webhook_bad_payload", extra={"source": "slack"})
        return reply(400)
    with log_context(company_id=ref.company_id, stage="review"):
        checked = await _check(deps, ref, reject=True)
        if checked is None:
            return reply(503)
        _, code = checked
        if code is not None:
            log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": code,
                                                 "action": "reject"})  # fmt: skip
            return _answer(deps, data, NOTES[code])
        if deps.slack_views is None:
            log.warning("slack_bot_token_missing", extra={"draft_id": ref.draft_id})
            return _answer(deps, data, NO_BOT_NOTE)
        trigger = data.get("trigger_id")
        channel, ts = _where(data)
        opened = isinstance(trigger, str) and bool(trigger) and await deps.slack_views.open_modal(
            trigger, reject_view(ref, channel, ts))  # fmt: skip
        if not opened:
            log.warning("reject_form_failed", extra={"draft_id": ref.draft_id})
            return _answer(deps, data, FORM_FAILED_NOTE)
    return reply(200)


def _errors(message: str) -> JSONResponse:
    return JSONResponse({"response_action": "errors", "errors": {REASON_BLOCK: message}})


def _reason(view: dict[str, Any]) -> str:
    state = view.get("state")
    values = state.get("values") if isinstance(state, dict) else None
    block = values.get(REASON_BLOCK) if isinstance(values, dict) else None
    field = block.get(REASON_ACTION) if isinstance(block, dict) else None
    raw = field.get("value") if isinstance(field, dict) else None
    return raw if isinstance(raw, str) else ""


def _metadata(view: dict[str, Any]) -> tuple[DraftRef, str, str] | None:
    try:
        meta = json.loads(view.get("private_metadata") or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    ref = parse_draft_value(
        f"{meta.get('company_id')}|{meta.get('draft_id')}|{meta.get('content_hash')}"
    )
    if ref is None:
        return None
    return ref, _slack_id(meta.get("channel")), _slack_id(meta.get("ts"))


async def reject_submission(deps: WebDeps, data: dict[str, Any]) -> JSONResponse:
    """view_submission of the reject form. The caller already checked signature and approver."""
    view = data.get("view")
    if not isinstance(view, dict) or view.get("callback_id") != REJECT_CALLBACK_ID:
        log.info("webhook_ignored", extra={"source": "slack"})
        return reply(200)
    parsed = _metadata(view)
    if parsed is None:
        log.warning("webhook_bad_payload", extra={"source": "slack"})
        return reply(400)
    ref, channel, ts = parsed
    reason = _reason(view).strip()
    if not reason:
        return _errors("A reason is required")
    if len(reason) > REASON_MAX:
        return _errors(f"At most {REASON_MAX} characters")
    with log_context(company_id=ref.company_id, stage="review"):
        async with deps.review_locks.hold(ref.draft_id):
            return await _reject_locked(deps, data, ref, reason, channel, ts)


async def _reject_locked(deps: WebDeps, data: dict[str, Any], ref: DraftRef, reason: str,
                         channel: str, ts: str) -> JSONResponse:  # fmt: skip
    checked = await _check(deps, ref, reject=True)
    if checked is None:
        return reply(503)
    loaded, code = checked
    if code is not None or loaded.draft is None:
        log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": code,
                                             "action": "reject_submit"})  # fmt: skip
        return _errors(NOTES.get(code or "missing", NOTES["missing"]))
    changed = await _fresh(deps, ref, loaded.draft, reject=True)
    if changed == "unreadable":
        return reply(503)
    if changed is not None:
        log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": changed,
                                             "action": "reject_submit"})  # fmt: skip
        return _errors(NOTES.get(changed, NOTES["stale"]))
    user_id = user_id_of(data)
    try:
        updated = rejected_update(loaded.draft, user_id, deps.now(), reason)
        await asyncio.to_thread(deps.store.update_draft, updated)
    except (OutreachError, ValueError) as exc:
        log.error("review_write_failed", extra={"draft_id": ref.draft_id,
                                                "error": type(exc).__name__})  # fmt: skip
        return reply(503)
    log.info("draft_rejected", extra={"draft_id": ref.draft_id})

    response = JSONResponse({"response_action": "clear"})
    if channel and ts:
        response.background = BackgroundTask(
            _show_rejected,
            deps,
            channel,
            ts,
            user_id,
            reason,
            CHANNEL_LABELS[loaded.draft.channel],
        )
    return response


async def _show_rejected(
    deps: WebDeps, channel: str, ts: str, user_id: str, reason: str, label: str
) -> None:
    """chat.update of the original review message (best-effort)."""
    if deps.slack_views is None:
        return
    try:
        shown = _escape(reason[:REASON_SHOWN])
        header = f"{label} draft"
        note = f"Rejected by <@{user_id}>: {shown}"
        await deps.slack_views.update_message(channel, ts, f"{header}: rejected",
                                              reviewed_blocks(header, note))  # fmt: skip
    except Exception as exc:  # the rejection is stored; the edit is an extra
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})
