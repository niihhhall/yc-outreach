"""JSON logging with pipeline context (company_id, founder_id, stage, workflow_id).

Rule: log ids, never emails, names, prompts or message bodies.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any, Final, Literal

CONTEXT_FIELDS: Final = ("company_id", "founder_id", "stage", "workflow_id")

_vars: Final[dict[str, ContextVar[str | None]]] = {
    name: ContextVar(f"outreach_{name}", default=None) for name in CONTEXT_FIELDS
}

_SECRET_KEY = re.compile(r"authorization|token|api_key|secret|password", re.IGNORECASE)
_RESERVED = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys() | {"message", "asctime"}
)


def current_context() -> dict[str, str | None]:
    return {name: var.get() for name, var in _vars.items()}


# Temporal activity attempt (1 = first try), for the run record; not a log field.
_attempt: Final[ContextVar[int]] = ContextVar("outreach_attempt", default=1)


def current_attempt() -> int:
    return _attempt.get()


@contextmanager
def attempt_context(attempt: int) -> Iterator[None]:
    token = _attempt.set(max(1, int(attempt)))
    try:
        yield
    finally:
        _attempt.reset(token)


@contextmanager
def log_context(**fields: str | None) -> Iterator[None]:
    """Bind context fields for the duration of the block; nested blocks restore on exit."""
    unknown = set(fields) - set(CONTEXT_FIELDS)
    if unknown:
        raise ValueError(f"unknown log context fields: {sorted(unknown)}")
    tokens: list[tuple[ContextVar[str | None], Token[str | None]]] = []
    for name, value in fields.items():
        var = _vars[name]
        tokens.append((var, var.set(None if value is None else str(value))))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        payload.update(current_context())
        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_"):
                continue
            payload[key] = "[redacted]" if _SECRET_KEY.search(key) else value
        if record.exc_info:
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
        return json.dumps(payload, default=str)


class _StreamHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Writes to whatever sys.stderr / sys.stdout is at emit time (survives test runners
    swapping it)."""

    def __init__(self, target: Literal["stderr", "stdout"]) -> None:
        super().__init__()
        self.target = target

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stdout if self.target == "stdout" else sys.stderr
        super().emit(record)


def setup_logging(
    level: int | str = logging.INFO, *, stream: Literal["stderr", "stdout"] = "stderr"
) -> None:
    """CLI commands log to stderr (stdout is their human output). `outreach worker` logs to
    stdout (Render log stream)."""
    handler = _StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # httpx logs full URLs (incl. filterByFormula values) at INFO.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
