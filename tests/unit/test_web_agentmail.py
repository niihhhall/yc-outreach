"""POST /webhooks/agentmail: Svix signature, dedupe, opt-out suppression first, signals."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest

from outreach.config import AppConfig, EnvSettings, load_config
from outreach.domain import EmailStatus, EventType, SuppressionReason
from outreach.errors import VendorError
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore
from outreach.web.signals import SignalError, SignalResult
from tests.conftest import REPO_CONFIG, SENDER
from tests.unit.test_track import setup
from tests.unit.web_helpers import NOW, UNIX, LoopCheckingState, Web, sign_svix, web_env


@pytest.fixture
def cfg() -> AppConfig:
    return load_config(REPO_CONFIG)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> EnvSettings:
    return web_env(monkeypatch)


@pytest.fixture
def web(cfg: AppConfig, env: EnvSettings) -> Web:
    store, _ = setup()
    return Web(cfg, env, store=store)


def received(event_id: str = "ev-1", *, text: str | None = "sounds good, Thursday?",
             mid: str = "in-1", sender: str = "Ada0 <ada0@example.com>",
             in_reply_to: str | None = "sent-0", inbox: str = SENDER) -> bytes:  # fmt: skip
    message: dict[str, Any] = {
        "inbox_id": inbox, "thread_id": "t1", "message_id": mid, "from": sender,
        "subject": "Re: Example Co", "preview": "preview", "in_reply_to": in_reply_to,
        "timestamp": "2026-10-21T07:59:00Z", "headers": {"Content-Type": "text/plain"},
    }  # fmt: skip
    if text is not None:
        message["text"] = text
    return json.dumps({"type": "event", "event_type": "message.received",
                       "event_id": event_id, "message": message}).encode()  # fmt: skip


def bounced(event_id: str = "ev-b", recipient: str = "ada0@example.com") -> bytes:
    return json.dumps({"event_type": "message.bounced", "event_id": event_id, "bounce": {
        "inbox_id": SENDER, "message_id": "sent-0", "timestamp": "2026-10-21T07:59:00Z",
        "type": "Permanent", "recipients": [{"address": recipient, "status": "failed"}],
    }}).encode()  # fmt: skip


def post(web: Web, body: bytes, *, msg_id: str = "msg_1", ts: int = UNIX,
         sig: str | None = None, sign_body: bytes | None = None) -> httpx.Response:  # fmt: skip
    signature = sig if sig is not None else sign_svix(msg_id, ts, sign_body or body)
    headers = {"svix-id": msg_id, "svix-timestamp": str(ts), "svix-signature": signature,
               "content-type": "application/json"}  # fmt: skip
    return web.client.post("/webhooks/agentmail", content=body, headers=headers)


def founder_ids(web: Web) -> list[str]:
    return [f.id for c in web.store.list_companies() for f in web.store.list_founders(c.id or "")
            if f.id]  # fmt: skip


def wf(web: Web) -> str:
    return f"founder-sequence-{web.store.list_companies()[0].id}"


def suppressed_everywhere(web: Web, fid: str) -> bool:
    f = web.store.get_founder(fid)
    kw: dict[str, Any] = {"email": None, "founder_id": None}
    return (web.store.is_suppressed(email=f.email, founder_id=None)
            and web.store.is_suppressed(**kw, linkedin_url=f.linkedin_url)
            and web.store.is_suppressed(**kw, x_handle=f.x_handle))  # fmt: skip


def test_valid_reply_signals_the_sequence(web: Web) -> None:
    resp = post(web, received())
    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    assert web.signaler.calls == [(wf(web), "reply", "interested")]
    ceo = founder_ids(web)[0]
    ev = web.store.list_events(ceo)
    assert [(e.type, e.reply_class, e.payload_ref) for e in ev] == [
        (EventType.REPLY, "interested", "in-1")]  # fmt: skip
    assert web.inbox.fetched == []  # the payload carried the text


OPT_OUT = received(text="please unsubscribe")


@pytest.mark.parametrize(
    "kw",
    [
        {"sig": sign_svix("msg_1", UNIX, OPT_OUT, key=b"wrong-key-wrong-key")},
        {"ts": UNIX - 301},
        {"ts": UNIX + 301},
        {"sign_body": OPT_OUT.replace(b"please", b"pleas3")},  # body changed after signing
        {"sig": ""},
    ],
    ids=["wrong-secret", "stale", "future", "tampered-body", "no-signature"],
)
def test_bad_signatures_are_401_without_effect(web: Web, kw: dict[str, Any]) -> None:
    resp = post(web, OPT_OUT, **kw)
    assert (resp.status_code, resp.json()) == (401, {"ok": False})
    assert web.signaler.calls == []
    assert web.store.list_suppressions() == []
    assert all(web.store.list_events(f) == [] for f in founder_ids(web))


def test_missing_svix_headers_are_401(web: Web) -> None:
    resp = web.client.post("/webhooks/agentmail", content=received())
    assert resp.status_code == 401
    assert web.signaler.calls == []


def test_same_event_twice_is_processed_once(web: Web) -> None:
    assert post(web, received(), msg_id="msg_org").status_code == 200
    assert post(web, received(), msg_id="msg_inbox").status_code == 200  # other svix-id
    assert len(web.signaler.calls) == 1
    assert len(web.store.list_events(founder_ids(web)[0])) == 1


def test_opt_out_is_suppressed_even_when_the_signal_fails(web: Web) -> None:
    web.signaler.error = SignalError("RPCError")
    body = received(text="unsubscribe me please")
    resp = post(web, body)
    assert (resp.status_code, resp.json()) == (503, {"ok": False})
    ceo = founder_ids(web)[0]
    assert suppressed_everywhere(web, ceo)  # safety first: before any signal attempt
    assert {s.reason for s in web.store.list_suppressions()} == {SuppressionReason.UNSUBSCRIBE}
    assert not web.state.values.get("webhook_dedupe_agentmail")  # not marked: AgentMail retries
    web.signaler.error = None
    assert post(web, body, msg_id="msg_retry").status_code == 200
    assert web.signaler.calls == [(wf(web), "reply", "unsubscribe")]
    assert len(web.store.list_events(ceo)) == 1
    assert suppressed_everywhere(web, ceo)


def test_opt_out_for_a_closed_sequence_is_200(web: Web) -> None:
    web.signaler.result = SignalResult.NO_WORKFLOW
    assert post(web, received(text="not interested, thanks")).status_code == 200
    assert suppressed_everywhere(web, founder_ids(web)[0])


def test_auto_reply_is_recorded_without_signal(web: Web) -> None:
    assert post(web, received(text="I am out of the office until Monday")).status_code == 200
    assert web.signaler.calls == []
    (ev,) = web.store.list_events(founder_ids(web)[0])
    assert ev.reply_class == "auto_reply"


def test_other_inbox_and_unknown_events_are_ignored(web: Web) -> None:
    assert post(web, received(inbox="someone@other.example.com")).status_code == 200
    other = json.dumps({"event_type": "message.delivered", "event_id": "ev-d"}).encode()
    assert post(web, other).status_code == 200
    assert web.signaler.calls == []
    assert all(web.store.list_events(f) == [] for f in founder_ids(web))


@pytest.mark.parametrize(
    "body",
    [
        b"{not json",
        json.dumps({"event_type": "message.received"}).encode(),
        json.dumps({"event_type": "message.received", "event_id": "e"}).encode(),
        json.dumps(
            {"event_type": "message.received", "event_id": "e", "message": {"inbox_id": SENDER}}
        ).encode(),
    ],
    ids=["bad-json", "no-event-id", "no-message", "no-message-id"],
)
def test_signed_but_unusable_body_is_400(web: Web, body: bytes) -> None:
    assert post(web, body).status_code == 400


def test_body_is_fetched_when_the_payload_has_no_text(web: Web) -> None:
    web.inbox.bodies["in-1"] = "please remove me"
    assert post(web, received(text=None)).status_code == 200
    assert web.inbox.fetched == ["in-1"]
    assert web.signaler.calls == [(wf(web), "reply", "unsubscribe")]


def test_bounce_marks_invalid_and_suppresses_without_signal(web: Web) -> None:
    ceo, cto = founder_ids(web)
    assert post(web, bounced()).status_code == 200
    f = web.store.get_founder(ceo)
    assert f.email_status is EmailStatus.INVALID
    assert suppressed_everywhere(web, ceo)
    assert web.signaler.calls == []
    assert post(web, bounced("ev-b2", recipient="someone@example.org")).status_code == 200
    assert web.store.get_founder(cto).email_status is EmailStatus.VALID
    assert len(web.store.list_events(ceo)) == 1


def test_early_bounce_is_retried_until_the_send_records(cfg: AppConfig, env: EnvSettings) -> None:
    """The bounce arrives while the Sender has claimed the draft but not yet recorded its
    message id: 503 (not marked), so the redelivery after the record suppresses."""
    store, (ceo, _) = setup()
    (d,) = store.list_drafts(founder_id=ceo)
    d.sent_at, d.message_id, d.send_attempt_at = None, None, NOW - timedelta(seconds=5)
    store.update_draft(d)
    web = Web(cfg, env, store=store)
    assert post(web, bounced()).status_code == 503
    assert not web.state.values.get("webhook_dedupe_agentmail")
    assert web.store.get_founder(ceo).email_status is EmailStatus.VALID
    d.sent_from, d.message_id, d.sent_at = SENDER, "sent-0", NOW  # the Sender records the send
    store.update_draft(d)
    assert post(web, bounced(), msg_id="msg_retry").status_code == 200
    assert web.store.get_founder(ceo).email_status is EmailStatus.INVALID
    assert suppressed_everywhere(web, ceo)


def test_bounce_for_a_stale_claim_is_not_retried(cfg: AppConfig, env: EnvSettings) -> None:
    store, (ceo, _) = setup()
    (d,) = store.list_drafts(founder_id=ceo)
    d.sent_at, d.message_id, d.send_attempt_at = None, None, NOW - timedelta(hours=1)
    store.update_draft(d)
    web = Web(cfg, env, store=store)
    assert post(web, bounced()).status_code == 200  # bounded: an old claim is not waited on


def test_state_store_is_never_touched_on_the_event_loop(cfg: AppConfig, env: EnvSettings) -> None:
    store, _ = setup()
    state = LoopCheckingState()
    web = Web(cfg, env, store=store, state=state)
    assert post(web, received()).status_code == 200
    assert post(web, received(), msg_id="msg_again").status_code == 200  # duplicate path
    assert post(web, received(inbox="x@other.example.com", mid="in-2"),
                msg_id="msg_other").status_code == 200  # fmt: skip
    assert state.values.get("webhook_dedupe_agentmail")
    assert state.on_loop == []


def test_store_failure_is_503_and_not_marked(web: Web, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*_a: Any, **_k: Any) -> Any:
        raise VendorError("airtable", 503, "down", retryable=True)

    monkeypatch.setattr(web.store, "find_draft_by_message_id", down)
    assert post(web, received()).status_code == 503
    assert not web.state.values.get("webhook_dedupe_agentmail")
    assert web.signaler.calls == []


def test_lost_dedupe_state_still_records_once(cfg: AppConfig, env: EnvSettings) -> None:
    store, _ = setup()
    first = Web(cfg, env, store=store)
    body = received(text="unsubscribe")
    assert post(first, body).status_code == 200
    again = Web(cfg, env, store=store, state=InMemoryStateStore())  # deploy reset .state
    assert post(again, body).status_code == 200
    ceo = founder_ids(first)[0]
    assert len(store.list_events(ceo)) == 1  # durable layer: events.payload_ref
    assert again.signaler.calls == [(wf(first), "reply", "unsubscribe")]
    assert isinstance(store, InMemoryStore)
