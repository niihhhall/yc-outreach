"""DNS-over-HTTPS resolver (Google Public DNS JSON API) and notifiers (Slack, stdout).

https://developers.google.com/speed/public-dns/docs/doh/json
https://api.slack.com/methods/chat.postMessage
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from typing import Any, Final

import httpx

from outreach.adapters.mailer import (
    APPROVE_ACTION_ID,
    APPROVE_DRAFT_ACTION_ID,
    REDRAFT_ACTION_ID,
    REJECT_DRAFT_ACTION_ID,
    REQUEST_CHANGES_ACTION_ID,
    RETRY_REDRAFT_ACTION_ID,
    DraftReview,
)
from outreach.domain.enums import Channel
from outreach.domain.review import draft_value, revise_failed_text
from outreach.errors import AuthError, ConfigError, VendorError
from outreach.services.http import RetryPolicy, send_with_retry

DOH: Final = "https://dns.google/resolve"
SLACK: Final = "https://slack.com/api/chat.postMessage"


def _json_dict(resp: httpx.Response) -> dict[str, Any] | None:
    """Parsed JSON object body, or None when the body is not JSON or not an object."""
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


class GoogleDoh:
    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0))

    def txt(self, name: str) -> list[str]:
        request = self._client.build_request("GET", DOH, params={"name": name, "type": "TXT"})
        resp = send_with_retry(self._client, request, vendor="dns", policy=RetryPolicy(),
                               idempotent=True)  # fmt: skip
        if resp.status_code != 200:
            raise VendorError("dns", resp.status_code, "lookup failed", retryable=True)
        data = _json_dict(resp)
        if data is None:  # caught by check_sending_domain: blocks sending, never allows it
            raise VendorError("dns", resp.status_code, "bad dns response", retryable=True)
        if data.get("Status") not in (0, 3):  # 0 NOERROR, 3 NXDOMAIN (no record)
            raise VendorError("dns", 200, f"dns status {data.get('Status')}", retryable=True)
        answers = data.get("Answer") or []
        out = []
        for ans in answers if isinstance(answers, list) else []:
            if isinstance(ans, dict) and ans.get("type") == 16:
                # TXT data may be split into quoted chunks: "v=spf1 " "include:..."
                out.append("".join(part for part in str(ans.get("data", "")).split('"')[1::2])
                           or str(ans.get("data", "")))  # fmt: skip
        return out


CHANNEL_LABELS: Final = {
    Channel.EMAIL: "Email",
    Channel.LI_NOTE: "LinkedIn note",
    Channel.LI_DM: "LinkedIn DM",
    Channel.X_DM: "X DM",
}
SECTION_LIMIT: Final = 3000  # Slack: a section text is at most 3000 characters
BODY_SHOWN: Final = 2800
NOTES_SHOWN: Final = 500
SUBJECT_SHOWN: Final = 300
TRUNCATED: Final = "...(truncated, full text in Airtable)"


MAX_ROUNDS_SHOWN: Final = 3  # domain.review.MAX_CHANGE_ROUNDS
LAST_ROUND_NOTE: Final = "Last change round: another request sends it to the human queue."
LIMIT_NOTE: Final = "Change limit reached, edit it in Airtable."


def review_header(review: DraftReview) -> str:
    """Short line: channel, founder first name, company (and the change round of a revised
    draft). Also the notification fallback."""
    label = CHANNEL_LABELS[review.channel]
    head = f"{review.banner}{label} draft for {review.founder_first_name} at {review.company_name}"
    if review.round > 0:
        head += f", revised (change round {review.round} of {MAX_ROUNDS_SHOWN})"
    return head


def _button(action_id: str, text: str, value: str) -> dict[str, Any]:
    return {"type": "button", "action_id": action_id, "value": value,
            "text": {"type": "plain_text", "text": text}}  # fmt: skip


def _shown(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + TRUNCATED


def draft_review_blocks(review: DraftReview) -> list[dict[str, Any]]:
    """One draft: header, (subject), full body, gate result and notes, Approve and Reject."""
    head = review_header(review)
    if review.channel is Channel.EMAIL and review.subject:
        head += f"\nSubject: {_shown(review.subject, SUBJECT_SHOWN)}"
    gate = f"Gate: {review.gate_result.value if review.gate_result else 'none'}"
    if review.gate_notes:
        gate += f" | {_shown(review.gate_notes, NOTES_SHOWN)}"
    value = draft_value(review.company_id, review.draft_id, review.content_hash)
    last = [{"type": "context", "elements": [{"type": "plain_text", "text": LAST_ROUND_NOTE}]}]
    return [
        {"type": "section", "text": {"type": "plain_text", "text": head}},
        {"type": "section",
         "text": {"type": "plain_text", "text": _shown(review.body, BODY_SHOWN) or "(empty)"}},
        {"type": "context", "elements": [{"type": "plain_text", "text": gate}]},
        *(last if review.round >= MAX_ROUNDS_SHOWN else []),
        {"type": "actions", "elements": [
            {
                "type": "button", "action_id": APPROVE_DRAFT_ACTION_ID, "value": value,
                "style": "primary", "text": {"type": "plain_text", "text": "Approve"},
                "confirm": {
                    "title": {"type": "plain_text", "text": "Approve draft"},
                    "text": {"type": "plain_text",
                             "text": "Approve this draft? It will be sent at its scheduled time."},
                    "confirm": {"type": "plain_text", "text": "Approve"},
                    "deny": {"type": "plain_text", "text": "Cancel"},
                },
            },
            _button(REQUEST_CHANGES_ACTION_ID, "Request changes", value),
            {
                "type": "button", "action_id": REJECT_DRAFT_ACTION_ID, "value": value,
                "style": "danger", "text": {"type": "plain_text", "text": "Reject"},
            },
        ]},
    ]  # fmt: skip


def reviewed_blocks(header: str, note: str) -> list[dict[str, Any]]:
    """The review message after a click: header, no buttons, one line saying what happened."""
    return [
        {"type": "section", "text": {"type": "plain_text", "text": header[:SECTION_LIMIT]}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": note[:SECTION_LIMIT]}]},
    ]


def rejected_blocks(
    header: str, note: str, value: str, *, can_redraft: bool
) -> list[dict[str, Any]]:
    """A rejected draft: who and why, then Redraft with a note while change rounds are left,
    else a line saying the limit is reached."""
    blocks = reviewed_blocks(header, note)
    if can_redraft:
        button = _button(REDRAFT_ACTION_ID, "Redraft with a note", value)
        blocks.append({"type": "actions", "elements": [button]})
    else:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": LIMIT_NOTE}]})
    return blocks


def retry_blocks(text: str, value: str) -> list[dict[str, Any]]:
    """A line and the Retry redraft button (the stored note is used again, no form)."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text[:SECTION_LIMIT]}},
        {"type": "actions",
         "elements": [_button(RETRY_REDRAFT_ACTION_ID, "Retry redraft", value)]},
    ]  # fmt: skip


def retired_blocks(text: str) -> list[dict[str, Any]]:
    """An old button that no longer acts: one line, no buttons."""
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text[:SECTION_LIMIT]}}]


class StdoutNotifier:
    def post(self, text: str) -> None:
        print(text, file=sys.stdout)  # noqa: T201

    def post_approval(self, text: str, company_id: str) -> None:
        self.post(text)  # no button on stdout: `outreach` has no approve command here

    def post_draft_review(self, review: DraftReview) -> None:
        self.post(f"{review_header(review)}\n{review.body}")

    def post_revise_failed(self, company_id: str, draft_id: str, value: str, can_retry: bool,
                           *, banner: str = "") -> None:  # fmt: skip
        self.post(banner + revise_failed_text(company_id, draft_id))


def approval_blocks(text: str, company_id: str) -> list[dict[str, Any]]:
    """Slack Block Kit: the alert text + one primary Approve button with a confirm dialog.
    The button only sends the `approve` signal; drafts.approved is still required."""
    return [
        {"type": "section", "text": {"type": "plain_text", "text": text}},
        {"type": "actions", "elements": [{
            "type": "button", "action_id": APPROVE_ACTION_ID, "value": company_id,
            "style": "primary", "text": {"type": "plain_text", "text": "Approve sends"},
            "confirm": {
                "title": {"type": "plain_text", "text": "Approve sends?"},
                "text": {"type": "plain_text",
                         "text": "Only drafts approved in Airtable are sent."},
                "confirm": {"type": "plain_text", "text": "Approve"},
                "deny": {"type": "plain_text", "text": "Cancel"},
            },
        }]},
    ]  # fmt: skip


def slack_when(unix: float) -> str:
    """Slack mrkdwn date: Slack shows the local time, with a UTC fallback."""
    return f"<!date^{int(unix)}^{{time}}|{datetime.fromtimestamp(unix, UTC):%H:%M} UTC>"


def approved_blocks(
    text: str, user_id: str, unix: float, *, approved: bool
) -> list[dict[str, Any]]:
    """The alert after a click: same text, no button, one line saying what happened.
    `<@id>` and `<!date^...>` are Slack mrkdwn: Slack renders the name and the local time."""
    when = slack_when(unix)
    note = (
        f"Approved by <@{user_id}> at {when}. Only drafts approved in Airtable are sent."
        if approved
        else f"No running sequence for this company, it may have finished. "
        f"Nothing was approved (checked by <@{user_id}> at {when})."
    )
    return [
        {"type": "section", "text": {"type": "plain_text", "text": text}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": note}]},
    ]


class SlackNotifier:
    def __init__(self, token: str | None, channel: str | None,
                 client: httpx.Client | None = None) -> None:  # fmt: skip
        if not token or not channel:
            raise ConfigError("SLACK_BOT_TOKEN / SLACK_APPROVAL_CHANNEL missing")
        self._headers = {"Authorization": f"Bearer {token.strip()}"}
        self._channel = channel.strip()
        self._client = client or httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0))

    def post(self, text: str) -> None:
        self._send({"channel": self._channel, "text": text})

    def post_approval(self, text: str, company_id: str) -> None:
        """`text` stays as the notification fallback; blocks add the Approve button."""
        self._send({"channel": self._channel, "text": text,
                    "blocks": approval_blocks(text, company_id)})  # fmt: skip

    def post_draft_review(self, review: DraftReview) -> None:
        self._send({"channel": self._channel, "text": review_header(review),
                    "blocks": draft_review_blocks(review)})  # fmt: skip

    def post_revise_failed(self, company_id: str, draft_id: str, value: str, can_retry: bool,
                           *, banner: str = "") -> None:  # fmt: skip
        text = banner + revise_failed_text(company_id, draft_id)
        blocks = retry_blocks(text, value) if can_retry else retired_blocks(text)
        self._send({"channel": self._channel, "text": text, "blocks": blocks})

    def _send(self, payload: dict[str, Any]) -> None:
        request = self._client.build_request("POST", SLACK, json=payload, headers=self._headers)
        resp = send_with_retry(self._client, request, vendor="slack",
                               policy=RetryPolicy(max_retries=2), idempotent=False)  # fmt: skip
        data: dict[str, Any] = {}
        if resp.status_code == 200:
            parsed = _json_dict(resp)
            if parsed is None:
                raise VendorError("slack", 200, "bad slack response", retryable=False)
            data = parsed
        if data.get("error") in ("invalid_auth", "not_authed", "token_revoked"):
            raise AuthError("slack rejected the bot token")
        if not data.get("ok"):
            raise VendorError("slack", resp.status_code, str(data.get("error") or "post failed"),
                              retryable=False)  # fmt: skip
