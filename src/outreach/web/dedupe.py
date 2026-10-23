"""Processed webhook event ids (fast dedupe layer), kept in the StateStore.

Ids are stored as sha256 hashes with the time they were marked, pruned after `ttl` and
capped at `cap` (oldest dropped). Best effort: on Render the state directory is reset on
deploy, so the durable layer is the Tracker's events.payload_ref check. A StateError is
logged and treated as "not seen": the request is processed again (idempotent), never 5xx.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Final

from outreach.adapters.state import StateStore
from outreach.errors import StateError

log = logging.getLogger(__name__)

DEFAULT_TTL: Final = timedelta(days=7)
DEFAULT_CAP: Final = 10_000


def _hash(event_id: str) -> str:
    return hashlib.sha256(event_id.encode("utf-8")).hexdigest()


class ProcessedEvents:
    def __init__(
        self,
        state: StateStore,
        key: str,
        now: Callable[[], float],
        *,
        ttl: timedelta = DEFAULT_TTL,
        cap: int = DEFAULT_CAP,
    ) -> None:
        self._state = state
        self._key = key
        self._now = now
        self._ttl = ttl.total_seconds()
        self._cap = cap
        self._lock = threading.Lock()

    def _load(self) -> dict[str, float]:
        raw = self._state.get(self._key)
        if raw is None:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        ids = data.get("ids") if isinstance(data, dict) and data.get("v") == 1 else None
        if not isinstance(ids, dict):
            return {}
        cutoff = self._now() - self._ttl
        return {k: float(v) for k, v in ids.items()
                if isinstance(k, str) and isinstance(v, int | float) and v >= cutoff}  # fmt: skip

    def seen(self, event_id: str) -> bool:
        with self._lock:
            try:
                return _hash(event_id) in self._load()
            except StateError:
                log.warning("webhook_dedupe_unavailable", extra={"op": "read", "key": self._key})
                return False

    def mark(self, event_id: str) -> None:
        with self._lock:
            try:
                ids = self._load()
                ids[_hash(event_id)] = self._now()
                if len(ids) > self._cap:
                    keep = sorted(ids.items(), key=lambda kv: kv[1])[-self._cap :]
                    ids = dict(keep)
                self._state.put(self._key, json.dumps({"v": 1, "ids": ids}))
            except StateError:
                log.warning("webhook_dedupe_unavailable", extra={"op": "write", "key": self._key})
