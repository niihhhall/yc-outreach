"""File run lock: `.locks/<name>.lock` created atomically (O_CREAT | O_EXCL).

The file holds the pid and UTC start time and is removed when the block exits. A lock left by
a crashed run is never broken automatically: the operator checks the AgentMail sent folder for
unresolved drafts, then deletes the file.
"""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from outreach.errors import LockHeldError

LOCK_NAME: Final = re.compile(r"[a-z0-9_-]{1,64}")


class FileRunLock:
    def __init__(self, directory: Path = Path(".locks")) -> None:
        self._dir = directory

    @contextmanager
    def hold(self, name: str) -> Iterator[None]:
        if not LOCK_NAME.fullmatch(name):
            raise ValueError(f"bad lock name: {name!r}")
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._dir / f"{name}.lock"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                held_by = " ".join(path.read_text(encoding="utf-8").split()) or "unknown"
            except (OSError, UnicodeDecodeError):
                held_by = "unknown"
            raise LockHeldError(
                f"run lock {path} is held ({held_by}); if no run is active, check the "
                "AgentMail sent folder for unresolved drafts, then delete the file"
            ) from None
        # The token proves ownership: if the operator deleted a stale lock and a newer run
        # took it, this run must not remove the newer run's file on exit.
        token = f"token={secrets.token_hex(16)}"
        started = datetime.now(UTC).isoformat()
        data = f"pid={os.getpid()} started={started} {token}\n".encode()
        try:
            written = os.write(fd, data)
            if written != len(data):
                raise OSError(f"short write to {path}")
        except OSError:
            # The file was created by this run but never got its token: remove it, or it
            # would stay behind as a stale lock that blocks every later run.
            os.close(fd)
            path.unlink(missing_ok=True)
            raise
        os.close(fd)
        try:
            yield
        finally:
            try:
                owned = token in path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                owned = False
            if owned:
                path.unlink(missing_ok=True)
