"""In-memory Store for tests and `store: memory` dry runs. Returns deep copies."""

from __future__ import annotations

import threading
import uuid
from datetime import datetime
from typing import TypeVar

from outreach.adapters.store import MAX_MESSAGE_ID
from outreach.domain.enums import RecordKind, Stage
from outreach.domain.models import (
    Company,
    Draft,
    Event,
    Founder,
    Record,
    RunRecord,
    Suppression,
    matches_suppression,
)
from outreach.domain.stages import check_stage_kind, is_done
from outreach.errors import NotFoundError

R = TypeVar("R", bound=Record)


def new_record_id() -> str:
    return "rec" + uuid.uuid4().hex[:14]


class InMemoryStateStore:
    """StateStore for tests: a dict."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def put(self, key: str, value: str) -> None:
        self.values[key] = value


class InMemoryStore:
    def __init__(self) -> None:
        self._companies: dict[str, Company] = {}
        self._founders: dict[str, Founder] = {}
        self._drafts: dict[str, Draft] = {}
        self._events: dict[str, Event] = {}
        self._suppressions: dict[str, Suppression] = {}
        self._runs: dict[str, RunRecord] = {}
        self._pasted: dict[str, tuple[str, str | None]] = {}  # record id -> (raw yc_url, name)
        self._lock = threading.Lock()

    # ---- generic helpers ----
    def _create(self, table: dict[str, R], rec: R) -> R:
        with self._lock:
            rid = new_record_id()
            stored = rec.model_copy(deep=True, update={"id": rid})
            table[rid] = stored
            return stored.model_copy(deep=True)

    @staticmethod
    def _get(table: dict[str, R], kind: str, id: str) -> R:
        try:
            return table[id].model_copy(deep=True)
        except KeyError:
            raise NotFoundError(f"{kind} {id} not found") from None

    def _update(self, table: dict[str, R], kind: str, rec: R) -> R:
        if rec.id is None:
            raise ValueError(f"{kind} update needs an id")
        with self._lock:
            if rec.id not in table:
                raise NotFoundError(f"{kind} {rec.id} not found")
            table[rec.id] = rec.model_copy(deep=True)
            return rec.model_copy(deep=True)

    def _delete(self, table: dict[str, R], kind: str, id: str) -> None:
        with self._lock:
            if id not in table:
                raise NotFoundError(f"{kind} {id} not found")
            del table[id]

    # ---- deletes (sandbox cleanup) ----
    def delete_company(self, id: str) -> None:
        self._delete(self._companies, "company", id)

    def delete_founder(self, id: str) -> None:
        self._delete(self._founders, "founder", id)

    def delete_draft(self, id: str) -> None:
        self._delete(self._drafts, "draft", id)

    def delete_event(self, id: str) -> None:
        self._delete(self._events, "event", id)

    def delete_suppression(self, id: str) -> None:
        self._delete(self._suppressions, "suppression", id)

    # ---- companies ----
    def create_company(self, c: Company) -> Company:
        return self._create(self._companies, c)

    def get_company(self, id: str) -> Company:
        return self._get(self._companies, "company", id)

    def find_company_by_yc_url(
        self, yc_url: str, *, exclude_id: str | None = None
    ) -> Company | None:
        for c in self._companies.values():
            if c.yc_url == yc_url and c.id != exclude_id:
                return c.model_copy(deep=True)
        # Pasted rows are real records on Airtable too, so they match by their raw url. Like
        # AirtableStore, a half-filled row (no name) is a partial match, never "absent".
        for rid, (raw, name) in self._pasted.items():
            if raw == yc_url and rid != exclude_id:
                slug = yc_url.rsplit("/", 1)[-1]
                return Company(id=rid, name=name or slug, yc_url=yc_url, stage=None)
        return None

    def list_companies(self, stage: Stage | None = None) -> list[Company]:
        return [
            c.model_copy(deep=True)
            for c in self._companies.values()
            if stage is None or c.stage == stage
        ]

    def update_company(self, c: Company) -> Company:
        return self._update(self._companies, "company", c)

    # ---- founders ----
    def create_founder(self, f: Founder) -> Founder:
        return self._create(self._founders, f)

    def get_founder(self, id: str) -> Founder:
        return self._get(self._founders, "founder", id)

    def list_founders(self, company_id: str) -> list[Founder]:
        return [
            f.model_copy(deep=True) for f in self._founders.values() if f.company_id == company_id
        ]

    def update_founder(self, f: Founder) -> Founder:
        return self._update(self._founders, "founder", f)

    # ---- drafts ----
    def create_draft(self, d: Draft) -> Draft:
        return self._create(self._drafts, d)

    def get_draft(self, id: str) -> Draft:
        return self._get(self._drafts, "draft", id)

    def list_drafts(
        self,
        *,
        founder_id: str | None = None,
        approved: bool | None = None,
        sent: bool | None = None,
        sent_since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Draft]:
        out: list[Draft] = []
        for d in self._drafts.values():
            if founder_id is not None and d.founder_id != founder_id:
                continue
            if approved is not None and d.approved != approved:
                continue
            if sent is not None and (d.sent_at is not None) != sent:
                continue
            if sent_since is not None and (d.sent_at is None or d.sent_at <= sent_since):
                continue
            out.append(d.model_copy(deep=True))
        return out if limit is None else out[: max(0, limit)]

    def update_draft(self, d: Draft) -> Draft:
        return self._update(self._drafts, "draft", d)

    def find_draft_by_message_id(self, message_id: str) -> Draft | None:
        if not message_id or len(message_id) > MAX_MESSAGE_ID:  # same rule as AirtableStore
            return None
        for d in self._drafts.values():
            if d.message_id and d.message_id == message_id:
                return d.model_copy(deep=True)
        return None

    def find_founders_by_email(self, email: str) -> list[Founder]:
        key = email.strip().lower()
        if not key:
            return []
        return [f.model_copy(deep=True) for f in self._founders.values()
                if f.email and f.email.strip().lower() == key]  # fmt: skip

    # ---- events ----
    def add_event(self, e: Event) -> Event:
        """Same rule as AirtableStore: one row per payload_ref, a known one is returned
        untouched (MARKEYE-82)."""
        return self.insert_event(e)[0]

    def insert_event(self, e: Event) -> tuple[Event, bool]:
        """(event, True) when this call created the row; a known payload_ref is returned
        untouched with False. Atomic under the store lock."""
        if not e.payload_ref:
            return self._create(self._events, e), True
        with self._lock:
            for existing in self._events.values():
                if existing.payload_ref == e.payload_ref:
                    return existing.model_copy(deep=True), False
            rid = new_record_id()
            stored = e.model_copy(deep=True, update={"id": rid})
            self._events[rid] = stored
            return stored.model_copy(deep=True), True

    def find_event_by_payload_ref(self, payload_ref: str) -> Event | None:
        if not payload_ref:
            return None
        for e in self._events.values():
            if e.payload_ref == payload_ref:
                return e.model_copy(deep=True)
        return None

    def list_events(self, founder_id: str) -> list[Event]:
        return [
            e.model_copy(deep=True) for e in self._events.values() if e.founder_id == founder_id
        ]

    # ---- runs ----
    def add_run(self, r: RunRecord) -> RunRecord:
        return self._create(self._runs, r)

    def list_runs(self, since: datetime) -> list[RunRecord]:
        if since.tzinfo is None:
            raise ValueError("since must be timezone-aware")
        return [r.model_copy(deep=True) for r in self._runs.values() if r.at > since]

    def delete_run(self, id: str) -> None:
        self._delete(self._runs, "run", id)

    # ---- suppressions ----
    def add_suppression(self, s: Suppression) -> Suppression:
        return self._create(self._suppressions, s)

    def is_suppressed(
        self,
        *,
        email: str | None,
        founder_id: str | None,
        linkedin_url: str | None = None,
        x_handle: str | None = None,
    ) -> bool:
        return matches_suppression(
            self._suppressions.values(), email=email, founder_id=founder_id,
            linkedin_url=linkedin_url, x_handle=x_handle,
        )  # fmt: skip

    def list_suppressions(self) -> list[Suppression]:
        return [s.model_copy(deep=True) for s in self._suppressions.values()]

    # ---- pasted rows (operator typed only a URL) ----
    def paste_company(self, raw_yc_url: str, *, name: str | None = None) -> str:
        """Test/dry-run helper: simulate a row with only yc_url (and maybe name) filled in."""
        rid = new_record_id()
        with self._lock:
            self._pasted[rid] = (raw_yc_url, name)
        return rid

    def list_pasted_companies(self) -> list[tuple[str, str]]:
        return [(rid, raw) for rid, (raw, _) in self._pasted.items()]

    def adopt_pasted_company(self, id: str, c: Company) -> Company:
        """Turn a pasted row into a full company record, keeping its record id."""
        with self._lock:
            if id not in self._pasted:
                raise NotFoundError(f"pasted row {id} not found")
            del self._pasted[id]
            stored = c.model_copy(deep=True, update={"id": id})
            self._companies[id] = stored
            return stored.model_copy(deep=True)

    # ---- stages ----
    def get_stage(self, kind: RecordKind, record_id: str) -> Stage | None:
        if kind is RecordKind.COMPANY:
            return self.get_company(record_id).stage
        return self.get_founder(record_id).stage

    def mark_stage(self, kind: RecordKind, record_id: str, stage: Stage) -> None:
        check_stage_kind(kind, stage)
        with self._lock:
            table: dict[str, Company] | dict[str, Founder]
            table = self._companies if kind is RecordKind.COMPANY else self._founders
            rec = table.get(record_id)
            if rec is None:
                raise NotFoundError(f"{kind} {record_id} not found")
            if not is_done(rec.stage, stage):
                rec.stage = stage
