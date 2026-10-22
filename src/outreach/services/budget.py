"""Per-day usage budgets (settings.limits), persisted in data/usage/ (git-ignored).

"Day" is the calendar date in guardrails.timezone, same as the send caps.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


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
        self._lock = threading.Lock()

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
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self._path)
