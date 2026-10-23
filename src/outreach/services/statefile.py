"""File state store: `.state/<key>.json` (git-ignored), written via a unique temp file per
write + os.replace.

A crash leaves the old file or the new one, never a torn one. Read or write failures raise
StateError.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from pathlib import Path
from typing import Final

from outreach.errors import StateError

STATE_KEY: Final = re.compile(r"[a-z0-9_-]{1,64}")


class FileStateStore:
    def __init__(self, directory: Path = Path(".state")) -> None:
        self._dir = directory

    def _path(self, key: str) -> Path:
        if not STATE_KEY.fullmatch(key):
            raise ValueError(f"bad state key: {key!r}")
        return self._dir / f"{key}.json"

    def get(self, key: str) -> str | None:
        path = self._path(key)
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as exc:
            raise StateError(f"could not read {path}: {type(exc).__name__}") from exc

    def put(self, key: str, value: str) -> None:
        """Each write gets its own temp file in the same directory, so concurrent writers
        never share (and clobber) one temp name; the last os.replace wins, whole file."""
        path = self._path(key)
        tmp: str | None = None
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self._dir, prefix=f".{key}.", suffix=".tmp")
            try:
                fh = os.fdopen(fd, "w", encoding="utf-8")
            except BaseException:
                os.close(fd)  # fdopen failed, so nothing owns the descriptor yet
                raise
            with fh:
                fh.write(value)
            os.replace(tmp, path)
            tmp = None
        except OSError as exc:
            raise StateError(f"could not write {path}: {type(exc).__name__}") from exc
        finally:
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
