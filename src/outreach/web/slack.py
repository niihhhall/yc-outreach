"""POST /webhooks/slack: Slack interactivity for the per-draft review messages.

Per-draft Approve and Reject (and the reject form) live in slack_review.py; Request changes,
Redraft with a note (on a rejected message), the changes form and Retry redraft live in
slack_changes.py. Forms are told apart by their callback_id.

Verified with the signing secret (v0 HMAC over the raw body, 5 minute window) before the
body is parsed. Only Slack member ids in SLACK_APPROVER_IDS may click or submit (403
otherwise). The old company-level "Approve sends" button is retired: a click on an old
message sends no signal; after the 200 the message is edited through the click's response_url
to a "retired" note (best-effort, only for https://hooks.slack.com/actions/ addresses).
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Final
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse

from outreach.adapters.mailer import (
    APPROVE_ACTION_ID,
    APPROVE_DRAFT_ACTION_ID,
    REDRAFT_ACTION_ID,
    REJECT_DRAFT_ACTION_ID,
    REQUEST_CHANGES_ACTION_ID,
    RETRY_REDRAFT_ACTION_ID,
)
from outreach.log import log_context
from outreach.services.notify import retired_blocks
from outreach.web.body import read_limited_body
from outreach.web.deps import WebDeps, get_deps
from outreach.web.responses import reply
from outreach.web.settings import BODY_LIMITS
from outreach.web.signing import verify_slack
from outreach.web.slack_changes import (
    CHANGES_CALLBACK_ID,
    changes_submission,
    open_changes_form,
    retry_redraft,
)
from outreach.web.slack_review import (
    approve_draft,
    open_reject_form,
    reject_submission,
    user_id_of,
)
from outreach.web.slack_update import is_slack_response_url

log = logging.getLogger(__name__)
router = APIRouter()

RECORD_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SLOW_RESPONSE_MS: Final = 500.0  # warn when the handler alone takes longer than this
RETIRED_NOTE: Final = "This button is retired. Use the per-draft messages below it."
ACTION_IDS: Final = (APPROVE_ACTION_ID, APPROVE_DRAFT_ACTION_ID, REJECT_DRAFT_ACTION_ID,
                     REQUEST_CHANGES_ACTION_ID, REDRAFT_ACTION_ID,
                     RETRY_REDRAFT_ACTION_ID)  # fmt: skip


def _first_action(data: dict[str, Any]) -> dict[str, Any] | None:
    actions = data.get("actions")
    if not isinstance(actions, list):
        return None
    return next(
        (a for a in actions if isinstance(a, dict) and a.get("action_id") in ACTION_IDS), None
    )


def _payload(body: bytes) -> dict[str, Any] | None:
    """The `payload` JSON object of a form-encoded interactivity request, or None."""
    try:
        form = parse_qs(body.decode("utf-8"), strict_parsing=False, max_num_fields=20)
        (raw,) = form["payload"]
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError, KeyError):
        return None
    return data if isinstance(data, dict) else None


@router.post("/webhooks/slack")
async def slack_webhook(request: Request) -> JSONResponse:
    started = time.monotonic()
    response = await _handle(request, started)
    elapsed_ms = (time.monotonic() - started) * 1000
    if elapsed_ms > SLOW_RESPONSE_MS:  # the handler itself; background work is not counted
        log.warning("slow_interactivity_response", extra={"duration_ms": round(elapsed_ms, 1)})
    return response


async def _handle(request: Request, started: float) -> JSONResponse:
    deps = get_deps(request)
    body = await read_limited_body(request, BODY_LIMITS["slack"])
    h = request.headers
    if not verify_slack(deps.settings.slack_secret.get_secret_value(),
                        h.get("x-slack-request-timestamp"), h.get("x-slack-signature"), body,
                        deps.unix()):  # fmt: skip
        log.warning("webhook_rejected", extra={"source": "slack"})
        return reply(401)
    data = _payload(body)
    if data is None:
        log.warning("webhook_bad_payload", extra={"source": "slack"})
        return reply(400)
    user_id = user_id_of(data)
    allowed = user_id in deps.settings.approver_ids
    kind = data.get("type")
    action = _first_action(data)
    if kind == "view_submission":
        log.info("slack_review_submit", extra={"approver_allowed": allowed})  # never the user id
        if not allowed:
            return reply(403)
        view = data.get("view")
        if isinstance(view, dict) and view.get("callback_id") == CHANGES_CALLBACK_ID:
            return await changes_submission(deps, data, started)
        return await reject_submission(deps, data, started)
    if kind != "block_actions" or action is None:
        log.info("webhook_ignored", extra={"source": "slack"})
        return reply(200)
    log.info("slack_approve_click", extra={"approver_allowed": allowed})  # never the user id
    if not allowed:
        return reply(403)
    action_id = action.get("action_id")
    if action_id == APPROVE_DRAFT_ACTION_ID:
        return await approve_draft(deps, data, action.get("value"), started)
    if action_id == REJECT_DRAFT_ACTION_ID:
        return await open_reject_form(deps, data, action.get("value"), started)
    if action_id == REQUEST_CHANGES_ACTION_ID:
        return await open_changes_form(deps, data, action.get("value"), started)
    if action_id == REDRAFT_ACTION_ID:
        return await open_changes_form(deps, data, action.get("value"), started, mode="redraft")
    if action_id == RETRY_REDRAFT_ACTION_ID:
        return await retry_redraft(deps, data, action.get("value"), started)
    company_id = action.get("value")
    if not isinstance(company_id, str) or not RECORD_ID.match(company_id):
        log.warning("webhook_bad_payload", extra={"source": "slack"})
        return reply(400)
    with log_context(company_id=company_id, stage="review"):
        log.info("retired_button_click")  # no signal: the per-draft messages approve
    response = reply(200)
    # The edit is a best-effort extra call: it runs after the 200 is sent, so a slow Slack never
    # pushes the answer past Slack's 3 second window (the operator would see a failed click).
    response.background = BackgroundTask(_show_retired, deps, data)
    return response


async def _show_retired(deps: WebDeps, data: dict[str, Any]) -> None:
    """Replace the old alert with the retired note via the click's response_url.
    Best-effort: a missing or foreign URL or a Slack error is logged only."""
    url = data.get("response_url")
    if not is_slack_response_url(url):
        if url is not None:
            log.warning("slack_update_skipped", extra={"reason": "foreign_response_url"})
        return
    try:  # building the body is part of the best-effort edit too
        body = {"replace_original": True, "text": RETIRED_NOTE,
                "blocks": retired_blocks(RETIRED_NOTE)}  # fmt: skip
        await deps.slack_update(str(url), body)
    except Exception as exc:  # best-effort; never the URL, never a traceback
        log.warning("slack_update_failed", extra={"error": type(exc).__name__})
