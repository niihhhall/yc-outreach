"""POST /webhooks/slack: signing secret, approver allowlist, approve signal."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from outreach.config import AppConfig, EnvSettings, load_config
from outreach.web.signals import SignalError, SignalResult
from tests.conftest import REPO_CONFIG
from tests.unit.web_helpers import APPROVER, UNIX, Web, sign_slack, web_env

COMPANY = "recCOMPANY0000001"


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Web:
    cfg: AppConfig = load_config(REPO_CONFIG)
    env: EnvSettings = web_env(monkeypatch)
    return Web(cfg, env)


RESPONSE_URL = "https://hooks.slack.com/actions/T0000/1111/synthetic"
ALERT = "[SANDBOX] [approval_needed] company recCOMPANY0000001 | drafts gated"


def click(*, user: str = APPROVER, action_id: str = "approve_sequence", value: str = COMPANY,
          kind: str = "block_actions",
          response_url: str | None = RESPONSE_URL) -> bytes:  # fmt: skip
    payload: dict[str, Any] = {"type": kind, "user": {"id": user, "username": "op"},
               "message": {"text": ALERT},
               "actions": [{"action_id": action_id, "value": value, "type": "button"}]}  # fmt: skip
    if response_url is not None:
        payload["response_url"] = response_url
    return urlencode({"payload": json.dumps(payload)}).encode()


def post(web: Web, body: bytes, *, ts: int = UNIX, sig: str | None = None,
         sign_body: bytes | None = None) -> httpx.Response:  # fmt: skip
    signature = sig if sig is not None else sign_slack(ts, sign_body or body)
    headers = {"X-Slack-Request-Timestamp": str(ts), "X-Slack-Signature": signature,
               "Content-Type": "application/x-www-form-urlencoded"}  # fmt: skip
    return web.client.post("/webhooks/slack", content=body, headers=headers)


def test_allowed_click_sends_approve(web: Web) -> None:
    resp = post(web, click())
    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    assert web.signaler.calls == [(f"founder-sequence-{COMPANY}", "approve", None)]
    assert web.signaler.timeouts == [2.5]


BODY = click()


@pytest.mark.parametrize(
    "kw",
    [
        {"sig": sign_slack(UNIX, BODY, secret="wrong-signing-secret-000")},
        {"ts": UNIX - 301},
        {"ts": UNIX + 301},
        {"sign_body": BODY.replace(b"approve", b"apprOve")},
        {"sig": "a" * 64},
    ],
    ids=["wrong-secret", "stale", "future", "tampered-body", "no-v0-prefix"],
)
def test_bad_signatures_are_401(web: Web, kw: dict[str, Any]) -> None:
    resp = post(web, BODY, **kw)
    assert (resp.status_code, resp.json()) == (401, {"ok": False})
    assert web.signaler.calls == []


def test_missing_headers_are_401(web: Web) -> None:
    assert web.client.post("/webhooks/slack", content=BODY).status_code == 401
    assert web.signaler.calls == []


def test_only_allowlisted_users_approve(web: Web, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        resp = post(web, click(user="U9999EVIL"))
    assert resp.status_code == 403
    assert web.signaler.calls == []
    assert "U9999EVIL" not in caplog.text
    assert APPROVER not in caplog.text


def test_other_actions_are_ignored(web: Web) -> None:
    assert post(web, click(action_id="something_else")).status_code == 200
    assert post(web, click(kind="view_submission")).status_code == 200
    assert web.signaler.calls == []


@pytest.mark.parametrize("value", ["", "rec/../../x", "a" * 65, "rec COMPANY"])
def test_implausible_company_id_is_400(web: Web, value: str) -> None:
    assert post(web, click(value=value)).status_code == 400
    assert web.signaler.calls == []


@pytest.mark.parametrize("body", [b"nopayload=1", b"payload=%7Bbad", b"payload=%5B1%5D"])
def test_signed_but_unusable_body_is_400(web: Web, body: bytes) -> None:
    assert post(web, body).status_code == 400


def test_signal_failure_is_503(web: Web) -> None:
    web.signaler.error = SignalError("TimeoutError")
    assert post(web, click()).status_code == 503


def test_closed_sequence_is_200(web: Web) -> None:
    web.signaler.result = SignalResult.NO_WORKFLOW
    assert post(web, click()).status_code == 200


def test_body_over_limit_is_413(web: Web) -> None:
    big = b"payload=" + b"x" * 65_537
    assert post(web, big).status_code == 413


# ---- MARKEYE-87: the alert is edited after a click ----


def test_click_replaces_the_button_with_who_and_when(web: Web) -> None:
    resp = post(web, click())
    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    ((url, body),) = web.slack_update.calls
    assert url == RESPONSE_URL
    assert body["replace_original"] is True
    blocks = body["blocks"]
    # the original text stays; the button (an "actions" block) is gone
    assert blocks[0]["text"]["text"] == ALERT
    assert all(b["type"] != "actions" for b in blocks)
    note = blocks[-1]["elements"][0]["text"]
    assert f"Approved by <@{APPROVER}>" in note
    assert f"<!date^{UNIX}^{{time}}|" in note
    assert "Only drafts approved in Airtable are sent" in note


def test_closed_sequence_says_nothing_was_approved(web: Web) -> None:
    web.signaler.result = SignalResult.NO_WORKFLOW
    assert post(web, click()).status_code == 200
    ((_, body),) = web.slack_update.calls
    note = body["blocks"][-1]["elements"][0]["text"]
    assert "Nothing was approved" in note
    assert "Approved by" not in note
    assert all(b["type"] != "actions" for b in body["blocks"])


def test_failed_signal_does_not_edit_the_message(web: Web) -> None:
    web.signaler.error = SignalError("TimeoutError")
    assert post(web, click()).status_code == 503
    assert web.slack_update.calls == []  # the button stays so the operator can press again


def test_disallowed_user_does_not_edit_the_message(web: Web) -> None:
    assert post(web, click(user="U9999EVIL")).status_code == 403
    assert web.slack_update.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.slack.com/actions/T/1/x",  # not https
        "https://hooks.slack.com.evil.example/actions/T/1/x",  # look-alike host
        "https://evil.example/hooks.slack.com/actions/T/1/x",
        "https://hooks.slack.com/other/T/1/x",  # not an actions path
        "https://user@hooks.slack.com/actions/T/1/x",
        "file:///etc/passwd",
        "",
    ],
)
def test_only_slack_response_urls_are_used(web: Web, url: str) -> None:
    resp = post(web, click(response_url=url))
    assert resp.status_code == 200  # the approval still goes through
    assert web.signaler.calls == [(f"founder-sequence-{COMPANY}", "approve", None)]
    assert web.slack_update.calls == []


def test_missing_response_url_still_approves(web: Web) -> None:
    assert post(web, click(response_url=None)).status_code == 200
    assert len(web.signaler.calls) == 1
    assert web.slack_update.calls == []


def test_a_failing_edit_never_fails_the_approval(
    web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    web.slack_update.error = RuntimeError("slack down")
    with caplog.at_level(logging.WARNING):
        resp = post(web, click())
    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    assert len(web.signaler.calls) == 1
    assert "slack_update_failed" in caplog.text
    assert RESPONSE_URL not in caplog.text  # the one-time URL is never logged


def test_approved_blocks_are_plain_data() -> None:
    from outreach.services.notify import approved_blocks

    blocks = approved_blocks("alert", APPROVER, 1_700_000_000, approved=True)
    assert blocks[0] == {"type": "section", "text": {"type": "plain_text", "text": "alert"}}
    assert blocks[-1]["type"] == "context"


def test_real_updater_posts_json_without_following_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from outreach.web import slack_update

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="ok")

    real = httpx.AsyncClient

    def fake_client(**kw: Any) -> httpx.AsyncClient:
        assert kw["follow_redirects"] is False
        return real(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(slack_update.httpx, "AsyncClient", fake_client)
    asyncio.run(slack_update.post_to_response_url(RESPONSE_URL, {"replace_original": True}))
    assert len(seen) == 1
    assert str(seen[0].url) == RESPONSE_URL
    assert json.loads(seen[0].content) == {"replace_original": True}

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    monkeypatch.setattr(
        slack_update.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(failing), **kw),
    )  # fmt: skip
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(slack_update.post_to_response_url(RESPONSE_URL, {}))


@pytest.mark.parametrize("error", ["invalid_blocks", "expired_url"])
def test_a_slack_refusal_with_status_200_is_an_error(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    """Slack can answer a response_url POST with HTTP 200 and {"ok": false, ...}: that edit
    did not happen and must not pass silently."""
    import asyncio

    from outreach.web import slack_update

    real = httpx.AsyncClient

    def refusing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": error})

    monkeypatch.setattr(
        slack_update.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(refusing), **kw),
    )  # fmt: skip
    with pytest.raises(slack_update.SlackEditError) as info:
        asyncio.run(slack_update.post_to_response_url(RESPONSE_URL, {}))
    assert info.value.code == error


def test_the_200_is_sent_before_the_alert_is_edited(web: Web) -> None:
    """Slack gives interactivity 3 seconds. The edit is a best-effort extra call that can be
    slow, so the reply must be complete first and the edit must run after it."""
    import asyncio

    from tests.unit.web_helpers import sign_slack as sign

    order: list[str] = []
    statuses: list[int] = []

    async def slow_edit(url: str, body: dict[str, Any]) -> None:
        order.append("edit_started")
        await asyncio.sleep(0)

    web.app.state.deps.slack_update = slow_edit
    body = click()
    headers = [
        (b"x-slack-request-timestamp", str(UNIX).encode()),
        (b"x-slack-signature", sign(UNIX, body).encode()),
        (b"content-type", b"application/x-www-form-urlencoded"),
        (b"content-length", str(len(body)).encode()),
    ]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "path": "/webhooks/slack", "raw_path": b"/webhooks/slack", "query_string": b"",
        "headers": headers, "server": ("test", 80), "client": ("test", 1), "scheme": "http",
        "root_path": "",
    }  # fmt: skip
    sent_request = False

    async def receive() -> dict[str, Any]:
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)  # the app never asks again; this is only a disconnect stand-in
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])
        if message["type"] == "http.response.body" and not message.get("more_body"):
            order.append("response_complete")

    asyncio.run(web.app(scope, receive, send))  # type: ignore[arg-type]
    assert statuses == [200]
    assert order == ["response_complete", "edit_started"]
    assert web.signaler.calls == [(f"founder-sequence-{COMPANY}", "approve", None)]


def test_an_error_building_the_edit_never_fails_the_approval(
    web: Web, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The whole edit is best-effort, including building its body. If that raises, the approval
    that already went through must still answer 200."""
    from outreach.web import slack as slack_route

    def boom(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise ValueError("bad blocks")

    monkeypatch.setattr(slack_route, "approved_blocks", boom)
    with caplog.at_level(logging.WARNING):
        resp = post(web, click())
    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    assert len(web.signaler.calls) == 1
    assert web.slack_update.calls == []
    assert "slack_update_failed" in caplog.text
