"""RecordingStore + SandboxLedger: every sandbox write is ledgered, nothing slips past."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from outreach.domain import EmailStatus, EventType, RecordKind, Stage, SuppressionReason
from outreach.domain.models import Event, Founder, Suppression
from outreach.domain.sandbox import LEDGER_KEY
from outreach.errors import GuardrailError, StateError
from outreach.sandbox.ledger import LedgerEntry, SandboxLedger, file_mutex
from outreach.sandbox.recording import RecordingStore
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore
from outreach.services.statefile import FileStateStore
from tests.conftest import make_company, make_draft, make_founder
from tests.unit.sandbox_helpers import NOW, recording


def _ops(ledger: SandboxLedger) -> list[tuple[str, str]]:
    return [(e.op, e.table) for e in ledger.entries()]


def test_create_company_founder_draft_event_suppression_are_ledgered() -> None:
    store, raw, ledger, _ = recording()
    c = store.create_company(make_company())
    f = store.create_founder(make_founder(id=None, company_id=c.id))
    d = store.create_draft(make_draft(id=None, founder_id=f.id))
    e = store.add_event(Event(founder_id=f.id, type=EventType.REPLY, at=NOW))
    s = store.add_suppression(Suppression(founder_id=f.id, reason=SuppressionReason.MANUAL,
                                          at=NOW))  # fmt: skip
    entries = ledger.entries()
    assert [(x.op, x.table, x.id) for x in entries] == [
        ("create", "companies", c.id), ("create", "founders", f.id), ("create", "drafts", d.id),
        ("create", "events", e.id), ("create", "suppressions", s.id),
    ]  # fmt: skip
    assert [x.seq for x in entries] == [1, 2, 3, 4, 5]
    assert raw.get_draft(d.id or "") == d


def _real(raw: InMemoryStore) -> tuple[str, str, str]:
    """A company, founder and draft that existed before the sandbox (not ledgered)."""
    c = raw.create_company(make_company())
    f = raw.create_founder(make_founder(id=None, company_id=c.id, stage=Stage.VERIFY))
    d = raw.create_draft(make_draft(id=None, founder_id=f.id))
    assert c.id
    assert f.id
    assert d.id
    return c.id, f.id, d.id


def test_update_records_only_changed_fields_with_previous_values() -> None:
    store, raw, ledger, _ = recording()
    _, fid, _ = _real(raw)
    f = store.get_founder(fid)
    store.update_founder(f.model_copy(update={"email_status": EmailStatus.INVALID,
                                              "stage": Stage.GATE}))  # fmt: skip
    (entry,) = ledger.entries()
    assert (entry.op, entry.table, entry.id) == ("update", "founders", fid)
    assert entry.before == {"email_status": "valid", "stage": "verify"}
    assert entry.after == {"email_status": "invalid", "stage": "gate"}
    assert raw.get_founder(fid).stage is Stage.GATE


def test_update_without_change_writes_no_entry() -> None:
    store, raw, ledger, _ = recording()
    _, fid, did = _real(raw)
    store.update_founder(store.get_founder(fid))
    store.update_draft(store.get_draft(did))
    assert ledger.entries() == []


def test_updates_of_sandbox_created_records_need_no_entry() -> None:
    store, _, ledger, _ = recording()
    c = store.create_company(make_company())
    store.update_company(c.model_copy(update={"summary": "x"}))
    store.mark_stage(RecordKind.COMPANY, c.id or "", Stage.RESEARCH)
    assert _ops(ledger) == [("create", "companies")]


def test_mark_stage_ledgered_and_noop_when_done() -> None:
    store, raw, ledger, _ = recording()
    _, fid, _ = _real(raw)
    store.mark_stage(RecordKind.FOUNDER, fid, Stage.SEND)
    store.mark_stage(RecordKind.FOUNDER, fid, Stage.DRAFT)  # already past: no entry
    (entry,) = ledger.entries()
    assert (entry.before, entry.after) == ({"stage": "verify"}, {"stage": "send"})
    assert raw.get_founder(fid).stage is Stage.SEND


class BrokenState(InMemoryStateStore):
    def __init__(self) -> None:
        super().__init__()
        self.fail = False

    def put(self, key: str, value: str) -> None:
        if self.fail:
            raise StateError("disk full")
        super().put(key, value)


def test_update_ledger_failure_stops_the_update() -> None:
    raw = InMemoryStore()
    _, fid, _ = _real(raw)
    state = BrokenState()
    store = RecordingStore(raw, SandboxLedger(state))
    state.fail = True
    with pytest.raises(StateError):
        store.update_founder(raw.get_founder(fid).model_copy(update={"stage": Stage.GATE}))
    with pytest.raises(StateError):
        store.mark_stage(RecordKind.FOUNDER, fid, Stage.SEND)
    assert raw.get_founder(fid).stage is Stage.VERIFY  # write-ahead: nothing changed


def test_create_ledger_failure_deletes_the_record_and_raises() -> None:
    raw = InMemoryStore()
    state = BrokenState()
    store = RecordingStore(raw, SandboxLedger(state))
    state.fail = True
    with pytest.raises(GuardrailError, match="sandbox_ledger_write_failed"):
        store.create_company(make_company())
    s = Suppression(founder_id="recFOUNDER0000001", reason=SuppressionReason.UNSUBSCRIBE,
                    at=NOW)  # fmt: skip
    with pytest.raises(GuardrailError, match="sandbox_ledger_write_failed"):
        store.add_suppression(s)
    assert raw.list_companies() == []
    assert raw.list_suppressions() == []


def test_pasted_rows_ignored_and_adopt_refused() -> None:
    store, raw, _, _ = recording()
    rid = raw.paste_company("ycombinator.com/companies/example-co")
    assert store.list_pasted_companies() == []
    with pytest.raises(GuardrailError, match="sandbox_no_pasted_rows"):
        store.adopt_pasted_company(rid, make_company())
    assert raw.list_pasted_companies() == [(rid, "ycombinator.com/companies/example-co")]


@pytest.mark.parametrize("method", ["delete_company", "delete_founder", "delete_draft",
                                    "delete_event", "delete_suppression"])  # fmt: skip
def test_delete_through_recording_store_refused(method: str) -> None:
    store, raw, _, _ = recording()
    c = raw.create_company(make_company())
    with pytest.raises(GuardrailError, match="sandbox_delete_only_via_cleanup"):
        getattr(store, method)(c.id)
    assert raw.get_company(c.id or "") == c


def test_ledger_seq_increments_across_threads() -> None:
    ledger = SandboxLedger(InMemoryStateStore())

    def work() -> None:
        for _ in range(20):
            ledger.append(op="create", table="events", id="recEVENT000000001")

    threads = [threading.Thread(target=work) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    seqs = [e.seq for e in ledger.entries()]
    assert sorted(seqs) == list(range(1, 101))


@pytest.mark.parametrize("raw_text", ["{not json", '{"v": 2, "entries": []}', "[]",
                                      '{"v": 1, "entries": [{"seq": 0}]}'])  # fmt: skip
def test_corrupt_ledger_fails_closed(raw_text: str) -> None:
    state = InMemoryStateStore()
    state.put("sandbox-ledger", raw_text)
    raw = InMemoryStore()
    _, fid, _ = _real(raw)
    store = RecordingStore(raw, SandboxLedger(state))
    with pytest.raises(StateError):
        store.update_founder(raw.get_founder(fid).model_copy(update={"stage": Stage.GATE}))
    with pytest.raises(StateError):
        SandboxLedger(state).is_empty()
    assert raw.get_founder(fid).stage is Stage.VERIFY
    assert state.get("sandbox-ledger") == raw_text  # never overwritten


def test_ledger_file_is_state_key_sandbox_ledger(tmp_path: Path) -> None:
    ledger = SandboxLedger(FileStateStore(tmp_path / ".state"))
    ledger.append(op="create", table="founders", id="recFOUNDER0000001")
    data = json.loads((tmp_path / ".state" / "sandbox-ledger.json").read_text("utf-8"))
    assert data["v"] == 1
    assert data["entries"][0]["id"] == "recFOUNDER0000001"


@pytest.mark.parametrize(
    "kw",
    [{"op": "update", "table": "events", "before": {"a": 1}, "after": {"a": 2}},
     {"op": "update", "table": "founders", "before": {}, "after": {}},
     {"op": "update", "table": "founders", "before": {"a": 1}, "after": {"b": 2}},
     {"op": "create", "table": "founders", "before": {"a": 1}, "after": {"a": 1}},
     {"op": "create", "table": "founders", "id": "rec123"},
     {"op": "create", "table": "people"}],
)  # fmt: skip
def test_ledger_entry_validation(kw: dict[str, Any]) -> None:
    ledger = SandboxLedger(InMemoryStateStore())
    args = {"id": "recFOUNDER0000001", **kw}
    with pytest.raises(StateError, match="bad sandbox ledger entry"):
        ledger.append(**args)
    assert ledger.entries() == []
    with pytest.raises(ValueError, match="validation error"):  # the model itself refuses too
        LedgerEntry(seq=1, at=NOW, **args)


def test_ledger_holds_no_free_text(gcfg: Any) -> None:
    """A full sandbox send + unsubscribe reply on a real founder: the ledger holds ids,
    table names and changed field values, never the body, reply text, emails or hashes."""
    from tests.unit.sandbox_helpers import sandbox_sender
    from tests.unit.test_send import setup
    from tests.unit.test_track import FakeInbox, msg

    raw = InMemoryStore()
    _, (did,) = setup(gcfg, store=raw)
    store, _, _ledger, state = recording(raw)
    assert sandbox_sender(store, gcfg).run().sent == [did]
    sent = raw.get_draft(did)
    from outreach.actions.track import Tracker

    reply = "please unsubscribe me, secret words here"
    inbox = FakeInbox([msg("in-1", "founder@sandbox.example.com", reply,
                           in_reply_to=sent.message_id)])  # fmt: skip
    Tracker(store, inbox, gcfg, sender_address="tester@agentmail.to", now=lambda: NOW).sync()
    text = state.get("sandbox-ledger") or ""
    assert "suppressions" in text
    for forbidden in ("secret words", "Hi Ada", "ada0@example.com", "sha256", "SANDBOX:"):
        assert forbidden not in text


# ---------- write-ahead creates (review B2) ----------


class LateCrash(InMemoryStore):
    """The Airtable create went through, then the process was interrupted (Ctrl+C) before
    the store call returned: the caller never sees the new id."""

    def add_suppression(self, s: Suppression) -> Suppression:
        super().add_suppression(s)
        raise KeyboardInterrupt

    def create_company(self, c: Any) -> Any:
        super().create_company(c)
        raise KeyboardInterrupt


def test_create_writes_pending_entry_before_the_inner_create() -> None:
    raw = InMemoryStore()
    ledger = SandboxLedger(InMemoryStateStore())
    seen: list[list[str]] = []

    class Spy(InMemoryStore):
        def create_company(self, c: Any) -> Any:
            seen.append([e.op for e in ledger.entries()])
            return raw.create_company(c)

    store = RecordingStore(Spy(), ledger)
    c = store.create_company(make_company())
    assert seen == [["pending_create"]]  # on disk before Airtable is called
    (entry,) = ledger.entries()
    assert (entry.op, entry.table, entry.id) == ("create", "companies", c.id)


def test_pending_suppression_entry_holds_match_keys_only() -> None:
    raw = LateCrash()
    store, _, ledger, state = recording(raw)
    s = Suppression(founder_id="recFOUNDER0000001", reason=SuppressionReason.UNSUBSCRIBE,
                    email_sha256="a" * 64, at=NOW)  # fmt: skip
    with pytest.raises(KeyboardInterrupt):
        store.add_suppression(s)
    (entry,) = ledger.entries()
    assert (entry.op, entry.table, entry.id) == ("pending_create", "suppressions", None)
    assert entry.after == {"founder_id": "recFOUNDER0000001", "reason": "unsubscribe",
                           "at": "2026-10-21T08:00:00.000Z"}  # fmt: skip
    assert "a" * 64 not in (state.get("sandbox-ledger") or "")
    assert len(raw.list_suppressions()) == 1  # created, but unknown to the caller


class InterruptingLedger(SandboxLedger):
    """Ctrl+C right after the inner create, while the create entry is being written."""

    def replace(self, seq: int, *, id: str) -> Any:
        raise KeyboardInterrupt


@pytest.mark.parametrize("kind", ["company", "suppression"])
def test_keyboard_interrupt_between_create_and_ledger_rolls_back(kind: str) -> None:
    raw = InMemoryStore()
    ledger = InterruptingLedger(InMemoryStateStore())
    store = RecordingStore(raw, ledger)
    s = Suppression(founder_id="recFOUNDER0000001", reason=SuppressionReason.UNSUBSCRIBE,
                    at=NOW)  # fmt: skip
    create = (lambda: store.create_company(make_company())) if kind == "company" else (
        lambda: store.add_suppression(s))  # fmt: skip
    with pytest.raises(KeyboardInterrupt):  # re-raised, not swallowed
        create()
    assert raw.list_companies() == []
    assert raw.list_suppressions() == []
    assert ledger.entries() == []  # rolled back: nothing left to undo


def test_inner_create_failure_keeps_pending_entry() -> None:
    """A failed create may still have reached Airtable (timeout): the entry stays."""

    class Down(InMemoryStore):
        def create_company(self, c: Any) -> Any:
            raise StateError("timeout")

    store, _, ledger, _ = recording(Down())
    with pytest.raises(StateError):
        store.create_company(make_company())
    assert [e.op for e in ledger.entries()] == ["pending_create"]
    assert not ledger.is_empty()  # sandbox OFF send stays refused until cleanup


def test_counts_include_pending_entries() -> None:
    ledger = SandboxLedger(InMemoryStateStore())
    ledger.append(op="pending_create", table="suppressions",
                  after={"founder_id": None, "reason": "bounce", "at": "x"})  # fmt: skip
    assert ledger.counts()["suppressions"] == {"created": 0, "updated": 0, "pending": 1}


@pytest.mark.parametrize(
    "kw",
    [{"op": "pending_create", "table": "founders", "id": "recFOUNDER0000001"},
     {"op": "pending_create", "table": "founders", "before": {"a": 1}},
     {"op": "pending_create", "table": "suppressions", "after": {"email_sha256": "x"}},
     {"op": "create", "table": "founders"}],
)  # fmt: skip
def test_pending_entry_validation(kw: dict[str, Any]) -> None:
    ledger = SandboxLedger(InMemoryStateStore())
    with pytest.raises(StateError, match="bad sandbox ledger entry"):
        ledger.append(**kw)
    assert ledger.entries() == []


def test_recording_serializes_ledger_append_and_store_write() -> None:
    """A second update of the same record waits for the first one's store write, so the
    ledger order is the write order (no false conflicts in cleanup)."""
    entered, release = threading.Event(), threading.Event()

    class Slow(InMemoryStore):
        calls = 0

        def update_founder(self, f: Founder) -> Founder:
            Slow.calls += 1
            if Slow.calls == 1:
                entered.set()
                release.wait(5)
            return super().update_founder(f)

    store, raw, ledger, state = recording(Slow())
    c = raw.create_company(make_company())
    f = raw.create_founder(make_founder(id=None, company_id=c.id))
    one = f.model_copy(update={"title": "CEO"})
    two = f.model_copy(update={"title": "CTO"})
    a = threading.Thread(target=store.update_founder, args=(one,))
    b = threading.Thread(target=store.update_founder, args=(two,))
    a.start()
    assert entered.wait(5)
    b.start()
    time.sleep(0.3)
    # read the stored ledger directly (entries() would wait for the lock A holds)
    stored = json.loads(state.get(LEDGER_KEY) or "{}")
    assert len(stored["entries"]) == 1  # B has not written its entry while A writes
    release.set()
    a.join(5)
    b.join(5)
    first, second = ledger.entries()
    assert first.after == {"title": "CEO"}
    assert second.before == {"title": "CEO"}


def test_created_reads_the_ledger_once_per_transaction() -> None:
    """Review P2: created() inside a transaction does not re-parse the ledger every call."""

    class Counting(InMemoryStateStore):
        gets = 0

        def get(self, key: str) -> str | None:
            Counting.gets += 1
            return super().get(key)

    ledger = SandboxLedger(Counting())
    ledger.append(op="create", table="companies", id="recAAAAAAAAAAAAAA")
    Counting.gets = 0
    with ledger.transaction():
        for _ in range(5):
            assert ledger.created("companies", "recAAAAAAAAAAAAAA")
        ledger.append(op="create", table="founders", id="recBBBBBBBBBBBBBB")
        assert ledger.created("founders", "recBBBBBBBBBBBBBB")
    assert Counting.gets <= 2
    assert ledger.created("founders", "recBBBBBBBBBBBBBB")


def test_sandbox_helpers_do_not_import_test_modules() -> None:
    """Review P2: shared helpers must not reach into another test module's fixtures."""
    src = (Path(__file__).parent / "sandbox_helpers.py").read_text(encoding="utf-8")
    assert "tests.unit.test_" not in src


# ---------- the cross-process lock (review: stale-lock races) ----------


def test_file_mutex_is_exclusive_and_releases_on_exit(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock"
    hold = file_mutex(lock, timeout_s=0.2)
    with hold():
        started = time.monotonic()
        with pytest.raises(StateError, match="lock busy"), hold():
            pass
        assert time.monotonic() - started < 5
    with hold():  # free again after the first holder left
        pass
    assert lock.exists()  # the file stays; only its OS lock changes hands


def test_file_mutex_has_no_stale_lock_logic_and_waits_out_airtable_retries() -> None:
    """Review P1s: nothing is broken or deleted by timeout, and a writer that waits behind an
    Airtable write retrying on rate limits (~90 s) does not give up."""
    import inspect

    params = inspect.signature(file_mutex).parameters
    assert "stale_s" not in params
    assert params["timeout_s"].default >= 180.0


def test_file_mutex_is_released_when_the_holder_process_dies(tmp_path: Path) -> None:
    """A crashed or killed run never leaves a lock behind that blocks later runs."""
    import subprocess
    import sys

    lock = tmp_path / "x.lock"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time\n"
            "from pathlib import Path\n"
            "from outreach.sandbox.ledger import file_mutex\n"
            "with file_mutex(Path(sys.argv[1]))():\n"
            "    print('locked', flush=True)\n"
            "    time.sleep(120)\n",
            str(lock),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(StateError, match="lock busy"), file_mutex(lock, timeout_s=0.2)():
            pass  # the live holder blocks us
    finally:
        child.kill()
        child.wait(timeout=30)
        if child.stdout:
            child.stdout.close()
    with file_mutex(lock, timeout_s=10.0)():  # the dead holder's lock is gone
        pass
