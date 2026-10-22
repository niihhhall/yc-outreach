"""StateStore Protocol: small durable key/value records (e.g. the inbox scan cursor)."""

from __future__ import annotations

from typing import Protocol


class StateStore(Protocol):
    def get(self, key: str) -> str | None:
        """The stored value, or None when the key was never written."""
        ...

    def put(self, key: str, value: str) -> None:
        """Replace the value atomically: a reader sees the old or the new one, never a mix."""
        ...
