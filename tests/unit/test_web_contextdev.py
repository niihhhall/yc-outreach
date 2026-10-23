"""POST /webhooks/contextdev: HMAC with WEBHOOK_SECRET, dedupe, minimal record for T19."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from outreach.config import load_config
from tests.conftest import REPO_CONFIG
from tests.unit.web_helpers import UNIX, LoopCheckingState, Web, sign_context, web_env

BODY = b'{"monitor":"m1","diff":"secret page text"}'


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Web:
    return Web(load_config(REPO_CONFIG), web_env(monkeypatch))


def post(web: Web, body: bytes = BODY, *, event_id: str | None = "evt_1", ts: int = UNIX,
         sig: str | None = None, sign_body: bytes | None = None,
         event: str = "monitor.changed") -> httpx.Response:  # fmt: skip
    headers = {"X-Context-Signature": sig if sig is not None
               else sign_context(ts, sign_body or body), "X-Context-Event": event}  # fmt: skip
    if event_id is not None:
        headers["X-Context-Id"] = event_id
    return web.client.post("/webhooks/contextdev", content=body, headers=headers)


def events(web: Web) -> list[dict[str, Any]]:
    raw = web.state.values.get("contextdev_events")
    return json.loads(raw) if raw else []


def test_valid_event_is_recorded_without_body(web: Web) -> None:
    resp = post(web)
    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    (e,) = events(web)
    assert (e["id"], e["event"]) == ("evt_1", "monitor.changed")
    assert set(e) == {"id", "event", "at"}
    assert "secret page text" not in web.state.values["contextdev_events"]
    assert web.signaler.calls == []  # T19 adds the workflow side


@pytest.mark.parametrize(
    "kw",
    [
        {"sig": sign_context(UNIX, BODY, secret="wrong-context-secret-00")},
        {"ts": UNIX - 301},
        {"sign_body": BODY + b" "},
        {"sig": "garbage"},
        {"sig": ""},
    ],
    ids=["wrong-secret", "stale", "tampered-body", "malformed", "missing"],
)
def test_bad_signatures_are_401(web: Web, kw: dict[str, Any]) -> None:
    assert post(web, **kw).status_code == 401
    assert events(web) == []


def test_missing_event_id_is_400(web: Web) -> None:
    assert post(web, event_id=None).status_code == 400


def test_duplicate_id_recorded_once(web: Web) -> None:
    assert post(web).status_code == 200
    assert post(web).status_code == 200
    assert len(events(web)) == 1


def test_event_name_is_sanitized(web: Web) -> None:
    assert post(web, event="<Script>Alert(1)</script>" + "a" * 100).status_code == 200
    (e,) = events(web)
    assert e["event"] == ("scriptalert1script" + "a" * 100)[:64]


def test_only_the_newest_500_are_kept(web: Web) -> None:
    web.state.values["contextdev_events"] = json.dumps(
        [{"id": f"old{i}", "event": "x", "at": "t"} for i in range(600)])  # fmt: skip
    assert post(web).status_code == 200
    kept = events(web)
    assert len(kept) == 500
    assert kept[-1]["id"] == "evt_1"
    assert kept[0]["id"] == "old101"


def test_state_store_is_never_touched_on_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    state = LoopCheckingState()
    web = Web(load_config(REPO_CONFIG), web_env(monkeypatch), state=state)
    assert post(web).status_code == 200
    assert post(web).status_code == 200  # duplicate path
    assert len(events(web)) == 1
    assert state.on_loop == []


def test_body_over_limit_is_413(web: Web) -> None:
    assert post(web, b"x" * 65_537).status_code == 413
