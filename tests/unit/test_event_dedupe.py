"""MARKEYE-82 item 1: the same inbox message never becomes two event rows."""

from __future__ import annotations

import threading
from datetime import UTC, datetime

from outreach.domain import Event, EventType
from outreach.sandbox.ledger import SandboxLedger
from outreach.sandbox.recording import RecordingStore
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore

AT = datetime(2026, 10, 26, 9, tzinfo=UTC)
FID = "recFOUNDER0000001"


def reply(ref: str | None = "<m1@example.com>") -> Event:
    return Event(founder_id=FID, type=EventType.REPLY, reply_class="interested",
                 payload_ref=ref, at=AT)  # fmt: skip


def test_memory_store_returns_the_existing_event_for_a_payload_ref() -> None:
    store = InMemoryStore()
    first = store.add_event(reply())
    second = store.add_event(reply())
    assert first.id == second.id
    assert len(store.list_events(FID)) == 1


def test_events_without_payload_ref_are_all_kept() -> None:
    store = InMemoryStore()
    store.add_event(reply(None))
    store.add_event(reply(None))
    assert len(store.list_events(FID)) == 2


def test_webhook_and_sync_racing_on_one_reply_store_one_row() -> None:
    store = InMemoryStore()
    start = threading.Barrier(8)

    def add() -> None:
        start.wait()
        store.add_event(reply())

    threads = [threading.Thread(target=add) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(store.list_events(FID)) == 1


def test_sandbox_ledger_records_only_the_first_create() -> None:
    raw = InMemoryStore()
    ledger = SandboxLedger(InMemoryStateStore())
    store = RecordingStore(raw, ledger)
    first = store.add_event(reply())
    second = store.add_event(reply())
    assert first.id == second.id
    assert ledger.counts()["events"]["created"] == 1


# ---------- review round 1 (PR 30) ----------


def test_a_known_payload_ref_returns_the_existing_row_unchanged() -> None:
    """Alex P2 / Macroscope High: a second add never rewrites the first row's fields."""
    store = InMemoryStore()
    first = store.add_event(reply().model_copy(update={"sent_message_id": "<ours@x>"}))
    second = store.add_event(reply().model_copy(update={"reply_class": "not_now"}))
    assert second.id == first.id
    (only,) = store.list_events(FID)
    assert (only.reply_class, only.sent_message_id) == ("interested", "<ours@x>")


def test_find_event_by_payload_ref_is_global() -> None:
    store = InMemoryStore()
    saved = store.add_event(reply())
    assert store.find_event_by_payload_ref("<m1@example.com>") == saved
    assert store.find_event_by_payload_ref("<other@x>") is None
    assert store.find_event_by_payload_ref("") is None


def test_sandbox_never_writes_over_a_pre_existing_event() -> None:
    """Macroscope High / CodeRabbit Major: a real row (made before the sandbox, any founder)
    is returned untouched and nothing is ledgered."""
    raw = InMemoryStore()
    real = raw.add_event(reply().model_copy(update={"founder_id": "recOTHERFOUNDER01"}))
    ledger = SandboxLedger(InMemoryStateStore())
    store = RecordingStore(raw, ledger)
    got = store.add_event(reply().model_copy(update={"reply_class": "not_now"}))
    assert got == real
    assert raw.find_event_by_payload_ref("<m1@example.com>") == real
    assert ledger.entries() == []


# ---------- review round 2 (PR 30): races on a brand-new payload_ref ----------


def test_insert_event_reports_who_created_the_row() -> None:
    store = InMemoryStore()
    first, created = store.insert_event(reply())
    again, created_again = store.insert_event(reply().model_copy(update={"reply_class": "x"}))
    assert (created, created_again) == (True, False)
    assert again == first


def test_sandbox_never_ledgers_a_row_another_writer_created_first() -> None:
    """Macroscope High / CodeRabbit Major: the lookup misses, another writer inserts, the
    sandbox's insert loses: nothing is ledgered, so cleanup cannot delete the real row."""
    raw = InMemoryStore()
    ledger = SandboxLedger(InMemoryStateStore())
    store = RecordingStore(raw, ledger)
    real_insert = raw.insert_event

    def racing_insert(e: Event) -> tuple[Event, bool]:
        real_insert(e.model_copy(update={"founder_id": "recOTHERFOUNDER01"}))  # the other writer
        return real_insert(e)

    raw.find_event_by_payload_ref = lambda _ref: None  # type: ignore[method-assign]  # the miss
    raw.insert_event = racing_insert  # type: ignore[method-assign]
    got = store.add_event(reply())
    assert got.founder_id == "recOTHERFOUNDER01"
    assert ledger.entries() == []


def test_long_payload_refs_are_still_found() -> None:
    """CodeRabbit Minor: inbox message ids have no length limit here."""
    store = InMemoryStore()
    ref = "<" + "a" * 1200 + "@example.com>"
    saved = store.add_event(reply(ref))
    assert store.find_event_by_payload_ref(ref) == saved
