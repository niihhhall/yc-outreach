"""sandbox/cleanup.py: deletes exactly what the sandbox created and restores exactly what
it changed, including a sandbox "unsubscribe" reply that suppressed a real founder."""

from __future__ import annotations

from typing import Any

import pytest

from outreach.actions.track import Tracker
from outreach.config import GuardrailsConfig
from outreach.domain import EmailStatus, EventType, RecordKind, Stage, SuppressionReason
from outreach.domain.models import Event, Suppression, suppression_for
from outreach.errors import VendorError
from outreach.sandbox.cleanup import run_cleanup
from outreach.sandbox.ledger import SandboxLedger
from outreach.sandbox.recording import RecordingStore
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore
from tests.conftest import make_company, make_draft, make_founder
from tests.unit.sandbox_helpers import AM_INBOX, TARGET, recording, sandbox_sender
from tests.unit.test_send import NOW, setup
from tests.unit.test_track import FakeInbox, msg


def _kinds(report: Any) -> list[tuple[str, str, str]]:
    return [(a.kind, a.table, a.id) for a in report.actions]


def _flow(gcfg: GuardrailsConfig, reply: Any) -> tuple[InMemoryStore, SandboxLedger, str, str,
                                                        str]:  # fmt: skip
    """A real founder + approved draft, then a sandbox send and a sandbox reply."""
    raw = InMemoryStore()
    _, (did,) = setup(gcfg, store=raw)
    fid = raw.get_draft(did).founder_id
    other = raw.add_suppression(Suppression(founder_id="recSOMEONE0000001",
                                            reason=SuppressionReason.MANUAL, at=NOW))  # fmt: skip
    assert other.id is not None
    store, _, ledger, _ = recording(raw)
    assert sandbox_sender(store, gcfg).run().sent == [did]
    sent = raw.get_draft(did)
    inbox = FakeInbox([reply(sent.message_id)])
    Tracker(store, inbox, gcfg, sender_address=AM_INBOX, now=lambda: NOW).sync()
    return raw, ledger, did, fid, other.id


def _unsubscribe(mid: str | None) -> Any:
    return msg("in-1", f"Sandbox <{TARGET}>", "please unsubscribe me", in_reply_to=mid)


def _bounce(mid: str | None) -> Any:
    return msg("in-9", "Mail Delivery Subsystem <mailer-daemon@example.net>",
               "Address not found: ada0@example.com", subject="Delivery Status Notification",
               in_reply_to=mid)  # fmt: skip


def _suppressed(raw: InMemoryStore, fid: str) -> bool:
    f = raw.get_founder(fid)
    return raw.is_suppressed(email=f.email, founder_id=f.id, linkedin_url=f.linkedin_url,
                             x_handle=f.x_handle)  # fmt: skip


def test_cleanup_unsubscribe_reply_removes_only_sandbox_suppressions(
    gcfg: GuardrailsConfig,
) -> None:
    raw, ledger, did, fid, other = _flow(gcfg, _unsubscribe)
    assert _suppressed(raw, fid)  # the sandbox reply suppressed the REAL founder
    assert raw.list_events(fid)
    report = run_cleanup(raw, ledger, dry_run=False)
    assert report.ok, report.actions
    assert not _suppressed(raw, fid)
    assert [s.id for s in raw.list_suppressions()] == [other]  # pre-existing one untouched
    assert raw.list_events(fid) == []
    f = raw.get_founder(fid)
    assert (f.stage, f.email_status) == (Stage.GATE, EmailStatus.VALID)
    d = raw.get_draft(did)
    assert (d.sent_at, d.sent_from, d.message_id, d.send_key, d.send_attempt_at) == (
        None, None, None, None, None)  # fmt: skip
    assert d.approved
    assert d.body == make_draft().body
    assert report.founders_after == {fid: False}
    assert ledger.is_empty()
    sup = [a for a in report.actions if a.table == "suppressions"]
    assert [a.kind for a in sup] == ["delete"]
    assert f"reason=unsubscribe founder={fid}" in sup[0].detail


def test_cleanup_bounce_restores_email_status_and_deletes_suppression(
    gcfg: GuardrailsConfig,
) -> None:
    raw, ledger, _, fid, other = _flow(gcfg, _bounce)
    assert raw.get_founder(fid).email_status is EmailStatus.INVALID
    assert _suppressed(raw, fid)
    report = run_cleanup(raw, ledger, dry_run=False)
    assert report.ok
    assert raw.get_founder(fid).email_status is EmailStatus.VALID
    assert not _suppressed(raw, fid)
    assert [s.id for s in raw.list_suppressions()] == [other]


def test_cleanup_reports_remaining_real_suppression(gcfg: GuardrailsConfig) -> None:
    raw, ledger, _, fid, _ = _flow(gcfg, _unsubscribe)
    raw.add_suppression(suppression_for(raw.get_founder(fid), SuppressionReason.MANUAL, NOW))
    report = run_cleanup(raw, ledger, dry_run=False)
    assert report.founders_after == {fid: True}  # a suppression the sandbox did not create


def test_cleanup_deletes_created_records_in_reverse_order() -> None:
    store, raw, ledger, _ = recording()
    c = store.create_company(make_company())
    f = store.create_founder(make_founder(id=None, company_id=c.id))
    d = store.create_draft(make_draft(id=None, founder_id=f.id))
    e = store.add_event(Event(founder_id=f.id, type=EventType.REPLY, at=NOW))
    s = store.add_suppression(Suppression(founder_id=f.id, reason=SuppressionReason.UNSUBSCRIBE,
                                          at=NOW))  # fmt: skip
    report = run_cleanup(raw, ledger, dry_run=False)
    assert _kinds(report) == [("delete", "suppressions", s.id), ("delete", "events", e.id),
                              ("delete", "drafts", d.id), ("delete", "founders", f.id),
                              ("delete", "companies", c.id)]  # fmt: skip
    assert raw.list_companies() == []
    assert raw.list_drafts() == []
    assert raw.list_suppressions() == []
    assert raw.list_events(f.id or "") == []


def _real_founder(raw: InMemoryStore) -> str:
    c = raw.create_company(make_company())
    f = raw.create_founder(make_founder(id=None, company_id=c.id, stage=Stage.VERIFY))
    assert f.id
    return f.id


def test_cleanup_restores_modified_fields_and_chains() -> None:
    store, raw, ledger, _ = recording()
    fid = _real_founder(raw)
    store.mark_stage(RecordKind.FOUNDER, fid, Stage.DRAFT)
    store.mark_stage(RecordKind.FOUNDER, fid, Stage.GATE)
    f = store.get_founder(fid)
    store.update_founder(f.model_copy(update={"email_status": EmailStatus.INVALID,
                                              "title": "CEO"}))  # fmt: skip
    report = run_cleanup(raw, ledger, dry_run=False)
    assert report.ok
    f = raw.get_founder(fid)
    assert (f.stage, f.email_status, f.title) == (Stage.VERIFY, EmailStatus.VALID,
                                                  "Founder & CEO")  # fmt: skip
    assert [a.kind for a in report.actions] == ["restore", "restore", "restore"]
    assert "stage: draft -> verify" in report.actions[-1].detail


def test_cleanup_skips_updates_of_records_created_in_sandbox() -> None:
    raw = InMemoryStore()
    ledger = SandboxLedger(InMemoryStateStore())
    c = raw.create_company(make_company())
    assert c.id
    ledger.append(op="create", table="companies", id=c.id)
    ledger.append(op="update", table="companies", id=c.id, before={"summary": None},
                  after={"summary": "x"})  # fmt: skip
    report = run_cleanup(raw, ledger, dry_run=False)
    assert _kinds(report) == [("skip", "companies", c.id), ("delete", "companies", c.id)]
    assert ledger.is_empty()


def test_cleanup_conflict_kept_and_reported() -> None:
    store, raw, ledger, _ = recording()
    fid = _real_founder(raw)
    store.mark_stage(RecordKind.FOUNDER, fid, Stage.GATE)
    raw.mark_stage(RecordKind.FOUNDER, fid, Stage.SEND)  # changed by hand after the sandbox
    report = run_cleanup(raw, ledger, dry_run=False)
    assert not report.ok
    assert [a.kind for a in report.actions] == ["conflict"]
    assert "stage" in report.actions[0].detail
    assert raw.get_founder(fid).stage is Stage.SEND  # never overwritten
    assert len(ledger.entries()) == 1  # kept for the operator


def test_cleanup_is_idempotent(gcfg: GuardrailsConfig) -> None:
    raw, ledger, *_ = _flow(gcfg, _unsubscribe)
    assert run_cleanup(raw, ledger, dry_run=False).ok
    again = run_cleanup(raw, ledger, dry_run=False)
    assert again.actions == []
    assert again.ok


class FailingDeletes(InMemoryStore):
    def delete_event(self, id: str) -> None:
        raise VendorError("airtable", 503, "down", retryable=True)


def test_cleanup_error_keeps_entry_and_continues() -> None:
    raw = FailingDeletes()
    store = RecordingStore(raw, SandboxLedger(InMemoryStateStore()))
    ledger = store._ledger
    c = store.create_company(make_company())
    e = store.add_event(Event(founder_id=None, type=EventType.REPLY, at=NOW))
    report = run_cleanup(raw, ledger, dry_run=False)
    assert not report.ok
    assert _kinds(report) == [("error", "events", e.id), ("delete", "companies", c.id)]
    assert [(x.op, x.table) for x in ledger.entries()] == [("create", "events")]


def test_cleanup_gone_record_is_ok() -> None:
    store, raw, ledger, _ = recording()
    c = store.create_company(make_company())
    fid = _real_founder(raw)
    store.mark_stage(RecordKind.FOUNDER, fid, Stage.GATE)
    raw.delete_company(c.id or "")
    raw.delete_founder(fid)
    report = run_cleanup(raw, ledger, dry_run=False)
    assert report.ok
    assert [a.kind for a in report.actions] == ["gone", "gone"]
    assert ledger.is_empty()


def test_cleanup_ledger_empty_afterwards(gcfg: GuardrailsConfig) -> None:
    raw, ledger, *_ = _flow(gcfg, _bounce)
    assert not ledger.is_empty()
    run_cleanup(raw, ledger, dry_run=False)
    assert ledger.is_empty()


class CountingStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.writes = 0
        self.counting = False

    def _count(self) -> None:
        if self.counting:
            self.writes += 1

    def update_company(self, c: Any) -> Any:
        self._count()
        return super().update_company(c)

    def update_founder(self, f: Any) -> Any:
        self._count()
        return super().update_founder(f)

    def update_draft(self, d: Any) -> Any:
        self._count()
        return super().update_draft(d)

    def mark_stage(self, kind: Any, record_id: str, stage: Any) -> None:
        self._count()
        super().mark_stage(kind, record_id, stage)

    def delete_company(self, id: str) -> None:
        self._count()
        super().delete_company(id)

    def delete_founder(self, id: str) -> None:
        self._count()
        super().delete_founder(id)

    def delete_draft(self, id: str) -> None:
        self._count()
        super().delete_draft(id)

    def delete_event(self, id: str) -> None:
        self._count()
        super().delete_event(id)

    def delete_suppression(self, id: str) -> None:
        self._count()
        super().delete_suppression(id)


def _counting_flow(gcfg: GuardrailsConfig) -> tuple[CountingStore, SandboxLedger,
                                                     InMemoryStateStore]:  # fmt: skip
    raw = CountingStore()
    _, (did,) = setup(gcfg, store=raw)
    state = InMemoryStateStore()
    ledger = SandboxLedger(state)
    store = RecordingStore(raw, ledger)
    created = store.create_company(make_company(yc_url="https://www.ycombinator.com/companies/sbx"))
    assert created.id
    store.mark_stage(RecordKind.COMPANY, created.id, Stage.RESEARCH)
    assert sandbox_sender(store, gcfg).run().sent == [did]
    mid = raw.get_draft(did).message_id
    Tracker(store, FakeInbox([_unsubscribe(mid)]), gcfg, sender_address=AM_INBOX,
            now=lambda: NOW).sync()  # fmt: skip
    raw.counting = True
    return raw, ledger, state


def test_cleanup_dry_run_makes_no_store_writes(gcfg: GuardrailsConfig) -> None:
    raw, ledger, _ = _counting_flow(gcfg)
    report = run_cleanup(raw, ledger, dry_run=True)
    assert report.dry_run
    assert raw.writes == 0
    assert report.founders_after == {}


def test_cleanup_dry_run_leaves_ledger_file_bytes_identical(gcfg: GuardrailsConfig) -> None:
    raw, ledger, state = _counting_flow(gcfg)
    before = state.get("sandbox-ledger")
    run_cleanup(raw, ledger, dry_run=True)
    assert state.get("sandbox-ledger") == before


def test_cleanup_dry_run_reports_same_actions_as_real_run(gcfg: GuardrailsConfig) -> None:
    raw, ledger, _ = _counting_flow(gcfg)
    dry = run_cleanup(raw, ledger, dry_run=True)
    real = run_cleanup(raw, ledger, dry_run=False)
    assert _kinds(dry) == _kinds(real)
    assert [a.detail for a in dry.actions] == [a.detail for a in real.actions]
    assert real.ok
    assert raw.writes > 0


@pytest.mark.parametrize("reply", [_unsubscribe, _bounce])
def test_cleanup_output_has_no_email_or_hash(gcfg: GuardrailsConfig, reply: Any) -> None:
    raw, ledger, *_ = _flow(gcfg, reply)
    report = run_cleanup(raw, ledger, dry_run=False)
    text = " ".join(f"{a.kind} {a.table} {a.id} {a.detail}" for a in report.actions)
    assert "@" not in text
    assert "sha" not in text


# ---------- unfinished creates (review B2) ----------


class CrashAfterCreate(InMemoryStore):
    """Ctrl+C during the Airtable call, after the row was created: no id came back."""

    crash = True

    def add_suppression(self, s: Suppression) -> Suppression:
        saved = super().add_suppression(s)
        if self.crash:
            raise KeyboardInterrupt
        return saved

    def create_company(self, c: Any) -> Any:
        saved = super().create_company(c)
        if self.crash:
            raise KeyboardInterrupt
        return saved


def test_cleanup_resolves_pending_suppression_left_by_a_crash(gcfg: GuardrailsConfig) -> None:
    """The critical case: Ctrl+C while the sandbox suppresses a REAL founder."""
    raw = CrashAfterCreate()
    raw.crash = False
    _, (did,) = setup(gcfg, store=raw)
    fid = raw.get_draft(did).founder_id
    other = raw.add_suppression(Suppression(founder_id=fid, reason=SuppressionReason.MANUAL,
                                            at=NOW))  # fmt: skip
    raw.crash = True
    store, _, ledger, _ = recording(raw)
    with pytest.raises(KeyboardInterrupt):
        store.add_suppression(suppression_for(raw.get_founder(fid),
                                              SuppressionReason.UNSUBSCRIBE, NOW))  # fmt: skip
    leaked = [s for s in raw.list_suppressions() if s.id != other.id]
    assert len(leaked) == 1
    assert [e.op for e in ledger.entries()] == ["pending_create"]
    dry = run_cleanup(raw, ledger, dry_run=True)
    assert _kinds(dry) == [("delete", "suppressions", leaked[0].id)]
    assert len(raw.list_suppressions()) == 2  # dry run changed nothing
    report = run_cleanup(raw, ledger, dry_run=False)
    assert report.ok, report.actions
    assert _kinds(report) == [("delete", "suppressions", leaked[0].id)]
    assert f"reason=unsubscribe founder={fid}" in report.actions[0].detail
    assert [s.id for s in raw.list_suppressions()] == [other.id]  # same founder, kept
    assert ledger.is_empty()


def test_cleanup_reports_pending_suppression_without_match() -> None:
    raw = InMemoryStore()
    ledger = SandboxLedger(InMemoryStateStore())
    ledger.append(op="pending_create", table="suppressions",
                  after={"founder_id": "recFOUNDER0000001", "reason": "unsubscribe",
                         "at": "2026-10-21T08:00:00.000Z"})  # fmt: skip
    raw.add_suppression(Suppression(founder_id="recFOUNDER0000001",
                                    reason=SuppressionReason.MANUAL, at=NOW))  # fmt: skip
    report = run_cleanup(raw, ledger, dry_run=False)
    assert not report.ok
    (action,) = report.actions
    assert action.kind == "error"
    assert "unresolved create in suppressions since" in action.detail
    assert len(raw.list_suppressions()) == 1  # a real one with another reason: untouched
    assert len(ledger.entries()) == 1  # kept


def test_cleanup_reports_pending_create_of_other_tables() -> None:
    raw = CrashAfterCreate()
    store, _, ledger, _ = recording(raw)
    with pytest.raises(KeyboardInterrupt):
        store.create_company(make_company())
    report = run_cleanup(raw, ledger, dry_run=False)
    assert not report.ok
    assert [(a.kind, a.table) for a in report.actions] == [("error", "companies")]
    assert "unresolved create in companies since" in report.actions[0].detail
    assert len(ledger.entries()) == 1


def test_cleanup_flags_drafts_still_approved_after_unsend(gcfg: GuardrailsConfig) -> None:
    """Review minor: a pre-existing approved draft the sandbox sent is still approved after
    cleanup; it is reported (never changed), so the operator unticks it."""
    raw, ledger, did, _, _ = _flow(gcfg, _unsubscribe)
    report = run_cleanup(raw, ledger, dry_run=False)
    assert report.still_approved == [did]
    assert raw.get_draft(did).approved  # cleanup never touches a field the sandbox did not set
    dry_raw, dry_ledger, dry_did, _, _ = _flow(gcfg, _unsubscribe)
    assert run_cleanup(dry_raw, dry_ledger, dry_run=True).still_approved == [dry_did]
