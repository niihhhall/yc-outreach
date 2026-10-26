"""RecordingStore: the Store every sandbox run uses (factory.build_store wraps it).

Reads pass through. Creates are write-ahead: a pending entry is saved before the inner
create and replaced by the create entry (with the new id) after it; if that write fails or is
interrupted the new record is deleted again. A pending entry left by a crash is resolved or
reported by cleanup. Updates (and
mark_stage) are ledgered BEFORE the inner update (write-ahead), with only the changed fields
and their previous values; updates of records the sandbox created need no entry (cleanup
deletes them). Pasted Airtable rows are ignored (an adopted row could not be restored) and
deletes are refused (only `outreach sandbox cleanup` deletes, through the raw store).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, TypeVar

from outreach.adapters.store import Store
from outreach.domain.enums import RecordKind, Stage
from outreach.domain.models import (
    Company,
    Draft,
    Event,
    Founder,
    Record,
    RunRecord,
    Suppression,
)
from outreach.domain.stages import check_stage_kind, is_done
from outreach.errors import GuardrailError
from outreach.sandbox.ledger import SandboxLedger, Table, changed_fields, pending_match, snapshot

log = logging.getLogger(__name__)

R = TypeVar("R", bound=Record)


class RecordingStore:
    def __init__(self, inner: Store, ledger: SandboxLedger) -> None:
        self._inner = inner
        self._ledger = ledger

    # ---------- write helpers ----------
    def _created(
        self,
        table: Table,
        create: Callable[[], R],
        delete: Callable[[str], None],
        match: dict[str, Any] | None = None,
        *,
        insert: Callable[[], tuple[R, bool]] | None = None,
    ) -> R:
        """Write-ahead create: pending entry, inner create, then the create entry.

        `insert` (instead of `create`) also says whether this call created the row: a row
        another writer created first is returned without a ledger entry, so cleanup never
        deletes it (MARKEYE-82).

        The pending entry stays when the inner create fails or is interrupted (the row may
        exist without an id we know); cleanup resolves it. When the create entry cannot be
        written (any exception, Ctrl+C included) the new row is deleted again and the pending
        entry removed; a KeyboardInterrupt or other BaseException is re-raised as is."""
        try:
            pending = self._ledger.append(op="pending_create", table=table, after=match)
        except Exception as exc:  # nothing was created
            log.error("sandbox_ledger_write_failed", extra={"error": type(exc).__name__})
            raise GuardrailError(("sandbox_ledger_write_failed",)) from exc
        saved, created = insert() if insert is not None else (create(), True)
        if saved.id is None:  # never from a real store; the pending entry stays
            raise GuardrailError(("sandbox_record_without_id",))
        if not created:  # another writer's row: not ours to undo
            self._ledger.remove({pending.seq})
            return saved
        try:
            self._ledger.replace(pending.seq, id=saved.id)
        except BaseException as exc:
            try:
                delete(saved.id)
            except Exception:
                extra = {"table": table, "record_id": saved.id}
                log.error("sandbox_unledgered_record", extra=extra)
            else:
                with contextlib.suppress(Exception):  # left over: cleanup reports it
                    self._ledger.remove({pending.seq})
            if not isinstance(exc, Exception):
                raise
            log.error("sandbox_ledger_write_failed", extra={"error": type(exc).__name__})
            raise GuardrailError(("sandbox_ledger_write_failed",)) from exc
        return saved

    def _updated(
        self, table: Table, rec: R, get: Callable[[str], R], update: Callable[[R], R]
    ) -> R:
        if rec.id is None:
            return update(rec)  # the inner store raises
        with self._ledger.transaction():  # read, ledger entry and Store write in one order
            if not self._ledger.created(table, rec.id):
                old, new = snapshot(get(rec.id)), snapshot(rec)
                fields = changed_fields(old, new)
                if fields:  # write-ahead: no entry, no update
                    self._ledger.append(op="update", table=table, id=rec.id,
                                        before={k: old.get(k) for k in fields},
                                        after={k: new[k] for k in fields})  # fmt: skip
            return update(rec)

    # ---------- companies ----------
    def create_company(self, c: Company) -> Company:
        inner = self._inner
        return self._created("companies", lambda: inner.create_company(c), inner.delete_company)

    def get_company(self, id: str) -> Company:
        return self._inner.get_company(id)

    def find_company_by_yc_url(
        self, yc_url: str, *, exclude_id: str | None = None
    ) -> Company | None:
        return self._inner.find_company_by_yc_url(yc_url, exclude_id=exclude_id)

    def list_companies(self, stage: Stage | None = None) -> list[Company]:
        return self._inner.list_companies(stage)

    def update_company(self, c: Company) -> Company:
        inner = self._inner
        return self._updated("companies", c, inner.get_company, inner.update_company)

    # ---------- founders ----------
    def create_founder(self, f: Founder) -> Founder:
        inner = self._inner
        return self._created("founders", lambda: inner.create_founder(f), inner.delete_founder)

    def get_founder(self, id: str) -> Founder:
        return self._inner.get_founder(id)

    def list_founders(self, company_id: str) -> list[Founder]:
        return self._inner.list_founders(company_id)

    def update_founder(self, f: Founder) -> Founder:
        inner = self._inner
        return self._updated("founders", f, inner.get_founder, inner.update_founder)

    # ---------- drafts ----------
    def create_draft(self, d: Draft) -> Draft:
        inner = self._inner
        return self._created("drafts", lambda: inner.create_draft(d), inner.delete_draft)

    def get_draft(self, id: str) -> Draft:
        return self._inner.get_draft(id)

    def list_drafts(
        self,
        *,
        founder_id: str | None = None,
        approved: bool | None = None,
        sent: bool | None = None,
        sent_since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Draft]:
        return self._inner.list_drafts(founder_id=founder_id, approved=approved, sent=sent,
                                       sent_since=sent_since, limit=limit)  # fmt: skip

    def update_draft(self, d: Draft) -> Draft:
        inner = self._inner
        return self._updated("drafts", d, inner.get_draft, inner.update_draft)

    def find_draft_by_message_id(self, message_id: str) -> Draft | None:
        return self._inner.find_draft_by_message_id(message_id)

    def find_founders_by_email(self, email: str) -> list[Founder]:
        return self._inner.find_founders_by_email(email)

    # ---------- events ----------
    def add_event(self, e: Event) -> Event:
        inner = self._inner
        if e.payload_ref:  # a known row (any founder) is returned untouched: nothing to undo
            existing = inner.find_event_by_payload_ref(e.payload_ref)
            if existing is not None:
                return existing
        return self._created("events", lambda: inner.add_event(e), inner.delete_event,
                             insert=lambda: inner.insert_event(e))  # fmt: skip

    def insert_event(self, e: Event) -> tuple[Event, bool]:
        inner = self._inner
        holder: list[bool] = []

        def insert() -> tuple[Event, bool]:
            saved, created = inner.insert_event(e)
            holder.append(created)
            return saved, created

        saved = self._created("events", lambda: inner.add_event(e), inner.delete_event,
                              insert=insert)  # fmt: skip
        return saved, bool(holder and holder[0])

    def find_event_by_payload_ref(self, payload_ref: str) -> Event | None:
        return self._inner.find_event_by_payload_ref(payload_ref)

    def list_events(self, founder_id: str) -> list[Event]:
        return self._inner.list_events(founder_id)

    # ---------- runs ----------
    def add_run(self, r: RunRecord) -> RunRecord:
        inner = self._inner
        return self._created("runs", lambda: inner.add_run(r), inner.delete_run)

    def list_runs(self, since: datetime) -> list[RunRecord]:
        return self._inner.list_runs(since)

    # ---------- suppressions ----------
    def add_suppression(self, s: Suppression) -> Suppression:
        inner = self._inner
        return self._created("suppressions", lambda: inner.add_suppression(s),
                             inner.delete_suppression, pending_match(s))  # fmt: skip

    def is_suppressed(
        self,
        *,
        email: str | None,
        founder_id: str | None,
        linkedin_url: str | None = None,
        x_handle: str | None = None,
    ) -> bool:
        return self._inner.is_suppressed(email=email, founder_id=founder_id,
                                         linkedin_url=linkedin_url, x_handle=x_handle)  # fmt: skip

    def list_suppressions(self) -> list[Suppression]:
        return self._inner.list_suppressions()

    # ---------- pasted rows: ignored in sandbox ----------
    def list_pasted_companies(self) -> list[tuple[str, str]]:
        return []

    def adopt_pasted_company(self, id: str, c: Company) -> Company:
        raise GuardrailError(("sandbox_no_pasted_rows",))

    # ---------- deletes: only `outreach sandbox cleanup` (raw store) ----------
    def _refuse_delete(self) -> None:
        raise GuardrailError(("sandbox_delete_only_via_cleanup",))

    def delete_company(self, id: str) -> None:
        self._refuse_delete()

    def delete_founder(self, id: str) -> None:
        self._refuse_delete()

    def delete_draft(self, id: str) -> None:
        self._refuse_delete()

    def delete_event(self, id: str) -> None:
        self._refuse_delete()

    def delete_run(self, id: str) -> None:
        self._refuse_delete()

    def delete_suppression(self, id: str) -> None:
        self._refuse_delete()

    # ---------- stages ----------
    def get_stage(self, kind: RecordKind, record_id: str) -> Stage | None:
        return self._inner.get_stage(kind, record_id)

    def mark_stage(self, kind: RecordKind, record_id: str, stage: Stage) -> None:
        check_stage_kind(kind, stage)
        table: Table = "companies" if kind is RecordKind.COMPANY else "founders"
        with self._ledger.transaction():  # read, ledger entry and Store write in one order
            if not self._ledger.created(table, record_id):
                prev = self._inner.get_stage(kind, record_id)
                if not is_done(prev, stage):  # write-ahead
                    self._ledger.append(op="update", table=table, id=record_id,
                                        before={"stage": prev.value if prev else None},
                                        after={"stage": stage.value})  # fmt: skip
            self._inner.mark_stage(kind, record_id, stage)
