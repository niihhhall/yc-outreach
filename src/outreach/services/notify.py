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
    REJECT_DRAFT_ACTION_ID,
    DraftReview,
)
from outreach.domain.enums import Channel
from outreach.domain.review import draft_value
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


def review_header(review: DraftReview) -> str:
    """Short line: channel, founder first name, company. Also the notification fallback."""
    label = CHANNEL_LABELS[review.channel]
    return f"{review.banner}{label} draft for {review.founder_first_name} at {review.company_name}"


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
    return [
        {"type": "section", "text": {"type": "plain_text", "text": head}},
        {"type": "section",
         "text": {"type": "plain_text", "text": _shown(review.body, BODY_SHOWN) or "(empty)"}},
        {"type": "context", "elements": [{"type": "plain_text", "text": gate}]},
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


class StdoutNotifier:
    def post(self, text: str) -> None:
        print(text, file=sys.stdout)  # noqa: T201

    def post_approval(self, text: str, company_id: str) -> None:
        self.post(text)  # no button on stdout: `outreach` has no approve command here

    def post_draft_review(self, review: DraftReview) -> None:
        self.post(f"{review_header(review)}\n{review.body}")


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
