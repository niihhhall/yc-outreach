"""Email verifiers: Reoon (power mode) -> MillionVerifier via an Activepieces /sync webhook.

Email addresses and response bodies are never logged.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Final

import httpx

from outreach.adapters.email import Verification, Verifier
from outreach.domain.enums import EmailStatus
from outreach.errors import AuthError, ConfigError, VendorError
from outreach.services.budget import DailyBudget
from outreach.services.http import RateLimiter, RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

REOON_URL: Final = "https://emailverifier.reoon.com/api/v1/verify"
_REOON_INVALID: Final = frozenset({"invalid", "disabled", "disposable", "spamtrap"})
_MV_MAP: Final = {
    "ok": EmailStatus.VALID,
    "catch_all": EmailStatus.CATCH_ALL,
    "invalid": EmailStatus.INVALID,
    "disposable": EmailStatus.INVALID,
}


def reoon_status(body: dict[str, Any]) -> EmailStatus:
    status = str(body.get("status") or "").lower()
    if status == "safe":
        return EmailStatus.VALID
    if status == "catch_all" or body.get("is_catch_all") is True:
        return EmailStatus.CATCH_ALL
    if status in _REOON_INVALID:
        return EmailStatus.INVALID
    if status == "role_account" and body.get("is_safe_to_send") is True:
        return EmailStatus.VALID
    return EmailStatus.UNKNOWN  # unknown, inbox_full, anything new


def mv_status(body: dict[str, Any]) -> EmailStatus:
    return _MV_MAP.get(str(body.get("result") or "").lower(), EmailStatus.UNKNOWN)


class ReoonVerifier:
    def __init__(
        self,
        api_key: str | None,
        budget: DailyBudget,
        *,
        client: httpx.Client | None = None,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ConfigError("REOON_API_KEY is missing")
        self._key = api_key.strip()
        self._budget = budget
        # power mode does live SMTP checks and can take a while
        self._client = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0))
        self._policy = policy or RetryPolicy(max_retries=2)
        self._limiter = RateLimiter(rate=2.0)
        self._sleep = sleep

    def verify(self, email: str) -> Verification:
        if self._budget.remaining() < 1:
            log.warning("reoon_budget_exhausted")
            return Verification(EmailStatus.UNKNOWN, "reoon", skipped=True)
        request = self._client.build_request(
            "GET", REOON_URL, params={"email": email, "key": self._key, "mode": "power"}
        )
        resp = send_with_retry(
            self._client, request, vendor="reoon", policy=self._policy, idempotent=True,
            limiter=self._limiter, sleep=self._sleep,
        )  # fmt: skip
        if resp.status_code in (401, 403):
            raise AuthError(f"reoon rejected the API key ({resp.status_code})")
        if resp.status_code != 200:
            raise VendorError("reoon", resp.status_code, "verify failed", retryable=False)
        body = resp.json()
        if str(body.get("status", "")).lower() == "error":
            # e.g. bad key or no credits: Reoon answers 200 with status=error
            raise VendorError("reoon", 200, "verify returned error", retryable=False)
        self._budget.consume(1)
        status = reoon_status(body)
        log.info("email_verified", extra={"vendor": "reoon", "result": status.value})
        return Verification(status, "reoon")


class MillionVerifierWebhook:
    """POST {"email"} to an Activepieces flow ending in "Return Response" (URL ends /sync)."""

    def __init__(
        self,
        url: str | None,
        *,
        client: httpx.Client | None = None,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not url or not url.strip().startswith("https://"):
            raise ConfigError("MV_WEBHOOK_URL is missing or not https")
        self._url = url.strip()
        self._client = client or httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0))
        self._policy = policy or RetryPolicy(max_retries=2)
        self._sleep = sleep

    def verify(self, email: str) -> Verification:
        request = self._client.build_request("POST", self._url, json={"email": email})
        resp = send_with_retry(
            self._client, request, vendor="millionverifier", policy=self._policy,
            idempotent=True, sleep=self._sleep,
        )  # fmt: skip
        if resp.status_code != 200:
            raise VendorError(
                "millionverifier", resp.status_code, "webhook failed", retryable=False
            )
        try:
            body = resp.json()
        except ValueError:
            raise VendorError(
                "millionverifier", 200, "webhook did not return JSON (URL must end /sync)",
                retryable=False,
            ) from None  # fmt: skip
        if not isinstance(body, dict) or not body:
            raise VendorError(
                "millionverifier", 200, "empty response (flow must end with Return Response)",
                retryable=False,
            )  # fmt: skip
        if str(body.get("result") or "").lower() == "error":
            # MillionVerifier itself refused (bad key, no credits, email not passed through).
            raise VendorError(
                "millionverifier", 200, f"verifier error: {str(body.get('error'))[:80]}",
                retryable=False,
            )  # fmt: skip
        status = mv_status(body)
        log.info("email_verified", extra={"vendor": "millionverifier", "result": status.value})
        return Verification(status, "millionverifier")


class BudgetedVerifier:
    """Wrap a verifier with a daily call budget; over budget -> unknown (skipped)."""

    def __init__(self, inner: Verifier, budget: DailyBudget) -> None:
        self._inner = inner
        self._budget = budget

    def verify(self, email: str) -> Verification:
        if self._budget.remaining() < 1:
            return Verification(EmailStatus.UNKNOWN, "budget", skipped=True)
        self._budget.consume(1)
        return self._inner.verify(email)


class ChainVerifier:
    """Reoon first; on `unknown` (or Reoon skipped) ask the fallback, if configured."""

    def __init__(self, primary: Verifier, fallback: Verifier | None = None) -> None:
        self._primary = primary
        self._fallback = fallback

    def verify(self, email: str) -> Verification:
        first = self._primary.verify(email)
        if first.status is not EmailStatus.UNKNOWN or self._fallback is None:
            return first
        try:
            second = self._fallback.verify(email)
        except VendorError as exc:
            log.warning("fallback_verifier_failed", extra={"error": str(exc.status)})
            return first
        return second if not second.skipped else first
