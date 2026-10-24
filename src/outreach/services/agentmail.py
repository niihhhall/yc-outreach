"""AgentMail sender (https://docs.agentmail.to/api-reference/inboxes/messages/send).

POST /v0/inboxes/{inbox_id}/messages/send, Bearer auth, plain text only (no tracking pixel).
Each send carries an `Idempotency-Key` header (https://docs.agentmail.to/idempotency:
1 to 256 chars from A-Z a-z 0-9 - . _ ~, kept 24 h; a retry with the same key returns the
original message). That is defence in depth only: a send is still NOT retried by this client
after the request may have reached AgentMail, so a timeout fails loudly instead.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import quote

import httpx

from outreach.adapters.mailer import InboxMessage, InboxMessageBody, InboxScan, SentMessage
from outreach.errors import AuthError, ConfigError, GuardrailError, VendorError
from outreach.services.http import RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

API: Final = "https://api.agentmail.to/v0"
VENDOR: Final = "agentmail"
IDEMPOTENCY_KEY: Final = re.compile(r"[A-Za-z0-9._~-]{1,256}")
_RECIPIENT_HEADERS: Final = frozenset(
    {"to", "cc", "bcc", "reply-to", "from", "sender", "return-path"}
)


def _json(resp: httpx.Response) -> Any:
    """Parsed body, or None when it is not JSON."""
    try:
        return resp.json()
    except ValueError:
        return None


class AgentMailMailer:
    def __init__(
        self,
        api_key: str | None,
        inbox: str | None,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        allow_agentmail_domain: bool = False,
        only_recipient: str | None = None,
    ) -> None:
        """`allow_agentmail_domain` and `only_recipient` are set by the factory in sandbox
        mode only: an agentmail.to inbox is accepted, and send() refuses any recipient other
        than `only_recipient` (second line of defence after SandboxMailer)."""
        if not api_key or not api_key.strip():
            raise ConfigError("AGENTMAIL_API_KEY is missing")
        if not inbox or "@" not in inbox:
            raise ConfigError("AGENTMAIL_INBOX is missing (the sending inbox address)")
        domain = inbox.strip().lower().rsplit("@", 1)[1]
        if (domain == "agentmail.to" or domain.endswith(".agentmail.to")) and not (
            allow_agentmail_domain
        ):
            raise ConfigError(
                "AGENTMAIL_INBOX must be on your warmed custom domain, not agentmail.to"
            )
        if only_recipient is not None and "@" not in only_recipient:
            raise ConfigError("only_recipient must be an email address")
        self._only = only_recipient.strip().lower() if only_recipient is not None else None
        self._inbox = inbox.strip().lower()
        self._headers = {"Authorization": f"Bearer {api_key.strip()}"}
        self._client = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        # POST: only retried when the connection was never made (idempotent=False).
        self._policy = RetryPolicy(max_retries=2)
        self._sleep = sleep

    @property
    def sender_address(self) -> str:
        return self._inbox

    def send(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        headers: Mapping[str, str],
        labels: list[str],
        idempotency_key: str | None = None,
    ) -> SentMessage:
        if self._only is not None:
            if to.strip().lower() != self._only:
                raise GuardrailError(("sandbox_recipient_blocked",))
            if any(k.strip().lower() in _RECIPIENT_HEADERS for k in headers):
                raise GuardrailError(("sandbox_recipient_header_blocked",))
        request_headers = dict(self._headers)
        if idempotency_key is not None:
            if not IDEMPOTENCY_KEY.fullmatch(idempotency_key):
                raise ConfigError("Idempotency-Key must be 1 to 256 chars of A-Z a-z 0-9 - . _ ~")
            request_headers["Idempotency-Key"] = idempotency_key
        body: dict[str, Any] = {
            "to": [to], "subject": subject, "text": text,
            "headers": dict(headers), "labels": labels,
        }  # fmt: skip
        url = f"{API}/inboxes/{quote(self._inbox, safe='@.')}/messages/send"
        request = self._client.build_request("POST", url, json=body, headers=request_headers)
        resp = send_with_retry(
            self._client, request, vendor=VENDOR, policy=self._policy, idempotent=False,
            sleep=self._sleep,
        )  # fmt: skip
        if resp.status_code in (401, 403):
            raise AuthError(f"agentmail rejected the API key ({resp.status_code})")
        data = _json(resp)
        if resp.status_code != 200:
            code = ""
            if isinstance(data, dict):
                code = str(data.get("code") or data.get("name") or "")
            raise VendorError(VENDOR, resp.status_code, code or "send failed", retryable=False)
        if not isinstance(data, dict):
            data = {}
        message_id, thread_id = data.get("message_id"), data.get("thread_id")
        if not isinstance(message_id, str) or not message_id.strip():
            # accepted (200) but unreadable: the mail may be out, so never retry
            raise VendorError(VENDOR, 200, "bad send response", retryable=False)
        log.info("email_sent", extra={"vendor": VENDOR})
        return SentMessage(message_id=message_id,
                           thread_id=thread_id if isinstance(thread_id, str) else None)  # fmt: skip

    def list_messages(self, *, after: datetime | None) -> InboxScan:
        """Every message in the inbox (both directions), oldest first (`ascending=true`,
        https://docs.agentmail.to/api-reference/inboxes/messages/list), paged.
        `complete` is False when the page cap stopped the scan with a page token left; the
        tracker's cursor continues from the newest message read. Page tokens are never kept."""
        url = f"{API}/inboxes/{quote(self._inbox, safe='@.')}/messages"
        params: dict[str, str] = {"limit": "100", "ascending": "true"}
        if after is not None:
            # AgentMail answers 400 to a "+00:00" offset; the "Z" form is accepted (live-checked).
            params["after"] = after.astimezone(UTC).isoformat().replace("+00:00", "Z")
        out: list[InboxMessage] = []
        complete = False
        for _ in range(50):  # hard page cap: never loop forever
            request = self._client.build_request("GET", url, params=params, headers=self._headers)
            resp = send_with_retry(self._client, request, vendor=VENDOR, policy=self._policy,
                                   idempotent=True, sleep=self._sleep)  # fmt: skip
            if resp.status_code in (401, 403):
                raise AuthError(f"agentmail rejected the API key ({resp.status_code})")
            if resp.status_code != 200:
                raise VendorError(VENDOR, resp.status_code, "list failed", retryable=False)
            data = _json(resp)
            if not isinstance(data, dict):
                raise VendorError(VENDOR, 200, "bad list response", retryable=False)
            messages = data.get("messages") or []
            if not isinstance(messages, list):
                raise VendorError(VENDOR, 200, "bad list response", retryable=False)
            for m in messages:
                parsed = parse_inbox_message(m) if isinstance(m, dict) else None
                if parsed is None:
                    # same rule as send(): no usable id, no dedupe key, so never processed
                    log.warning("inbox_message_skipped_bad_id", extra={"vendor": VENDOR})
                    continue
                out.append(parsed)
            token = data.get("next_page_token")
            if not token:
                complete = True
                break
            params = {**params, "page_token": str(token)}
        if not complete:
            log.warning("inbox_scan_incomplete", extra={"vendor": VENDOR})
        return InboxScan(messages=out, complete=complete)

    def get_message(self, message_id: str) -> InboxMessageBody:
        """GET /v0/inboxes/{inbox_id}/messages/{message_id}
        (https://docs.agentmail.to/api-reference/inboxes/messages/get). Never logged."""
        url = (f"{API}/inboxes/{quote(self._inbox, safe='@.')}/messages/"
               f"{quote(message_id, safe='')}")  # fmt: skip
        request = self._client.build_request("GET", url, headers=self._headers)
        resp = send_with_retry(self._client, request, vendor=VENDOR, policy=self._policy,
                               idempotent=True, sleep=self._sleep)  # fmt: skip
        if resp.status_code in (401, 403):
            raise AuthError(f"agentmail rejected the API key ({resp.status_code})")
        if resp.status_code != 200:
            raise VendorError(VENDOR, resp.status_code, "get message failed", retryable=False)
        data = _json(resp)
        if not isinstance(data, dict):
            raise VendorError(VENDOR, 200, "bad message response", retryable=False)
        return parse_message_body(data)


def parse_inbox_message(m: Mapping[str, Any]) -> InboxMessage | None:
    """An AgentMail message object (list item or webhook `message`) as an InboxMessage, or
    None when it has no usable message_id."""
    mid = m.get("message_id")
    if not isinstance(mid, str) or not mid.strip():
        return None
    return InboxMessage(
        message_id=mid, thread_id=_str(m.get("thread_id")),
        sender=str(m.get("from") or ""), subject=_str(m.get("subject")),
        preview=str(m.get("preview") or ""), in_reply_to=_str(m.get("in_reply_to")),
        timestamp=_str(m.get("timestamp")), references=_references(m),
    )  # fmt: skip


def has_body(m: Mapping[str, Any]) -> bool:
    """The message object carries its text (webhook payloads usually do)."""
    return isinstance(m.get("extracted_text"), str) or isinstance(m.get("text"), str)


def parse_message_body(data: Mapping[str, Any]) -> InboxMessageBody:
    """Full message text, in memory only (never stored or logged)."""
    # extracted_text drops quoted parts (good for classifying), but a DSN cites our
    # Message-ID in parts extraction may drop, so the full text is kept for that search
    text = data.get("extracted_text") or data.get("text") or ""
    full_text = data.get("text") or text
    headers = data.get("headers")
    if not isinstance(headers, dict):
        headers = {}
    content_type = next((str(v) for k, v in headers.items()
                         if str(k).lower() == "content-type"), None)  # fmt: skip
    return InboxMessageBody(text=str(text), content_type=content_type,
                            references=_references(data), full_text=str(full_text))  # fmt: skip


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _references(m: Mapping[str, Any]) -> tuple[str, ...]:
    refs = m.get("references")
    if not isinstance(refs, list):
        return ()
    return tuple(r for r in refs if isinstance(r, str) and r)
