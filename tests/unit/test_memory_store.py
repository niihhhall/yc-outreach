"""Behavioural Store contract, run on InMemoryStore. Airtable parity is covered by tests/live."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from outreach.domain import (
    Channel,
    Event,
    EventType,
    RecordKind,
    Stage,
    SuppressionReason,
    suppression_for,
)
from outreach.errors import NotFoundError
from outreach.services.memory_store import InMemoryStore
from tests.conftest import make_company, make_draft, make_founder

AT = datetime(2026, 10, 21, 8, tzinfo=UTC)


@pytest.fixture
def store() -> InMemoryStore:
    return InMemoryStore()


def test_company_crud(store: InMemoryStore) -> None:
    c = store.create_company(make_company())
    assert c.id is not None
    assert c.id.startswith("rec")
    assert len(c.id) == 17
    assert store.get_company(c.id) == c
    assert store.find_company_by_yc_url(c.yc_url) == c
    assert store.find_company_by_yc_url("https://www.ycombinator.com/companies/none") is None
    c.summary = "Example Co does X for Y."
    store.update_company(c)
    assert store.get_company(c.id).summary == "Example Co does X for Y."


def test_not_found(store: InMemoryStore) -> None:
    with pytest.raises(NotFoundError):
        store.get_company("recMISSING0000000")
    with pytest.raises(NotFoundError):
        store.update_founder(make_founder(id="recMISSING0000000"))


def test_returns_copies(store: InMemoryStore) -> None:
    c = store.create_company(make_company())
    assert c.id is not None
    c.summary = "changed locally"
    assert store.get_company(c.id).summary is None  # no update_* call -> not persisted


def test_list_filters(store: InMemoryStore) -> None:
    c1 = store.create_company(make_company(stage=Stage.INTAKE))
    store.create_company(make_company(yc_url="https://www.ycombinator.com/companies/b"))
    assert [c.id for c in store.list_companies(Stage.INTAKE)] == [c1.id]
    assert len(store.list_companies()) == 2
    assert c1.id is not None
    f = store.create_founder(make_founder(id=None, company_id=c1.id))
    assert store.list_founders(c1.id) == [f]
    assert f.id is not None
    sent = store.create_draft(
        make_draft(id=None, founder_id=f.id, sent_at=AT, sent_from="a@s.example.com")
    )
    unsent = store.create_draft(make_draft(id=None, founder_id=f.id, approved=False))
    assert store.list_drafts(sent=True) == [sent]
    assert store.list_drafts(approved=False) == [unsent]
    assert store.list_drafts(sent_since=AT - timedelta(hours=1)) == [sent]
    assert store.list_drafts(sent_since=AT) == []
    assert len(store.list_drafts(founder_id=f.id)) == 2
    e = store.add_event(Event(founder_id=f.id, type=EventType.ERROR, at=AT))
    assert store.list_events(f.id) == [e]


def test_mark_stage_advance_only(store: InMemoryStore) -> None:
    c = store.create_company(make_company())
    assert c.id is not None
    store.mark_stage(RecordKind.COMPANY, c.id, Stage.BRIEF)
    store.mark_stage(RecordKind.COMPANY, c.id, Stage.INTAKE)  # no regression
    assert store.get_stage(RecordKind.COMPANY, c.id) is Stage.BRIEF
    with pytest.raises(ValueError, match="belongs to"):
        store.mark_stage(RecordKind.COMPANY, c.id, Stage.SEND)


@pytest.mark.parametrize(
    "lookup",
    [
        {"email": "ADA@example.com", "founder_id": None},
        {"email": None, "founder_id": None, "linkedin_url": "linkedin.com/in/ada-example"},
        {"email": None, "founder_id": None, "x_handle": "https://x.com/Ada_Example"},
        {"email": None, "founder_id": "recFOUNDER0000001"},
    ],
)
def test_is_suppressed_by_each_identifier(store: InMemoryStore, lookup: dict[str, str]) -> None:
    store.add_suppression(suppression_for(make_founder(), SuppressionReason.UNSUBSCRIBE, AT))
    assert store.is_suppressed(**lookup) is True


def test_not_suppressed(store: InMemoryStore) -> None:
    store.add_suppression(suppression_for(make_founder(), SuppressionReason.UNSUBSCRIBE, AT))
    assert store.is_suppressed(email="bob@example.com", founder_id="recOTHER000000001") is False
    assert store.is_suppressed(email="not an email", founder_id=None) is False


def test_reingested_founder_still_suppressed(store: InMemoryStore) -> None:
    old = make_founder(email=None, x_handle=None)
    store.add_suppression(suppression_for(old, SuppressionReason.NOT_INTERESTED, AT))
    # retention deleted the founder; it comes back under a new id with only a LinkedIn URL
    new = store.create_founder(make_founder(id=None, email=None, x_handle=None))
    assert new.id != old.id
    assert store.is_suppressed(
        email=new.email, founder_id=new.id, linkedin_url=new.linkedin_url, x_handle=new.x_handle
    )


def test_draft_channel_roundtrip(store: InMemoryStore) -> None:
    d = store.create_draft(make_draft(id=None, channel=Channel.LI_NOTE, subject=None))
    assert d.id is not None
    assert store.get_draft(d.id).channel is Channel.LI_NOTE


def test_find_draft_by_message_id(store: InMemoryStore) -> None:
    f = store.create_founder(make_founder(id=None))
    assert f.id is not None
    store.create_draft(make_draft(id=None, founder_id=f.id))  # no message_id
    sent = store.create_draft(make_draft(id=None, founder_id=f.id, message_id="<m1@x>",
                                         sent_at=AT, sent_from="ada@send.example.com"))  # fmt: skip
    hit = store.find_draft_by_message_id("<m1@x>")
    assert hit is not None
    assert hit.id == sent.id
    assert store.find_draft_by_message_id("<missing@x>") is None
    assert store.find_draft_by_message_id("") is None  # same rule as Airtable (MARKEYE-82)
    assert store.find_draft_by_message_id("x" * 999) is None


def test_find_founders_by_email(store: InMemoryStore) -> None:
    a = store.create_founder(make_founder(id=None, email="ada@example.com"))
    b = store.create_founder(make_founder(id=None, email="ada@example.com", name="Ada Two"))
    store.create_founder(make_founder(id=None, email="bob@example.com"))
    found = {f.id for f in store.find_founders_by_email("  ADA@Example.com ")}
    assert found == {a.id, b.id}
    assert store.find_founders_by_email("nobody@example.com") == []
    assert store.find_founders_by_email("  ") == []
