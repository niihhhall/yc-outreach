"""Exa search (https://docs.exa.ai): keyword search with page text. Out of credits -> skipped."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Final

import httpx

from outreach.adapters.research import PageText, SearchResult
from outreach.errors import AuthError, ConfigError, VendorError
from outreach.services.budget import DailyBudget
from outreach.services.http import RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

URL: Final = "https://api.exa.ai/search"
VENDOR: Final = "exa"
EST_COST_USD: Final = 0.01  # conservative per-search estimate when Exa omits costDollars


class ExaSearch:
    name = "exa"

    def __init__(
        self,
        api_key: str | None,
        budget: DailyBudget,  # dollars per day (settings.limits.exa_usd)
        *,
        client: httpx.Client | None = None,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ConfigError("EXA_API_KEY is missing")
        self._headers = {"x-api-key": api_key.strip()}
        self._budget = budget
        self._client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
        self._policy = policy or RetryPolicy()
        self._sleep = sleep
        self._out_of_credits = False

    def search(self, query: str) -> SearchResult:
        if self._out_of_credits:
            return SearchResult(skipped=True, note="exa out of credits")
        if self._budget.remaining() < EST_COST_USD:
            return SearchResult(skipped=True, note="exa daily budget used up")
        body: dict[str, Any] = {"query": query, "numResults": 8, "type": "keyword",
                                "contents": {"text": {"maxCharacters": 6000}}}  # fmt: skip
        request = self._client.build_request("POST", URL, json=body, headers=self._headers)
        resp = send_with_retry(
            self._client, request, vendor=VENDOR, policy=self._policy, idempotent=True,
            sleep=self._sleep,
        )  # fmt: skip
        if resp.status_code == 402:
            self._out_of_credits = True
            log.warning("exa_out_of_credits")
            return SearchResult(
                skipped=True, note="exa out of credits (top up at dashboard.exa.ai)"
            )
        if resp.status_code in (401, 403):
            raise AuthError(f"exa rejected the API key ({resp.status_code})")
        if resp.status_code != 200:
            raise VendorError(VENDOR, resp.status_code, "search failed", retryable=False)
        data = resp.json()
        cost = (data.get("costDollars") or {}).get("total")
        self._budget.consume(float(cost) if isinstance(cost, int | float) else EST_COST_USD)
        hits = tuple(
            PageText(url=str(r["url"]), title=r.get("title") or None, text=str(r.get("text") or ""))
            for r in data.get("results") or []
            if r.get("url")
        )
        return SearchResult(hits=hits)
