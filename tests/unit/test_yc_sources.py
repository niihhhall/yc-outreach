"""yc-oss directory + YC page parser/reader (MockTransport, no network)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from outreach.errors import VendorError
from outreach.services.http import RateLimiter
from outreach.services.yc_oss import YcOssDirectory, to_entry
from outreach.services.yc_page import YCPageParseError, YCPageReader, parse_yc_page
from tests.unit.test_airtable import Recorder

FIX = Path(__file__).resolve().parents[1] / "fixtures"
PLYXL: dict[str, Any] = json.loads((FIX / "yc_oss_plyxl.json").read_text(encoding="utf-8"))
PAGE = (FIX / "yc_page_example.html").read_text(encoding="utf-8")

SYNTH = [
    PLYXL,
    {"slug": "example-co", "name": "Example Co", "website": "https://example.com/",
     "batch": "Winter 2027", "url": "https://www.ycombinator.com/companies/example-co",
     "team_size": 4, "tags": ["B2B"], "isHiring": True},
    {"slug": "twin-a", "name": "Twin", "url": "https://www.ycombinator.com/companies/twin-a"},
    {"slug": "twin-b", "name": "Twin", "url": "https://www.ycombinator.com/companies/twin-b"},
    {"slug": "", "name": "No Slug"},
    "not a dict",
]  # fmt: skip


# ---------- yc-oss ----------


def test_to_entry_real_plyxl_record() -> None:
    e = to_entry(PLYXL)
    assert e is not None
    assert e.slug == "plyxl"
    assert e.name == "Plyxl"
    assert e.yc_url == "https://www.ycombinator.com/companies/plyxl"
    assert e.website == "https://plyxl.com/"
    assert e.batch == "Winter 2027"
    assert e.team_size == 4
    assert "AI" in e.tags
    assert e.source_url == "https://yc-oss.github.io/api/batches/winter-2027/plyxl.json"


def _dir(tmp_path: Path, rec: Recorder, **kw: Any) -> YcOssDirectory:
    return YcOssDirectory(
        cache_dir=tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(rec)),
        sleep=lambda _s: None,
        **kw,
    )


def test_directory_downloads_caches_and_indexes(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(200, json=SYNTH))
    d = _dir(tmp_path, rec)
    assert d.get("PLYXL") is not None
    assert d.get("missing") is None
    assert [e.slug for e in d.find_by_name("example co")] == ["example-co"]
    assert len(d.find_by_name("Twin")) == 2
    assert d.find_by_name("  ") == []
    assert (tmp_path / "all.json").is_file()
    # second instance uses the fresh cache: no request
    rec2 = Recorder()
    assert _dir(tmp_path, rec2).get("example-co") is not None
    assert rec2.requests == []


def test_directory_refreshes_stale_cache_and_falls_back(tmp_path: Path) -> None:
    (tmp_path / "all.json").write_text(json.dumps(SYNTH), encoding="utf-8")
    old = time.time() - 48 * 3600
    os.utime(tmp_path / "all.json", (old, old))
    rec = Recorder(*[httpx.Response(503) for _ in range(4)])
    d = _dir(tmp_path, rec)
    assert d.get("plyxl") is not None  # stale cache used when download fails
    assert len(rec.requests) == 4


def test_directory_no_cache_and_download_fails(tmp_path: Path) -> None:
    d = _dir(tmp_path, Recorder(httpx.Response(404)))
    with pytest.raises(VendorError):
        d.get("plyxl")


# ---------- YC page ----------


def test_parse_synthetic_page() -> None:
    p = parse_yc_page(PAGE)
    assert p.slug == "example-co"
    assert p.name == "Example Co"
    assert p.yc_url == "https://www.ycombinator.com/companies/example-co"
    assert p.website == "https://example.com/"
    assert p.batch == "Winter 2027"
    assert p.team_size == 4
    assert len(p.founders) == 5
    active = p.active_founders
    assert [f.title for f in active] == [
        "Founder/CEO", "Founder/COO", "Founder/COO + President", "Founder/CTO",
    ]  # fmt: skip
    assert active[0].linkedin_url == "https://www.linkedin.com/in/ada-example"
    assert active[0].x_handle is None
    assert active[1].x_handle is None  # empty string -> None
    assert active[2].full_name == "Cy O'Example"  # HTML entities decoded
    assert active[2].linkedin_url == "https://www.linkedin.com/in/cy-oexample"
    assert active[2].x_handle == "cy_example"  # /following stripped
    assert active[3].x_handle == "diexample"  # ?s=11 stripped, lowercased


@pytest.mark.parametrize(
    "doc",
    [
        "<html><body>no data</body></html>",
        '<div data-page="not json"></div>',
        '<div data-page="{&quot;props&quot;:{}}"></div>',
        '<div data-page="{&quot;props&quot;:{&quot;company&quot;:'
        '{&quot;name&quot;:&quot;X&quot;}}}"></div>',
    ],
)
def test_parse_rejects_bad_pages(doc: str) -> None:
    with pytest.raises(YCPageParseError):
        parse_yc_page(doc)


def _reader(rec: Recorder) -> YCPageReader:
    return YCPageReader(
        client=httpx.Client(transport=httpx.MockTransport(rec)),
        limiter=RateLimiter(rate=1e9),
        sleep=lambda _s: None,
    )


def test_reader_fetches_canonical_url() -> None:
    rec = Recorder(httpx.Response(200, text=PAGE))
    profile = _reader(rec).read("ycombinator.com/companies/Example-Co/")
    assert profile is not None
    assert str(rec.requests[0].url) == "https://www.ycombinator.com/companies/example-co"


def test_reader_404_and_layout_change() -> None:
    assert _reader(Recorder(httpx.Response(404))).read("ycombinator.com/companies/x") is None
    with pytest.raises(VendorError, match="format changed"):
        _reader(Recorder(httpx.Response(200, text="<html></html>"))).read(
            "ycombinator.com/companies/x"
        )
