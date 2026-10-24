"""Sandbox ledger: every record the sandbox created or changed, in the StateStore
(`.state/sandbox-ledger.json`, git-ignored). `outreach sandbox cleanup` undoes it.

Entries hold table names, record ids and, for updates, only the changed field values
(before and after). Creates are write-ahead: a `pending_create` entry (table, time and, for
suppressions, the founder id, reason and `at` used to find the row again) is saved BEFORE the
Store create and replaced by a `create` entry with the new id after it. A pending entry left
behind (crash, Ctrl+C, a create that failed after reaching Airtable) keeps the ledger not
clean until cleanup resolves it. A missing ledger is empty; an unreadable or invalid one raises
StateError (fail closed: the Store write does not happen).
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from outreach.adapters.state import StateStore
from outreach.domain.models import Record
from outreach.domain.sandbox import LEDGER_KEY, LEDGER_TABLES, UPDATABLE_TABLES
from outreach.errors import StateError

Table = Literal["companies", "founders", "drafts", "events", "suppressions"]
Op = Literal["create", "update", "pending_create"]
Locker = Callable[[], AbstractContextManager[None]]
RECORD_ID_PATTERN = r"^rec[A-Za-z0-9]{14}$"
LOCK_PATH = Path(".state/sandbox-ledger.lock")
# what a pending suppression create keeps to find the row again (no hashes, no free text)
PENDING_MATCH_KEYS = frozenset({"founder_id", "reason", "at"})
RecordId = Annotated[str, Field(pattern=RECORD_ID_PATTERN)]


class LedgerEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    seq: int = Field(ge=1)
    at: AwareDatetime
    op: Op
    table: Table
    id: RecordId | None = None  # None only for pending_create
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.op == "pending_create":
            if self.id is not None or self.before:
                raise ValueError("a pending create has no id and no previous values")
            if self.after and (
                self.table != "suppressions" or set(self.after) - PENDING_MATCH_KEYS
            ):
                raise ValueError("a pending create keeps only suppression match keys")
            return self
        if self.id is None:
            raise ValueError("a create or update entry needs the record id")
        if self.op == "create":
            if self.before or self.after:
                raise ValueError("a create entry has no field values")
        else:
            if self.table not in UPDATABLE_TABLES:
                raise ValueError(f"{self.table} records are never updated")
            if not self.before or set(self.before) != set(self.after):
                raise ValueError("an update entry needs the same changed fields before and after")
        return self


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: Literal[1] = 1
    entries: list[LedgerEntry] = Field(default_factory=list)


def _value(value: Any) -> Any:
    """JSON value of one field. Datetimes are UTC with millisecond precision (what Airtable
    keeps), so a value read back compares equal to the value written."""
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_value(v) for v in value]
    return value


def snapshot(rec: Record) -> dict[str, Any]:
    """Every field except id, as comparable JSON values."""
    return {k: _value(getattr(rec, k)) for k in type(rec).model_fields if k != "id"}


def pending_match(s: Record) -> dict[str, Any]:
    """The keys a pending suppression create keeps to find its row again after a crash."""
    snap = snapshot(s)
    return {k: snap[k] for k in sorted(PENDING_MATCH_KEYS)}


def changed_fields(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    return [k for k in new if old.get(k) != new[k]]


def file_mutex(
    path: Path = LOCK_PATH,
    *,
    timeout_s: float = 60.0,
    stale_s: float = 120.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Locker:
    """Cross-process mutex for one ledger read-modify-write (an update also holds it across
    the Store write): a lock file created with O_CREAT | O_EXCL that holds the owner's token,
    and only the owner removes it. A lock older than `stale_s` is broken; waiting longer
    than `timeout_s` raises StateError."""

    @contextlib.contextmanager
    def hold() -> Iterator[None]:
        deadline = time.monotonic() + timeout_s
        token = uuid.uuid4().hex.encode()  # who owns the lock file
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StateError(f"could not create {path.parent}: {type(exc).__name__}") from exc
        while True:
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    age = time.time() - path.stat().st_mtime
                except FileNotFoundError:
                    continue  # released meanwhile: try again
                except OSError as exc:
                    raise StateError(f"could not read {path}: {type(exc).__name__}") from exc
                if age > stale_s:
                    with contextlib.suppress(FileNotFoundError):
                        path.unlink()
                    continue
                if time.monotonic() >= deadline:
                    raise StateError(f"sandbox ledger lock busy: {path}") from None
                sleep(0.05)
                continue
            except OSError as exc:
                raise StateError(f"could not lock {path}: {type(exc).__name__}") from exc
            try:
                os.write(fd, token)
            finally:
                os.close(fd)
            break
        try:
            yield
        finally:
            # release only a lock this holder still owns: after a stale break the file
            # belongs to the writer that took over
            with contextlib.suppress(OSError):
                if path.read_bytes() == token:
                    path.unlink()

    return hold


class SandboxLedger:
    def __init__(
        self,
        state: StateStore,
        *,
        locker: Locker | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._state = state
        self._locker = locker
        self._lock = threading.RLock()
        self._depth = 0
        self._now = now

    @contextlib.contextmanager
    def _held(self) -> Iterator[None]:
        # re-entrant: a transaction() keeps the lock across the ledger append and the Store
        # write; the file lock is taken once, by the outermost holder
        with self._lock, contextlib.ExitStack() as stack:
            if self._depth == 0 and self._locker:
                stack.enter_context(self._locker())
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1

    def transaction(self) -> AbstractContextManager[None]:
        """Hold the ledger lock (this process and the file lock) until the block ends."""
        return self._held()

    def _read(self) -> _File:
        raw = self._state.get(LEDGER_KEY)
        if raw is None or not raw.strip():
            return _File()
        try:
            return _File.model_validate(json.loads(raw))
        except (ValueError, ValidationError) as exc:  # JSONDecodeError is a ValueError
            raise StateError(f"sandbox ledger unreadable: {type(exc).__name__}") from None

    def _write(self, data: _File) -> None:
        self._state.put(LEDGER_KEY, data.model_dump_json(indent=1))

    def entries(self) -> list[LedgerEntry]:
        with self._held():
            return list(self._read().entries)

    def is_empty(self) -> bool:
        return not self.entries()

    def created(self, table: Table, id: str) -> bool:
        """The sandbox created this record (its later updates need no entry)."""
        return any(e.op == "create" and e.table == table and e.id == id for e in self.entries())

    def append(
        self,
        *,
        op: Op,
        table: Table,
        id: str | None = None,
        before: Mapping[str, Any] | None = None,
        after: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        with self._held():
            data = self._read()
            seq = max((e.seq for e in data.entries), default=0) + 1
            try:
                entry = LedgerEntry(seq=seq, at=self._now(), op=op, table=table, id=id,
                                    before=dict(before or {}), after=dict(after or {}))  # fmt: skip
            except ValidationError as exc:
                n = exc.error_count()
                raise StateError(f"bad sandbox ledger entry: {n} error(s)") from None
            data.entries.append(entry)
            self._write(data)
            return entry

    def replace(self, seq: int, *, id: str) -> LedgerEntry:
        """Turn pending entry `seq` into the `create` entry of record `id` (one write)."""
        with self._held():
            data = self._read()
            i = next((n for n, x in enumerate(data.entries)
                      if x.seq == seq and x.op == "pending_create"), None)  # fmt: skip
            if i is None:
                raise StateError(f"sandbox ledger has no pending entry {seq}")
            e = data.entries[i]
            try:
                entry = LedgerEntry(seq=seq, at=e.at, op="create", table=e.table, id=id)
            except ValidationError as exc:
                n = exc.error_count()
                raise StateError(f"bad sandbox ledger entry: {n} error(s)") from None
            data.entries[i] = entry
            self._write(data)
            return entry

    def remove(self, seqs: Collection[int]) -> None:
        drop = set(seqs)
        if not drop:
            return
        with self._held():
            data = self._read()
            data.entries = [e for e in data.entries if e.seq not in drop]
            self._write(data)

    def counts(self) -> dict[str, dict[str, int]]:
        out = {t: {"created": 0, "updated": 0, "pending": 0} for t in LEDGER_TABLES}
        names = {"create": "created", "update": "updated", "pending_create": "pending"}
        for e in self.entries():
            out[e.table][names[e.op]] += 1
        return out
