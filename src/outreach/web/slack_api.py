"""Slack Web API calls for the Reject form: views.open, chat.update and chat.postEphemeral.

Behind a small Protocol so the route tests inject a fake. The bot token is sent only in the
Authorization header and is never logged; neither is any response body. `open_modal` runs on
the click path (Slack's 3 second trigger window): short timeout, no retry. `update_message`
is a best-effort background call: one retry on a transport error.
"""

from __future__ import annotations

import logging
from typing import Any, Final, Protocol

import httpx

log = logging.getLogger(__name__)

API: Final = "https://slack.com/api/"
OPEN_TIMEOUT: Final = httpx.Timeout(2.5, connect=1.0)
UPDATE_TIMEOUT: Final = httpx.Timeout(5.0, connect=2.0)


class SlackViews(Protocol):
    async def aclose(self) -> None: ...

    async def open_modal(self, trigger_id: str, view: dict[str, Any]) -> bool: ...

    async def update_message(
        self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
    ) -> bool: ...

    async def post_ephemeral(self, channel: str, user: str, text: str) -> bool: ...


class HttpxSlackViews:
    def __init__(self, token: str, client: httpx.AsyncClient | None = None) -> None:
        self._headers = {"Authorization": f"Bearer {token.strip()}"}
        self._client = client or httpx.AsyncClient(follow_redirects=False)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _call(
        self, method: str, payload: dict[str, Any], timeout: httpx.Timeout, attempts: int
    ) -> bool:
        for attempt in range(attempts):
            try:
                resp = await self._client.post(
                    API + method, json=payload, headers=self._headers, timeout=timeout
                )
                data = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("slack_api_failed", extra={"method": method,
                            "error": type(exc).__name__, "attempt": attempt + 1})  # fmt: skip
                continue
            ok = resp.status_code == 200 and isinstance(data, dict) and data.get("ok") is True
            if not ok:
                code = data.get("error") if isinstance(data, dict) else None
                short = code if isinstance(code, str) and len(code) < 40 else None
                log.warning("slack_api_refused", extra={"method": method,
                            "status": resp.status_code, "code": short})  # fmt: skip
            return ok
        return False

    async def open_modal(self, trigger_id: str, view: dict[str, Any]) -> bool:
        return await self._call("views.open", {"trigger_id": trigger_id, "view": view},
                                OPEN_TIMEOUT, attempts=1)  # fmt: skip

    async def update_message(
        self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
    ) -> bool:
        payload = {"channel": channel, "ts": ts, "text": text, "blocks": blocks}
        return await self._call("chat.update", payload, UPDATE_TIMEOUT, attempts=2)

    async def post_ephemeral(self, channel: str, user: str, text: str) -> bool:
        """chat.postEphemeral: a private note to one user. Best effort, one retry."""
        payload = {"channel": channel, "user": user, "text": text}
        return await self._call("chat.postEphemeral", payload, UPDATE_TIMEOUT, attempts=2)
