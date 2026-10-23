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


def click(*, user: str = APPROVER, action_id: str = "approve_sequence", value: str = COMPANY,
          kind: str = "block_actions") -> bytes:  # fmt: skip
    payload = {"type": kind, "user": {"id": user, "username": "op"},
               "actions": [{"action_id": action_id, "value": value, "type": "button"}]}  # fmt: skip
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
