"""RunLock Protocol: one real send run at a time (Phase 1 file lock, Phase 2 store claim)."""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Protocol


class RunLock(Protocol):
    def hold(self, name: str) -> AbstractContextManager[None]:
        """Hold the named lock for the `with` block. Raises LockHeldError when it is taken."""
        ...
