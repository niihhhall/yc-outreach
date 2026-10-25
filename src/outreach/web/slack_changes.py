"""Request changes and Redraft with a note from Slack (MARKEYE-92 slice C).

Called by `slack_webhook` after the signature and the approver allow-list have passed. Both
buttons open one Slack form (views.open FIRST, from the payload alone) with a required note.
The submit validates the note locally and answers `clear` at once; a background task under
the draft's lock re-checks the draft (company, unsent, gated, not suppressed, the status of
the mode, content hash and change round), stores the change request on that one draft and
sends `revise(draft_id)` to the company's sequence: the redraft itself runs in the worker.
At the round limit the draft goes to the human queue instead (a `review` wake-up, no revise).
Retry redraft (after a revise signal that failed, or a redraft that failed) writes nothing and
opens no form: it re-checks the draft and sends `revise(draft_id)` again with the stored note.
Logs carry ids, outcomes and durations only: never the note, draft text, a Slack user id,
the token or a response_url.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Final, Literal

from starlette.responses import JSONResponse

from outreach.domain.models import Draft
from outreach.domain.review import (
    MAX_CHANGE_ROUNDS,
    DraftRef,
    changes_requested_update,
    content_hash,
    draft_value,
    parse_draft_value,
)
from outreach.errors import OutreachError
from outreach.log import log_context
from outreach.services.notify import CHANNEL_LABELS, retry_blocks, reviewed_blocks
from outreach.web.deps import WebDeps
from outreach.web.responses import reply
from outreach.web.settings import SLACK_SIGNAL_TIMEOUT
from outreach.web.signals import SignalError, SignalResult
from outreach.web.slack_review import (
    LOAD_FAILED_NOTE,
    NO_BOT_NOTE,
    NOTES,
    Progress,
    best_effort,
    check,
    committed,
    escape,
    fresh,
    log_click,
    note_only,
    post_to_response_url,
    slack_id,
    tell,
    user_id_of,
    wake,
    where,
)
from outreach.workflows.contract import SIGNAL_REVISE, founder_sequence_id

log = logging.getLogger(__name__)
Mode = Literal["changes", "redraft"]
CHANGES_CALLBACK_ID: Final = "changes_draft_modal"
NOTE_BLOCK: Final = "note_block"
NOTE_ACTION: Final = "note"
NOTE_MAX: Final = 2000
NOTE_SHOWN: Final = 200
FORM_FAILED_NOTE: Final = "The form could not be opened. Press the button again."
SAVE_NOTE: Final = "Could not save, open the form again"
RESTART_NOTE: Final = "The service restarted, open the form again"


def changes_view(ref: DraftRef, channel: str, ts: str, mode: Mode) -> dict[str, Any]:
    meta = {"company_id": ref.company_id, "draft_id": ref.draft_id,
            "content_hash": ref.content_hash, "channel": channel, "ts": ts,
            "mode": mode}  # fmt: skip
    return {
        "type": "modal",
        "callback_id": CHANGES_CALLBACK_ID,
        "private_metadata": json.dumps(meta),
        "title": {"type": "plain_text", "text": "Request changes"},
        "submit": {"type": "plain_text", "text": "Send for redraft"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [{
            "type": "input", "block_id": NOTE_BLOCK,
            "label": {"type": "plain_text",
                      "text": "What is wrong, and what do you want instead?"},
            "hint": {"type": "plain_text",
                     "text": "Used as an instruction for the rewrite. It cannot add facts, "
                             "numbers or offer terms."},
            "element": {"type": "plain_text_input", "action_id": NOTE_ACTION,
                        "multiline": True, "max_length": NOTE_MAX},
        }],
    }  # fmt: skip


async def open_changes_form(deps: WebDeps, data: dict[str, Any], value: object,
                            started: float | None = None,
                            mode: Mode = "changes") -> JSONResponse:  # fmt: skip
    """views.open first, from the payload alone (a trigger_id lives 3 seconds); checks follow
    in the background and the submit re-checks."""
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
                view = changes_view(ref, channel, ts, mode)
                opened = isinstance(trigger, str) and bool(trigger) and (
                    await deps.slack_views.open_modal(trigger, view))  # fmt: skip
            except Exception as exc:  # never fail the 200 on a client bug
                log.warning("slack_open_failed", extra={"error": type(exc).__name__})
    deps.tasks.spawn(_open_task(deps, data, ref, opened, started, mode))
    return reply(200)


async def _open_task(deps: WebDeps, data: dict[str, Any], ref: DraftRef, opened: bool | None,
                     started: float, mode: Mode) -> None:  # fmt: skip
    action = f"{mode}_open"
    with log_context(company_id=ref.company_id, stage="review"):
        if opened is None:
            await note_only(deps, data, NO_BOT_NOTE)
            outcome = "no_bot_token"
        elif not opened:
            log.warning("changes_form_failed", extra={"draft_id": ref.draft_id})
            await note_only(deps, data, FORM_FAILED_NOTE)
            outcome = "form_failed"
        else:
            try:
                checked = await check(deps, ref, action=mode)
                if checked is None:
                    await note_only(deps, data, LOAD_FAILED_NOTE)
                    outcome = "load_failed"
                elif checked[1] is not None:
                    code = checked[1]
                    refused = {"draft_id": ref.draft_id, "reason": code, "action": action}
                    log.warning("review_refused", extra=refused)
                    await note_only(deps, data, NOTES.get(code, NOTES["missing"]))
                    outcome = f"refused:{code}"
                else:
                    outcome = "form_opened"
            except Exception as exc:  # the clicker still gets a note and the click a log line
                log.error("review_task_failed", extra={"error": type(exc).__name__})
                await note_only(deps, data, LOAD_FAILED_NOTE)
                outcome = "load_failed"
        log_click(action, ref.draft_id, outcome, started)


def _errors(message: str) -> JSONResponse:
    return JSONResponse({"response_action": "errors", "errors": {NOTE_BLOCK: message}})


def _note(view: dict[str, Any]) -> str:
    state = view.get("state")
    values = state.get("values") if isinstance(state, dict) else None
    block = values.get(NOTE_BLOCK) if isinstance(values, dict) else None
    field = block.get(NOTE_ACTION) if isinstance(block, dict) else None
    raw = field.get("value") if isinstance(field, dict) else None
    return raw if isinstance(raw, str) else ""


def _metadata(view: dict[str, Any]) -> tuple[DraftRef, str, str, Mode] | None:
    try:
        meta = json.loads(view.get("private_metadata") or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("mode") not in ("changes", "redraft"):
        return None
    ref = parse_draft_value(
        f"{meta.get('company_id')}|{meta.get('draft_id')}|{meta.get('content_hash')}"
    )
    if ref is None:
        return None
    mode: Mode = "redraft" if meta["mode"] == "redraft" else "changes"
    return ref, slack_id(meta.get("channel")), slack_id(meta.get("ts")), mode


async def changes_submission(deps: WebDeps, data: dict[str, Any],
                             started: float | None = None) -> JSONResponse:  # fmt: skip
    """view_submission of the changes form. The caller checked signature and approver."""
    started = started or time.monotonic()
    view = data.get("view")
    if not isinstance(view, dict) or view.get("callback_id") != CHANGES_CALLBACK_ID:
        log.info("webhook_ignored", extra={"source": "slack"})
        return reply(200)
    parsed = _metadata(view)
    if parsed is None:
        log.warning("webhook_bad_payload", extra={"source": "slack"})
        return reply(400)
    ref, channel, ts, mode = parsed
    note = _note(view).strip()
    if not note:
        return _errors("A note is required")
    if len(note) > NOTE_MAX:
        return _errors(f"At most {NOTE_MAX} characters")
    deps.tasks.spawn(_changes_task(deps, data, ref, note, channel, ts, mode, started))
    return JSONResponse({"response_action": "clear"})


Shown = tuple[str, list[dict[str, Any]]]  # (fallback text, blocks) of the edited message


async def _changes_task(deps: WebDeps, data: dict[str, Any], ref: DraftRef, note: str,
                        channel: str, ts: str, mode: Mode, started: float) -> None:  # fmt: skip
    user_id = user_id_of(data)
    with log_context(company_id=ref.company_id, stage="review"):
        outcome: str = "lock_failed"  # only the lock can fail before _changes_locked sets it
        message: str | None = SAVE_NOTE
        shown: Shown | None = None
        progress = Progress()
        locked = False
        try:
            async with deps.review_locks.hold(ref.draft_id):
                locked = True
                try:
                    outcome, message, shown = await _changes_locked(deps, ref, note, user_id,
                                                                    mode, progress)  # fmt: skip
                except asyncio.CancelledError:  # shutdown: a stored note stays and is shown
                    await best_effort(_cancelled(deps, progress, channel, ts, user_id))
                    log_click("changes_submit", ref.draft_id, "cancelled", started)
                    raise
        except Exception as exc:  # the user still hears about it
            phase = "work" if locked else "lock"
            log.error("review_task_failed", extra={"error": type(exc).__name__, "phase": phase})
            outcome, message = ("save_failed" if locked else "lock_failed"), SAVE_NOTE
        if shown is not None:
            await _edit(deps, channel, ts, shown)
        elif message is not None:
            await tell(deps, channel, user_id, message)
        log_click("changes_submit", ref.draft_id, outcome, started)


async def _cancelled(deps: WebDeps, progress: Progress, channel: str, ts: str,
                     user_id: str) -> None:  # fmt: skip
    result = await committed(progress.commit)
    if result is not None and result[2] is not None:
        await _edit(deps, channel, ts, result[2])
    else:
        await tell(deps, channel, user_id, RESTART_NOTE)


async def _changes_locked(
    deps: WebDeps, ref: DraftRef, note: str, user_id: str, mode: Mode, progress: Progress
) -> tuple[str, str | None, Shown | None]:
    """(outcome, private note on failure, edited message). Holds the draft's lock."""
    checked = await check(deps, ref, action=mode)
    if checked is None:
        return "load_failed", LOAD_FAILED_NOTE, None
    loaded, code = checked
    if code is not None or loaded.draft is None:
        log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": code,
                                             "action": "changes_submit"})  # fmt: skip
        return f"refused:{code or 'missing'}", NOTES.get(code or "missing", NOTES["missing"]), None
    changed = await fresh(deps, ref, loaded.draft, action=mode)
    if changed == "unreadable":
        return "load_failed", LOAD_FAILED_NOTE, None
    if changed is not None:
        log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": changed,
                                             "action": "changes_submit"})  # fmt: skip
        return f"refused:{changed}", NOTES.get(changed, NOTES["stale"]), None
    progress.commit = asyncio.ensure_future(_commit_changes(deps, ref, loaded.draft, note, user_id))
    return await asyncio.shield(progress.commit)  # a cancel cannot cut the write


async def _commit_changes(
    deps: WebDeps, ref: DraftRef, draft: Draft, note: str, user_id: str
) -> tuple[str, str | None, Shown | None]:
    """The critical section: the store write, then the revise signal (or the wake-up)."""
    try:
        updated = changes_requested_update(draft, user_id, deps.now(), note)
        stored = await asyncio.to_thread(deps.store.update_draft, updated)
    except (OutreachError, ValueError) as exc:
        log.error("review_write_failed", extra={"draft_id": ref.draft_id,
                                                "error": type(exc).__name__})  # fmt: skip
        return "save_failed", SAVE_NOTE, None
    log.info("draft_changes_requested", extra={"draft_id": ref.draft_id,
                                               "round": stored.review_round})  # fmt: skip
    header = f"{CHANNEL_LABELS[stored.channel]} draft"
    if stored.review_round >= MAX_CHANGE_ROUNDS:  # the human queue: no more redrafts
        await wake(deps, ref)
        text = (f"Changes requested by <@{user_id}>. This draft reached {MAX_CHANGE_ROUNDS} "
                "change rounds and is now in the human queue: edit it in Airtable. "
                "No more redrafts.")  # fmt: skip
        return "human_queue", None, (text, reviewed_blocks(header, text))
    outcome, shown = await send_revise(deps, ref, stored, header, (
        f"Changes requested by <@{user_id}> (change round {stored.review_round + 1} of "
        f"{MAX_CHANGE_ROUNDS}): {escape(note[:NOTE_SHOWN])}. "
        "A revised draft will follow as a new message."
    ), f"Note saved by <@{user_id}>")  # fmt: skip
    return outcome, None, shown


async def send_revise(deps: WebDeps, ref: DraftRef, draft: Draft, header: str, sent_text: str,
                      who: str) -> tuple[str, Shown]:  # fmt: skip
    """`revise(draft_id)` to the sequence and the message that says what happened."""
    try:
        result = await deps.signaler.signal(founder_sequence_id(ref.company_id), SIGNAL_REVISE,
                                            ref.draft_id, timeout=SLACK_SIGNAL_TIMEOUT)  # fmt: skip
    except SignalError as exc:
        log.error("signal_failed", extra={"signal": SIGNAL_REVISE, "error": str(exc)})
        text = f"{who}, but the redraft could not be started."
        value = draft_value(ref.company_id, ref.draft_id, content_hash(draft))
        return "signal_failed", (text, retry_blocks(f"{header}: {text}", value))
    if result is SignalResult.NO_WORKFLOW:
        log.warning("sequence_not_found", extra={"signal": SIGNAL_REVISE})
        text = (f"{who}, but no sequence is running for this company, so no redraft "
                "was made.")  # fmt: skip
        return "no_workflow", (text, reviewed_blocks(header, text))
    log.info("signal_sent", extra={"signal": SIGNAL_REVISE})
    return "revise_sent", (sent_text, reviewed_blocks(header, sent_text))


async def _edit(deps: WebDeps, channel: str, ts: str, shown: Shown) -> None:
    """chat.update of the clicked review message (best-effort, logged)."""
    if deps.slack_views is None or not channel or not ts:
        log.warning("review_message_not_edited", extra={
            "action": "changes", "has_channel": bool(channel), "has_ts": bool(ts),
            "has_client": deps.slack_views is not None,
        })  # fmt: skip
        return
    text, blocks = shown
    try:
        ok = await deps.slack_views.update_message(channel, ts, text, blocks)
    except Exception as exc:  # the note is stored; the edit is an extra
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})
        return
    log.log(logging.INFO if ok else logging.WARNING, "review_message_edited",
            extra={"action": "changes", "ok": ok})  # fmt: skip


async def retry_redraft(deps: WebDeps, data: dict[str, Any], value: object,
                        started: float | None = None) -> JSONResponse:  # fmt: skip
    """Retry redraft click: answer 200 at once; the check and the signal run afterwards."""
    started = started or time.monotonic()
    ref = parse_draft_value(value)
    if ref is None:
        log.warning("webhook_bad_payload", extra={"source": "slack"})
        return reply(400)
    deps.tasks.spawn(_retry_task(deps, data, ref, started))
    return reply(200)


async def _retry_task(deps: WebDeps, data: dict[str, Any], ref: DraftRef,
                      started: float) -> None:  # fmt: skip
    with log_context(company_id=ref.company_id, stage="review"):
        outcome = "lock_failed"
        locked = False
        try:
            async with deps.review_locks.hold(ref.draft_id):
                locked = True
                outcome = await _retry_locked(deps, data, ref)
        except asyncio.CancelledError:
            log_click("retry_redraft", ref.draft_id, "cancelled", started)
            raise
        except Exception as exc:
            phase = "work" if locked else "lock"
            log.error("review_task_failed", extra={"error": type(exc).__name__, "phase": phase})
            outcome = "save_failed" if locked else "lock_failed"
            await note_only(deps, data, LOAD_FAILED_NOTE)
        log_click("retry_redraft", ref.draft_id, outcome, started)


async def _retry_locked(deps: WebDeps, data: dict[str, Any], ref: DraftRef) -> str:
    checked = await check(deps, ref, action="retry")
    if checked is None:
        await note_only(deps, data, LOAD_FAILED_NOTE)
        return "load_failed"
    loaded, code = checked
    if code is not None or loaded.draft is None:
        log.warning("review_refused", extra={"draft_id": ref.draft_id, "reason": code,
                                             "action": "retry_redraft"})  # fmt: skip
        await note_only(deps, data, NOTES.get(code or "missing", NOTES["missing"]))
        return f"refused:{code or 'missing'}"
    changed = await fresh(deps, ref, loaded.draft, action="retry")
    if changed is not None:
        note = LOAD_FAILED_NOTE if changed == "unreadable" else NOTES.get(changed, NOTES["stale"])
        await note_only(deps, data, note)
        return "load_failed" if changed == "unreadable" else f"refused:{changed}"
    user_id = user_id_of(data)
    header = f"{CHANNEL_LABELS[loaded.draft.channel]} draft"
    sent = f"Redraft retried by <@{user_id}>. A revised draft will follow as a new message."
    outcome, (text, blocks) = await send_revise(deps, ref, loaded.draft, header, sent,
                                                f"Retry by <@{user_id}>")  # fmt: skip
    await post_to_response_url(deps, data, {"replace_original": True, "text": text,
                                            "blocks": blocks}, "retry")  # fmt: skip
    return outcome
