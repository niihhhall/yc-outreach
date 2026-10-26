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
