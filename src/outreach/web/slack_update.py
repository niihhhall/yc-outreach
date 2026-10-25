"""Edit the approval alert after a click, through the click's `response_url`.

The response_url is a one-time Slack address that needs no token or scope. It is only ever
used when it is an https://hooks.slack.com/actions/... address, so a payload can never point
this service at another host. The edit is best-effort: the caller logs a failure and the
approval stands. The URL itself is a credential for that one message and is never logged.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

SlackUpdate = Callable[[str, dict[str, Any]], Awaitable[None]]

ALLOWED_HOST: Final = "hooks.slack.com"
ALLOWED_PREFIX: Final = "/actions/"
UPDATE_TIMEOUT: Final = httpx.Timeout(3.0, connect=2.0)


def is_slack_response_url(url: object) -> bool:
    """True only for https://hooks.slack.com/actions/... with no credentials or odd port."""
    if not isinstance(url, str) or not url or len(url) > 512:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname == ALLOWED_HOST
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
        and parts.path.startswith(ALLOWED_PREFIX)
    )


class SlackEditError(Exception):
    """Slack answered the edit with {"ok": false}: the message did not change. `code` is
    Slack's short error code (for example invalid_blocks), safe to log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _refusal_code(resp: httpx.Response) -> str | None:
    """Slack's error code when a 2xx answer still says {"ok": false}, else None. A plain
    `ok` text body (the older answer) counts as success."""
    try:
        data = resp.json()
    except ValueError:
        return None
    if isinstance(data, dict) and data.get("ok") is False:
        code = data.get("error")
        return code if isinstance(code, str) and 0 < len(code) <= 40 else "unknown"
    return None


async def post_to_response_url(url: str, body: dict[str, Any]) -> None:
    """POST the replacement message. Raises on a transport error, a non-2xx answer, or a
    2xx answer whose body says {"ok": false} (SlackEditError)."""
    async with httpx.AsyncClient(timeout=UPDATE_TIMEOUT, follow_redirects=False) as client:
        resp = await client.post(url, json=body)
        resp.raise_for_status()
        code = _refusal_code(resp)
        if code is not None:
            raise SlackEditError(code)
