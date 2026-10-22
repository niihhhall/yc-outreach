"""Public YC company page reader. The page embeds its data as JSON in a `data-page`
attribute (Inertia.js), so founders are parsed deterministically, without an LLM.
Public page only; never logged in.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any, Final

import httpx

from outreach.domain.stages import normalize_linkedin, normalize_x, normalize_yc_url
from outreach.domain.yc import YCFounder, YCProfile
from outreach.errors import VendorError
from outreach.services.http import RateLimiter, RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

VENDOR: Final = "yc_page"
USER_AGENT: Final = "yc-outreach/0.1 (operator-run research; public pages only)"


class YCPageParseError(ValueError):
    """The page loaded but its embedded data was missing or changed shape."""


class _DataPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.value: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.value is None:
            for name, val in attrs:
                if name == "data-page" and val:
                    self.value = val
                    return


def _str(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _linkedin(url: Any) -> str | None:
    """Keep the profile URL as https://www.linkedin.com/in/<slug>; drop anything else."""
    text = _str(url)
    if not text:
        return None
    try:
        return "https://www." + normalize_linkedin(text)
    except ValueError:
        return None


def _x(url: Any) -> str | None:
    text = _str(url)
    if not text:
        return None
    try:
        return normalize_x(text)
    except ValueError:
        return None


def parse_yc_page(html: str) -> YCProfile:
    """HTML of a YC company page -> profile. Raises YCPageParseError if data is missing."""
    finder = _DataPage()
    finder.feed(html)
    if finder.value is None:
        raise YCPageParseError("no data-page attribute")
    try:
        page = json.loads(finder.value)
        company = page["props"]["company"]
    except (ValueError, KeyError, TypeError) as exc:
        raise YCPageParseError("data-page has no props.company") from exc
    if not isinstance(company, dict):
        raise YCPageParseError("props.company is not an object")
    slug = _str(company.get("slug"))
    name = _str(company.get("name"))
    if not slug or not name:
        raise YCPageParseError("company has no slug or name")
    founders: list[YCFounder] = []
    for raw in company.get("founders") or []:
        if not isinstance(raw, dict) or not _str(raw.get("full_name")):
            continue
        founders.append(
            YCFounder(
                full_name=str(raw["full_name"]).strip(),
                title=_str(raw.get("title")),
                linkedin_url=_linkedin(raw.get("linkedin_url")),
                x_handle=_x(raw.get("twitter_url")),
                is_active=raw.get("is_active") is not False,
            )
        )
    team = company.get("team_size")
    year = company.get("year_founded")
    return YCProfile(
        slug=slug.lower(),
        name=name,
        yc_url=normalize_yc_url(f"ycombinator.com/companies/{slug}"),
        website=_str(company.get("website")),
        batch=_str(company.get("batch_name")) or _str(company.get("batch")),
        one_liner=_str(company.get("one_liner")),
        long_description=_str(company.get("long_description")),
        team_size=team if isinstance(team, int) and team >= 0 else None,
        year_founded=year if isinstance(year, int) else None,
        status=_str(company.get("ycdc_status")),
        tags=tuple(str(t) for t in company.get("tags") or ()),
        founders=tuple(founders),
    )


class YCPageReader:
    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        policy: RetryPolicy | None = None,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
        )
        self._policy = policy or RetryPolicy()
        self._limiter = limiter or RateLimiter(rate=1.0)  # be polite: 1 page/s
        self._sleep = sleep

    def read(self, yc_url: str) -> YCProfile | None:
        url = normalize_yc_url(yc_url)
        request = self._client.build_request("GET", url)
        resp = send_with_retry(
            self._client, request, vendor=VENDOR, policy=self._policy, idempotent=True,
            limiter=self._limiter, sleep=self._sleep,
        )  # fmt: skip
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise VendorError(VENDOR, resp.status_code, "page fetch failed", retryable=False)
        try:
            return parse_yc_page(resp.text)
        except YCPageParseError as exc:
            # Page layout changed: fail loudly, never guess.
            raise VendorError(VENDOR, 200, f"page format changed: {exc}", retryable=False) from exc
