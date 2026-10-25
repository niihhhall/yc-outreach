"""Slack Web API client for the Reject form: views.open and chat.update."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from outreach.web.slack_api import HttpxSlackViews

pytestmark = pytest.mark.asyncio

TOKEN = "xoxb-synthetic-token"


def make(handler: httpx.MockTransport) -> HttpxSlackViews:
    return HttpxSlackViews(TOKEN, client=httpx.AsyncClient(transport=handler))


async def test_open_modal_posts_view_with_bearer_token() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    views = make(httpx.MockTransport(handle))
    assert await views.open_modal("trig.1", {"type": "modal"}) is True
    (req,) = seen
    assert req.url.path == "/api/views.open"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(req.content) == {"trigger_id": "trig.1", "view": {"type": "modal"}}
    assert req.extensions["timeout"]["read"] <= 2.5


async def test_open_modal_false_on_slack_error_and_never_retries() -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"ok": False, "error": "expired_trigger_id"})

    assert await make(httpx.MockTransport(handle)).open_modal("t", {}) is False
    assert calls == 1


async def test_open_modal_false_on_transport_error() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow")

    assert await make(httpx.MockTransport(handle)).open_modal("t", {}) is False


async def test_update_message_retries_once_then_gives_up() -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("slow")

    views = make(httpx.MockTransport(handle))
    assert await views.update_message("C1", "1.2", "t", []) is False
    assert calls == 2


async def test_update_message_payload() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    views = make(httpx.MockTransport(handle))
    assert await views.update_message("C1", "1.2", "txt", [{"type": "divider"}]) is True
    assert seen[0].url.path == "/api/chat.update"
    assert json.loads(seen[0].content) == {
        "channel": "C1", "ts": "1.2", "text": "txt", "blocks": [{"type": "divider"}]}  # fmt: skip


async def test_token_and_body_are_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": "invalid_auth", "x": "SECRETBODY"})

    with caplog.at_level(logging.DEBUG):
        await make(httpx.MockTransport(handle)).open_modal("t", {"private_metadata": "meta"})
    assert TOKEN not in caplog.text
    assert "SECRETBODY" not in caplog.text
    assert "meta" not in caplog.text


async def test_aclose_closes_the_http_client() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    views = HttpxSlackViews(TOKEN, client=client)
    await views.aclose()
    assert client.is_closed


async def test_post_ephemeral_payload_and_token_handling(caplog: pytest.LogCaptureFixture) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    views = make(httpx.MockTransport(handle))
    with caplog.at_level(logging.DEBUG):
        assert await views.post_ephemeral("C1", "U1", "Could not save") is True
    (req,) = seen
    assert req.url.path == "/api/chat.postEphemeral"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(req.content) == {"channel": "C1", "user": "U1", "text": "Could not save"}
    assert TOKEN not in req.content.decode()
    assert TOKEN not in caplog.text


async def test_post_ephemeral_retries_once_on_transport_error() -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("slow")

    assert await make(httpx.MockTransport(handle)).post_ephemeral("C1", "U1", "t") is False
    assert calls == 2


async def test_post_ephemeral_false_on_slack_error_without_retry() -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"ok": False, "error": "channel_not_found"})

    assert await make(httpx.MockTransport(handle)).post_ephemeral("C1", "U1", "t") is False
    assert calls == 1
