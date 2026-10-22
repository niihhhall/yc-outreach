"""Email finder APIs: Prospeo (enrich-person), Hunter (email-finder v2), GetProspect (v2).

Docs (checked 2026-10-22):
- https://prospeo.io/api-docs/enrich-person   POST, header X-KEY; NO_MATCH is free.
- https://hunter.io/api-documentation/v2       GET /v2/email-finder, header X-API-KEY.
- https://getprospect.com/api-docs/email-finder POST /v2/email/find, header x-api-key;
  not_found / accept_all are free.
Only addresses on the company domain are accepted. Emails and response bodies are never logged.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable
from typing import Any, Final

import httpx

from outreach.adapters.email import FinderHit, FinderQuery
from outreach.domain.email import name_parts
from outreach.errors import AuthError, ConfigError, VendorError
from outreach.services.budget import DailyBudget
from outreach.services.http import RetryPolicy, send_with_retry

log = logging.getLogger(__name__)


def _on_domain(email: Any, domain: str) -> str | None:
    text = str(email or "").strip().lower()
    return text if text.endswith("@" + domain) and text.count("@") == 1 else None


class _Finder:
    name: str = "finder"
    vendor: str = "finder"

    def __init__(
        self,
        api_key: str | None,
        budget: DailyBudget,
        *,
        client: httpx.Client | None = None,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        env_name: str = "API key",
        timeout: float = 60.0,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ConfigError(f"{env_name} is missing")
        self._key = api_key.strip()
        self._budget = budget
        self._client = client or httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0))
        self._policy = policy or RetryPolicy(max_retries=2)
        self._sleep = sleep
        self._exhausted = False

    def _send(self, request: httpx.Request) -> httpx.Response:
        return send_with_retry(
            self._client, request, vendor=self.vendor, policy=self._policy, idempotent=True,
            sleep=self._sleep,
        )  # fmt: skip

    def _ready(self) -> bool:
        return not (self._exhausted or self._budget.remaining() < 1)

    def _out_of_credits(self) -> None:
        self._exhausted = True
        log.warning("finder_out_of_credits", extra={"vendor": self.vendor})


class ProspeoFinder(_Finder):
    name = vendor = "prospeo"
    URL: Final = "https://api.prospeo.io/enrich-person"

    def __init__(self, api_key: str | None, budget: DailyBudget, **kw: Any) -> None:
        kw.setdefault("env_name", "PROSPEO_API_KEY")
        super().__init__(api_key, budget, **kw)

    def find(self, query: FinderQuery) -> FinderHit | None:
        if not self._ready():
            return None
        data: dict[str, Any] = (
            {"linkedin_url": query.linkedin_url}
            if query.linkedin_url
            else {"full_name": query.full_name, "company_website": query.domain}
        )
        body = {"only_verified_email": False, "enrich_mobile": False, "data": data}
        request = self._client.build_request(
            "POST", self.URL, json=body, headers={"X-KEY": self._key}
        )
        resp = self._send(request)
        payload: dict[str, Any] = {}
        with contextlib.suppress(ValueError):
            payload = resp.json()
        code = str(payload.get("error_code") or "").upper()
        if code == "INVALID_API_KEY" or resp.status_code in (401, 403):
            raise AuthError("prospeo rejected the API key")
        if code in ("INSUFFICIENT_CREDITS", "NO_CREDITS") or resp.status_code == 402:
            self._out_of_credits()
            return None
        if code == "NO_MATCH":
            return None
        if resp.status_code != 200 or payload.get("error"):
            raise VendorError(
                "prospeo", resp.status_code, code or "request failed", retryable=False
            )
        if not payload.get("free_enrichment"):
            self._budget.consume(1)
        person = payload.get("person") or {}
        email_obj = person.get("email") or {}
        email = _on_domain(email_obj.get("email"), query.domain)
        if email is None:
            return None
        return FinderHit(email=email, vendor=self.vendor)


class HunterFinder(_Finder):
    name = vendor = "hunter"
    URL: Final = "https://api.hunter.io/v2/email-finder"

    def __init__(self, api_key: str | None, budget: DailyBudget, **kw: Any) -> None:
        kw.setdefault("env_name", "HUNTER_API_KEY")
        super().__init__(api_key, budget, **kw)

    def find(self, query: FinderQuery) -> FinderHit | None:
        if not self._ready():
            return None
        parts = name_parts(query.full_name)
        params = {"domain": query.domain}
        if parts:
            params |= {"first_name": parts[0], "last_name": parts[1]}
        else:
            params["full_name"] = query.full_name
        request = self._client.build_request(
            "GET", self.URL, params=params, headers={"X-API-KEY": self._key}
        )
        # Hunter's 429 means "usage limit reached" (not transient): never retry it.
        resp = self._client.send(request)
        if resp.status_code in (500, 502, 503, 504):
            resp = self._send(request)
        if resp.status_code == 401:
            raise AuthError("hunter rejected the API key")
        if resp.status_code == 429:
            self._out_of_credits()
            return None
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise VendorError("hunter", resp.status_code, "email-finder failed", retryable=False)
        data = resp.json().get("data") or {}
        email = _on_domain(data.get("email"), query.domain)
        if email is None:
            return None  # Hunter charges only when an email is returned
        self._budget.consume(1)
        published: str | None = None
        for src in data.get("sources") or []:
            uri = str(src.get("uri") or "")
            host = (httpx.URL(uri).host or "").lower() if uri.startswith("http") else ""
            if src.get("still_on_page") and (
                host == query.domain or host.endswith("." + query.domain)
            ):
                published = uri
                break
        return FinderHit(email=email, vendor=self.vendor, published_url=published)


class GetProspectFinder(_Finder):
    name = vendor = "getprospect"
    URL: Final = "https://api.getprospect.com/v2/email/find"

    def __init__(self, api_key: str | None, budget: DailyBudget, **kw: Any) -> None:
        kw.setdefault("timeout", 100.0)  # docs: live searches can exceed a minute
        kw.setdefault("env_name", "GETPROSPECT_API_KEY")
        super().__init__(api_key, budget, **kw)

    def find(self, query: FinderQuery) -> FinderHit | None:
        if not self._ready():
            return None
        body = {"data": {"full_name": query.full_name, "domain": query.domain}}
        request = self._client.build_request(
            "POST", self.URL, json=body, headers={"x-api-key": self._key}
        )
        resp = self._send(request)
        if resp.status_code == 401:
            raise AuthError("getprospect rejected the API key")
        if resp.status_code == 402:
            self._out_of_credits()
            return None
        if resp.status_code in (404, 408):
            return None  # not found / timed out (never charged)
        if resp.status_code != 200:
            raise VendorError("getprospect", resp.status_code, "email find failed", retryable=False)
        data = resp.json().get("data") or {}
        if str(data.get("status") or "").lower() != "valid":
            return None
        email = _on_domain(data.get("email"), query.domain)
        if email is None:
            return None
        self._budget.consume(1)
        return FinderHit(email=email, vendor=self.vendor)
