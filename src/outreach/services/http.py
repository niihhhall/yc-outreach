"""Shared HTTP plumbing: retry with backoff + jitter, and a per-process rate limiter."""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from outreach.errors import VendorError

log = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# Errors where the request never reached the server, so even a POST is safe to retry.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout)


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 3
    base: float = 1.0
    factor: float = 2.0
    cap: float = 30.0
    jitter: float = 0.2  # +/- fraction
    default_429_wait: float | None = None  # None -> exponential backoff

    def backoff(self, attempt: int, rng: random.Random) -> float:
        raw = min(self.cap, self.base * self.factor**attempt)
        return max(0.0, raw * (1 + rng.uniform(-self.jitter, self.jitter)))


@dataclass
class RateLimiter:
    """Minimum spacing of 1/rate seconds between requests; thread-safe."""

    rate: float
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    _next: float = field(default=0.0, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def acquire(self) -> None:
        interval = 1.0 / self.rate
        with self._lock:
            now = self.clock()
            wait = self._next - now
            if wait > 0:
                self.sleep(wait)
                now += wait
            self._next = now + interval


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def send_with_retry(
    client: httpx.Client,
    request: httpx.Request,
    *,
    vendor: str,
    policy: RetryPolicy,
    idempotent: bool,
    limiter: RateLimiter | None = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> httpx.Response:
    """Send `request`; retry 429 always, 5xx/transport errors only when `idempotent`
    (or when the connection was never made). Returns the first non-retried response;
    raises VendorError(retryable=True) when retries are exhausted.
    """
    rng = rng or random.SystemRandom()
    last_status: int | None = None
    for attempt in range(policy.max_retries + 1):
        if limiter is not None:
            limiter.acquire()
        wait: float | None = None
        try:
            resp = client.send(request)
        except _NOT_SENT as exc:
            last_status = None
            reason = type(exc).__name__
        except httpx.TransportError as exc:
            if not idempotent:
                raise VendorError(vendor, None, type(exc).__name__, retryable=False) from exc
            last_status = None
            reason = type(exc).__name__
        else:
            status = resp.status_code
            if status not in RETRY_STATUSES or (status != 429 and not idempotent):
                return resp
            last_status = status
            reason = f"status {status}"
            if status == 429:
                wait = _retry_after(resp)
                if wait is None:
                    wait = policy.default_429_wait
            resp.close()
        if attempt >= policy.max_retries:
            break
        delay = wait if wait is not None else policy.backoff(attempt, rng)
        log.warning(
            "http_retry",
            extra={"vendor": vendor, "attempt": attempt + 1, "reason": reason, "delay_s": delay},
        )
        sleep(delay)
    raise VendorError(vendor, last_status, "retries exhausted", retryable=True)
