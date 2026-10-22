"""Reply/bounce tracking and the performance report. Fake inbox, synthetic data only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from outreach.actions.track import Tracker
from outreach.adapters.mailer import InboxMessage
from outreach.config import GuardrailsConfig
from outreach.domain import Channel, EmailStatus, EventType, Stage, SuppressionReason
from outreach.domain.models import Suppression, identity_hashes
from outreach.domain.replies import address_of, classify_reply, is_bounce
from outreach.errors import VendorError
from outreach.services.agentmail import AgentMailMailer
from outreach.services.memory_store import InMemoryStore
from tests.conftest import SENDER, make_company, make_draft, make_founder
from tests.unit.test_airtable import Recorder

SENT_AT = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "cls"),
    [
        ("Please unsubscribe me", "unsubscribe"),
        ("Not interested, and please remove me", "unsubscribe"),  # opt-out wins
        ("Thanks but not interested", "not_interested"),
        ("I am out of the office until Monday", "auto_reply"),
        ("Not right now, maybe next quarter", "not_now"),
        ("Sounds good, Thursday works for me", "interested"),
        ("Talk to Bo instead, he handles this", "referral"),
        ("Who are you?", "human"),
    ],
)
def test_classify(text: str, cls: str) -> None:
    assert classify_reply(text) == cls


def test_bounce_and_address() -> None:
    assert is_bounce("Mail Delivery Subsystem <mailer-daemon@example.net>", "Delivery Status")
    assert is_bounce("x@example.com", "Undeliverable: Hi")
    assert not is_bounce("Ada <ada@example.com>", "Re: Example Co")
    assert address_of("Ada Example <Ada@Example.com>") == "ada@example.com"


class FakeInbox:
    def __init__(self, messages: list[InboxMessage]) -> None:
        self.messages = messages

    def list_messages(self, *, after: datetime | None) -> list[InboxMessage]:
        return self.messages


def msg(mid: str, sender: str, preview: str, *, subject: str = "Re: Example Co",
        in_reply_to: str | None = None, timestamp: str | None = None) -> InboxMessage:  # fmt: skip
    return InboxMessage(mid, "t1", sender, subject, preview, in_reply_to, timestamp)


def setup(store: InMemoryStore | None = None) -> tuple[InMemoryStore, list[str]]:
    store = store or InMemoryStore()
    c = store.create_company(make_company())
    assert c.id is not None
    ids = []
    for i, title in enumerate(("Founder/CEO", "Founder/CTO")):
        f = store.create_founder(make_founder(id=None, company_id=c.id, name=f"Ada{i} Example",
                                              email=f"ada{i}@example.com", title=title,
                                              stage=Stage.SEND))  # fmt: skip
        assert f.id is not None
        store.create_draft(make_draft(id=None, founder_id=f.id, sent_at=SENT_AT + timedelta(i),
                                      sent_from=SENDER, message_id=f"sent-{i}",
                                      copy_source="offer:role:"
                                      + ("ceo", "cto")[i]))  # fmt: skip
        ids.append(f.id)
    return store, ids


def tracker(store: InMemoryStore, gcfg: GuardrailsConfig, inbox: FakeInbox) -> Tracker:
    return Tracker(store, inbox, gcfg, sender_address=SENDER,
                   now=lambda: SENT_AT + timedelta(days=3))  # fmt: skip


def test_reply_recorded_by_thread_and_sender(gcfg: GuardrailsConfig) -> None:
    store, (ceo, cto) = setup()
    inbox = FakeInbox([
        msg("in-1", "Ada0 <ada0@example.com>", "Sounds good, Thursday works", in_reply_to="sent-0"),
        msg("in-2", "ada1@example.com", "Who is this?"),
        msg("out-1", SENDER, "our own outgoing mail"),
        msg("in-3", "stranger@example.org", "hello"),
    ])  # fmt: skip
    report = tracker(store, gcfg, inbox).sync()
    assert dict(report.replies) == {"interested": 1, "human": 1}
    assert report.unmatched == 1
    ev = store.list_events(ceo)
    assert (ev[0].type, ev[0].reply_class, ev[0].payload_ref) == (
        EventType.REPLY,
        "interested",
        "in-1",
    )
    assert store.list_events(cto)[0].reply_class == "human"
    again = tracker(store, gcfg, inbox).sync()
    assert again.skipped_seen == 2  # idempotent
    assert len(store.list_events(ceo)) == 1


def test_event_links_sent_message_and_uses_message_time(gcfg: GuardrailsConfig) -> None:
    store, (ceo, cto) = setup()
    inbox = FakeInbox([
        msg("in-1", "ada0@example.com", "Sounds good", in_reply_to="sent-0",
            timestamp="2026-10-23T09:00:00Z"),
        msg("in-2", "ada1@example.com", "Who is this?", in_reply_to="sent-1"),
        msg("in-3", "ada1@example.com", "Hello?", timestamp="not a time"),
    ])  # fmt: skip
    tracker(store, gcfg, inbox).sync()
    ev = store.list_events(ceo)[0]
    assert ev.sent_message_id == "sent-0"
    assert ev.at == datetime(2026, 10, 23, 9, 0, tzinfo=UTC)
    by_ref = {e.payload_ref: e for e in store.list_events(cto)}
    assert by_ref["in-2"].sent_message_id == "sent-1"
    assert by_ref["in-2"].at == SENT_AT + timedelta(days=3)  # no timestamp -> now
    assert by_ref["in-3"].at == SENT_AT + timedelta(days=3)  # unparseable -> now


def test_opt_out_suppresses_every_channel(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    inbox = FakeInbox(
        [msg("in-1", "ada0@example.com", "Not interested, thanks", in_reply_to="sent-0")]
    )
    report = tracker(store, gcfg, inbox).sync()
    assert report.suppressed == 1
    f = store.get_founder(ceo)
    assert store.is_suppressed(email=None, founder_id=None, linkedin_url=f.linkedin_url)
    assert store.is_suppressed(email=f.email, founder_id=None)


def test_stop_suppresses_every_current_identity(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    f = store.get_founder(ceo)
    store.add_suppression(Suppression(reason=SuppressionReason.MANUAL, at=SENT_AT,
                                      **identity_hashes(email=f.email)))  # fmt: skip
    assert not store.is_suppressed(email=None, founder_id=None, linkedin_url=f.linkedin_url)
    inbox = FakeInbox([msg("in-1", "ada0@example.com", "Please unsubscribe me",
                           in_reply_to="sent-0")])  # fmt: skip
    tracker(store, gcfg, inbox).sync()
    assert store.is_suppressed(email=None, founder_id=None, linkedin_url=f.linkedin_url)
    assert store.is_suppressed(email=None, founder_id=None, x_handle=f.x_handle)
    assert store.is_suppressed(email=None, founder_id=ceo)


class FlakySuppressionStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.fail_next = True

    def add_suppression(self, s: Suppression) -> Suppression:
        if self.fail_next:
            self.fail_next = False
            raise VendorError("airtable", 503, "unavailable", retryable=True)
        return super().add_suppression(s)


def test_failed_suppression_is_retried_next_sync(gcfg: GuardrailsConfig) -> None:
    store = FlakySuppressionStore()
    _, (ceo, _) = setup(store)
    inbox = FakeInbox([msg("in-1", "ada0@example.com", "Please unsubscribe me",
                           in_reply_to="sent-0")])  # fmt: skip
    with pytest.raises(VendorError):
        tracker(store, gcfg, inbox).sync()
    assert store.list_events(ceo) == []  # not recorded, so the next sync retries it
    report = tracker(store, gcfg, inbox).sync()
    assert report.suppressed == 1
    assert store.is_suppressed(email="ada0@example.com", founder_id=None)
    assert len(store.list_events(ceo)) == 1
    assert tracker(store, gcfg, inbox).sync().skipped_seen == 1


def test_bounce_marks_invalid_and_suppresses(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    bounce = msg("in-9", "Mail Delivery Subsystem <mailer-daemon@example.net>",
                 "Address not found: ada0@example.com",
                 subject="Delivery Status Notification")  # fmt: skip
    report = tracker(store, gcfg, FakeInbox([bounce])).sync()
    assert report.bounces == 1
    assert store.get_founder(ceo).email_status is EmailStatus.INVALID
    assert store.list_events(ceo)[0].type is EventType.BOUNCE
    assert store.is_suppressed(email="ada0@example.com", founder_id=None)


def test_report_groups(gcfg: GuardrailsConfig) -> None:
    store, _ = setup()
    inbox = FakeInbox([msg("in-1", "ada0@example.com", "Sounds good", in_reply_to="sent-0")])
    t = tracker(store, gcfg, inbox)
    t.sync()
    r = t.report()
    assert r["company"] == [{"key": "Example Co", "sent": 2, "replied": 1, "bounced": 0,
                             "opt_out": 0, "interested": 1, "reply_rate": 0.5}]  # fmt: skip
    roles = {row["key"]: row["replied"] for row in r["role"]}
    assert roles == {"ceo": 1, "cto": 0}
    assert {row["key"] for row in r["copy_source"]} == {"offer:role:ceo", "offer:role:cto"}


def test_no_inbox_or_nothing_sent(gcfg: GuardrailsConfig) -> None:
    assert Tracker(InMemoryStore(), None, gcfg).sync().unmatched == 0
    empty = Tracker(InMemoryStore(), FakeInbox([msg("x", "a@example.com", "hi")]), gcfg)
    assert empty.sync().unmatched == 0
    assert empty.report() == {"company": [], "role": [], "copy_source": []}


def test_agentmail_list_messages_pages() -> None:
    page1 = {"messages": [{"message_id": "m1", "thread_id": "t", "from": "a@example.com",
                           "subject": "Re", "preview": "hi", "in_reply_to": "s1"}],
             "next_page_token": "p2"}  # fmt: skip
    page2 = {"messages": [{"message_id": "m2", "thread_id": "t", "from": "b@example.com"}]}
    rec = Recorder(httpx.Response(200, json=page1), httpx.Response(200, json=page2))
    m = AgentMailMailer("k", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    out = m.list_messages(after=SENT_AT)
    assert [x.message_id for x in out] == ["m1", "m2"]
    assert out[0].in_reply_to == "s1"
    assert rec.requests[1].url.params["page_token"] == "p2"
    assert rec.requests[0].url.params["after"].startswith("2026-10-21T08:00:00")
    assert Channel.EMAIL.value == "email"
