"""POST /webhooks/slack: Request changes, Redraft with a note, Retry redraft (slice C)."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from outreach.config import load_config
from outreach.domain import ReviewStatus
from outreach.domain.review import content_hash, draft_value
from outreach.errors import VendorError
from outreach.web.signals import SignalError, SignalResult
from tests.conftest import REPO_CONFIG
from tests.unit.test_web_slack_review import (
    APPROVER,
    REASON,
    SECRET_BODY,
    Seed,
    click_body,
    form,
    metadata,
    post,
    submission_body,
)
from tests.unit.web_helpers import NOW, UNIX, Web, web_env

NOTE = "Shorter, and lead with the weekly releases."


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Web:
    return Web(load_config(REPO_CONFIG), web_env(monkeypatch))


def changes_body(seed: Seed, note: str | None, *, mode: str = "changes", user: str = APPROVER,
                 meta: str | None = None) -> bytes:  # fmt: skip
    values = {"note_block": {"note": {"type": "plain_text_input", "value": note}}}
    return form({"type": "view_submission", "user": {"id": user},
                 "view": {"callback_id": "changes_draft_modal",
                          "private_metadata": meta or metadata(seed, mode=mode),
                          "state": {"values": values}}})  # fmt: skip


def outcomes(caplog: pytest.LogCaptureFixture, action: str) -> list[str]:
    return [str(getattr(r, "outcome", "")) for r in caplog.records
            if r.message == "review_click" and getattr(r, "action", None) == action]  # fmt: skip


def wf(seed: Seed) -> str:
    return f"founder-sequence-{seed.company_id}"


def rejected_seed(web: Web, **kw: Any) -> Seed:
    return Seed(web, review_status=ReviewStatus.REJECTED, review_note=REASON,
                reviewed_by="U1AAA", reviewed_at=NOW, **kw)  # fmt: skip


# ---------- Request changes: the form ----------


def test_request_changes_opens_the_form_before_any_store_read(web: Web) -> None:
    seed = Seed(web)
    value = seed.value
    reads: list[str] = []
    real = web.store.get_draft

    def spy(draft_id: str) -> Any:
        reads.append("read")
        web.slack_views.order.append("read")
        return real(draft_id)

    web.store.get_draft = spy  # type: ignore[method-assign]
    resp = post(web, click_body("request_changes_draft", value))
    assert resp.status_code == 200
    ((trigger, view),) = web.slack_views.modals
    assert trigger == "trig.1"
    assert web.slack_views.order[0] != "read"  # views.open came first
    assert view["callback_id"] == "changes_draft_modal"
    assert view["title"]["text"] == "Request changes"
    assert view["submit"]["text"] == "Send for redraft"
    (block,) = view["blocks"]
    assert (block["block_id"], block["element"]["action_id"]) == ("note_block", "note")
    assert block["element"]["max_length"] == 2000
    assert block["label"]["text"] == "What is wrong, and what do you want instead?"
    assert "cannot add facts, numbers or offer terms" in block["hint"]["text"]
    meta = json.loads(view["private_metadata"])
    assert meta["mode"] == "changes"
    assert (meta["draft_id"], meta["content_hash"]) == (seed.draft_id, content_hash(seed.draft))
    assert seed.draft.review_status is None


def test_blank_or_long_note_returns_form_errors(web: Web) -> None:
    seed = Seed(web)
    for blank in ("", "  \n ", None):
        resp = post(web, changes_body(seed, blank))
        assert resp.json() == {"response_action": "errors",
                               "errors": {"note_block": "A note is required"}}  # fmt: skip
    resp = post(web, changes_body(seed, "n" * 2001))
    assert resp.json() == {"response_action": "errors",
                           "errors": {"note_block": "At most 2000 characters"}}  # fmt: skip
    assert seed.draft.review_status is None
    assert web.signaler.calls == []


def test_request_changes_on_a_rejected_draft_says_rejected(web: Web) -> None:
    seed = rejected_seed(web)
    assert post(web, click_body("request_changes_draft", seed.value)).status_code == 200
    note = web.slack_update.calls[-1][1]["text"]
    assert "rejected" in note
    assert "already approved" not in note


@pytest.mark.parametrize("case", ["no_bot_token", "form_failed"])
def test_changes_open_failures_are_their_own_outcome(
    web: Web, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    seed = Seed(web)
    if case == "no_bot_token":
        web.app.state.deps.slack_views = None
    else:
        web.slack_views.open_ok = False
    with caplog.at_level(logging.INFO):
        assert post(web, click_body("request_changes_draft", seed.value)).status_code == 200
    assert outcomes(caplog, "changes_open") == [case]


# ---------- Request changes: the submit ----------


def test_submit_stores_the_note_and_signals_revise(
    web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    seed = Seed(web)
    with caplog.at_level(logging.DEBUG):
        resp = post(web, changes_body(seed, f"  {NOTE}  "))
    assert resp.json() == {"response_action": "clear"}
    d = seed.draft
    assert (d.review_status, d.review_note, d.reviewed_by, d.reviewed_at, d.approved) == (
        ReviewStatus.CHANGES_REQUESTED, NOTE, APPROVER, NOW, False)  # fmt: skip
    assert web.signaler.calls == [(wf(seed), "revise", seed.draft_id)]
    ((channel, ts, _text, blocks),) = web.slack_views.updates
    assert (channel, ts) == ("C0ALERT01", "1700000000.000100")
    shown = json.dumps(blocks)
    assert f"Changes requested by <@{APPROVER}> (change round 1 of 3)" in shown
    assert "A revised draft will follow as a new message." in shown
    assert NOTE not in caplog.text
    assert APPROVER not in caplog.text
    assert SECRET_BODY not in caplog.text


def test_round_limit_request_goes_to_the_human_queue(web: Web) -> None:
    seed = Seed(web, review_round=3)
    assert post(web, changes_body(seed, NOTE)).json() == {"response_action": "clear"}
    d = seed.draft
    assert (d.review_status, d.review_round) == (ReviewStatus.CHANGES_REQUESTED, 3)
    assert web.signaler.calls == [(wf(seed), "review", seed.draft_id)]  # no revise
    shown = json.dumps(web.slack_views.updates[-1][3])
    assert "reached 3 change rounds and is now in the human queue" in shown
    assert "No more redrafts." in shown


def test_no_workflow_and_signal_error_texts(web: Web) -> None:
    seed = Seed(web)
    web.signaler.result = SignalResult.NO_WORKFLOW
    post(web, changes_body(seed, NOTE))
    assert "no sequence is running for this company" in json.dumps(web.slack_views.updates[-1][3])
    other = Seed(web)
    web.signaler.result = SignalResult.SENT
    web.signaler.error = SignalError("temporal down")
    post(web, changes_body(other, NOTE))
    blocks = web.slack_views.updates[-1][3]
    assert "the redraft could not be started" in json.dumps(blocks)
    (actions,) = [b for b in blocks if b["type"] == "actions"]
    (button,) = actions["elements"]
    assert button["action_id"] == "retry_redraft"
    assert button["value"] == draft_value(other.company_id, other.draft_id,
                                          content_hash(other.draft))  # fmt: skip
    assert other.draft.review_status is ReviewStatus.CHANGES_REQUESTED  # the note is kept


def test_submit_refused_for_a_stale_or_approved_draft(web: Web) -> None:
    seed = Seed(web)
    meta = metadata(seed, mode="changes")
    web.store.update_draft(seed.draft.model_copy(update={"body": "edited"}))
    assert post(web, changes_body(seed, NOTE, meta=meta)).json() == {"response_action": "clear"}
    assert "changed after" in web.slack_views.ephemerals[-1][2]
    assert seed.draft.review_status is None
    approved = Seed(web)
    assert post(web, click_body("approve_draft", approved.value)).status_code == 200
    web.signaler.calls.clear()
    post(web, changes_body(approved, NOTE))
    assert "already approved" in web.slack_views.ephemerals[-1][2]
    assert approved.draft.review_status is ReviewStatus.APPROVED
    assert web.signaler.calls == []


def test_submit_write_failure_is_reported_privately(web: Web) -> None:
    seed = Seed(web)

    def boom(_d: Any) -> Any:
        raise VendorError("airtable", 500, "down", retryable=True)

    web.store.update_draft = boom  # type: ignore[method-assign]
    post(web, changes_body(seed, NOTE))
    assert "open the form again" in web.slack_views.ephemerals[-1][2]
    assert web.signaler.calls == []


def test_changes_lock_failure_logs_lock_failed(
    web: Web, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = Seed(web)

    def broken(_draft_id: str) -> Any:
        raise RuntimeError("lock broke")

    monkeypatch.setattr(web.app.state.deps.review_locks, "hold", broken)
    with caplog.at_level(logging.INFO):
        post(web, changes_body(seed, NOTE))
    assert outcomes(caplog, "changes_submit") == ["lock_failed"]
    assert seed.draft.review_status is None


# ---------- approver, signature, company ----------


@pytest.mark.parametrize("action", ["request_changes_draft", "redraft_draft", "retry_redraft"])
def test_new_clicks_need_an_approver_and_a_signature(web: Web, action: str) -> None:
    seed = Seed(web)
    assert post(web, click_body(action, seed.value, user="U9999EVIL")).status_code == 403
    body = click_body(action, seed.value)
    headers = {"X-Slack-Request-Timestamp": str(UNIX), "X-Slack-Signature": "v0=" + "c" * 64}
    assert web.client.post("/webhooks/slack", content=body, headers=headers).status_code == 401
    assert web.slack_views.modals == []
    assert web.signaler.calls == []


def test_changes_submit_needs_an_approver_and_a_signature(web: Web) -> None:
    seed = Seed(web)
    assert post(web, changes_body(seed, NOTE, user="U9999EVIL")).status_code == 403
    body = changes_body(seed, NOTE)
    headers = {"X-Slack-Request-Timestamp": str(UNIX), "X-Slack-Signature": "v0=" + "d" * 64}
    assert web.client.post("/webhooks/slack", content=body, headers=headers).status_code == 401
    assert seed.draft.review_status is None


def test_changes_for_another_companys_draft_is_refused(web: Web) -> None:
    seed = Seed(web)
    meta = metadata(seed, company_id="recOTHERCO0000001", mode="changes")
    post(web, changes_body(seed, NOTE, meta=meta))
    assert "does not match its company" in web.slack_views.ephemerals[-1][2]
    assert seed.draft.review_status is None
    assert web.signaler.calls == []


def test_reject_reason_is_not_used_as_a_changes_note(web: Web) -> None:
    """The reject form and the changes form are told apart by callback id."""
    seed = Seed(web)
    resp = post(web, submission_body(metadata(seed), REASON))
    assert resp.json() == {"response_action": "clear"}
    assert seed.draft.review_status is ReviewStatus.REJECTED


# ---------- Redraft with a note (rejected drafts) ----------


@pytest.mark.parametrize(("rnd", "button"), [(0, True), (2, True), (3, False)])
def test_rejected_message_offers_redraft_below_the_limit(web: Web, rnd: int, button: bool) -> None:
    seed = Seed(web, review_round=rnd)
    post(web, submission_body(metadata(seed), REASON))
    ((_c, _t, _text, blocks),) = web.slack_views.updates
    shown = json.dumps(blocks)
    assert f"Rejected by <@{APPROVER}>: {REASON}" in shown
    actions = [b for b in blocks if b["type"] == "actions"]
    if button:
        ((b,),) = [a["elements"] for a in actions]
        assert (b["action_id"], b["text"]["text"]) == ("redraft_draft", "Redraft with a note")
        assert b["value"] == seed.value
    else:
        assert actions == []
        assert "Change limit reached, edit it in Airtable." in shown


def test_redraft_click_opens_the_form_in_redraft_mode(web: Web) -> None:
    seed = rejected_seed(web)
    assert post(web, click_body("redraft_draft", seed.value)).status_code == 200
    ((_t, view),) = web.slack_views.modals
    assert json.loads(view["private_metadata"])["mode"] == "redraft"
    assert web.slack_update.calls == []  # no refusal note


def test_redraft_click_on_a_pending_draft_is_refused(web: Web) -> None:
    seed = Seed(web)
    assert post(web, click_body("redraft_draft", seed.value)).status_code == 200
    assert "not rejected" in web.slack_update.calls[-1][1]["text"]


def test_redraft_submit_replaces_the_reject_reason(web: Web) -> None:
    seed = rejected_seed(web, review_round=1)
    resp = post(web, changes_body(seed, NOTE, mode="redraft"))
    assert resp.json() == {"response_action": "clear"}
    d = seed.draft
    assert (d.review_status, d.review_note, d.approved) == (
        ReviewStatus.CHANGES_REQUESTED, NOTE, False)  # fmt: skip
    assert web.signaler.calls == [(wf(seed), "revise", seed.draft_id)]
    assert "(change round 2 of 3)" in json.dumps(web.slack_views.updates[-1][3])


def test_redraft_submit_at_the_limit_is_refused(web: Web) -> None:
    seed = rejected_seed(web, review_round=3)
    post(web, changes_body(seed, NOTE, mode="redraft"))
    assert "reached 3 change rounds" in web.slack_views.ephemerals[-1][2]
    assert seed.draft.review_status is ReviewStatus.REJECTED
    assert web.signaler.calls == []


# ---------- Retry redraft ----------


def changes_seed(web: Web, **kw: Any) -> Seed:
    return Seed(web, review_status=ReviewStatus.CHANGES_REQUESTED, review_note=NOTE,
                reviewed_by="U1AAA", reviewed_at=NOW, **kw)  # fmt: skip


def test_retry_resends_revise_without_a_write_or_a_form(web: Web) -> None:
    seed = changes_seed(web, gate_notes="revise_failed")
    writes: list[Any] = []
    real = web.store.update_draft
    web.store.update_draft = lambda d: (writes.append(d), real(d))[1]  # type: ignore[method-assign]
    assert post(web, click_body("retry_redraft", seed.value)).status_code == 200
    assert web.signaler.calls == [(wf(seed), "revise", seed.draft_id)]
    assert writes == []
    assert web.slack_views.modals == []
    ((_, body),) = web.slack_update.calls
    assert body["replace_original"] is True
    shown = json.dumps(body["blocks"])
    assert f"Redraft retried by <@{APPROVER}>. A revised draft will follow" in shown
    assert all(b["type"] != "actions" for b in body["blocks"])


def test_retry_on_a_pending_draft_is_refused(web: Web) -> None:
    seed = Seed(web)
    assert post(web, click_body("retry_redraft", seed.value)).status_code == 200
    assert web.signaler.calls == []
    assert "no redraft to retry" in web.slack_update.calls[-1][1]["text"]


def test_retry_signal_error_keeps_the_button(web: Web) -> None:
    seed = changes_seed(web)
    web.signaler.error = SignalError("temporal down")
    assert post(web, click_body("retry_redraft", seed.value)).status_code == 200
    blocks = web.slack_update.calls[-1][1]["blocks"]
    assert "the redraft could not be started" in json.dumps(blocks)
    ((button,),) = [b["elements"] for b in blocks if b["type"] == "actions"]
    assert button["action_id"] == "retry_redraft"


def test_retry_no_workflow_says_so(web: Web) -> None:
    seed = changes_seed(web)
    web.signaler.result = SignalResult.NO_WORKFLOW
    post(web, click_body("retry_redraft", seed.value))
    assert "no sequence is running" in json.dumps(web.slack_update.calls[-1][1]["blocks"])
