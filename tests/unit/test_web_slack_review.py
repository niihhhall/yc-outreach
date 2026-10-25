"""POST /webhooks/slack: per-draft Approve and Reject (MARKEYE-92 slice B)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from outreach.config import AppConfig, EnvSettings, load_config
from outreach.domain import Channel, Draft, GateResult, ReviewStatus, SuppressionReason
from outreach.domain.models import suppression_for
from outreach.domain.review import content_hash, draft_value
from outreach.errors import VendorError
from outreach.web.signals import SignalError, SignalResult
from outreach.web.slack_review import approve_draft, reject_submission
from tests.conftest import REPO_CONFIG, make_company, make_draft, make_founder
from tests.unit.web_helpers import APPROVER, NOW, UNIX, Web, sign_slack, web_env

RESPONSE_URL = "https://hooks.slack.com/actions/T0000/1111/synthetic"
HEADER = "Email draft for Ada at Example Co"
SECRET_BODY = "Hi Ada, a very private sentence about Example Co."
REASON = "Too pushy for a first touch"


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Web:
    cfg: AppConfig = load_config(REPO_CONFIG)
    env: EnvSettings = web_env(monkeypatch)
    return Web(cfg, env)


class Seed:
    def __init__(self, web: Web, **draft_kw: Any) -> None:
        self.web = web
        c = web.store.create_company(make_company())
        assert c.id is not None
        self.company_id = c.id
        f = web.store.create_founder(make_founder(id=None, company_id=c.id))
        assert f.id is not None
        self.founder_id = f.id
        kw: dict[str, Any] = {"approved": False, "body": SECRET_BODY, "id": None,
                              "founder_id": f.id, **draft_kw}  # fmt: skip
        d = web.store.create_draft(make_draft(**kw))
        assert d.id is not None
        self.draft_id = d.id

    @property
    def draft(self) -> Draft:
        return self.web.store.get_draft(self.draft_id)

    @property
    def value(self) -> str:
        return draft_value(self.company_id, self.draft_id, content_hash(self.draft))


def form(payload: dict[str, Any]) -> bytes:
    return urlencode({"payload": json.dumps(payload)}).encode()


def click_body(action_id: str, value: str, *, user: str = APPROVER,
               trigger: str | None = "trig.1") -> bytes:  # fmt: skip
    payload: dict[str, Any] = {
        "type": "block_actions", "user": {"id": user, "username": "op"},
        "message": {"text": HEADER, "ts": "1700000000.000100"},
        "container": {"channel_id": "C0ALERT01", "message_ts": "1700000000.000100"},
        "channel": {"id": "C0ALERT01"},
        "response_url": RESPONSE_URL,
        "actions": [{"action_id": action_id, "value": value, "type": "button"}],
    }  # fmt: skip
    if trigger is not None:
        payload["trigger_id"] = trigger
    return form(payload)


def metadata(seed: Seed, **over: Any) -> str:
    data = {"company_id": seed.company_id, "draft_id": seed.draft_id,
            "content_hash": content_hash(seed.draft), "channel": "C0ALERT01",
            "ts": "1700000000.000100", **over}  # fmt: skip
    return json.dumps(data)


def submission_body(meta: str, reason: str | None, *, user: str = APPROVER,
                    callback_id: str = "reject_draft_modal") -> bytes:  # fmt: skip
    values = {"reason_block": {"reason": {"type": "plain_text_input", "value": reason}}}
    return form({"type": "view_submission", "user": {"id": user},
                 "view": {"callback_id": callback_id, "private_metadata": meta,
                          "state": {"values": values}}})  # fmt: skip


def post(web: Web, body: bytes, *, ts: int = UNIX) -> httpx.Response:
    headers = {"X-Slack-Request-Timestamp": str(ts), "X-Slack-Signature": sign_slack(ts, body),
               "Content-Type": "application/x-www-form-urlencoded"}  # fmt: skip
    return web.client.post("/webhooks/slack", content=body, headers=headers)


def assert_untouched(seed: Seed, web: Web) -> None:
    d = seed.draft
    assert (d.approved, d.review_status, d.reviewed_by) == (False, None, None)
    assert web.signaler.calls == []


# ---------- Approve ----------


def test_approve_happy_path(web: Web) -> None:
    seed = Seed(web)
    resp = post(web, click_body("approve_draft", seed.value))
    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    d = seed.draft
    assert (d.approved, d.review_status, d.reviewed_by, d.reviewed_at) == (
        True, ReviewStatus.APPROVED, APPROVER, NOW)  # fmt: skip
    assert web.signaler.calls == [(f"founder-sequence-{seed.company_id}", "review", seed.draft_id)]
    ((url, body),) = web.slack_update.calls
    assert url == RESPONSE_URL
    assert body["replace_original"] is True
    assert f"Approved by <@{APPROVER}>" in json.dumps(body["blocks"])
    assert all(b["type"] != "actions" for b in body["blocks"])


def test_double_approve_is_a_noop(web: Web) -> None:
    seed = Seed(web)
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200
    writes: list[Draft] = []
    real = web.store.update_draft
    web.store.update_draft = lambda d: (writes.append(d), real(d))[1]  # type: ignore[method-assign]
    again = post(web, click_body("approve_draft", seed.value))
    assert again.status_code == 200
    assert writes == []
    assert seed.draft.review_status is ReviewStatus.APPROVED
    assert f"Approved by <@{APPROVER}>" in json.dumps(web.slack_update.calls[-1][1]["blocks"])


@pytest.mark.parametrize(
    "case",
    ["unknown", "wrong_company", "sent", "suppressed", "ungated", "unchecked", "rejected",
     "stale"],
)  # fmt: skip
def test_approve_refusals_change_nothing(web: Web, case: str) -> None:
    kw: dict[str, Any] = {}
    if case == "sent":
        kw = {"sent_at": NOW, "sent_from": "a@b.co"}
    elif case == "ungated":
        kw = {"gate_result": None}
    elif case == "unchecked":
        kw = {"gate_result": GateResult.UNCHECKED}
    elif case == "rejected":
        kw = {"review_status": ReviewStatus.REJECTED, "review_note": "no",
              "reviewed_by": "U1AAA", "reviewed_at": NOW}  # fmt: skip
    seed = Seed(web, **kw)
    value = seed.value
    if case == "unknown":
        value = draft_value(seed.company_id, "recNOSUCHDRAFT01", content_hash(seed.draft))
    elif case == "wrong_company":
        value = draft_value("recOTHERCO0000001", seed.draft_id, content_hash(seed.draft))
    elif case == "suppressed":
        web.store.add_suppression(
            suppression_for(web.store.get_founder(seed.founder_id), SuppressionReason.MANUAL, NOW)
        )
    elif case == "stale":
        edited = seed.draft.model_copy(update={"body": "edited after the message went out"})
        web.store.update_draft(edited)
    resp = post(web, click_body("approve_draft", value))
    assert resp.status_code == 200
    assert web.signaler.calls == []
    assert seed.draft.approved is False
    assert seed.draft.review_status in (None, ReviewStatus.REJECTED)
    ((_, body),) = web.slack_update.calls
    assert body.get("replace_original") is not True  # a note, the message keeps its buttons
    assert body["text"]


def test_approve_by_non_approver_is_403(web: Web, caplog: pytest.LogCaptureFixture) -> None:
    seed = Seed(web)
    with caplog.at_level(logging.INFO):
        resp = post(web, click_body("approve_draft", seed.value, user="U9999EVIL"))
    assert resp.status_code == 403
    assert_untouched(seed, web)
    assert "U9999EVIL" not in caplog.text


@pytest.mark.parametrize("value", ["", "a|b", "rec 1|rec2|abcdef012345", "x|y|ZZZZZZZZZZZZ"])
def test_approve_bad_value_is_400(web: Web, value: str) -> None:
    seed = Seed(web)
    assert post(web, click_body("approve_draft", value)).status_code == 400
    assert_untouched(seed, web)


def test_bad_signature_is_401_before_anything(web: Web) -> None:
    seed = Seed(web)
    body = click_body("approve_draft", seed.value)
    headers = {"X-Slack-Request-Timestamp": str(UNIX), "X-Slack-Signature": "v0=" + "a" * 64}
    resp = web.client.post("/webhooks/slack", content=body, headers=headers)
    assert resp.status_code == 401
    assert_untouched(seed, web)


def test_store_write_failure_is_reported_in_the_message(web: Web) -> None:
    seed = Seed(web)

    def boom(_d: Draft) -> Draft:
        raise VendorError("airtable", 500, "down", retryable=True)

    web.store.update_draft = boom  # type: ignore[method-assign]
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200  # was 503
    assert web.signaler.calls == []
    assert "Could not save, press Approve again" in web.slack_update.calls[-1][1]["text"]


def test_signal_failure_is_reported_and_second_press_finishes(web: Web) -> None:
    seed = Seed(web)
    web.signaler.error = SignalError("temporal down")
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200  # was 503
    assert web.signaler.calls == []
    assert seed.draft.review_status is ReviewStatus.APPROVED  # the tick is already stored
    web.signaler.error = None
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200
    assert len(web.signaler.calls) == 1


def test_no_workflow_is_not_cached_so_a_later_click_signals(web: Web) -> None:
    seed = Seed(web)
    web.signaler.result = SignalResult.NO_WORKFLOW
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200
    assert len(web.signaler.calls) == 1  # tried, nobody was waiting
    web.signaler.result = SignalResult.SENT  # the workflow exists now
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200
    assert len(web.signaler.calls) == 2
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200
    assert len(web.signaler.calls) == 2  # delivered once: now cached


def test_approve_logs_carry_no_draft_text_or_user(
    web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    seed = Seed(web)
    with caplog.at_level(logging.DEBUG):
        post(web, click_body("approve_draft", seed.value))
    assert SECRET_BODY not in caplog.text
    assert APPROVER not in caplog.text
    assert RESPONSE_URL not in caplog.text


def _not_edited(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.message == "review_message_not_edited"]


def test_skip_log_has_url_true_for_foreign_url(web: Web, caplog: pytest.LogCaptureFixture) -> None:
    seed = Seed(web)
    payload = json.loads(urlencode_payload(click_body("approve_draft", seed.value)))
    payload["response_url"] = "https://evil.example.com/hook"
    with caplog.at_level(logging.WARNING):
        assert post(web, form(payload)).status_code == 200
    assert any(getattr(r, "reason", None) == "foreign_response_url" for r in caplog.records)
    records = _not_edited(caplog)
    assert records
    assert all(getattr(r, "has_url", None) is True for r in records)


def test_skip_log_has_url_false_when_missing(web: Web, caplog: pytest.LogCaptureFixture) -> None:
    seed = Seed(web)
    payload = json.loads(urlencode_payload(click_body("approve_draft", seed.value)))
    del payload["response_url"]
    with caplog.at_level(logging.WARNING):
        assert post(web, form(payload)).status_code == 200
    records = _not_edited(caplog)
    assert records
    assert all(getattr(r, "has_url", None) is False for r in records)


def urlencode_payload(body: bytes) -> str:
    """The JSON payload inside a form body built by `form`."""
    from urllib.parse import parse_qs

    (raw,) = parse_qs(body.decode())["payload"]
    return raw


# ---------- Reject click ----------


def test_reject_opens_the_modal(web: Web) -> None:
    seed = Seed(web)
    resp = post(web, click_body("reject_draft", seed.value))
    assert resp.status_code == 200
    ((trigger, view),) = web.slack_views.modals
    assert trigger == "trig.1"
    assert view["type"] == "modal"
    assert view["callback_id"] == "reject_draft_modal"
    assert view["submit"]["text"] == "Reject draft"
    (block,) = view["blocks"]
    assert (block["type"], block["block_id"]) == ("input", "reason_block")
    assert block["element"]["multiline"] is True
    assert block["element"]["max_length"] == 2000
    assert block["element"]["action_id"] == "reason"
    assert not block.get("optional")
    meta = json.loads(view["private_metadata"])
    assert meta == {"company_id": seed.company_id, "draft_id": seed.draft_id,
                    "content_hash": content_hash(seed.draft), "channel": "C0ALERT01",
                    "ts": "1700000000.000100"}  # fmt: skip
    assert_untouched(seed, web)


def test_reject_missing_bot_token_says_so(web: Web, caplog: pytest.LogCaptureFixture) -> None:
    seed = Seed(web)
    web.app.state.deps.slack_views = None
    with caplog.at_level(logging.WARNING):
        resp = post(web, click_body("reject_draft", seed.value))
    assert resp.status_code == 200
    ((_, body),) = web.slack_update.calls
    assert "SLACK_BOT_TOKEN is not set on the web service" in body["text"]
    assert "slack_bot_token_missing" in caplog.text
    assert_untouched(seed, web)


def _click_outcomes(caplog: pytest.LogCaptureFixture, action: str) -> list[str]:
    return [str(getattr(r, "outcome", "")) for r in caplog.records
            if r.message == "review_click" and getattr(r, "action", None) == action]  # fmt: skip


def test_reject_click_without_bot_token_logs_no_bot_token(
    web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    seed = Seed(web)
    web.app.state.deps.slack_views = None
    with caplog.at_level(logging.INFO):
        assert post(web, click_body("reject_draft", seed.value)).status_code == 200
    assert _click_outcomes(caplog, "reject_open") == ["no_bot_token"]


def test_reject_views_open_failure_answers_200(web: Web) -> None:
    seed = Seed(web)
    web.slack_views.open_ok = False
    assert post(web, click_body("reject_draft", seed.value)).status_code == 200
    assert_untouched(seed, web)


@pytest.mark.parametrize("case", ["stale", "sent", "approved", "non_approver", "bad_value"])
def test_reject_click_refusals_send_a_note(web: Web, case: str) -> None:
    kw: dict[str, Any] = {}
    if case == "sent":
        kw = {"sent_at": NOW, "sent_from": "a@b.co"}
    seed = Seed(web, **kw)
    value, user = seed.value, APPROVER
    if case == "stale":
        web.store.update_draft(seed.draft.model_copy(update={"body": "edited"}))
    elif case == "approved":
        assert post(web, click_body("approve_draft", seed.value)).status_code == 200
        web.signaler.calls.clear()
    elif case == "non_approver":
        user = "U9999EVIL"
    elif case == "bad_value":
        value = "nope"
    resp = post(web, click_body("reject_draft", value, user=user))
    assert resp.status_code == {"non_approver": 403, "bad_value": 400}.get(case, 200)
    # the form opens first (no store read before views.open); the background checks then
    # send a private note, and the submit re-checks. Non-approver and bad value never open it.
    opened = case in ("stale", "sent", "approved")
    assert len(web.slack_views.modals) == int(opened)
    if opened:
        assert web.slack_update.calls[-1][1]["response_type"] == "ephemeral"


# ---------- Reject submission ----------


def test_blank_reason_returns_errors_and_stores_nothing(web: Web) -> None:
    seed = Seed(web)
    for blank in ("", "   \n ", None):
        resp = post(web, submission_body(metadata(seed), blank))
        assert resp.status_code == 200
        assert resp.json() == {"response_action": "errors",
                               "errors": {"reason_block": "A reason is required"}}  # fmt: skip
    assert_untouched(seed, web)
    assert web.slack_views.updates == []


def test_valid_reason_stores_the_rejection(web: Web, caplog: pytest.LogCaptureFixture) -> None:
    seed = Seed(web)
    other = web.store.create_draft(make_draft(id=None, founder_id=seed.founder_id,
                                              channel=Channel.LI_DM, subject=None,
                                              approved=False))  # fmt: skip
    with caplog.at_level(logging.DEBUG):
        resp = post(web, submission_body(metadata(seed), f"  {REASON}  "))
    assert (resp.status_code, resp.json()) == (200, {"response_action": "clear"})
    d = seed.draft
    assert (d.review_status, d.review_note, d.approved) == (
        ReviewStatus.REJECTED, REASON, False)  # fmt: skip
    assert (d.reviewed_by, d.reviewed_at) == (APPROVER, NOW)
    # wakes the sequence with the draft id (it re-reads the store); never approves anything
    assert web.signaler.calls == [(f"founder-sequence-{seed.company_id}", "review", seed.draft_id)]
    assert other.id is not None
    assert web.store.get_draft(other.id).review_status is None  # other drafts untouched
    suppressed = web.store.is_suppressed(email="ada@example.com", founder_id=seed.founder_id)
    assert suppressed is False
    ((channel, ts, text, blocks),) = web.slack_views.updates
    assert (channel, ts) == ("C0ALERT01", "1700000000.000100")
    assert f"Rejected by <@{APPROVER}>: {REASON}" in json.dumps(blocks)
    # the only button left on a rejected message is Redraft with a note (slice C)
    buttons = [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]
    assert buttons == ["redraft_draft"]
    assert text
    assert REASON not in caplog.text
    assert APPROVER not in caplog.text


def test_long_reason_is_cut_to_200_chars_in_the_message(web: Web) -> None:
    seed = Seed(web)
    reason = "r" * 500
    assert post(web, submission_body(metadata(seed), reason)).status_code == 200
    assert seed.draft.review_note == reason
    blocks = web.slack_views.updates[0][3]
    assert "r" * 200 in json.dumps(blocks)
    assert "r" * 201 not in json.dumps(blocks)


def test_too_long_reason_is_an_error(web: Web) -> None:
    seed = Seed(web)
    resp = post(web, submission_body(metadata(seed), "r" * 2001))
    assert resp.json()["response_action"] == "errors"
    assert_untouched(seed, web)


def test_submission_from_non_approver_is_403(web: Web) -> None:
    seed = Seed(web)
    resp = post(web, submission_body(metadata(seed), REASON, user="U9999EVIL"))
    assert resp.status_code == 403
    assert_untouched(seed, web)


def test_submission_with_stale_hash_is_refused(web: Web) -> None:
    seed = Seed(web)
    meta = metadata(seed)
    web.store.update_draft(seed.draft.model_copy(update={"body": "edited"}))
    resp = post(web, submission_body(meta, REASON))
    assert resp.status_code == 200
    assert resp.json() == {"response_action": "clear"}  # was errors; the note comes privately
    assert "changed after" in web.slack_views.ephemerals[-1][2]
    assert seed.draft.review_status is None
    assert web.slack_views.updates == []


def test_submission_for_a_sent_draft_is_refused(web: Web) -> None:
    seed = Seed(web)
    meta = metadata(seed)
    web.store.update_draft(seed.draft.model_copy(update={"sent_at": NOW, "sent_from": "a@b.co"}))
    resp = post(web, submission_body(meta, REASON))
    assert resp.json() == {"response_action": "clear"}  # was errors; the note comes privately
    assert "already sent" in web.slack_views.ephemerals[-1][2]
    assert seed.draft.review_status is None


@pytest.mark.parametrize(
    "meta",
    [
        "",
        "not json",
        "[]",
        '{"company_id": "x"}',
        '{"company_id": "a b", "draft_id": "r", "content_hash": "x"}',
    ],
)
def test_submission_with_bad_metadata_is_400(web: Web, meta: str) -> None:
    seed = Seed(web)
    assert post(web, submission_body(meta, REASON)).status_code == 400
    assert_untouched(seed, web)


def test_submission_with_foreign_channel_skips_the_message_edit(web: Web) -> None:
    seed = Seed(web)
    resp = post(web, submission_body(metadata(seed, channel="bad channel", ts=""), REASON))
    assert resp.json() == {"response_action": "clear"}
    assert seed.draft.review_status is ReviewStatus.REJECTED
    assert web.slack_views.updates == []


def test_submission_bad_signature_is_401(web: Web) -> None:
    seed = Seed(web)
    body = submission_body(metadata(seed), REASON)
    headers = {"X-Slack-Request-Timestamp": str(UNIX), "X-Slack-Signature": "v0=" + "b" * 64}
    assert web.client.post("/webhooks/slack", content=body, headers=headers).status_code == 401
    assert seed.draft.review_status is None


def test_submission_store_failure_is_reported_privately(web: Web) -> None:
    seed = Seed(web)
    meta = metadata(seed)

    def boom(_d: Draft) -> Draft:
        raise VendorError("airtable", 500, "down", retryable=True)

    web.store.update_draft = boom  # type: ignore[method-assign]
    resp = post(web, submission_body(meta, REASON))
    assert (resp.status_code, resp.json()) == (200, {"response_action": "clear"})  # was 503
    assert "open the form again" in web.slack_views.ephemerals[-1][2]


def _task_failed_phases(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [str(getattr(r, "phase", "")) for r in caplog.records
            if r.message == "review_task_failed"]  # fmt: skip


def test_reject_lock_failure_logs_lock_failed(
    web: Web, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = Seed(web)

    def broken_hold(_draft_id: str) -> Any:
        raise RuntimeError("lock broke")

    monkeypatch.setattr(web.app.state.deps.review_locks, "hold", broken_hold)
    with caplog.at_level(logging.INFO):
        resp = post(web, submission_body(metadata(seed), REASON))
    assert resp.json() == {"response_action": "clear"}
    assert _click_outcomes(caplog, "reject_submit") == ["lock_failed"]
    assert _task_failed_phases(caplog) == ["lock"]
    assert seed.draft.review_status is None


def test_reject_work_failure_inside_the_lock_logs_save_failed(
    web: Web, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.web import slack_review

    seed = Seed(web)

    async def boom(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("bug inside the lock")

    monkeypatch.setattr(slack_review, "_reject_locked", boom)
    with caplog.at_level(logging.INFO):
        resp = post(web, submission_body(metadata(seed), REASON))
    assert resp.json() == {"response_action": "clear"}
    assert _click_outcomes(caplog, "reject_submit") == ["save_failed"]
    assert _task_failed_phases(caplog) == ["work"]


def test_message_edit_failure_does_not_undo_the_rejection(web: Web) -> None:
    seed = Seed(web)
    web.slack_views.update_ok = False
    resp = post(web, submission_body(metadata(seed), REASON))
    assert resp.json() == {"response_action": "clear"}
    assert seed.draft.review_status is ReviewStatus.REJECTED


def test_unknown_view_callback_is_ignored(web: Web) -> None:
    seed = Seed(web)
    resp = post(web, submission_body(metadata(seed), REASON, callback_id="other_modal"))
    assert resp.status_code == 200
    assert_untouched(seed, web)


def test_rejected_draft_cannot_be_approved_afterwards(web: Web) -> None:
    seed = Seed(web)
    value = seed.value
    assert post(web, submission_body(metadata(seed), REASON)).status_code == 200
    assert post(web, click_body("approve_draft", value)).status_code == 200
    assert seed.draft.review_status is ReviewStatus.REJECTED
    assert seed.draft.approved is False
    # only the rejection woke the sequence; the refused Approve sent nothing
    assert web.signaler.calls == [(f"founder-sequence-{seed.company_id}", "review", seed.draft_id)]


# ---------- concurrent review clicks (one final state) ----------
def _slow_reads(web: Web) -> None:
    """Every draft read takes a moment, so two unserialized handlers would both see pending."""
    real = web.store.get_draft

    def slow(draft_id: str) -> Draft:
        draft = real(draft_id)
        time.sleep(0.05)
        return draft

    web.store.get_draft = slow  # type: ignore[method-assign]


def _approve_data() -> dict[str, Any]:
    return {"user": {"id": APPROVER}, "response_url": RESPONSE_URL}


def _reject_data(seed: Seed) -> dict[str, Any]:
    values = {"reason_block": {"reason": {"type": "plain_text_input", "value": REASON}}}
    view = {"callback_id": "reject_draft_modal", "private_metadata": metadata(seed),
            "state": {"values": values}}  # fmt: skip
    return {"type": "view_submission", "user": {"id": APPROVER}, "view": view}


@pytest.mark.parametrize("approve_first", [True, False], ids=["approve_first", "reject_first"])
def test_concurrent_approve_and_reject_end_in_one_consistent_state(
    web: Web, approve_first: bool
) -> None:
    seed = Seed(web)
    _slow_reads(web)
    deps = web.app.state.deps
    value = seed.value
    meta_seed = _reject_data(seed)

    async def race() -> None:
        approve = approve_draft(deps, _approve_data(), value)
        reject = reject_submission(deps, meta_seed)
        await asyncio.gather(*((approve, reject) if approve_first else (reject, approve)))
        await deps.tasks.drain()  # the store work now runs after the answers

    asyncio.run(race())
    d = seed.draft
    if d.review_status is ReviewStatus.REJECTED:
        assert d.approved is False
        assert len(web.signaler.calls) == 1  # the rejection's wake-up; the refused Approve none
    else:
        assert d.review_status is ReviewStatus.APPROVED
        assert d.approved is True
        assert len(web.signaler.calls) == 1
        assert d.review_note is None  # the refused Reject wrote nothing
    assert (d.review_status is ReviewStatus.APPROVED) == d.approved


def test_approve_queued_behind_a_reject_does_not_overwrite_the_rejection(web: Web) -> None:
    seed = Seed(web)
    _slow_reads(web)
    deps = web.app.state.deps
    stale = {**_approve_data(), "message": {"text": HEADER, "blocks": [
        {"type": "section", "text": {"type": "mrkdwn", "text": "draft"}},
        {"type": "actions", "elements": []}]}}  # fmt: skip

    async def race() -> None:
        await reject_submission(deps, _reject_data(seed))  # task 1 takes the lock first
        await approve_draft(deps, stale, seed.value)  # task 2 waits, then is refused
        await deps.tasks.drain()

    asyncio.run(race())
    assert seed.draft.review_status is ReviewStatus.REJECTED
    assert len(web.slack_views.updates) == 1  # the rejection message was published
    # the queued Approve never replaced the message (no "Working on it...", no restore)
    assert all(body.get("replace_original") is not True for _, body in web.slack_update.calls)
    ((_, note),) = web.slack_update.calls
    assert note["response_type"] == "ephemeral"
    assert "rejected" in note["text"]
    assert len(web.signaler.calls) == 1  # the rejection's wake-up; the queued Approve none


def test_a_change_between_the_read_and_the_write_is_refused(web: Web) -> None:
    seed = Seed(web)
    deps = web.app.state.deps
    value = seed.value  # hashed before the store is wrapped
    real = web.store.get_draft
    reads: list[int] = []

    def edited_after_first_read(draft_id: str) -> Draft:
        draft = real(draft_id)
        reads.append(1)
        if len(reads) == 2:  # the re-read just before the write sees another process's edit
            web.store.update_draft(draft.model_copy(update={"body": "Edited elsewhere."}))
            return real(draft_id)
        return draft

    web.store.get_draft = edited_after_first_read  # type: ignore[method-assign]

    async def click() -> int:
        resp = await approve_draft(deps, _approve_data(), value)
        await deps.tasks.drain()  # the store work now runs after the answer
        return resp.status_code

    assert asyncio.run(click()) == 200
    d = seed.draft
    assert (d.approved, d.review_status, d.reviewed_by) == (False, None, None)
    assert web.signaler.calls == []


def test_approve_on_original_message_after_recheck_void_is_stale(web: Web) -> None:
    """The gate line is part of what the operator approves: an approval voided by the re-check
    (same text, new gate codes) cannot be re-approved from the message that showed the old line."""
    from outreach.domain.review import recheck_update

    seed = Seed(web, approved=True)  # ticked in Airtable
    original = seed.value
    web.store.update_draft(recheck_update(seed.draft, ("invented_number",)))
    assert post(web, click_body("approve_draft", original)).status_code == 200
    d = seed.draft
    assert (d.approved, d.review_status) == (False, None)
    assert web.signaler.calls == []
    assert "changed after" in web.slack_update.calls[-1][1]["text"]


def test_each_approve_click_signals_once_and_approves_no_other_draft(web: Web) -> None:
    """Contract: Approve ticks only its own draft; a repeat click does not signal again."""
    seed = Seed(web)
    other = web.store.create_draft(make_draft(
        id=None, founder_id=seed.founder_id, channel=Channel.LI_NOTE,
        subject=None, approved=False))  # fmt: skip
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200
    assert web.signaler.calls == [(f"founder-sequence-{seed.company_id}", "review", seed.draft_id)]
    assert other.id is not None
    untouched = web.store.get_draft(other.id)
    assert (untouched.approved, untouched.review_status) == (False, None)
    assert post(web, click_body("approve_draft", seed.value)).status_code == 200
    assert len(web.signaler.calls) == 1  # was 2: a repeat click on a signalled draft is a no-op


def test_reject_sends_review_signal_and_a_signal_failure_keeps_the_rejection(web: Web) -> None:
    seed = Seed(web)
    web.signaler.error = SignalError("temporal down")
    resp = post(web, submission_body(metadata(seed), REASON))
    assert resp.json() == {"response_action": "clear"}
    assert seed.draft.review_status is ReviewStatus.REJECTED  # stored; the poll is the fallback
    assert len(web.slack_views.updates) == 1  # and the message still shows it


def test_fresh_refuses_when_round_changed(web: Web) -> None:
    """A redraft round written by the worker between the read and the write is refused."""
    seed = Seed(web)
    deps = web.app.state.deps
    value = seed.value
    real = web.store.get_draft
    reads: list[int] = []

    def round_bumped_after_first_read(draft_id: str) -> Draft:
        draft = real(draft_id)
        reads.append(1)
        if len(reads) == 2:
            web.store.update_draft(draft.model_copy(update={"review_round": 1}))
            return real(draft_id)
        return draft

    web.store.get_draft = round_bumped_after_first_read  # type: ignore[method-assign]

    async def click() -> None:
        await approve_draft(deps, _approve_data(), value)
        await deps.tasks.drain()

    asyncio.run(click())
    assert seed.draft.approved is False
    assert web.signaler.calls == []


def test_round_limit_note_names_the_domain_limit() -> None:
    """Review (Alex P2): the round-limit note is built from MAX_CHANGE_ROUNDS, not a literal."""
    from outreach.domain.review import MAX_CHANGE_ROUNDS
    from outreach.web.slack_review import NOTES

    assert NOTES["round_limit"].startswith(f"This draft reached {MAX_CHANGE_ROUNDS} change rounds.")
