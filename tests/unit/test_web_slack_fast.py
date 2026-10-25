"""Slack review clicks answer at once; store and Temporal work runs in the background
(MARKEYE-92 slice B2)."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from outreach.config import AppConfig, EnvSettings, load_config
from outreach.domain import ReviewStatus
from outreach.errors import VendorError
from outreach.web import slack as slack_route
from outreach.web.signals import SignalError
from outreach.web.slack_review import approve_draft, open_reject_form, reject_submission
from tests.conftest import REPO_CONFIG
from tests.unit.test_web_slack_review import (
    HEADER,
    REASON,
    RESPONSE_URL,
    SECRET_BODY,
    Seed,
    form,
    metadata,
    post,
    submission_body,
)
from tests.unit.web_helpers import APPROVER, NOW, Web, web_env

ORIGINAL_BLOCKS: list[dict[str, Any]] = [
    {"type": "section", "block_id": "b1", "text": {"type": "plain_text", "text": HEADER}},
    {"type": "actions", "block_id": "b2", "elements": [
        {"type": "button", "action_id": "approve_draft", "text": {"type": "plain_text",
                                                                  "text": "Approve"}},
        {"type": "button", "action_id": "reject_draft", "text": {"type": "plain_text",
                                                                 "text": "Reject"}},
    ]},
]  # fmt: skip


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Web:
    cfg: AppConfig = load_config(REPO_CONFIG)
    env: EnvSettings = web_env(monkeypatch)
    return Web(cfg, env)


def click_data(action_id: str, value: str, *, blocks: bool = True) -> dict[str, Any]:
    message: dict[str, Any] = {"text": HEADER, "ts": "1700000000.000100"}
    if blocks:
        message["blocks"] = ORIGINAL_BLOCKS
    return {
        "type": "block_actions", "user": {"id": APPROVER}, "trigger_id": "trig.1",
        "message": message, "response_url": RESPONSE_URL,
        "container": {"channel_id": "C0ALERT01", "message_ts": "1700000000.000100"},
        "actions": [{"action_id": action_id, "value": value, "type": "button"}],
    }  # fmt: skip


def click_body(action_id: str, value: str) -> bytes:
    return form(click_data(action_id, value))


def submit_data(seed: Seed, reason: str | None = REASON, **meta: Any) -> dict[str, Any]:
    values = {"reason_block": {"reason": {"type": "plain_text_input", "value": reason}}}
    view = {"callback_id": "reject_draft_modal", "private_metadata": metadata(seed, **meta),
            "state": {"values": values}}  # fmt: skip
    return {"type": "view_submission", "user": {"id": APPROVER}, "view": view}


@contextmanager
def blocked_store(web: Web) -> Iterator[threading.Event]:
    """Every store call waits on the returned event (set it to let them through)."""
    gate = threading.Event()
    store = web.store
    for name in ("get_draft", "get_founder", "is_suppressed", "update_draft"):
        real = getattr(store, name)

        def wrapped(*a: Any, _real: Any = real, **kw: Any) -> Any:
            gate.wait(5)
            return _real(*a, **kw)

        setattr(store, name, wrapped)
    try:
        yield gate
    finally:
        gate.set()


def review_clicks(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [r.__dict__ for r in caplog.records if r.getMessage() == "review_click"]


# ---------- the answer never waits for the store ----------


@pytest.mark.asyncio
async def test_approve_click_answers_while_the_store_is_blocked(web: Web) -> None:
    seed = Seed(web)
    value, deps = seed.value, web.app.state.deps
    with blocked_store(web) as gate:
        resp = await asyncio.wait_for(approve_draft(deps, click_data("approve_draft", value),
                                                    value), 0.5)  # fmt: skip
        assert resp.status_code == 200
        assert deps.tasks.pending == 1
        assert web.signaler.calls == []  # nothing happened yet
        gate.set()
        await deps.tasks.drain()
    assert seed.draft.approved is True
    assert len(web.signaler.calls) == 1


@pytest.mark.asyncio
async def test_reject_click_answers_while_the_store_is_blocked(web: Web) -> None:
    seed = Seed(web)
    value, deps = seed.value, web.app.state.deps
    with blocked_store(web) as gate:
        resp = await asyncio.wait_for(open_reject_form(deps, click_data("reject_draft", value),
                                                       value), 0.5)  # fmt: skip
        assert resp.status_code == 200
        assert len(web.slack_views.modals) == 1
        gate.set()
        await deps.tasks.drain()


@pytest.mark.asyncio
async def test_reject_submit_answers_clear_while_the_store_is_blocked(web: Web) -> None:
    seed = Seed(web)
    deps = web.app.state.deps
    data = submit_data(seed)
    with blocked_store(web) as gate:
        resp = await asyncio.wait_for(reject_submission(deps, data), 0.5)
        assert resp.body == b'{"response_action":"clear"}'
        assert web.slack_views.updates == []
        gate.set()
        await deps.tasks.drain()
    assert seed.draft.review_status is ReviewStatus.REJECTED
    assert len(web.slack_views.updates) == 1


@pytest.mark.parametrize("reason", ["", "   ", None, "r" * 2001])
@pytest.mark.asyncio
async def test_reject_submit_validation_errors_come_back_without_the_store(
    web: Web, reason: str | None
) -> None:
    seed = Seed(web)
    deps = web.app.state.deps
    with blocked_store(web):
        resp = await asyncio.wait_for(reject_submission(deps, submit_data(seed, reason)), 0.5)
    assert json.loads(resp.body)["response_action"] == "errors"
    assert deps.tasks.pending == 0


# ---------- Approve: Working, then the final state ----------


def test_approve_shows_working_then_approved(web: Web) -> None:
    seed = Seed(web)
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200
    (_, working), (_, final) = web.slack_update.calls
    assert working["replace_original"] is True
    assert "Working on it..." in json.dumps(working["blocks"])
    assert all(b["type"] != "actions" for b in working["blocks"])
    assert f"Approved by <@{APPROVER}>" in json.dumps(final["blocks"])
    assert all(b["type"] != "actions" for b in final["blocks"])
    assert len(web.signaler.calls) == 1


def test_failed_write_restores_the_original_message_and_does_not_signal(web: Web) -> None:
    seed = Seed(web)
    value = seed.value

    def boom(_d: Any) -> Any:
        raise VendorError("airtable", 500, "down", retryable=True)

    web.store.update_draft = boom  # type: ignore[method-assign]
    assert post(web, click_body("approve_draft", value)).status_code == 200
    assert web.signaler.calls == []
    (_, _working), (_, restored) = web.slack_update.calls
    assert restored["replace_original"] is True
    blocks = restored["blocks"]
    assert "Could not save, press Approve again" in json.dumps(blocks[0])
    assert "sequence could not be notified" not in json.dumps(blocks[0])
    assert blocks[1:] == ORIGINAL_BLOCKS  # the buttons are back, untouched


def test_failed_signal_restores_the_original_message(web: Web) -> None:
    seed = Seed(web)
    web.signaler.error = SignalError("temporal down")
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200
    restored = web.slack_update.calls[-1][1]
    note = json.dumps(restored["blocks"][0])
    assert "Approval saved, but the sequence could not be notified" in note
    assert "Could not save" not in note  # the draft WAS written
    assert seed.draft.approved is True
    assert restored["blocks"][1:] == ORIGINAL_BLOCKS


@pytest.mark.parametrize("case", ["stale", "sent", "rejected"])
def test_refused_approve_explains_itself_without_overwriting_final_states(
    web: Web, case: str
) -> None:
    kw: dict[str, Any] = {}
    if case == "sent":
        kw = {"sent_at": NOW, "sent_from": "a@b.co"}
    elif case == "rejected":
        kw = {"review_status": ReviewStatus.REJECTED, "review_note": "no",
              "reviewed_by": "U1AAA", "reviewed_at": NOW}  # fmt: skip
    seed = Seed(web, **kw)
    value = seed.value
    if case == "stale":
        web.store.update_draft(seed.draft.model_copy(update={"body": "edited later"}))
    assert post(web, click_body("approve_draft", value)).status_code == 200
    assert web.signaler.calls == []
    last = web.slack_update.calls[-1][1]
    if case == "stale":  # transient: the original message comes back with the reason on top
        assert "changed after" in json.dumps(last["blocks"][0])
        assert last["blocks"][1:] == ORIGINAL_BLOCKS
    else:  # final state: the message is left alone, the clicker gets a private note
        assert last["response_type"] == "ephemeral"
        assert last.get("replace_original") is False
        assert {"sent": "already sent", "rejected": "was rejected"}[case] in last["text"]
        assert all(c[1].get("replace_original") is not True for c in web.slack_update.calls)
    assert seed.draft.approved is False


def _after_working(web: Web, monkeypatch: pytest.MonkeyPatch, seed: Seed, case: str) -> None:
    """The draft reaches a final state AFTER the Working edit, and `_fresh` reports it."""
    from outreach.web import slack_review

    async def fresh(deps: Any, ref: Any, seen: Any, *, reject: bool) -> str:
        if case == "rejected":
            web.store.update_draft(seed.draft.model_copy(update={
                "review_status": ReviewStatus.REJECTED, "review_note": "too long",
                "reviewed_by": "U1AAA", "reviewed_at": NOW}))  # fmt: skip
        elif case == "sent":
            web.store.update_draft(seed.draft.model_copy(update={
                "sent_at": NOW, "sent_from": "a@b.co"}))  # fmt: skip
        else:
            web.store.update_draft(seed.draft.model_copy(update={
                "approved": True, "review_status": ReviewStatus.APPROVED,
                "reviewed_by": "U2BBB", "reviewed_at": NOW}))  # fmt: skip
        return {"rejected": "rejected", "sent": "sent", "approved": "already_reviewed"}[case]

    monkeypatch.setattr(slack_review, "_fresh", fresh)


@pytest.mark.parametrize(
    ("case", "expected"),
    [("rejected", "Rejected by <@U1AAA>: too long"), ("sent", "Already sent"),
     ("approved", "Approved by <@U2BBB>")],
)  # fmt: skip
def test_final_state_after_the_working_edit_never_leaves_working(
    web: Web, monkeypatch: pytest.MonkeyPatch, case: str, expected: str
) -> None:
    seed = Seed(web)
    value = seed.value
    _after_working(web, monkeypatch, seed, case)
    assert post(web, click_body("approve_draft", value)).status_code == 200
    (_, working), (_, last) = web.slack_update.calls
    assert "Working on it..." in json.dumps(working["blocks"])
    assert last["replace_original"] is True
    assert "Working on it..." not in json.dumps(last["blocks"])
    assert expected in json.dumps(last["blocks"])
    assert all(b["type"] != "actions" for b in last["blocks"])
    assert web.signaler.calls == []


@pytest.mark.parametrize(("reported", "stored"), [("already_reviewed", "rejected"),
                                                  ("rejected", "pending")])  # fmt: skip
def test_final_state_shows_what_the_store_holds_not_the_reported_outcome(
    web: Web, monkeypatch: pytest.MonkeyPatch, reported: str, stored: str
) -> None:
    """The draft changes again between the refusal and the final edit (another click, or the
    worker): the message must show the stored state, never one it no longer has."""
    from outreach.web import slack_review

    seed = Seed(web)
    value = seed.value

    async def fresh(deps: Any, ref: Any, seen: Any, *, reject: bool) -> str:
        if stored == "rejected":
            web.store.update_draft(seed.draft.model_copy(update={
                "review_status": ReviewStatus.REJECTED, "review_note": "too long",
                "reviewed_by": "U1AAA", "reviewed_at": NOW}))  # fmt: skip
        else:  # back to pending, with a stale review time left on the record
            web.store.update_draft(seed.draft.model_copy(update={
                "review_status": ReviewStatus.PENDING, "reviewed_at": NOW}))  # fmt: skip
        return reported

    monkeypatch.setattr(slack_review, "_fresh", fresh)
    assert post(web, click_body("approve_draft", value)).status_code == 200
    last = json.dumps(web.slack_update.calls[-1][1]["blocks"])
    assert "Working on it..." not in last
    if stored == "rejected":
        assert "Rejected by <@U1AAA>: too long" in last
        assert "Approved by" not in last
    else:  # no final state stored: the original message comes back with the reason
        assert "Approved by" not in last
        assert "Rejected by" not in last
        assert web.slack_update.calls[-1][1]["blocks"][1:] == ORIGINAL_BLOCKS
    assert web.signaler.calls == []


def test_approved_by_someone_else_between_the_reads_shows_approved_not_live_buttons(
    web: Web,
) -> None:
    """Real `_fresh` path (no monkeypatch): another actor approves between the two reads."""
    seed = Seed(web)
    value = seed.value
    real = web.store.get_draft
    reads: list[int] = []

    def get_draft(draft_id: str) -> Any:
        reads.append(1)
        if len(reads) == 2:  # the re-read in _fresh: the other approval has landed
            web.store.update_draft(seed.draft.model_copy(update={
                "approved": True, "review_status": ReviewStatus.APPROVED,
                "reviewed_by": "U2BBB", "reviewed_at": NOW}))  # fmt: skip
        return real(draft_id)

    web.store.get_draft = get_draft  # type: ignore[method-assign]
    assert post(web, click_body("approve_draft", value)).status_code == 200
    last = web.slack_update.calls[-1][1]
    assert last["replace_original"] is True
    assert "Working on it..." not in json.dumps(last["blocks"])
    assert "Approved by <@U2BBB>" in json.dumps(last["blocks"])
    assert all(b["type"] != "actions" for b in last["blocks"])
    assert web.signaler.calls == []


def test_rejected_after_working_with_an_unreadable_store_restores_the_original(
    web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.web import slack_review

    seed = Seed(web)
    value = seed.value
    _after_working(web, monkeypatch, seed, "rejected")
    real = slack_review._check
    calls: list[int] = []

    async def check(deps: Any, ref: Any, *, reject: bool) -> Any:
        calls.append(1)
        return None if len(calls) >= 2 else await real(deps, ref, reject=reject)

    monkeypatch.setattr(slack_review, "_check", check)
    assert post(web, click_body("approve_draft", value)).status_code == 200
    last = web.slack_update.calls[-1][1]
    assert "Working on it..." not in json.dumps(last["blocks"])
    assert last["blocks"][1:] == ORIGINAL_BLOCKS


def test_a_restored_message_does_not_stack_notes(web: Web) -> None:
    seed = Seed(web)
    value = seed.value
    web.signaler.error = SignalError("down")
    data = click_data("approve_draft", value)
    assert post(web, form(data)).status_code == 200
    first = web.slack_update.calls[-1][1]["blocks"]
    data["message"]["blocks"] = first  # Slack now shows the restored message
    web.slack_update.calls.clear()
    assert post(web, form(data)).status_code == 200
    again = web.slack_update.calls[-1][1]["blocks"]
    assert len(again) == len(first)


def test_two_rapid_approve_clicks_write_once_and_signal_once(web: Web) -> None:
    seed = Seed(web)
    value, deps = seed.value, web.app.state.deps
    writes: list[Any] = []
    real = web.store.update_draft
    web.store.update_draft = lambda d: (writes.append(d), real(d))[1]  # type: ignore[method-assign]

    async def race() -> None:
        data = click_data("approve_draft", value)
        await asyncio.gather(approve_draft(deps, data, value), approve_draft(deps, data, value))
        await deps.tasks.drain()

    asyncio.run(race())
    assert len(writes) == 1
    assert len(web.signaler.calls) == 1


# ---------- Reject click: views.open first ----------


def test_reject_click_opens_the_form_before_any_store_call(web: Web) -> None:
    seed = Seed(web)
    value = seed.value
    order = web.slack_views.order
    real = web.store.get_draft

    def logged(draft_id: str) -> Any:
        order.append("store")
        return real(draft_id)

    web.store.get_draft = logged  # type: ignore[method-assign]
    assert post(web, click_body("reject_draft", value)).status_code == 200
    assert order[0] == "open_modal"
    assert "store" in order  # the checks still run, afterwards


def test_reject_click_on_a_refused_draft_sends_a_private_note(web: Web) -> None:
    seed = Seed(web, sent_at=NOW, sent_from="a@b.co")
    assert post(web, click_body("reject_draft", seed.value)).status_code == 200
    ((_, body),) = web.slack_update.calls
    assert body["response_type"] == "ephemeral"
    assert "already sent" in body["text"]


def test_reject_click_form_failure_posts_the_form_failed_note(web: Web) -> None:
    seed = Seed(web)
    web.slack_views.open_ok = False
    assert post(web, click_body("reject_draft", seed.value)).status_code == 200
    ((_, body),) = web.slack_update.calls
    assert body["response_type"] == "ephemeral"
    assert "Press Reject again" in body["text"]


# ---------- Reject submit: outcome reported privately ----------


def test_valid_submit_stores_then_edits_the_message(web: Web) -> None:
    seed = Seed(web)
    resp = post(web, submission_body(metadata(seed), REASON))
    assert resp.json() == {"response_action": "clear"}
    assert seed.draft.review_status is ReviewStatus.REJECTED
    ((channel, ts, _, blocks),) = web.slack_views.updates
    assert (channel, ts) == ("C0ALERT01", "1700000000.000100")
    assert f"Rejected by <@{APPROVER}>: {REASON}" in json.dumps(blocks)
    assert web.slack_views.ephemerals == []


EDIT_LOGS = ("review_message_edited", "review_message_not_edited")


def _edits(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [r.__dict__ for r in caplog.records if r.getMessage() in EDIT_LOGS]


def test_a_rejection_without_channel_or_ts_logs_that_the_message_was_not_edited(
    web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    """The stored rejection stands, but a missing channel or ts must not skip the edit
    silently: the log says the message was not edited, and why (ids and booleans only)."""
    seed = Seed(web)
    with caplog.at_level(logging.INFO):
        post(web, submission_body(metadata(seed, channel="", ts=""), REASON))
    assert seed.draft.review_status is ReviewStatus.REJECTED
    assert web.slack_views.updates == []
    [edit] = _edits(caplog)
    assert edit["msg"] == "review_message_not_edited"
    assert (edit["action"], edit["has_channel"], edit["has_ts"]) == ("reject", False, False)


def test_every_message_edit_logs_its_result(web: Web, caplog: pytest.LogCaptureFixture) -> None:
    seed = Seed(web)
    with caplog.at_level(logging.INFO):
        post(web, submission_body(metadata(seed), REASON))
        other = Seed(web)
        post(web, click_body("approve_draft", other.value))
    got = [(e["msg"], e["action"], e["ok"]) for e in _edits(caplog)]
    assert ("review_message_edited", "reject", True) in got
    assert ("review_message_edited", "approve_working", True) in got
    assert ("review_message_edited", "approve_final", True) in got


def test_a_refused_message_edit_is_logged_with_its_slack_code(
    web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    from outreach.web.slack_update import SlackEditError

    async def refusing(url: str, body: dict[str, Any]) -> None:
        raise SlackEditError("invalid_blocks")

    web.app.state.deps.slack_update = refusing
    seed = Seed(web)
    with caplog.at_level(logging.INFO):
        post(web, click_body("approve_draft", seed.value))
    failed = [e for e in _edits(caplog) if e["ok"] is False]
    assert failed
    assert all(e["code"] == "invalid_blocks" for e in failed)


def test_submit_on_an_already_rejected_draft_sends_a_note_and_writes_nothing(web: Web) -> None:
    seed = Seed(web)
    meta = metadata(seed)
    assert post(web, submission_body(meta, REASON)).status_code == 200
    web.slack_views.updates.clear()
    writes: list[Any] = []
    real = web.store.update_draft
    web.store.update_draft = lambda d: (writes.append(d), real(d))[1]  # type: ignore[method-assign]
    resp = post(web, submission_body(meta, "second try"))
    assert resp.json() == {"response_action": "clear"}
    assert writes == []
    assert web.slack_views.updates == []
    ((channel, user, text),) = web.slack_views.ephemerals
    assert (channel, user) == ("C0ALERT01", APPROVER)
    assert "was rejected" in text


def test_submit_save_failure_sends_a_note(web: Web) -> None:
    seed = Seed(web)
    meta = metadata(seed)

    def boom(_d: Any) -> Any:
        raise VendorError("airtable", 500, "down", retryable=True)

    web.store.update_draft = boom  # type: ignore[method-assign]
    assert post(web, submission_body(meta, REASON)).json() == {"response_action": "clear"}
    ((_, _, text),) = web.slack_views.ephemerals
    assert "Could not save, open the form again" in text


def test_submit_refusal_without_a_channel_only_logs(
    web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    seed = Seed(web, sent_at=NOW, sent_from="a@b.co")
    with caplog.at_level(logging.INFO):
        resp = post(web, submission_body(metadata(seed, channel="", ts=""), REASON))
    assert resp.json() == {"response_action": "clear"}
    assert web.slack_views.ephemerals == []
    assert [c["outcome"] for c in review_clicks(caplog)] == ["refused:sent"]


@pytest.mark.asyncio
async def test_reject_open_unexpected_error_still_notes_and_logs(
    web: Web, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from outreach.web import slack_review

    seed = Seed(web)
    value, deps = seed.value, web.app.state.deps

    async def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(slack_review, "_check", boom)
    with caplog.at_level(logging.INFO):
        resp = await open_reject_form(deps, click_data("reject_draft", value), value)
        await deps.tasks.drain()
    assert resp.status_code == 200
    assert [(c["action"], c["outcome"]) for c in review_clicks(caplog)] == [
        ("reject_open", "load_failed")
    ]
    ((_, note),) = web.slack_update.calls
    assert note["response_type"] == "ephemeral"
    assert "Could not read that draft" in note["text"]


# ---------- logging ----------


def test_review_click_logs_carry_outcome_and_no_draft_text(
    web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    seed = Seed(web)
    value, meta = seed.value, metadata(seed)
    with caplog.at_level(logging.DEBUG):
        post(web, click_body("approve_draft", value))
        post(web, click_body("approve_draft", value))
        post(web, click_body("reject_draft", value))
        post(web, submission_body(meta, REASON))
    clicks = review_clicks(caplog)
    assert [(c["action"], c["outcome"]) for c in clicks] == [
        ("approve", "approved"),
        ("approve", "already_approved"),
        ("reject_open", "refused:already_reviewed"),
        ("reject_submit", "refused:already_reviewed"),
    ]  # fmt: skip
    assert all(c["draft_id"] == seed.draft_id for c in clicks)
    assert all(isinstance(c["duration_ms"], float) for c in clicks)
    assert SECRET_BODY not in caplog.text
    assert REASON not in caplog.text
    assert APPROVER not in caplog.text
    assert RESPONSE_URL not in caplog.text


@pytest.mark.parametrize("case", ["form_opened", "form_failed", "rejected", "save_failed",
                                  "signal_failed"])  # fmt: skip
def test_review_click_outcomes(web: Web, caplog: pytest.LogCaptureFixture, case: str) -> None:
    seed = Seed(web)
    value, meta = seed.value, metadata(seed)

    def boom(_d: Any) -> Any:
        raise VendorError("airtable", 500, "down", retryable=True)

    if case == "form_failed":
        web.slack_views.open_ok = False
    elif case == "save_failed":
        web.store.update_draft = boom  # type: ignore[method-assign]
    elif case == "signal_failed":
        web.signaler.error = SignalError("down")
    with caplog.at_level(logging.INFO):
        if case in ("form_opened", "form_failed"):
            post(web, click_body("reject_draft", value))
        elif case in ("rejected", "save_failed"):
            post(web, submission_body(meta, REASON))
        else:
            post(web, click_body("approve_draft", value))
    assert [c["outcome"] for c in review_clicks(caplog)] == [case]


def test_a_lock_failure_is_logged_as_lock_failed_not_save_failed(
    web: Web, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seed = Seed(web)
    value = seed.value
    locks = web.app.state.deps.review_locks

    def broken(_draft_id: str) -> Any:
        raise RuntimeError("lock unavailable")

    monkeypatch.setattr(locks, "hold", broken)
    with caplog.at_level(logging.INFO):
        post(web, click_body("approve_draft", value))
    assert [c["outcome"] for c in review_clicks(caplog)] == ["lock_failed"]
    assert seed.draft.approved is False


def test_a_store_read_failure_in_the_final_edit_is_not_logged_as_slack(
    web: Web, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The final-state edit re-reads the store; a non-Outreach read error must be logged as a
    read failure (pointing at the store), and the original message still comes back."""
    from outreach.web import slack_review

    seed = Seed(web)
    value = seed.value
    _after_working(web, monkeypatch, seed, "rejected")
    real = slack_review._check
    calls: list[int] = []

    async def check(deps: Any, ref: Any, *, reject: bool) -> Any:
        calls.append(1)
        if len(calls) == 2:  # the re-read in _show_terminal
            raise RuntimeError("store broke")
        return await real(deps, ref, reject=reject)

    monkeypatch.setattr(slack_review, "_check", check)
    with caplog.at_level(logging.WARNING):
        post(web, click_body("approve_draft", value))
    names = [r.getMessage() for r in caplog.records]
    assert "review_final_read_failed" in names
    assert "slack_update_failed" not in names
    assert web.slack_update.calls[-1][1]["blocks"][1:] == ORIGINAL_BLOCKS


def test_slow_handler_warning(web: Web, caplog: pytest.LogCaptureFixture,
                              monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    seed = Seed(web)
    with caplog.at_level(logging.WARNING):
        post(web, click_body("approve_draft", seed.value))
    assert "slow_interactivity_response" not in caplog.text  # a fast handler stays quiet
    monkeypatch.setattr(slack_route, "SLOW_RESPONSE_MS", -1.0)
    with caplog.at_level(logging.WARNING):
        post(web, click_body("approve_draft", seed.value))
    assert "slow_interactivity_response" in caplog.text


def test_reject_click_with_an_unknown_refusal_code_falls_back_to_the_missing_note(
    web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.web import slack_review

    seed = Seed(web)
    monkeypatch.setattr(slack_review, "refusal", lambda *a, **kw: "brand_new_code")
    assert post(web, click_body("reject_draft", seed.value)).status_code == 200
    ((_, body),) = web.slack_update.calls
    assert body["response_type"] == "ephemeral"
    assert "no longer exists" in body["text"]


# ---------- shutdown cancels a task mid-flight (MARKEYE-92 B2 review) ----------


@contextmanager
def stalled(web: Web, name: str, *, on_call: int = 1) -> Iterator[threading.Event]:
    """The `on_call`-th call of store.<name> waits on the returned event."""
    gate = threading.Event()
    real = getattr(web.store, name)
    count = [0]

    def wrapped(*a: Any, **kw: Any) -> Any:
        count[0] += 1
        if count[0] == on_call:
            gate.wait(5)
        return real(*a, **kw)

    setattr(web.store, name, wrapped)
    try:
        yield gate
    finally:
        gate.set()


async def _until(check: Any, seconds: float = 3.0) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while not check():
        assert asyncio.get_running_loop().time() < end, "condition not reached"
        await asyncio.sleep(0.01)


def _messages(web: Web) -> list[str]:
    return [json.dumps(c[1].get("blocks", c[1].get("text"))) for c in web.slack_update.calls]


@pytest.mark.asyncio
async def test_cancel_before_the_write_restores_the_original_message(web: Web) -> None:
    seed = Seed(web)
    value, deps = seed.value, web.app.state.deps
    with stalled(web, "get_draft", on_call=2):  # the re-read in _fresh stalls
        await approve_draft(deps, click_data("approve_draft", value), value)
        await _until(lambda: len(web.slack_update.calls) == 1)  # Working is shown
        await deps.tasks.drain(timeout=0.05)  # shutdown: the task is cancelled
    assert deps.tasks.pending == 0
    last = web.slack_update.calls[-1][1]
    assert last["replace_original"] is True
    assert "The service restarted, press Approve again" in json.dumps(last["blocks"][0])
    assert last["blocks"][1:] == ORIGINAL_BLOCKS
    assert seed.draft.approved is False
    assert web.signaler.calls == []


@pytest.mark.asyncio
async def test_cancel_during_the_write_lets_it_finish_and_shows_approved(web: Web) -> None:
    seed = Seed(web)
    value, deps = seed.value, web.app.state.deps
    with stalled(web, "update_draft") as gate:
        await approve_draft(deps, click_data("approve_draft", value), value)
        await _until(lambda: len(web.slack_update.calls) == 1)
        await asyncio.sleep(0.1)  # the write is now in flight
        asyncio.get_running_loop().call_later(0.2, gate.set)
        await deps.tasks.drain(timeout=0.05)
    assert seed.draft.approved is True  # the write that started is never undone
    assert len(web.signaler.calls) == 1  # and the signal that follows it is not skipped
    messages = _messages(web)
    assert "Working on it..." not in messages[-1]
    assert f"Approved by <@{APPROVER}>" in messages[-1]


@pytest.mark.asyncio
async def test_cancel_during_a_slow_signal_keeps_the_saved_approval(web: Web) -> None:
    seed = Seed(web)
    value, deps = seed.value, web.app.state.deps
    release = asyncio.Event()
    real = web.signaler.signal

    async def slow(*a: Any, **kw: Any) -> Any:
        await release.wait()
        return await real(*a, **kw)

    web.signaler.signal = slow  # type: ignore[method-assign]
    await approve_draft(deps, click_data("approve_draft", value), value)
    await _until(lambda: seed.draft.approved)  # written, the signal is pending
    asyncio.get_running_loop().call_later(0.1, release.set)
    await deps.tasks.drain(timeout=0.05)
    assert len(web.signaler.calls) == 1
    assert "Working on it..." not in _messages(web)[-1]


@pytest.mark.asyncio
async def test_cancel_before_the_reject_write_tells_the_submitter(web: Web) -> None:
    seed = Seed(web)
    deps = web.app.state.deps
    data = submit_data(seed)
    with stalled(web, "get_draft", on_call=2):  # the second load (_fresh) stalls
        await reject_submission(deps, data)
        await asyncio.sleep(0.1)
        await deps.tasks.drain(timeout=0.05)
    assert deps.tasks.pending == 0
    ((_, user, text),) = web.slack_views.ephemerals
    assert user == APPROVER
    assert "The service restarted, open the form again" in text
    assert seed.draft.review_status is not ReviewStatus.REJECTED


@pytest.mark.asyncio
async def test_cancel_during_the_reject_write_finishes_it_and_edits_the_message(
    web: Web,
) -> None:
    seed = Seed(web)
    deps = web.app.state.deps
    data = submit_data(seed)
    with stalled(web, "update_draft") as gate:
        await reject_submission(deps, data)
        await asyncio.sleep(0.2)  # the write is now in flight
        asyncio.get_running_loop().call_later(0.2, gate.set)
        await deps.tasks.drain(timeout=0.05)
    assert seed.draft.review_status is ReviewStatus.REJECTED
    assert web.slack_views.ephemerals == []
    ((_, _, _, blocks),) = web.slack_views.updates
    assert "Rejected by" in json.dumps(blocks)


@pytest.mark.asyncio
async def test_cleanup_timeout_cancels_and_retrieves_the_cleanup_task(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from outreach.web import slack_review

    monkeypatch.setattr(slack_review, "CANCEL_CLEANUP_TIMEOUT", 0.05)
    state: list[str] = []

    async def slow_cleanup() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            state.append("cancelled")
            raise

    caplog.set_level(logging.WARNING)
    await slack_review._best_effort(slow_cleanup())
    assert state == ["cancelled"]  # not left running past the budget
    assert any(r.message == "review_cleanup_failed" for r in caplog.records)


@pytest.mark.asyncio
async def test_reject_cancel_keeps_the_draft_lock_until_the_cleanup_is_done(web: Web) -> None:
    """A cancel during the rejection write must not release the draft lock before the
    cleanup has waited for that write: a concurrent click would interleave with it."""
    seed = Seed(web)
    deps = web.app.state.deps
    data = submit_data(seed)
    draft_id = seed.draft.id
    with stalled(web, "update_draft") as gate:
        await reject_submission(deps, data)
        await asyncio.sleep(0.2)  # the write is now in flight
        drain = asyncio.create_task(deps.tasks.drain(timeout=0.05))
        await asyncio.sleep(0.15)  # cancelled; the cleanup now waits for the write
        held_during_cleanup = draft_id in deps.review_locks._locks
        gate.set()
        await drain
    assert held_during_cleanup
    assert seed.draft.review_status is ReviewStatus.REJECTED


@pytest.mark.asyncio
async def test_the_test_drain_also_runs_when_the_request_raises() -> None:
    """The test-only ASGI wrapper must drain background tasks on the error path too."""
    from outreach.web.deps import TaskRegistry
    from tests.unit.web_helpers import _Draining

    finished: list[str] = []

    async def work() -> None:
        await asyncio.sleep(0.05)
        finished.append("done")

    class App:
        def __init__(self) -> None:
            self.state = type("S", (), {"deps": type("D", (), {"tasks": TaskRegistry()})()})()

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            self.state.deps.tasks.spawn(work())
            raise RuntimeError("handler broke")

    with pytest.raises(RuntimeError):
        await _Draining(App())({"type": "http"}, None, None)
    assert finished == ["done"]
