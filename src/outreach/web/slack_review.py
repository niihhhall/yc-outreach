"""Per-draft Approve and Reject from Slack (MARKEYE-92 slice B, B2).

Called by `slack_webhook` after the signature and the approver allow-list have passed.
Slack wants an answer within 3 seconds and the Airtable reads and writes can take longer, so
every handler here does only cheap local work (parse and validate), answers 200 at once and
hands the store and Temporal work to a background task kept in `deps.tasks`. Nothing awaits a
store call or a signal on the request path. The outcome is reported in the message itself.

Approve replaces the message with "Working on it...", ticks the draft (approved, review fields),
wakes the sequence with the idempotent `review(draft_id)` signal and shows the final state; if a
check refuses or the save fails, the original message comes back with a short note on top.
Reject opens a Slack form (views.open) FIRST, from the payload alone (a trigger_id lives 3
seconds); the submission stores the rejection in the background, wakes the sequence with
`review(draft_id)` (a failure is logged only), never suppresses the founder and never touches
another draft. Every action re-checks the draft (and its change round): it
must exist, belong to the company in the button, be unsent, gated, not suppressed, not
rejected, and its content hash must still match (a stale message is refused). Logs carry ids,
outcomes and durations only: never draft text, the reason, a Slack user id, the token or a
response_url.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from starlette.responses import JSONResponse

from outreach.domain.enums import ReviewStatus
from outreach.domain.models import Draft, Founder
from outreach.domain.review import (
    MAX_CHANGE_ROUNDS,
    DraftRef,
    ReviewAction,
    approved_update,
    content_hash,
    draft_value,
    parse_draft_value,
    refusal,
    rejected_update,
)
from outreach.errors import NotFoundError, OutreachError
from outreach.log import log_context
from outreach.services.notify import CHANNEL_LABELS, rejected_blocks, reviewed_blocks, slack_when
from outreach.web.deps import WebDeps
from outreach.web.responses import reply
from outreach.web.settings import SLACK_SIGNAL_TIMEOUT
from outreach.web.signals import SignalError, SignalResult
from outreach.web.slack_update import SlackEditError, is_slack_response_url
from outreach.workflows.contract import SIGNAL_REVIEW, founder_sequence_id

log = logging.getLogger(__name__)
REJECT_CALLBACK_ID: Final = "reject_draft_modal"
REASON_BLOCK: Final = "reason_block"
REASON_ACTION: Final = "reason"
REASON_MAX: Final = 2000
REASON_SHOWN: Final = 200
SIGNALLED_KEPT: Final = 1024
NOTE_BLOCK_ID: Final = "review_note"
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
    "round_limit": (
        f"This draft reached {MAX_CHANGE_ROUNDS} change rounds. "
        "It is in the human queue: edit it in Airtable."
    ),
    "not_rejected": "That draft is not rejected. Nothing changed.",
    "nothing_to_retry": "There is no redraft to retry for that draft. Nothing changed.",
}
NO_BOT_NOTE: Final = "SLACK_BOT_TOKEN is not set on the web service, so the form cannot open."
FORM_FAILED_NOTE: Final = "The reject form could not be opened. Press Reject again."
WORKING_NOTE: Final = "Working on it..."
SAVE_APPROVE_NOTE: Final = "Could not save, press Approve again"
SIGNAL_APPROVE_NOTE: Final = (
    "Approval saved, but the sequence could not be notified. Press Approve again"
)
RESTART_APPROVE_NOTE: Final = "The service restarted, press Approve again"
RESTART_REJECT_NOTE: Final = "The service restarted, open the form again"
CANCEL_COMMIT_WAIT: Final = 4.0  # seconds a cancelled task waits for its write and signal
CANCEL_CLEANUP_TIMEOUT: Final = 6.0  # seconds the whole post-cancel cleanup may take
SAVE_REJECT_NOTE: Final = "Could not save, open the form again"
LOAD_FAILED_NOTE: Final = "Could not read that draft, try again."
# The draft is in a final state; its message already shows it, so a refused click must not
# restore its own (stale) copy of the message. The clicker gets a private note instead.
TERMINAL_REFUSALS: Final = frozenset(
    {"refused:rejected", "refused:sent", "refused:already_reviewed"}
)


@dataclass(frozen=True)
class Rejected:
    """What the rejected message shows: the channel label and the Redraft button."""

    label: str
    value: str  # button value of the redraft (company|draft|hash)
    can_redraft: bool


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


async def check(
    deps: WebDeps, ref: DraftRef, *, action: ReviewAction
) -> tuple[Loaded, str | None] | None:
    """(loaded, refusal code) or None when the store could not be read."""
    try:
        loaded = await asyncio.to_thread(_load, deps, ref)
    except OutreachError as exc:
        log.error("review_load_failed", extra={"error": type(exc).__name__})
        return None
    code = refusal(loaded.draft, loaded.founder, ref, suppressed=loaded.suppressed,
                   action=action)  # fmt: skip
    return loaded, code


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _log_edit(action: str, ok: bool, code: str | None = None) -> None:
    """One line per message edit: which edit and whether Slack applied it (never text)."""
    log.log(logging.INFO if ok else logging.WARNING, "review_message_edited",
            extra={"action": action, "ok": ok, "code": code})  # fmt: skip


async def post_to_response_url(
    deps: WebDeps, data: dict[str, Any], body: dict[str, Any], action: str = "edit"
) -> None:
    """Best-effort POST to the click's response_url (only hooks.slack.com/actions/)."""
    url = data.get("response_url")
    if not is_slack_response_url(url):
        if url is not None:
            log.warning("slack_update_skipped", extra={"reason": "foreign_response_url"})
        log.warning("review_message_not_edited",
                    extra={"action": action, "has_url": url is not None})  # fmt: skip
        return
    try:
        await deps.slack_update(str(url), body)
    except SlackEditError as exc:  # Slack said no: the message did not change
        _log_edit(action, False, exc.code)
        return
    except Exception as exc:  # never the URL, never a traceback
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})
        _log_edit(action, False, type(exc).__name__)
        return
    _log_edit(action, True)


def _header(data: dict[str, Any]) -> str:
    message = data.get("message")
    text = message.get("text") if isinstance(message, dict) else None
    return text if isinstance(text, str) and text else "Draft review"


async def note_only(deps: WebDeps, data: dict[str, Any], note: str) -> None:
    """A private note to the clicker; the review message keeps its buttons."""
    await post_to_response_url(deps, data, {"response_type": "ephemeral",
                                             "replace_original": False, "text": note},
                                "note")  # fmt: skip


def log_click(action: str, draft_id: str, outcome: str, started: float) -> None:
    """One INFO line per click or submit: ids and the outcome only, never text."""
    log.info("review_click", extra={
        "action": action, "draft_id": draft_id, "outcome": outcome,
        "duration_ms": round((time.monotonic() - started) * 1000, 1),
    })  # fmt: skip


def _original_blocks(data: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The clicked message's blocks (minus an earlier restore note), or None when unusable."""
    message = data.get("message")
    blocks = message.get("blocks") if isinstance(message, dict) else None
    if not isinstance(blocks, list) or not blocks or not all(isinstance(b, dict) for b in blocks):
        return None
    return [b for b in blocks if b.get("block_id") != NOTE_BLOCK_ID]


def _working_body(data: dict[str, Any]) -> dict[str, Any]:
    header = _header(data)
    return {"replace_original": True, "text": header,
            "blocks": reviewed_blocks(header, WORKING_NOTE)}  # fmt: skip


async def _restore(deps: WebDeps, data: dict[str, Any], note: str) -> None:
    """Put the original message back with `note` on top; without its blocks, a private note."""
    blocks = _original_blocks(data)
    if blocks is None:
        await note_only(deps, data, note)
        return
    top = {"type": "context", "block_id": NOTE_BLOCK_ID,
           "elements": [{"type": "mrkdwn", "text": note}]}  # fmt: skip
    await post_to_response_url(deps, data, {"replace_original": True, "text": _header(data),
                                             "blocks": [top, *blocks]}, "restore")  # fmt: skip


def user_id_of(data: dict[str, Any]) -> str:
    """Slack member id of the clicker ('' when absent). Shared with web/slack.py."""
    user = data.get("user")
    uid = user.get("id") if isinstance(user, dict) else None
    return uid if isinstance(uid, str) else ""


def _mark_signalled(deps: WebDeps, draft_id: str) -> None:
    deps.signalled[draft_id] = None
    while len(deps.signalled) > SIGNALLED_KEPT:
        del deps.signalled[next(iter(deps.signalled))]


async def approve_draft(deps: WebDeps, data: dict[str, Any], value: object,
                        started: float | None = None) -> JSONResponse:  # fmt: skip
    ref = parse_draft_value(value)
    if ref is None:
        log.warning("webhook_bad_payload", extra={"source": "slack"})
        return reply(400)
    deps.tasks.spawn(_approve_task(deps, data, ref, started or time.monotonic()))
    return reply(200)


async def _approve_task(deps: WebDeps, data: dict[str, Any], ref: DraftRef,
                        started: float) -> None:  # fmt: skip
    with log_context(company_id=ref.company_id, stage="review"):
        outcome = "lock_failed"  # only the lock can fail before _approve_flow sets it
        try:  # check, write, signal AND the message edit run under the draft's lock, so a
            # click queued behind a Reject cannot overwrite the rejection with its stale copy
            async with deps.review_locks.hold(ref.draft_id):
                progress = Progress()
                try:
                    outcome = await _approve_flow(deps, data, ref, progress)
                except asyncio.CancelledError:  # shutdown: do not leave "Working on it..."
                    await best_effort(_approve_cancelled(deps, data, progress))
                    log_click("approve", ref.draft_id, "cancelled", started)
                    raise
        except Exception as exc:  # the lock itself failed: nothing was edited
            log.error("review_task_failed", extra={"error": type(exc).__name__})
        log_click("approve", ref.draft_id, outcome, started)


async def _approve_flow(deps: WebDeps, data: dict[str, Any], ref: DraftRef,
                        progress: Progress) -> str:  # fmt: skip
    """Check, write, signal and the final message edit. Every path that ends after the Working
    edit leaves a non-Working message: approved, the stored final state, or the original."""
    try:
        outcome, note, final = await _approve_locked(deps, data, ref, progress)
    except Exception as exc:  # never leave the message on "Working on it..."
        log.error("review_task_failed", extra={"error": type(exc).__name__})
        outcome, note, final = "save_failed", SAVE_APPROVE_NOTE, None
    if final is not None:
        await _show_approved(deps, data, *final)
    elif outcome in TERMINAL_REFUSALS and progress.working:
        await _show_terminal(deps, data, ref, outcome, note or SAVE_APPROVE_NOTE)
    elif outcome in TERMINAL_REFUSALS:  # the message already shows the final state
        await note_only(deps, data, note or SAVE_APPROVE_NOTE)
    else:
        await _restore(deps, data, note or SAVE_APPROVE_NOTE)
    return outcome


async def best_effort(coro: Coroutine[Any, Any, None]) -> None:
    """Run cleanup work after a cancel: shielded (a second cancel cannot cut it) and bounded."""
    task = asyncio.ensure_future(coro)
    try:
        await asyncio.wait_for(asyncio.shield(task), CANCEL_CLEANUP_TIMEOUT)
    except Exception as exc:  # includes the timeout: the cleanup is a courtesy
        task.cancel()  # wait_for only cancelled the shield: stop the cleanup itself
        await asyncio.gather(task, return_exceptions=True)  # and retrieve its outcome
        log.warning("review_cleanup_failed", extra={"error": type(exc).__name__})


async def committed[T](commit: asyncio.Future[T] | None) -> T | None:
    """The result of the critical section once it has finished (waits a bounded time for one
    that is still running; it is never cancelled). None when it has not run or did not finish."""
    if commit is None:
        return None
    if not commit.done():
        await asyncio.wait({commit}, timeout=CANCEL_COMMIT_WAIT)
    if commit.done() and not commit.cancelled() and commit.exception() is None:
        return commit.result()
    return None


async def _approve_cancelled(deps: WebDeps, data: dict[str, Any], progress: Progress) -> None:
    """After a cancel: a write that happened stays (and its message shows it); otherwise the
    original message comes back with a restart note. Nothing was edited before Working."""
    result = await committed(progress.commit)
    if result is not None and result[2] is not None:
        await _show_approved(deps, data, *result[2])
    elif progress.working:
        note = result[1] if result is not None and result[1] else RESTART_APPROVE_NOTE
        await _restore(deps, data, note)


async def fresh(deps: WebDeps, ref: DraftRef, seen: Draft, *, action: ReviewAction) -> str | None:
    """Second layer: re-read the draft right before the write and refuse when it is no longer
    what the first read saw. Airtable has no conditional update, so a change made outside this
    process (an edit, a gate re-run) between the read and the write can only be caught here.
    The Slice C redraft runs in the worker process and will need its own guard."""
    again = await check(deps, ref, action=action)
    if again is None:
        return "unreadable"
    loaded, code = again
    if code is not None or loaded.draft is None:
        return code or "missing"
    now = loaded.draft
    if now.review_status is ReviewStatus.APPROVED and seen.review_status is not (
        ReviewStatus.APPROVED
    ):  # approved by someone else meanwhile: a final state, not a stale draft
        return "already_reviewed"
    if (now.review_status, now.approved, now.review_round, content_hash(now)) != (
        seen.review_status,
        seen.approved,
        seen.review_round,
        content_hash(seen),
    ):
        return "stale"
    return None


@dataclass
class Progress:
    working: bool = False  # the message was replaced by "Working on it..."
    commit: asyncio.Future[Any] | None = None  # the write (+ signal): a cancel never cuts it


async def _approve_locked(
    deps: WebDeps, data: dict[str, Any], ref: DraftRef, progress: Progress
) -> tuple[str, str | None, tuple[str, datetime] | None]:
    """(outcome, note for a failure, (by, at) for the final state). Holds the draft's lock."""
    checked = await check(deps, ref, action="approve")
    if checked is None:
        return "load_failed", LOAD_FAILED_NOTE, None
    loaded, code = checked
    if code is not None or loaded.draft is None:
        log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": code,
                                             "action": "approve"})  # fmt: skip
        return f"refused:{code or 'missing'}", NOTES.get(code or "missing", NOTES["missing"]), None
    if _original_blocks(data) is not None:  # only now: a refused click must not touch the message
        progress.working = True
        await post_to_response_url(deps, data, _working_body(data), "approve_working")
    draft = loaded.draft
    already = draft.review_status is ReviewStatus.APPROVED and draft.approved
    if not already:
        changed = await fresh(deps, ref, draft, action="approve")
        if changed == "unreadable":
            return "load_failed", LOAD_FAILED_NOTE, None
        if changed is not None:
            log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": changed,
                                                 "action": "approve"})  # fmt: skip
            return f"refused:{changed}", NOTES.get(changed, NOTES["stale"]), None
    # The write and the signal run as one shielded unit: a cancel (shutdown) cannot stop
    # between them. A retried click is idempotent, so a half-done unit is safe to repeat.
    progress.commit = asyncio.ensure_future(_commit_approval(deps, data, ref, draft, already))
    return await asyncio.shield(progress.commit)


async def _commit_approval(
    deps: WebDeps, data: dict[str, Any], ref: DraftRef, draft: Draft, already: bool
) -> tuple[str, str | None, tuple[str, datetime] | None]:
    """The critical section of Approve: the store write, then the idempotent signal."""
    user_id = user_id_of(data)
    if not already:
        try:
            updated = approved_update(draft, user_id, deps.now())
            await asyncio.to_thread(deps.store.update_draft, updated)
        except (OutreachError, ValueError) as exc:
            log.error("review_write_failed", extra={"draft_id": ref.draft_id,
                                                    "error": type(exc).__name__})  # fmt: skip
            return "save_failed", SAVE_APPROVE_NOTE, None
        by, at = user_id, deps.now()
        log.info("draft_approved", extra={"draft_id": ref.draft_id})
    else:
        by, at = draft.reviewed_by or user_id, draft.reviewed_at or deps.now()
        log.info("draft_already_approved", extra={"draft_id": ref.draft_id})
    if not (already and ref.draft_id in deps.signalled):
        workflow_id = founder_sequence_id(ref.company_id)
        try:  # idempotent: also finishes a click whose first signal failed
            result = await deps.signaler.signal(workflow_id, SIGNAL_REVIEW, ref.draft_id,
                                                timeout=SLACK_SIGNAL_TIMEOUT)  # fmt: skip
        except SignalError as exc:
            log.error("signal_failed", extra={"signal": SIGNAL_REVIEW, "error": str(exc)})
            return "signal_failed", SIGNAL_APPROVE_NOTE, None
        if result is SignalResult.NO_WORKFLOW:
            log.warning("sequence_not_found", extra={"signal": SIGNAL_REVIEW})
        else:  # only a delivered signal is cached; a later click retries otherwise
            _mark_signalled(deps, ref.draft_id)
    return ("already_approved" if already else "approved"), None, (by, at)


async def _show_terminal(deps: WebDeps, data: dict[str, Any], ref: DraftRef, outcome: str,
                         note: str) -> None:  # fmt: skip
    """The draft reached a final state after the Working edit: show that state, never Working.
    Built from the stored review; when it cannot be read, the original message with the note."""
    try:
        checked = await check(deps, ref, action="approve")
    except Exception as exc:  # a store read, not Slack: log it as such, then restore
        log.warning("review_final_read_failed", extra={"error": type(exc).__name__})
        checked = None
    try:
        draft = checked[0].draft if checked is not None else None
        header = _header(data)
        text: str | None = None
        if outcome == "refused:sent":
            text = "Already sent"
        # Show only what the store holds now: the draft may have changed since `outcome`
        # was decided (another click, or the worker), so each branch checks the stored status.
        elif draft is not None and draft.review_status is ReviewStatus.REJECTED:
            text = f"Rejected by <@{draft.reviewed_by or 'unknown'}>: " + escape(
                (draft.review_note or "")[:REASON_SHOWN]
            )
        elif (
            draft is not None
            and draft.review_status is ReviewStatus.APPROVED
            and draft.reviewed_at is not None
        ):
            text = (f"Approved by <@{draft.reviewed_by or 'unknown'}> at "
                    f"{slack_when(draft.reviewed_at.timestamp())}")  # fmt: skip
        if text is not None:
            body = {"replace_original": True, "text": header,
                    "blocks": reviewed_blocks(header, text)}  # fmt: skip
            await post_to_response_url(deps, data, body, "approve_final")
            return
    except Exception as exc:  # fall through to the restore
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})
    await _restore(deps, data, note)


async def _show_approved(deps: WebDeps, data: dict[str, Any], by: str, at: datetime) -> None:
    try:
        header = _header(data)
        note = f"Approved by <@{by}> at {slack_when(at.timestamp())}"
        body = {"replace_original": True, "text": header,
                "blocks": reviewed_blocks(header, note)}  # fmt: skip
    except Exception as exc:  # best-effort
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})
        return
    await post_to_response_url(deps, data, body, "approve_final")


def slack_id(value: object) -> str:
    return value if isinstance(value, str) and SLACK_ID.match(value) else ""


def where(data: dict[str, Any]) -> tuple[str, str]:
    """Channel id and message ts of the clicked review message ('' when absent)."""
    container = data.get("container")
    channel_obj = data.get("channel")
    message = data.get("message")
    channel = slack_id(container.get("channel_id")) if isinstance(container, dict) else ""
    if not channel and isinstance(channel_obj, dict):
        channel = slack_id(channel_obj.get("id"))
    ts = slack_id(container.get("message_ts")) if isinstance(container, dict) else ""
    if not ts and isinstance(message, dict):
        ts = slack_id(message.get("ts"))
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


async def open_reject_form(deps: WebDeps, data: dict[str, Any], value: object,
                           started: float | None = None) -> JSONResponse:  # fmt: skip
    """views.open first, from the payload alone (no store read before it); checks follow."""
    started = started or time.monotonic()
    ref = parse_draft_value(value)
    if ref is None:
        log.warning("webhook_bad_payload", extra={"source": "slack"})
        return reply(400)
    opened: bool | None = False
    with log_context(company_id=ref.company_id, stage="review"):
        if deps.slack_views is None:
            log.warning("slack_bot_token_missing", extra={"draft_id": ref.draft_id})
            opened = None
        else:
            trigger = data.get("trigger_id")
            channel, ts = where(data)
            try:
                opened = (
                    isinstance(trigger, str)
                    and bool(trigger)
                    and (await deps.slack_views.open_modal(trigger, reject_view(ref, channel, ts)))
                )
            except Exception as exc:  # never fail the 200 on a client bug
                log.warning("slack_open_failed", extra={"error": type(exc).__name__})
    deps.tasks.spawn(_reject_open_task(deps, data, ref, opened, started))
    return reply(200)


async def _reject_open_task(deps: WebDeps, data: dict[str, Any], ref: DraftRef,
                            opened: bool | None, started: float) -> None:  # fmt: skip
    """After views.open: report a failed open, or run the checks (the submit re-checks)."""
    with log_context(company_id=ref.company_id, stage="review"):
        if opened is None:
            await note_only(deps, data, NO_BOT_NOTE)
            outcome = "no_bot_token"
        elif not opened:
            log.warning("reject_form_failed", extra={"draft_id": ref.draft_id})
            await note_only(deps, data, FORM_FAILED_NOTE)
            outcome = "form_failed"
        else:
            try:
                checked = await check(deps, ref, action="reject")
                if checked is None:
                    await note_only(deps, data, LOAD_FAILED_NOTE)
                    outcome = "load_failed"
                elif checked[1] is not None:
                    code = checked[1]
                    log.warning("review_refused", extra={"draft_id": ref.draft_id,
                                                         "reason": code,
                                                         "action": "reject"})  # fmt: skip
                    await note_only(deps, data, NOTES.get(code, NOTES["missing"]))
                    outcome = f"refused:{code}"
                else:
                    outcome = "form_opened"
            except Exception as exc:  # the clicker still gets a note and the click a log line
                log.error("review_task_failed", extra={"error": type(exc).__name__})
                await note_only(deps, data, LOAD_FAILED_NOTE)
                outcome = "load_failed"
        log_click("reject_open", ref.draft_id, outcome, started)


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
    return ref, slack_id(meta.get("channel")), slack_id(meta.get("ts"))


async def reject_submission(deps: WebDeps, data: dict[str, Any],
                            started: float | None = None) -> JSONResponse:  # fmt: skip
    """view_submission of the reject form. The caller already checked signature and approver.
    Validates the reason locally, answers `clear` at once; the store work runs afterwards."""
    started = started or time.monotonic()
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
    deps.tasks.spawn(_reject_task(deps, data, ref, reason, channel, ts, started))
    return JSONResponse({"response_action": "clear"})


async def _reject_task(deps: WebDeps, data: dict[str, Any], ref: DraftRef, reason: str,
                       channel: str, ts: str, started: float) -> None:  # fmt: skip
    user_id = user_id_of(data)
    with log_context(company_id=ref.company_id, stage="review"):
        label: Rejected | None = None
        progress = Progress()
        outcome: str = "lock_failed"  # only the lock can fail before _reject_locked sets it
        note: str | None = SAVE_REJECT_NOTE
        locked = False
        try:
            async with deps.review_locks.hold(ref.draft_id):
                locked = True
                try:
                    outcome, note, label = await _reject_locked(deps, data, ref, reason, progress)
                except asyncio.CancelledError:  # shutdown: inside the lock, like Approve, so
                    # the in-flight write stays serialized while the cleanup waits for it
                    await best_effort(
                        _reject_cancelled(deps, progress, channel, ts, user_id, reason)
                    )
                    log_click("reject_submit", ref.draft_id, "cancelled", started)
                    raise
        except Exception as exc:  # the user still hears about it
            phase = "work" if locked else "lock"
            log.error("review_task_failed", extra={"error": type(exc).__name__, "phase": phase})
            outcome, note = ("save_failed" if locked else "lock_failed"), SAVE_REJECT_NOTE
        if label is not None:
            await _show_rejected(deps, channel, ts, user_id, reason, label)
        elif note is not None:
            await tell(deps, channel, user_id, note)
        log_click("reject_submit", ref.draft_id, outcome, started)


async def _reject_cancelled(deps: WebDeps, progress: Progress, channel: str, ts: str,
                            user_id: str, reason: str) -> None:  # fmt: skip
    """After a cancel: a rejection that was written stays (and its message shows it);
    otherwise the submitter is told to open the form again."""
    result = await committed(progress.commit)
    if result is not None and result[2] is not None:
        await _show_rejected(deps, channel, ts, user_id, reason, result[2])
    else:
        note = result[1] if result is not None and result[1] else RESTART_REJECT_NOTE
        await tell(deps, channel, user_id, note)


async def _reject_locked(
    deps: WebDeps, data: dict[str, Any], ref: DraftRef, reason: str, progress: Progress
) -> tuple[str, str | None, Rejected | None]:
    """(outcome, note for a failure, what the rejected message shows). Holds the draft's lock."""
    checked = await check(deps, ref, action="reject")
    if checked is None:
        return "load_failed", LOAD_FAILED_NOTE, None
    loaded, code = checked
    if code is not None or loaded.draft is None:
        log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": code,
                                             "action": "reject_submit"})  # fmt: skip
        return f"refused:{code or 'missing'}", NOTES.get(code or "missing", NOTES["missing"]), None
    changed = await fresh(deps, ref, loaded.draft, action="reject")
    if changed == "unreadable":
        return "load_failed", LOAD_FAILED_NOTE, None
    if changed is not None:
        log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": changed,
                                             "action": "reject_submit"})  # fmt: skip
        return f"refused:{changed}", NOTES.get(changed, NOTES["stale"]), None
    progress.commit = asyncio.ensure_future(
        _commit_rejection(deps, data, ref, loaded.draft, reason)
    )
    return await asyncio.shield(progress.commit)  # a cancel cannot cut the write


async def _commit_rejection(
    deps: WebDeps, data: dict[str, Any], ref: DraftRef, draft: Draft, reason: str
) -> tuple[str, str | None, Rejected | None]:
    """The critical section of Reject: the store write."""
    try:
        updated = rejected_update(draft, user_id_of(data), deps.now(), reason)
        await asyncio.to_thread(deps.store.update_draft, updated)
    except (OutreachError, ValueError) as exc:
        log.error("review_write_failed", extra={"draft_id": ref.draft_id,
                                                "error": type(exc).__name__})  # fmt: skip
        return "save_failed", SAVE_REJECT_NOTE, None
    log.info("draft_rejected", extra={"draft_id": ref.draft_id})
    await wake(deps, ref)
    value = draft_value(ref.company_id, ref.draft_id, content_hash(updated))
    return "rejected", None, Rejected(CHANNEL_LABELS[draft.channel], value,
                                      updated.review_round < MAX_CHANGE_ROUNDS)  # fmt: skip


async def wake(deps: WebDeps, ref: DraftRef) -> None:
    """`review(draft_id)` after a stored decision: the sequence re-reads the store. A failure
    is logged only (the stored decision stays; the sequence polls every 6 hours)."""
    try:
        result = await deps.signaler.signal(founder_sequence_id(ref.company_id), SIGNAL_REVIEW,
                                            ref.draft_id, timeout=SLACK_SIGNAL_TIMEOUT)  # fmt: skip
    except SignalError as exc:
        log.warning("signal_failed", extra={"signal": SIGNAL_REVIEW, "error": str(exc)})
        return
    if result is SignalResult.NO_WORKFLOW:
        log.warning("sequence_not_found", extra={"signal": SIGNAL_REVIEW})


async def tell(deps: WebDeps, channel: str, user_id: str, note: str) -> None:
    """A private note to the submitter (chat.postEphemeral). Without a channel: log only."""
    if not channel or not user_id or deps.slack_views is None:
        log.warning("review_note_not_sent", extra={"has_channel": bool(channel)})
        return
    try:
        await deps.slack_views.post_ephemeral(channel, user_id, note)
    except Exception as exc:  # best-effort
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})


async def _show_rejected(
    deps: WebDeps, channel: str, ts: str, user_id: str, reason: str, rejected: Rejected
) -> None:
    """chat.update of the original review message: who and why, and Redraft with a note while
    change rounds are left (best-effort, but never silent)."""
    if deps.slack_views is None or not channel or not ts:
        log.warning("review_message_not_edited", extra={
            "action": "reject", "has_channel": bool(channel), "has_ts": bool(ts),
            "has_client": deps.slack_views is not None,
        })  # fmt: skip
        return
    try:
        shown = escape(reason[:REASON_SHOWN])
        header = f"{rejected.label} draft"
        note = f"Rejected by <@{user_id}>: {shown}"
        blocks = rejected_blocks(header, note, rejected.value, can_redraft=rejected.can_redraft)
        ok = await deps.slack_views.update_message(channel, ts, f"{header}: rejected", blocks)
    except Exception as exc:  # the rejection is stored; the edit is an extra
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})
        _log_edit("reject", False, type(exc).__name__)
        return
    _log_edit("reject", ok, None if ok else "chat_update_refused")
