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
    approve, reject = actions["elements"]
    assert (approve["action_id"], approve["style"]) == ("approve_draft", "primary")
    assert (reject["action_id"], reject["style"]) == ("reject_draft", "danger")
    assert approve["value"] == reject["value"] == "recCO1|recDR1|abcdef012345"
    assert {"title", "text", "confirm", "deny"} <= approve["confirm"].keys()
    assert "confirm" not in reject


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
