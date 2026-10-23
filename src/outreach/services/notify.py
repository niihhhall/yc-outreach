"""DNS-over-HTTPS resolver (Google Public DNS JSON API) and notifiers (Slack, stdout).

https://developers.google.com/speed/public-dns/docs/doh/json
https://api.slack.com/methods/chat.postMessage
"""

from __future__ import annotations

import sys
from typing import Any, Final

import httpx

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


class StdoutNotifier:
    def post(self, text: str) -> None:
        print(text, file=sys.stdout)  # noqa: T201


class SlackNotifier:
    def __init__(self, token: str | None, channel: str | None,
                 client: httpx.Client | None = None) -> None:  # fmt: skip
        if not token or not channel:
            raise ConfigError("SLACK_BOT_TOKEN / SLACK_APPROVAL_CHANNEL missing")
        self._headers = {"Authorization": f"Bearer {token.strip()}"}
        self._channel = channel.strip()
        self._client = client or httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0))

    def post(self, text: str) -> None:
        request = self._client.build_request(
            "POST", SLACK, json={"channel": self._channel, "text": text}, headers=self._headers
        )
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
