"""Reply/bounce tracking and the performance report. Fake inbox, synthetic data only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from outreach.actions.track import Tracker
from outreach.adapters.mailer import InboxMessage, InboxMessageBody, InboxScan
from outreach.config import GuardrailsConfig
from outreach.domain import Channel, EmailStatus, EventType, Stage, SuppressionReason
from outreach.domain.models import Event, Suppression, identity_hashes
from outreach.domain.replies import (
    address_of,
    classify_reply,
    is_bounce,
    is_dsn_content,
    is_dsn_sender,
)
from outreach.errors import VendorError
from outreach.services.agentmail import AgentMailMailer
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore
from tests.conftest import SENDER, make_company, make_draft, make_founder
from tests.unit.test_airtable import Recorder

SENT_AT = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "cls"),
    [
        ("Please unsubscribe me", "unsubscribe"),
        ("Not interested, and please remove me", "unsubscribe"),  # opt-out wins
        ("Thanks but not interested", "not_interested"),
        ("I'm not really interested", "not_interested"),  # soft declines never read as interest
        ("We are not at all interested", "not_interested"),
        ("Honestly we're no longer interested", "not_interested"),
        ("I don't think we're interested right now", "not_interested"),
        ("We have no interest in this", "not_interested"),
        ("Very interested, send times", "interested"),
        # affirmative turns must never become a permanent stop
        ("I'm not only interested but ready to book a call", "interested"),
        ("We are not just interested, we want a trial", "interested"),
        ("Not sure but interested, tell me more", "interested"),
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


def test_dsn_helpers() -> None:
    assert is_dsn_sender("Mail Delivery Subsystem <MAILER-DAEMON@example.net>")
    assert is_dsn_sender("postmaster@example.net")
    assert not is_dsn_sender("attacker@example.org")
    assert not is_dsn_sender("Mailer-Daemon <attacker@example.org>")  # display name is not trusted
    assert is_dsn_content('multipart/report; report-type="delivery-status"; boundary=x')
    assert is_dsn_content("Multipart/Report; Report-Type=delivery-status")
    assert not is_dsn_content("multipart/report; report-type=disposition-notification")
    assert not is_dsn_content("text/plain")
    assert not is_dsn_content(None)


class FakeInbox:
    def __init__(
        self,
        messages: list[InboxMessage],
        bodies: dict[str, InboxMessageBody] | None = None,
        *,
        complete: bool = True,
    ) -> None:
        self.messages = messages
        self.bodies = bodies or {}
        self.complete = complete

    def list_messages(self, *, after: datetime | None) -> InboxScan:
        return InboxScan(messages=self.messages, complete=self.complete)

    def get_message(self, message_id: str) -> InboxMessageBody:
        if message_id in self.bodies:
            return self.bodies[message_id]
        m = next(x for x in self.messages if x.message_id == message_id)
        return InboxMessageBody(text=m.preview, content_type="text/plain", references=())


def msg(mid: str, sender: str, preview: str, *, subject: str = "Re: Example Co",
        in_reply_to: str | None = None, timestamp: str | None = None,
        references: tuple[str, ...] = ()) -> InboxMessage:  # fmt: skip
    return InboxMessage(mid, "t1", sender, subject, preview, in_reply_to, timestamp, references)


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
                 subject="Delivery Status Notification", in_reply_to="sent-0")  # fmt: skip
    report = tracker(store, gcfg, FakeInbox([bounce])).sync()
    assert report.bounces == 1
    assert store.get_founder(ceo).email_status is EmailStatus.INVALID
    assert store.list_events(ceo)[0].type is EventType.BOUNCE
    assert store.is_suppressed(email="ada0@example.com", founder_id=None)


def assert_untouched(store: InMemoryStore, founder_id: str) -> None:
    f = store.get_founder(founder_id)
    assert f.email_status is EmailStatus.VALID
    assert not store.is_suppressed(email=f.email, founder_id=f.id,
                                   linkedin_url=f.linkedin_url, x_handle=f.x_handle)  # fmt: skip


def test_spoofed_bounce_is_review_only(gcfg: GuardrailsConfig) -> None:
    store, (ceo, cto) = setup()
    spoof = msg("in-9", "attacker@example.org", "Undeliverable: ada0@example.com",
                subject="Undeliverable")  # fmt: skip
    inbox = FakeInbox([spoof])
    report = tracker(store, gcfg, inbox).sync()
    assert (report.bounces, report.review, report.suppressed) == (0, 1, 0)
    assert_untouched(store, ceo)
    ev = store.list_events(ceo)
    assert [(e.type, e.reply_class, e.payload_ref) for e in ev] == [
        (EventType.ERROR, "human", "in-9")
    ]
    assert store.list_events(cto) == []
    again = tracker(store, gcfg, inbox).sync()  # once per payload_ref
    assert again.review == 0
    assert len(store.list_events(ceo)) == 1


def test_real_dsn_citing_our_message_bounces(gcfg: GuardrailsConfig) -> None:
    store, (ceo, cto) = setup()
    by_header = msg("in-8", "Mail Delivery Subsystem <mailer-daemon@example.net>",
                    "Address not found: ada1@example.com",  # preview never picks the founder
                    subject="Delivery Status Notification", in_reply_to="sent-0")  # fmt: skip
    by_text = msg("in-9", "notifications@example.net", "Your message could not be delivered",
                  subject="Returned mail")  # fmt: skip
    dsn = InboxMessageBody(
        text="Final-Recipient: rfc822; someone\nOriginal-Message-ID: <sent-1>\n",
        content_type='multipart/report; report-type="delivery-status"; boundary=b1',
        references=(),
    )
    report = tracker(store, gcfg, FakeInbox([by_header, by_text], {"in-9": dsn})).sync()
    assert (report.bounces, report.review) == (2, 0)
    for fid, sent in ((ceo, "sent-0"), (cto, "sent-1")):
        f = store.get_founder(fid)
        assert f.email_status is EmailStatus.INVALID
        assert store.is_suppressed(email=f.email, founder_id=None)
        [ev] = store.list_events(fid)
        assert (ev.type, ev.sent_message_id) == (EventType.BOUNCE, sent)


def test_dsn_without_our_message_id_is_review_only(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    dsn = msg("in-9", "Mail Delivery Subsystem <mailer-daemon@example.net>",
              "Address not found: ada0@example.com",
              subject="Delivery Status Notification")  # fmt: skip
    body = InboxMessageBody(text="Address not found: ada0@example.com\nMessage-ID: <other-1>",
                            content_type="multipart/report; report-type=delivery-status",
                            references=("other-0",))  # fmt: skip
    report = tracker(store, gcfg, FakeInbox([dsn], {"in-9": body})).sync()
    assert (report.bounces, report.review) == (0, 1)
    assert_untouched(store, ceo)
    [ev] = store.list_events(ceo)
    assert (ev.type, ev.reply_class) == (EventType.ERROR, "human")


def test_founder_unsubscribe_from_own_address_still_suppresses(gcfg: GuardrailsConfig) -> None:
    store, (_, cto) = setup()
    inbox = FakeInbox([msg("in-1", "Ada1 <ada1@example.com>", "please unsubscribe me")])
    report = tracker(store, gcfg, inbox).sync()
    assert report.suppressed == 1
    f = store.get_founder(cto)
    assert store.is_suppressed(email=f.email, founder_id=None)
    assert store.is_suppressed(email=None, founder_id=None, linkedin_url=f.linkedin_url)
    assert store.is_suppressed(email=None, founder_id=None, x_handle=f.x_handle)
    [ev] = store.list_events(cto)
    assert (ev.type, ev.reply_class, ev.sent_message_id) == (EventType.REPLY, "unsubscribe", None)


def test_unsubscribe_from_founder_with_only_unresolved_send(gcfg: GuardrailsConfig) -> None:
    store = InMemoryStore()
    c = store.create_company(make_company())
    assert c.id is not None
    f = store.create_founder(make_founder(id=None, company_id=c.id, email="ada0@example.com",
                                          stage=Stage.GATE))  # fmt: skip
    assert f.id is not None
    # claimed before the mailer call, never recorded as sent: it may have been delivered
    store.create_draft(make_draft(id=None, founder_id=f.id, approved=True,
                                  send_key="recX:send", send_attempt_at=SENT_AT))  # fmt: skip
    inbox = FakeInbox([msg("in-1", "Ada <ada0@example.com>", "please unsubscribe me")])
    report = tracker(store, gcfg, inbox).sync()
    assert (report.suppressed, report.unmatched) == (1, 0)
    assert store.is_suppressed(email=f.email, founder_id=None)
    assert store.is_suppressed(email=None, founder_id=None, linkedin_url=f.linkedin_url)
    assert store.is_suppressed(email=None, founder_id=None, x_handle=f.x_handle)
    assert tracker(store, gcfg, inbox).report()["company"] == []  # not counted as sent


def test_dsn_citation_found_in_full_text_not_extracted(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    dsn = msg("in-9", "Mail Delivery Subsystem <mailer-daemon@example.net>",
              "Address not found", subject="Delivery Status Notification")  # fmt: skip
    body = InboxMessageBody(text="Address not found", content_type="text/plain", references=(),
                            full_text="Address not found\nMessage-ID: <sent-0>\n")  # fmt: skip
    report = tracker(store, gcfg, FakeInbox([dsn], {"in-9": body})).sync()
    assert (report.bounces, report.review) == (1, 0)
    assert store.get_founder(ceo).email_status is EmailStatus.INVALID


def test_unsubscribe_late_in_long_reply_suppresses(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    reply = msg("in-1", "ada0@example.com", "Thanks for the note, a few thoughts",
                in_reply_to="sent-0")  # fmt: skip
    text = "\n".join(f"thought {i} about the product" for i in range(30)) + "\nPlease unsubscribe."
    body = InboxMessageBody(text=text, content_type="text/plain", references=())
    report = tracker(store, gcfg, FakeInbox([reply], {"in-1": body})).sync()
    assert report.suppressed == 1
    assert store.is_suppressed(email="ada0@example.com", founder_id=None)
    [ev] = store.list_events(ceo)
    assert ev.reply_class == "unsubscribe"
    assert ev.model_dump(exclude={"id", "at"}) == {  # no reply text stored anywhere
        "founder_id": ceo, "type": EventType.REPLY, "reply_class": "unsubscribe",
        "payload_ref": "in-1", "sent_message_id": "sent-0",
    }  # fmt: skip


def test_quoted_footer_is_not_an_opt_out(gcfg: GuardrailsConfig) -> None:
    store, (ceo, cto) = setup()
    footer = gcfg.compliance.unsubscribe_text
    quoted_text = ("Sounds good, Thursday\n\n"
                   "On Wed, Oct 21, 2026 at 8:00 AM Ada <ada@send.example.com> wrote:\n"
                   f"> Hi Ada, quick idea.\n> {footer}\n")  # fmt: skip
    unquoted_text = f"Works for me, Friday.\n{footer}\n"
    # previews are the leading text of the body, so they carry the footer too
    quoted = msg("in-1", "ada0@example.com", quoted_text.replace("\n", " "), in_reply_to="sent-0")
    unquoted = msg("in-2", "ada1@example.com", unquoted_text.replace("\n", " "),
                   in_reply_to="sent-1")  # fmt: skip
    quoted_body = InboxMessageBody(text=quoted_text, content_type="text/plain", references=())
    unquoted_body = InboxMessageBody(text=unquoted_text, content_type="text/plain",
                                     references=())  # fmt: skip
    inbox = FakeInbox([quoted, unquoted], {"in-1": quoted_body, "in-2": unquoted_body})
    report = tracker(store, gcfg, inbox).sync()
    assert (report.suppressed, dict(report.replies)) == (0, {"interested": 2})
    for fid in (ceo, cto):
        assert_untouched(store, fid)
        assert store.list_events(fid)[0].reply_class == "interested"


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


def test_report_counts_a_duplicated_reply_event_once(gcfg: GuardrailsConfig) -> None:
    """Webhook and sync-replies racing on one message can both add its event row; the
    report counts per sent draft, so the duplicate never inflates replies or opt-outs."""
    store, (ceo, _) = setup()
    for _ in range(2):
        store.add_event(Event(founder_id=ceo, type=EventType.REPLY, reply_class="unsubscribe",
                              payload_ref="in-1", sent_message_id="sent-0",
                              at=SENT_AT + timedelta(hours=1)))  # fmt: skip
    (row,) = tracker(store, gcfg, FakeInbox([])).report()["company"]
    assert (row["sent"], row["replied"], row["opt_out"]) == (2, 1, 1)


def two_sends() -> InMemoryStore:
    store = InMemoryStore()
    c = store.create_company(make_company())
    assert c.id is not None
    f = store.create_founder(make_founder(id=None, company_id=c.id, email="ada0@example.com",
                                          stage=Stage.SEND))  # fmt: skip
    assert f.id is not None
    for i, tag in enumerate(("a", "b")):
        store.create_draft(make_draft(id=None, founder_id=f.id, sent_at=SENT_AT + timedelta(i),
                                      sent_from=SENDER, message_id=f"sent-{tag}",
                                      copy_source=f"copy:{tag}"))  # fmt: skip
    return store


def replied_by_copy(t: Tracker) -> dict[str, int]:
    return {row["key"]: row["replied"] for row in t.report()["copy_source"]}


def test_reply_credited_only_to_matched_draft(gcfg: GuardrailsConfig) -> None:
    late = (SENT_AT + timedelta(days=2)).isoformat()
    store = two_sends()
    t = tracker(store, gcfg, FakeInbox([msg("in-1", "ada0@example.com", "Sounds good",
                                            in_reply_to="sent-a", timestamp=late)]))  # fmt: skip
    t.sync()
    assert replied_by_copy(t) == {"copy:a": 1, "copy:b": 0}  # thread wins over time
    store = two_sends()
    t = tracker(store, gcfg, FakeInbox([msg("in-2", "ada0@example.com", "Who is this?",
                                            timestamp=late)]))  # fmt: skip
    t.sync()
    assert replied_by_copy(t) == {"copy:a": 0, "copy:b": 1}  # latest send before the reply
    store = two_sends()
    between = (SENT_AT + timedelta(hours=12)).isoformat()
    t = tracker(store, gcfg, FakeInbox([msg("in-3", "ada0@example.com", "Who is this?",
                                            timestamp=between)]))  # fmt: skip
    t.sync()
    assert replied_by_copy(t) == {"copy:a": 1, "copy:b": 0}


def test_no_inbox_or_nothing_sent(gcfg: GuardrailsConfig) -> None:
    assert Tracker(InMemoryStore(), None, gcfg).sync().unmatched == 0
    empty = Tracker(InMemoryStore(), FakeInbox([msg("x", "a@example.com", "hi")]), gcfg)
    assert empty.sync().unmatched == 0
    assert empty.report() == {"company": [], "role": [], "copy_source": []}


def test_orphaned_sent_draft_does_not_abort_sync_or_report(gcfg: GuardrailsConfig) -> None:
    store, _ = setup()
    store.create_draft(make_draft(id=None, founder_id="recGONE0000000001", sent_at=SENT_AT,
                                  sent_from=SENDER, message_id="sent-gone"))  # fmt: skip
    inbox = FakeInbox([msg("in-1", "ada0@example.com", "please unsubscribe me",
                           in_reply_to="sent-0")])  # fmt: skip
    t = tracker(store, gcfg, inbox)
    assert t.sync().suppressed == 1  # the other founders' opt-outs still apply
    assert store.is_suppressed(email="ada0@example.com", founder_id=None)
    assert sum(r["sent"] for r in t.report()["company"]) == 2


def test_agentmail_list_messages_pages() -> None:
    page1 = {"messages": [{"message_id": "m1", "thread_id": "t", "from": "a@example.com",
                           "subject": "Re", "preview": "hi", "in_reply_to": "s1",
                           "references": ["s0", "s1"]}],
             "next_page_token": "p2"}  # fmt: skip
    page2 = {"messages": [{"message_id": "m2", "thread_id": "t", "from": "b@example.com"}]}
    rec = Recorder(httpx.Response(200, json=page1), httpx.Response(200, json=page2))
    m = AgentMailMailer("k", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    scan = m.list_messages(after=SENT_AT)
    assert scan.complete is True
    out = scan.messages
    assert [x.message_id for x in out] == ["m1", "m2"]
    assert out[0].in_reply_to == "s1"
    assert (out[0].references, out[1].references) == (("s0", "s1"), ())
    assert rec.requests[1].url.params["page_token"] == "p2"
    assert rec.requests[0].url.params["after"].startswith("2026-10-21T08:00:00")
    assert rec.requests[0].url.params["after"].endswith("Z")  # "+00:00" is a live 400
    assert "+" not in rec.requests[0].url.params["after"]
    assert Channel.EMAIL.value == "email"


def test_agentmail_list_skips_messages_without_valid_id(caplog: pytest.LogCaptureFixture) -> None:
    rows = [{"message_id": None}, {"from": "a@example.com"}, {"message_id": 7},
            {"message_id": "  "}, "not-a-dict", {"message_id": "m1", "timestamp": 5}]  # fmt: skip
    rec = Recorder(httpx.Response(200, json={"messages": rows}))
    m = AgentMailMailer("k", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    with caplog.at_level("WARNING"):
        scan = m.list_messages(after=None)
    assert [x.message_id for x in scan.messages] == ["m1"]
    assert scan.messages[0].timestamp is None  # a non-str timestamp is dropped
    skipped = [r for r in caplog.records if r.getMessage() == "inbox_message_skipped_bad_id"]
    assert len(skipped) == 5


def test_agentmail_page_cap_marks_scan_incomplete() -> None:
    def page(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"messages": [], "next_page_token": "more"})

    rec = Recorder(*([page] * 60))
    m = AgentMailMailer("k", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    result = m.list_messages(after=SENT_AT)
    assert result.complete is False
    assert len(rec.requests) == 50  # the hard page cap still holds
    done = Recorder(httpx.Response(200, json={"messages": []}))
    m2 = AgentMailMailer("k", "ada@send.example.com",
                         client=httpx.Client(transport=httpx.MockTransport(done)))  # fmt: skip
    assert m2.list_messages(after=None).complete is True


def test_incomplete_scan_reported(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    inbox = FakeInbox([msg("in-1", "ada0@example.com", "Sounds good", in_reply_to="sent-0")],
                      complete=False)  # fmt: skip
    report = tracker(store, gcfg, inbox).sync()
    assert report.incomplete is True
    assert len(store.list_events(ceo)) == 1  # what was read is still processed
    assert tracker(store, gcfg, FakeInbox([])).sync().incomplete is False


class CappedInbox(FakeInbox):
    """Oldest first, honours `after` (strictly newer), at most `cap` messages per scan with
    complete=False while more remain: models the AgentMail 50 page cap."""

    def __init__(self, messages: list[InboxMessage], cap: int = 5) -> None:
        super().__init__(messages)
        self.cap = cap
        self.afters: list[datetime | None] = []

    def list_messages(self, *, after: datetime | None) -> InboxScan:
        self.afters.append(after)
        rest = [m for m in self.messages
                if after is None or datetime.fromisoformat(m.timestamp or "") > after]  # fmt: skip
        return InboxScan(messages=rest[: self.cap], complete=len(rest) <= self.cap)


def at_minute(i: int) -> str:
    return (SENT_AT + timedelta(minutes=i)).isoformat()


def big_inbox() -> list[InboxMessage]:
    out = [msg(f"in-{i}", f"x{i}@example.org", "hello", timestamp=at_minute(i))
           for i in range(1, 12)]  # fmt: skip
    out.append(msg("in-12", "ada0@example.com", "please unsubscribe me", in_reply_to="sent-0",
                   timestamp=at_minute(12)))  # fmt: skip
    return out


def stateful(store: InMemoryStore, gcfg: GuardrailsConfig, inbox: FakeInbox,
             state: InMemoryStateStore) -> Tracker:  # fmt: skip
    return Tracker(store, inbox, gcfg, sender_address=SENDER, state=state,
                   now=lambda: SENT_AT + timedelta(days=3))  # fmt: skip


def test_cursor_reads_past_page_cap_across_syncs(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    inbox = CappedInbox(big_inbox())
    state = InMemoryStateStore()
    for _ in range(2):
        report = stateful(store, gcfg, inbox, state).sync()
        assert report.incomplete is True
        assert not store.is_suppressed(email="ada0@example.com", founder_id=ceo)
    report = stateful(store, gcfg, inbox, state).sync()
    assert report.incomplete is False
    assert report.suppressed == 1
    assert store.is_suppressed(email="ada0@example.com", founder_id=ceo)
    first, second, third = (a for a in inbox.afters if a is not None)
    assert first < second < third  # every capped scan made progress
    events = len(store.list_events(ceo))
    again = stateful(store, gcfg, inbox, state).sync()
    assert again.suppressed == 0
    assert len(store.list_events(ceo)) == events  # dedupe: no second event


@pytest.mark.parametrize(
    "cursor",
    [
        "not json {",
        '{"v": 1, "inbox": "other@send.example.com", "after": "2026-10-23T00:00:00+00:00", '
        '"resume": false}',
        f'{{"v": 1, "inbox": "{SENDER}", "after": "2026-10-23T00:00:00", "resume": false}}',
        f'{{"v": 1, "inbox": "{SENDER}", "after": "2026-10-25T08:00:00+00:00", "resume": false}}',
    ],
)
def test_bad_or_foreign_cursor_is_ignored(gcfg: GuardrailsConfig, cursor: str) -> None:
    store, (ceo, _) = setup()
    state = InMemoryStateStore()
    state.put("inbox_cursor", cursor)
    inbox = CappedInbox(big_inbox(), cap=100)
    report = stateful(store, gcfg, inbox, state).sync()
    assert inbox.afters == [SENT_AT - timedelta(minutes=5)]  # scanned from the earliest send
    assert report.suppressed == 1
    assert store.is_suppressed(email="ada0@example.com", founder_id=ceo)


def test_agentmail_lists_oldest_first() -> None:
    page1 = {"messages": [{"message_id": "m1"}], "next_page_token": "p2"}
    rec = Recorder(httpx.Response(200, json=page1), httpx.Response(200, json={"messages": []}))
    m = AgentMailMailer("k", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    m.list_messages(after=SENT_AT)
    for req in rec.requests:
        assert req.url.params["ascending"] == "true"
        assert req.url.params["after"].startswith("2026-10-21T08:00:00")
    assert rec.requests[1].url.params["page_token"] == "p2"


def test_agentmail_get_message_reads_body_type_and_references() -> None:
    data = {"message_id": "<m1@x>", "text": "full body", "extracted_text": "new text",
            "references": ["<s1@x>", 7],
            "headers": {"Content-Type": "multipart/report"}}  # fmt: skip
    rec = Recorder(httpx.Response(200, json=data), httpx.Response(200, json={"text": "only"}))
    m = AgentMailMailer("k", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    body = m.get_message("<m1@x>")
    assert (body.text, body.full_text, body.content_type, body.references) == (
        "new text", "full body", "multipart/report", ("<s1@x>",))  # fmt: skip
    assert rec.requests[0].url.raw_path.endswith(b"/messages/%3Cm1%40x%3E")
    only = m.get_message("m2")
    assert (only.text, only.full_text) == ("only", "only")


# ---------- webhook path: Tracker.ingest / ingest_bounce (same rules as sync) ----------


def _body(text: str) -> InboxMessageBody:
    return InboxMessageBody(text=text, content_type="text/plain", references=())


def _suppressed_everywhere(store: InMemoryStore, fid: str) -> bool:
    f = store.get_founder(fid)
    kw = {"email": None, "founder_id": None}
    return (
        store.is_suppressed(email=f.email, founder_id=None)
        and store.is_suppressed(**kw, linkedin_url=f.linkedin_url)
        and store.is_suppressed(**kw, x_handle=f.x_handle)
    )


def test_ingest_thread_opt_out_suppresses_every_identity(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    m = msg("in-9", "Ada0 <ada0@example.com>", "x", in_reply_to="sent-0")
    t = tracker(store, gcfg, FakeInbox([])).ingest(m, lambda _: _body("please unsubscribe"))
    assert (t.kind, t.reply_class, t.stop, t.founder_id) == ("reply", "unsubscribe", True, ceo)
    assert t.company_id == store.get_founder(ceo).company_id
    assert _suppressed_everywhere(store, ceo)
    ev = store.list_events(ceo)
    assert [(e.type, e.payload_ref) for e in ev] == [(EventType.REPLY, "in-9")]


def test_ingest_from_only_opt_out_of_claimed_founder(gcfg: GuardrailsConfig) -> None:
    store = InMemoryStore()
    f = store.create_founder(make_founder(id=None))
    assert f.id is not None
    store.create_draft(make_draft(id=None, founder_id=f.id, send_attempt_at=SENT_AT))
    m = msg("in-1", "ada@example.com", "x", subject="hi")
    t = tracker(store, gcfg, FakeInbox([])).ingest(m, lambda _: _body("not interested"))
    assert (t.kind, t.reply_class, t.stop) == ("reply", "not_interested", True)
    assert _suppressed_everywhere(store, f.id)


def test_ingest_repeat_is_seen_and_reapplies_stop(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    tr = tracker(store, gcfg, FakeInbox([]))
    m = msg("in-9", "ada0@example.com", "x", in_reply_to="sent-0")
    tr.ingest(m, lambda _: _body("unsubscribe"))
    store._suppressions.clear()  # a lost suppression row is re-created on the repeat
    t = tr.ingest(m, lambda _: _body("unsubscribe"))
    assert (t.kind, t.reply_class, t.stop) == ("seen", "unsubscribe", True)
    assert _suppressed_everywhere(store, ceo)
    assert len(store.list_events(ceo)) == 1


def test_ingest_own_and_unmatched(gcfg: GuardrailsConfig) -> None:
    store, _ = setup()
    tr = tracker(store, gcfg, FakeInbox([]))
    assert tr.ingest(msg("o", SENDER, "x"), lambda _: _body("x")).kind == "own"
    t = tr.ingest(msg("s", "stranger@example.org", "please unsubscribe"), lambda _: _body("x"))
    assert t.kind == "unmatched"
    assert store.list_suppressions() == []


def test_ingest_quoted_opt_out_does_not_stop(gcfg: GuardrailsConfig) -> None:
    store, _ = setup()
    text = f"Sounds good!\n> {gcfg.compliance.unsubscribe_text}\n> not interested"
    m = msg("in-9", "ada0@example.com", "x", in_reply_to="sent-0")
    t = tracker(store, gcfg, FakeInbox([])).ingest(m, lambda _: _body(text))
    assert (t.kind, t.reply_class, t.stop) == ("reply", "interested", False)
    assert store.list_suppressions() == []


def test_ingest_bounce(gcfg: GuardrailsConfig) -> None:
    store, (ceo, cto) = setup()
    tr = tracker(store, gcfg, FakeInbox([]))
    t = tr.ingest_bounce("ev1", "sent-0", ["Ada0 <ADA0@example.com>"], SENT_AT)
    assert (t.kind, t.founder_id) == ("bounce", ceo)
    assert store.get_founder(ceo).email_status is EmailStatus.INVALID
    assert _suppressed_everywhere(store, ceo)
    ev = store.list_events(ceo)
    assert [(e.type, e.payload_ref) for e in ev] == [(EventType.BOUNCE, "agentmail-event:ev1")]
    assert tr.ingest_bounce("ev1", "sent-0", ["ada0@example.com"]).kind == "seen"
    assert len(store.list_events(ceo)) == 1
    # recipient is not the owner of the cited message: nothing happens
    assert tr.ingest_bounce("ev2", "sent-1", ["other@example.com"]).kind == "unmatched"
    assert store.get_founder(cto).email_status is EmailStatus.VALID
    assert tr.ingest_bounce("ev3", "unknown-id", ["ada1@example.com"]).kind == "unmatched"
    assert store.list_events(cto) == []


def test_agentmail_parse_helpers() -> None:
    from outreach.services.agentmail import has_body, parse_inbox_message, parse_message_body

    assert parse_inbox_message({"message_id": " "}) is None
    m = parse_inbox_message({"message_id": "m1", "from": "a@example.com", "subject": "s",
                             "preview": "p", "in_reply_to": "x", "timestamp": "t",
                             "references": ["r1", 3, ""]})  # fmt: skip
    assert m is not None
    assert (m.sender, m.subject, m.preview, m.in_reply_to, m.references) == (
        "a@example.com", "s", "p", "x", ("r1",))  # fmt: skip
    body = parse_message_body({"extracted_text": "new", "text": "full",
                               "headers": {"CONTENT-TYPE": "text/plain"}})  # fmt: skip
    assert (body.text, body.full_text, body.content_type) == ("new", "full", "text/plain")
    assert has_body({"text": ""})
    assert not has_body({"preview": "p"})
