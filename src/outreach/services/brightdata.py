"""Bright Data REST API (https://docs.brightdata.com): Web Unlocker (fetch pages that block
bots) and SERP API (Google results). Public pages only: never used for LinkedIn/X.

Bright Data reports failures with HTTP 200 + an `x-brd-error` header, so both are checked.
"""

from __future__ import annotations

import html
import json
import logging
import time
from collections.abc import Callable
from typing import Any, Final
from urllib.parse import quote_plus

import httpx

from outreach.adapters.research import ExtractResult, PageText, SearchResult
from outreach.errors import AuthError, ConfigError
from outreach.services.budget import DailyBudget
from outreach.services.http import RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

API: Final = "https://api.brightdata.com/request"
VENDOR: Final = "brightdata"
MAX_CHARS: Final = 200_000  # raw HTML can be large; emails only need a scan
BLOCKED_HOSTS: Final = ("linkedin.com", "x.com", "twitter.com", "facebook.com", "instagram.com")


def _blocked(url: str) -> bool:
    host = httpx.URL(url).host.lower()
    return any(host == b or host.endswith("." + b) for b in BLOCKED_HOSTS)


class _BrightData:
    def __init__(
        self,
        api_key: str | None,
        zone: str | None,
        budget: DailyBudget,
        *,
        client: httpx.Client | None = None,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ConfigError("BRIGHTDATA_API_KEY is missing")
        if not zone or not zone.strip():
            raise ConfigError("Bright Data zone name is missing")
        self._headers = {"Authorization": f"Bearer {api_key.strip()}"}
        self._zone = zone.strip()
        self._budget = budget
        self._client = client or httpx.Client(timeout=httpx.Timeout(150.0, connect=10.0))
        self._policy = policy or RetryPolicy(max_retries=1)
        self._sleep = sleep

    def _get(self, url: str) -> str | None:
        """Raw body for `url`, or None when the target could not be fetched."""
        body: dict[str, Any] = {"zone": self._zone, "url": url, "format": "raw"}
        request = self._client.build_request("POST", API, json=body, headers=self._headers)
        resp = send_with_retry(
            self._client, request, vendor=VENDOR, policy=self._policy, idempotent=True,
            sleep=self._sleep,
        )  # fmt: skip
        if resp.status_code in (401, 403):
            raise AuthError(f"bright data rejected the API key ({resp.status_code})")
        error = resp.headers.get("x-brd-error") or ""
        if "auth failed" in error.lower():
            # e.g. ip_blacklisted: the zone's allowed-IP list does not include this machine
            raise AuthError(f"bright data zone {self._zone}: {error[:120]}")
        if resp.status_code == 400 and "not found" in resp.text.lower():
            raise ConfigError(f"bright data zone {self._zone!r} not found (create it or fix .env)")
        self._budget.consume(1)
        if resp.status_code != 200 or error:
            log.info("brightdata_target_failed", extra={"status": resp.status_code})
            return None
        return resp.text[:MAX_CHARS]


class BrightDataUnlocker(_BrightData):
    """Researcher: fetch company pages through Web Unlocker (raw HTML, entities decoded)."""

    def extract(self, urls: list[str]) -> ExtractResult:
        pages: list[PageText] = []
        failed: list[str] = []
        for url in dict.fromkeys(urls):
            if _blocked(url):
                continue
            if self._budget.remaining() < 1:
                return ExtractResult(pages=tuple(pages), failed=tuple(failed),
                                     skipped_budget=not pages)  # fmt: skip
            text = self._get(url)
            if text is None:
                failed.append(url)
            else:
                pages.append(PageText(url=url, title=None, text=html.unescape(text)))
        return ExtractResult(pages=tuple(pages), failed=tuple(failed))


class BrightDataSerp(_BrightData):
    """WebSearch: Google results via the SERP zone (`brd_json=1` -> parsed JSON)."""

    name = "brightdata_serp"

    def search(self, query: str) -> SearchResult:
        if self._budget.remaining() < 1:
            return SearchResult(skipped=True, note="bright data daily budget used up")
        url = f"https://www.google.com/search?q={quote_plus(query)}&hl=en&gl=us&brd_json=1"
        raw = self._get(url)
        if raw is None:
            return SearchResult(note="serp request failed")
        try:
            data = json.loads(raw)
            organic = (data.get("organic") or []) if isinstance(data, dict) else []
            hits = tuple(
                PageText(
                    url=str(o["link"]),
                    title=o.get("title") or None,
                    text=f"{o.get('title') or ''}\n{o.get('description') or ''}",
                )
                for o in organic
                if isinstance(o, dict) and o.get("link") and not _blocked(str(o["link"]))
            )
        except ValueError:
            # Not JSON: scan the result page itself (source = the search URL).
            hits = (PageText(url=url, title=None, text=html.unescape(raw)),)
        return SearchResult(hits=hits)
