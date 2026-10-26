"""`outreach sandbox cleanup`: undo every ledgered sandbox write, newest first.

- update of a record the sandbox created: skipped (the record is deleted below).
- update: each field whose current value still equals the value the sandbox wrote is put
  back; a field already back is left alone; any other value is a conflict (nothing of that
  entry is restored, the entry is kept, the report is not ok).
- create: the record is deleted; already gone is fine.
- pending create (a crash or a failed create left it): a suppression is found again by
  founder id, reason and `at` (only rows no other entry owns) and deleted; anything else,
  or no match, is an error "unresolved create in <table> since <time>" and the entry is kept.
- a pre-existing draft whose sandbox send was undone but is still `approved` is reported in
  `still_approved` (never changed: the sandbox did not set it) so the operator unticks it.
- any other error keeps the entry and continues. Handled entries leave the ledger one by
  one, so a rerun is idempotent. A dry run makes the same decisions with zero Store writes
  and zero ledger writes.
Only ids listed in the ledger are touched. Output holds table names, ids, field names and
enum values only (never free text, emails or hashes).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any, Literal

from outreach.adapters.store import Store
from outreach.domain.models import Company, Draft, Founder, Record, Suppression
from outreach.errors import NotFoundError, OutreachError
from outreach.sandbox.ledger import LedgerEntry, SandboxLedger, pending_match, snapshot

log = logging.getLogger(__name__)

Kind = Literal["delete", "restore", "gone", "skip", "conflict", "error"]
_SHOWN = 40  # characters of a restored value shown (stage / status / ids)


@dataclass(frozen=True)
class CleanupAction:
    kind: Kind
    table: str
    id: str
    detail: str = ""


@dataclass
class CleanupReport:
    dry_run: bool
    actions: list[CleanupAction] = field(default_factory=list)
    # founder id -> still suppressed after cleanup (by a record the sandbox did not create)
    founders_after: dict[str, bool] = field(default_factory=dict)
    # pre-existing drafts whose sandbox send was undone but that are still approved
    still_approved: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(a.kind in ("conflict", "error") for a in self.actions)

    def count(self, kind: Kind) -> int:
        return sum(1 for a in self.actions if a.kind == kind)


def _show(value: Any) -> str:
    if value is None:
        return "empty"
    if isinstance(value, bool | int | float):
        return str(value)
    if isinstance(value, str) and "@" not in value and "\n" not in value:
        return value[:_SHOWN]
    return "(value)"


def _get(store: Store, table: str, id: str) -> Record:
    if table == "companies":
        return store.get_company(id)
    if table == "founders":
        return store.get_founder(id)
    if table == "drafts":
        return store.get_draft(id)
    raise ValueError(f"no single-record read for {table}")


def _deleter(store: Store, table: str) -> Callable[[str], None]:
    return {"companies": store.delete_company, "founders": store.delete_founder,
            "drafts": store.delete_draft, "events": store.delete_event,
            "suppressions": store.delete_suppression, "runs": store.delete_run}[table]  # fmt: skip


def _updater(store: Store, rec: Record) -> None:
    if isinstance(rec, Company):
        store.update_company(rec)
    elif isinstance(rec, Founder):
        store.update_founder(rec)
    elif isinstance(rec, Draft):
        store.update_draft(rec)
    else:  # pragma: no cover - the ledger refuses updates on other tables
        raise TypeError(type(rec).__name__)


def _describe(s: Suppression | None) -> str:
    if s is None:
        return ""
    return f"reason={s.reason.value} founder={s.founder_id or '-'}"


class _Run:
    def __init__(self, store: Store, ledger: SandboxLedger, dry_run: bool) -> None:
        self.store = store
        self.ledger = ledger
        self.dry_run = dry_run
        self.report = CleanupReport(dry_run=dry_run)
        self.overlay: dict[tuple[str, str], dict[str, Any]] = {}  # values already put back
        self.deleted: set[tuple[str, str]] = set()
        self.founders: set[str] = set()
        self._suppressions: dict[str, Suppression] | None = None

    def act(self, kind: Kind, e: LedgerEntry, detail: str = "", id: str | None = None) -> None:
        self.report.actions.append(CleanupAction(kind, e.table, id or e.id or "-", detail))

    def done(self, e: LedgerEntry) -> None:
        if not self.dry_run:
            self.ledger.remove({e.seq})

    def suppressions(self) -> dict[str, Suppression]:
        if self._suppressions is None:
            self._suppressions = {s.id: s for s in self.store.list_suppressions() if s.id}
        return self._suppressions

    def update(self, e: LedgerEntry, created: Collection[tuple[str, str]]) -> None:
        if e.id is None:  # the entry model requires it
            raise ValueError("ledger entry without a record id")
        if (e.table, e.id) in created:
            self.act("skip", e, "created in sandbox, deleted below")
            self.done(e)
            return
        if e.table == "founders":
            self.founders.add(e.id)
        try:
            current_rec = _get(self.store, e.table, e.id)
        except NotFoundError:
            self.act("gone", e)
            self.done(e)
            return
        current = {**snapshot(current_rec), **self.overlay.get((e.table, e.id), {})}
        restore: dict[str, Any] = {}
        conflicts: list[str] = []
        for name, before in e.before.items():
            now = current.get(name)
            if now == e.after.get(name):
                restore[name] = before
            elif now != before:
                conflicts.append(name)
        if conflicts:
            self.act("conflict", e, "changed since the sandbox: " + ", ".join(sorted(conflicts)))
            return  # entry kept
        if not restore:
            self.act("gone", e, "already restored")
            self.done(e)
            return
        detail = ", ".join(f"{k}: {_show(e.after.get(k))} -> {_show(v)}"
                           for k, v in restore.items())  # fmt: skip
        if not self.dry_run:
            data = {**current_rec.model_dump(mode="json"), **restore}
            _updater(self.store, type(current_rec).model_validate(data))
        self.overlay.setdefault((e.table, e.id), {}).update(restore)
        self.act("restore", e, detail)
        unsent = any(k in restore and restore[k] is None for k in ("sent_at", "send_attempt_at"))
        if (isinstance(current_rec, Draft) and current_rec.approved and unsent
                and e.id not in self.report.still_approved):  # fmt: skip
            self.report.still_approved.append(e.id)
        self.done(e)

    def pending(self, e: LedgerEntry, created: Collection[tuple[str, str]]) -> None:
        unresolved = (
            f"unresolved create in {e.table} since {e.at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
        )
        if e.table != "suppressions" or not e.after:
            self.act("error", e, unresolved)
            return  # kept: the operator checks Airtable by hand
        matches = [(sid, s) for sid, s in self.suppressions().items()
                   if ("suppressions", sid) not in created
                   and pending_match(s) == e.after]  # fmt: skip
        if not matches:
            self.act("error", e, unresolved)
            return  # kept
        for sid, s in matches:
            detail = _describe(s) + " (unfinished create)"
            if s.founder_id:
                self.founders.add(s.founder_id)
            if self.dry_run:
                self.act("delete", e, detail, id=sid)
                continue
            try:
                self.store.delete_suppression(sid)
            except NotFoundError:
                self.act("gone", e, detail, id=sid)
            else:
                self.act("delete", e, detail, id=sid)
            self.deleted.add(("suppressions", sid))
        self.done(e)

    def create(self, e: LedgerEntry) -> None:
        if e.id is None:  # the entry model requires it
            raise ValueError("ledger entry without a record id")
        detail = ""
        if e.table == "suppressions":
            s = self.suppressions().get(e.id)
            detail = _describe(s)
            if s is not None and s.founder_id:
                self.founders.add(s.founder_id)
            if s is None:
                self.act("gone", e)
                self.done(e)
                return
        if self.dry_run:
            if e.table in ("companies", "founders", "drafts"):
                try:
                    _get(self.store, e.table, e.id)
                except NotFoundError:
                    self.act("gone", e)
                    return
            self.act("delete", e, detail)
            return
        try:
            _deleter(self.store, e.table)(e.id)
        except NotFoundError:
            self.act("gone", e, detail)
        else:
            self.act("delete", e, detail)
        self.deleted.add((e.table, e.id))
        self.done(e)


def run_cleanup(store: Store, ledger: SandboxLedger, *, dry_run: bool) -> CleanupReport:
    """Undo the ledger on `store` (the RAW store, never the RecordingStore)."""
    entries = sorted(ledger.entries(), key=lambda e: e.seq, reverse=True)
    created = {(e.table, e.id) for e in entries if e.op == "create" and e.id is not None}
    run = _Run(store, ledger, dry_run)
    for e in entries:
        try:
            if e.op == "update":
                run.update(e, created)
            elif e.op == "pending_create":
                run.pending(e, created)
            else:
                run.create(e)
        except (OutreachError, ValueError) as exc:  # ValueError: a bad id or record
            log.error("sandbox_cleanup_error", extra={"table": e.table, "record_id": e.id or "-",
                                                      "error": type(exc).__name__})  # fmt: skip
            run.act("error", e, type(exc).__name__)
    if not dry_run:
        for fid in sorted(run.founders):
            if ("founders", fid) in run.deleted:
                continue
            try:
                f = store.get_founder(fid)
            except NotFoundError:
                continue
            run.report.founders_after[fid] = store.is_suppressed(
                email=f.email, founder_id=f.id, linkedin_url=f.linkedin_url, x_handle=f.x_handle
            )
    return run.report
