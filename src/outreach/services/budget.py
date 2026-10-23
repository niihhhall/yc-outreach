"""Per-day usage budgets (settings.limits), persisted in data/usage/ (git-ignored).

"Day" is the calendar date in guardrails.timezone, same as the send caps.

Several DailyBudget objects can point at the same file (the worker builds one per action,
and activities run in parallel threads), so the write lock is per file, shared across
instances, and every write uses its own temp file. The remaining() check and the later
consume() are not one step: parallel callers can overshoot a limit by at most one call
each (bounded by the worker's activity threads), never lose a recorded spend.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _file_lock(path: Path) -> threading.Lock:
    """One lock per budget file for the whole process."""
    key = os.path.normcase(os.path.abspath(path))
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


class DailyBudget:
    def __init__(
        self,
        name: str,
        limit: float,
        *,
        tz: ZoneInfo,
        directory: Path = Path("data/usage"),
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.name = name
        self.limit = limit
        self._tz = tz
        self._path = directory / f"{name}.json"
        self._now = now
        self._lock = _file_lock(self._path)

    def _day(self) -> str:
        return self._now().astimezone(self._tz).date().isoformat()

    def _read(self) -> dict[str, float]:
        if not self._path.is_file():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except ValueError:
            return {}
        return {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def used(self) -> float:
        return self._read().get(self._day(), 0.0)

    def remaining(self) -> float:
        return max(0.0, self.limit - self.used())

    def consume(self, amount: float) -> None:
        if amount <= 0:
            return
        with self._lock:
            data = self._read()
            day = self._day()
            data = {day: data.get(day, 0.0) + amount}  # keep only today
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=f".{self.name}.",
                                       suffix=".tmp")  # fmt: skip
            try:
                try:
                    fh = os.fdopen(fd, "w", encoding="utf-8")
                except BaseException:
                    os.close(fd)
                    raise
                with fh:
                    fh.write(json.dumps(data))
                os.replace(tmp, self._path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
