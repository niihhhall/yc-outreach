"""File state store: `.state/<key>.json` (git-ignored), written via a temp file + os.replace.

A crash leaves the old file or the new one, never a torn one. Read or write failures raise
StateError.
"""

from __future__ import annotations

import os
import re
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
        except OSError as exc:
            raise StateError(f"could not read {path}: {type(exc).__name__}") from exc

    def put(self, key: str, value: str) -> None:
        path = self._path(key)
        tmp = path.with_name(f"{path.name}.tmp")
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(value, encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            raise StateError(f"could not write {path}: {type(exc).__name__}") from exc
