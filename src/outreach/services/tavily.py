"""Tavily extract (https://docs.tavily.com/documentation/api-reference/endpoint/extract).

Basic depth costs 1 credit per 5 successful URLs; failed URLs are free. Page text is never logged.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Final

import httpx

from outreach.adapters.research import ExtractResult, PageText, SearchResult
from outreach.errors import AuthError, ConfigError, VendorError
from outreach.services.budget import DailyBudget
from outreach.services.http import RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

URL: Final = "https://api.tavily.com/extract"
SEARCH_URL: Final = "https://api.tavily.com/search"
VENDOR: Final = "tavily"
MAX_URLS: Final = 20  # Tavily per-request limit
MAX_CHARS: Final = 20_000  # per page; keeps LLM prompts bounded


class TavilyResearcher:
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
            raise ConfigError("TAVILY_API_KEY is missing")
        self._headers = {"Authorization": f"Bearer {api_key.strip()}"}
        self._budget = budget
        self._client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
        self._policy = policy or RetryPolicy()
        self._sleep = sleep

    def extract(self, urls: list[str]) -> ExtractResult:
        urls = [u for u in dict.fromkeys(urls) if u.startswith(("https://", "http://"))][:MAX_URLS]
        if not urls:
            return ExtractResult()
        # Worst case cost is ceil(n/5) credits; refuse rather than overspend.
        worst = -(-len(urls) // 5)
        if self._budget.remaining() < worst:
            log.warning("tavily_budget_exhausted", extra={"remaining": self._budget.remaining()})
            return ExtractResult(skipped_budget=True)
        body: dict[str, Any] = {"urls": urls, "extract_depth": "basic", "include_usage": True}
        request = self._client.build_request("POST", URL, json=body, headers=self._headers)
        resp = send_with_retry(
            self._client, request, vendor=VENDOR, policy=self._policy, idempotent=True,
            sleep=self._sleep,
        )  # fmt: skip
        if resp.status_code in (401, 403):
            raise AuthError(f"tavily rejected the API key ({resp.status_code})")
        if resp.status_code != 200:
            raise VendorError(VENDOR, resp.status_code, "extract failed", retryable=False)
        data = resp.json()
        pages = tuple(
            PageText(
                url=str(r.get("url")),
                title=(r.get("title") or None),
                text=str(r.get("raw_content") or "")[:MAX_CHARS],
            )
            for r in data.get("results") or []
            if r.get("url") and (r.get("raw_content") or "").strip()
        )
        failed = tuple(str(f.get("url")) for f in data.get("failed_results") or [] if f.get("url"))
        usage = data.get("usage") or {}
        used = float(usage["credits"]) if "credits" in usage else float(-(-len(pages) // 5))
        self._budget.consume(used)
        log.info(
            "tavily_extract",
            extra={"n_pages": len(pages), "n_failed": len(failed), "credits": used},
        )
        return ExtractResult(pages=pages, failed=failed, credits=used)


class TavilySearch:
    """Tavily search (basic depth = 1 credit). Shares the daily Tavily credit budget."""

    name = "tavily"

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
            raise ConfigError("TAVILY_API_KEY is missing")
        self._headers = {"Authorization": f"Bearer {api_key.strip()}"}
        self._budget = budget
        self._client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
        self._policy = policy or RetryPolicy()
        self._sleep = sleep

    def search(self, query: str) -> SearchResult:
        if self._budget.remaining() < 1:
            return SearchResult(skipped=True, note="tavily daily budget used up")
        body = {"query": query, "max_results": 8, "search_depth": "basic",
                "include_raw_content": "text", "include_usage": True}  # fmt: skip
        request = self._client.build_request("POST", SEARCH_URL, json=body, headers=self._headers)
        resp = send_with_retry(
            self._client, request, vendor=VENDOR, policy=self._policy, idempotent=True,
            sleep=self._sleep,
        )  # fmt: skip
        if resp.status_code in (401, 403):
            raise AuthError(f"tavily rejected the API key ({resp.status_code})")
        if resp.status_code != 200:
            raise VendorError(VENDOR, resp.status_code, "search failed", retryable=False)
        data = resp.json()
        self._budget.consume(float((data.get("usage") or {}).get("credits", 1)))
        hits = tuple(
            PageText(
                url=str(r["url"]),
                title=r.get("title") or None,
                text=(str(r.get("raw_content") or "") + "\n" + str(r.get("content") or ""))[
                    :MAX_CHARS
                ],
            )
            for r in data.get("results") or []
            if r.get("url")
        )
        return SearchResult(hits=hits)
