"""yc-oss company directory (https://github.com/yc-oss/api): a daily JSON snapshot of
YC's public company index. Unofficial; can lag a day. Cached on disk (data/ is git-ignored).
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import httpx

from outreach.domain.stages import normalize_yc_url
from outreach.domain.yc import YCDirectoryEntry
from outreach.errors import VendorError
from outreach.services.http import RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

ALL_URL: Final = "https://yc-oss.github.io/api/companies/all.json"
VENDOR: Final = "yc_oss"


def to_entry(raw: dict[str, Any]) -> YCDirectoryEntry | None:
    """yc-oss record -> entry; None when the record has no usable slug/name."""
    slug = str(raw.get("slug") or "").strip().lower()
    name = str(raw.get("name") or "").strip()
    if not slug or not name:
        return None
    try:
        yc_url = normalize_yc_url(str(raw.get("url") or f"ycombinator.com/companies/{slug}"))
    except ValueError:
        return None
    team = raw.get("team_size")
    return YCDirectoryEntry(
        slug=slug,
        name=name,
        yc_url=yc_url,
        website=(raw.get("website") or None),
        batch=raw.get("batch") or None,
        one_liner=raw.get("one_liner") or None,
        long_description=raw.get("long_description") or None,
        team_size=team if isinstance(team, int) and team >= 0 else None,
        industry=raw.get("industry") or None,
        subindustry=raw.get("subindustry") or None,
        tags=tuple(str(t) for t in raw.get("tags") or ()),
        stage=raw.get("stage") or None,
        status=raw.get("status") or None,
        is_hiring=bool(raw.get("isHiring")),
        source_url=raw.get("api") or None,
    )


class YcOssDirectory:
    def __init__(
        self,
        *,
        cache_dir: Path = Path("data/yc-oss"),
        max_age_hours: float = 24.0,
        url: str = ALL_URL,
        client: httpx.Client | None = None,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cache = cache_dir / "all.json"
        self._max_age = max_age_hours * 3600
        self._url = url
        self._client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
        self._policy = policy or RetryPolicy()
        self._sleep = sleep
        self._clock = clock
        self._by_slug: dict[str, YCDirectoryEntry] | None = None

    # ---------- loading ----------
    def _fresh(self) -> bool:
        if not self._cache.is_file():
            return False
        return self._clock() - self._cache.stat().st_mtime < self._max_age

    def _download(self) -> list[dict[str, Any]]:
        request = self._client.build_request("GET", self._url)
        resp = send_with_retry(
            self._client, request, vendor=VENDOR, policy=self._policy, idempotent=True,
            sleep=self._sleep,
        )  # fmt: skip
        if resp.status_code != 200:
            raise VendorError(VENDOR, resp.status_code, "download failed", retryable=False)
        data = resp.json()
        if not isinstance(data, list):
            raise VendorError(VENDOR, 200, "unexpected payload", retryable=False)
        self._cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._cache.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self._cache)
        log.info("yc_oss_downloaded", extra={"companies": len(data)})
        return data

    def _load(self) -> dict[str, YCDirectoryEntry]:
        if self._by_slug is not None:
            return self._by_slug
        if self._fresh():
            raw = json.loads(self._cache.read_text(encoding="utf-8"))
        else:
            try:
                raw = self._download()
            except VendorError:
                if not self._cache.is_file():
                    raise
                log.warning("yc_oss_stale_cache_used")
                raw = json.loads(self._cache.read_text(encoding="utf-8"))
        index: dict[str, YCDirectoryEntry] = {}
        for item in raw:
            entry = to_entry(item) if isinstance(item, dict) else None
            if entry is not None:
                index[entry.slug] = entry
        self._by_slug = index
        return index

    # ---------- CompanyDirectory ----------
    def get(self, slug: str) -> YCDirectoryEntry | None:
        return self._load().get(slug.strip().lower())

    def find_by_name(self, name: str) -> list[YCDirectoryEntry]:
        key = name.strip().casefold()
        if not key:
            return []
        return [e for e in self._load().values() if e.name.casefold() == key]
