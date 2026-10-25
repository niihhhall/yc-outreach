"""Per-draft Slack review message: blocks, notifier methods, sandbox prefix."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from outreach.adapters.mailer import DraftReview, DraftReviewNotifier
from outreach.domain import Channel, GateResult
from outreach.sandbox.mailer import SandboxNotifier
from outreach.services.notify import (
    SlackNotifier,
    StdoutNotifier,
    draft_review_blocks,
    rejected_blocks,
    retired_blocks,
    retry_blocks,
    review_header,
    reviewed_blocks,
)

LABELS = {
    Channel.EMAIL: "Email",
    Channel.LI_NOTE: "LinkedIn note",
    Channel.LI_DM: "LinkedIn DM",
    Channel.X_DM: "X DM",
}


def review(channel: Channel = Channel.EMAIL, **kw: Any) -> DraftReview:
    base: dict[str, Any] = {
        "company_id": "recCO1",
        "company_name": "Example Co",
        "founder_first_name": "Ada",
        "draft_id": "recDR1",
        "channel": channel,
        "subject": "Quick test" if channel is Channel.EMAIL else None,
        "body": "Hi Ada, saw Example Co ships weekly.",
        "gate_result": GateResult.PASS,
        "gate_notes": None,
        "content_hash": "abcdef012345",
    }
    base.update(kw)
    return DraftReview(**base)


@pytest.mark.parametrize("channel", list(Channel))
def test_one_message_per_draft_for_each_channel(channel: Channel) -> None:
    blocks = draft_review_blocks(review(channel))
    text = json.dumps(blocks)
    assert LABELS[channel] in blocks[0]["text"]["text"]
    assert "Example Co" in blocks[0]["text"]["text"]
    assert "Ada" in blocks[0]["text"]["text"]
    assert "ships weekly" in text
    assert ("Subject: Quick test" in text) is (channel is Channel.EMAIL)
    assert "pass" in text
    assert [b["type"] for b in blocks].count("actions") == 1


def test_buttons_and_value() -> None:
    actions = draft_review_blocks(review())[-1]
    approve, changes, reject = actions["elements"]
    assert (approve["action_id"], approve["style"]) == ("approve_draft", "primary")
    assert changes["action_id"] == "request_changes_draft"
    assert changes["text"]["text"] == "Request changes"
    assert "style" not in changes
    assert (reject["action_id"], reject["style"]) == ("reject_draft", "danger")
    assert approve["value"] == changes["value"] == reject["value"] == "recCO1|recDR1|abcdef012345"
    assert {"title", "text", "confirm", "deny"} <= approve["confirm"].keys()
    assert "confirm" not in reject
    assert "confirm" not in changes


@pytest.mark.parametrize(
    ("rnd", "header"),
    [
        (0, "Email draft for Ada at Example Co"),
        (1, "Email draft for Ada at Example Co, revised (change round 1 of 3)"),
        (3, "Email draft for Ada at Example Co, revised (change round 3 of 3)"),
    ],
)
def test_round_label(rnd: int, header: str) -> None:
    r = review(round=rnd)
    assert review_header(r) == header
    blocks = draft_review_blocks(r)
    assert blocks[0]["text"]["text"].split("\n")[0] == header
    last = "Last change round: another request sends it to the human queue."
    assert (last in json.dumps(blocks)) is (rnd == 3)


def test_round_label_follows_the_domain_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review (Alex P2): the header and the last-round note follow MAX_CHANGE_ROUNDS, they
    do not restate it."""
    from outreach.services import notify

    monkeypatch.setattr(notify, "MAX_CHANGE_ROUNDS", 5)
    r = review(round=3)
    assert review_header(r).endswith("(change round 3 of 5)")
    assert "Last change round" not in json.dumps(draft_review_blocks(r))


def test_rejected_blocks_offer_redraft_below_the_limit() -> None:
    value = "recCO1|recDR1|abcdef012345"
    below = rejected_blocks("Email draft", "Rejected by <@U1>: too long", value, can_redraft=True)
    (actions,) = [b for b in below if b["type"] == "actions"]
    (button,) = actions["elements"]
    assert (button["action_id"], button["value"]) == ("redraft_draft", value)
    assert button["text"]["text"] == "Redraft with a note"
    assert "Rejected by <@U1>: too long" in json.dumps(below)
    at_limit = rejected_blocks("Email draft", "Rejected by <@U1>: no", value, can_redraft=False)
    assert all(b["type"] != "actions" for b in at_limit)
    assert "Change limit reached, edit it in Airtable." in json.dumps(at_limit)


def test_retry_and_retired_blocks() -> None:
    value = "recCO1|recDR1|abcdef012345"
    blocks = retry_blocks("Redraft could not start.", value)
    (actions,) = [b for b in blocks if b["type"] == "actions"]
    (button,) = actions["elements"]
    assert (button["action_id"], button["value"]) == ("retry_redraft", value)
    assert button["text"]["text"] == "Retry redraft"
    retired = retired_blocks("This button is retired. Use the per-draft messages below it.")
    assert all(b["type"] != "actions" for b in retired)
    assert "This button is retired" in json.dumps(retired)


REVISE_FAILED_TEXT = ("Redraft failed for draft recDR1 (company recCO1). It is in the human "
                      "queue: retry, or edit it in Airtable.")  # fmt: skip


@pytest.mark.parametrize("can_retry", [True, False])
def test_slack_post_revise_failed(can_retry: bool) -> None:
    rec = Recorder()
    n = SlackNotifier("xoxb-test", "C123", client=httpx.Client(transport=httpx.MockTransport(rec)))
    n.post_revise_failed("recCO1", "recDR1", "recCO1|recDR1|abcdef012345", can_retry)
    (req,) = rec.requests
    body = json.loads(req.content)
    assert body["text"] == REVISE_FAILED_TEXT
    has_button = any(b["type"] == "actions" for b in body["blocks"])
    assert has_button is can_retry


def test_stdout_post_revise_failed(capsys: pytest.CaptureFixture[str]) -> None:
    StdoutNotifier().post_revise_failed("recCO1", "recDR1", "recCO1|recDR1|abcdef012345", True)
    assert REVISE_FAILED_TEXT in capsys.readouterr().out


def test_sandbox_notifier_prefixes_revise_failed() -> None:
    rec = Recorder()
    slack = SlackNotifier("xoxb-test", "C123",
                          client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    SandboxNotifier(slack).post_revise_failed("recCO1", "recDR1", "recCO1|recDR1|abcdef012345",
                                              False)  # fmt: skip
    assert json.loads(rec.requests[0].content)["text"] == "[SANDBOX] " + REVISE_FAILED_TEXT

    class Plain:
        def __init__(self) -> None:
            self.posts: list[str] = []

        def post(self, text: str) -> None:
            self.posts.append(text)

    plain = Plain()
    SandboxNotifier(plain).post_revise_failed("recCO1", "recDR1", "x|y|z", True)
    assert plain.posts == ["[SANDBOX] " + REVISE_FAILED_TEXT]


def test_approve_confirm_text_exact() -> None:
    approve = draft_review_blocks(review())[-1]["elements"][0]
    confirm = approve["confirm"]
    assert confirm["title"]["text"] == "Approve draft"
    assert confirm["text"]["text"] == "Approve this draft? It will be sent at its scheduled time."
    assert confirm["confirm"]["text"] == "Approve"
    assert confirm["deny"]["text"] == "Cancel"


def test_long_body_is_truncated_with_marker() -> None:
    blocks = draft_review_blocks(review(body="x" * 6000, gate_notes="n" * 5000))
    for b in blocks:
        if b["type"] == "section":
            assert len(b["text"]["text"]) <= 3000
    assert "...(truncated, full text in Airtable)" in json.dumps(blocks)


def test_gate_notes_are_shown() -> None:
    blocks = draft_review_blocks(review(gate_result=GateResult.HUMAN, gate_notes="invented_number"))
    assert "human" in json.dumps(blocks)
    assert "invented_number" in json.dumps(blocks)


def test_reviewed_blocks_have_no_buttons() -> None:
    blocks = reviewed_blocks("Email draft for Ada", "Approved by <@U1> at 08:00")
    assert all(b["type"] != "actions" for b in blocks)
    assert "Approved by <@U1>" in json.dumps(blocks)


class Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"ok": True})


def test_slack_notifier_posts_one_message() -> None:
    rec = Recorder()
    client = httpx.Client(transport=httpx.MockTransport(rec))
    n = SlackNotifier("xoxb-test", "C123", client=client)
    assert isinstance(n, DraftReviewNotifier)
    n.post_draft_review(review())
    (req,) = rec.requests
    body = json.loads(req.content)
    assert body["channel"] == "C123"
    assert body["text"]
    assert body["blocks"][-1]["type"] == "actions"


class Inner:
    def __init__(self) -> None:
        self.posts: list[str] = []
        self.reviews: list[DraftReview] = []

    def post(self, text: str) -> None:
        self.posts.append(text)

    def post_draft_review(self, r: DraftReview) -> None:
        self.reviews.append(r)

    def post_revise_failed(self, company_id: str, draft_id: str, value: str, can_retry: bool,
                           *, banner: str = "") -> None:  # fmt: skip
        self.posts.append(f"{banner}revise_failed {draft_id}")


def test_sandbox_notifier_prefixes_review() -> None:
    inner = Inner()
    n = SandboxNotifier(inner)
    assert isinstance(n, DraftReviewNotifier)
    n.post_draft_review(review())
    (got,) = inner.reviews
    assert got.banner == "[SANDBOX] "
    assert got.body == review().body
    assert got.draft_id == "recDR1"


def test_sandbox_notifier_falls_back_to_a_plain_post() -> None:
    class Plain:
        def __init__(self) -> None:
            self.posts: list[str] = []

        def post(self, text: str) -> None:
            self.posts.append(text)

    plain = Plain()
    SandboxNotifier(plain).post_draft_review(review())
    assert plain.posts
    assert plain.posts[0].startswith("[SANDBOX] ")


def test_stdout_notifier_prints(capsys: pytest.CaptureFixture[str]) -> None:
    StdoutNotifier().post_draft_review(review())
    out = capsys.readouterr().out
    assert "Example Co" in out
    assert "ships weekly" in out
