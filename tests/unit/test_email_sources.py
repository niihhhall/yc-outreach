"""Web email sources: Bright Data (Unlocker + SERP), Exa, Tavily search, and their use in the
waterfall. MockTransport only; synthetic data (example.com)."""

from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from outreach.actions.email_waterfall import EmailWaterfall
from outreach.adapters.research import ExtractResult, PageText, SearchResult
from outreach.domain import Company, Confidence, EmailSource, Founder, Stage
from outreach.errors import AuthError, ConfigError
from outreach.services.brightdata import BrightDataSerp, BrightDataUnlocker
from outreach.services.budget import DailyBudget
from outreach.services.exa import ExaSearch
from outreach.services.memory_store import InMemoryStore
from outreach.services.tavily import TavilySearch
from tests.unit.test_airtable import Recorder
from tests.unit.test_email_waterfall import FakeVerifier
from tests.unit.test_research import FakeResearcher

IST = ZoneInfo("Asia/Kolkata")


def _budget(tmp_path: Path, limit: float = 20) -> DailyBudget:
    return DailyBudget("b", limit, tz=IST, directory=tmp_path)


def _client(rec: Recorder) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(rec))


# ---------- Bright Data ----------


def test_unlocker_fetches_and_decodes(tmp_path: Path) -> None:
    rec = Recorder(
        httpx.Response(200, text='<a href="mailto:ada&#64;example.com">mail</a>'),
        httpx.Response(200, headers={"x-brd-error": "target 404"}, text=""),
    )
    u = BrightDataUnlocker("bd", "mcp_unlocker", _budget(tmp_path), client=_client(rec),
                           sleep=lambda _s: None)  # fmt: skip
    out = u.extract(["https://example.com/", "https://example.com/contact",
                     "https://www.linkedin.com/in/ada"])  # fmt: skip
    assert "ada@example.com" in out.pages[0].text
    assert out.failed == ("https://example.com/contact",)
    assert len(rec.requests) == 2  # linkedin never requested
    assert rec.body(0) == {"zone": "mcp_unlocker", "url": "https://example.com/", "format": "raw"}
    assert rec.requests[0].headers["Authorization"] == "Bearer bd"


def test_unlocker_auth_and_zone_errors(tmp_path: Path) -> None:
    ip = Recorder(
        httpx.Response(200, headers={"x-brd-error": "Auth Failed (code: ip_blacklisted)"})
    )
    with pytest.raises(AuthError, match="ip_blacklisted"):
        BrightDataUnlocker("bd", "z", _budget(tmp_path), client=_client(ip)).extract(
            ["https://example.com/"]
        )
    missing = Recorder(httpx.Response(400, text='zone "z" not found'))
    with pytest.raises(ConfigError, match="not found"):
        BrightDataUnlocker("bd", "z", _budget(tmp_path), client=_client(missing)).extract(
            ["https://example.com/"]
        )


def test_unlocker_budget(tmp_path: Path) -> None:
    rec = Recorder()
    out = BrightDataUnlocker("bd", "z", _budget(tmp_path, 0), client=_client(rec)).extract(
        ["https://example.com/"]
    )
    assert out.skipped_budget
    assert rec.requests == []


def test_serp_json_and_blocked_hosts(tmp_path: Path) -> None:
    rec = Recorder(
        httpx.Response(
            200,
            json={"organic": [
                {"link": "https://blog.example.org/post", "title": "T",
                 "description": "bo@example.com"},
                {"link": "https://www.linkedin.com/in/bo", "description": "bo@example.com"},
            ]},
        )
    )  # fmt: skip
    s = BrightDataSerp("bd", "serp_api1", _budget(tmp_path), client=_client(rec))
    out = s.search('"@example.com"')
    assert [h.url for h in out.hits] == ["https://blog.example.org/post"]
    sent = rec.body()["url"]
    assert sent.startswith("https://www.google.com/search?q=%22%40example.com%22")
    assert "brd_json=1" in sent


# ---------- Exa / Tavily search ----------


def test_exa_search_and_out_of_credits(tmp_path: Path) -> None:
    rec = Recorder(
        httpx.Response(200, json={"results": [{"url": "https://example.org/a", "text": "x"}],
                                  "costDollars": {"total": 0.005}}),
        httpx.Response(402, json={"tag": "NO_MORE_CREDITS"}),
    )  # fmt: skip
    budget = DailyBudget("exa", 0.35, tz=IST, directory=tmp_path)
    exa = ExaSearch("exa-key", budget, client=_client(rec), sleep=lambda _s: None)
    assert [h.url for h in exa.search('"@example.com"').hits] == ["https://example.org/a"]
    assert rec.requests[0].headers["x-api-key"] == "exa-key"
    assert budget.used() == pytest.approx(0.005)
    skipped = exa.search("q")
    assert skipped.skipped
    assert "out of credits" in (skipped.note or "")
    assert exa.search("q").skipped  # no further requests once out of credits
    assert len(rec.requests) == 2


def test_tavily_search(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(200, json={
        "results": [{"url": "https://example.com/team", "raw_content": "ada@example.com"}],
        "usage": {"credits": 1},
    }))  # fmt: skip
    budget = _budget(tmp_path, 32)
    out = TavilySearch("tvly", budget, client=_client(rec)).search('"@example.com"')
    assert "ada@example.com" in out.hits[0].text
    assert rec.body()["search_depth"] == "basic"
    assert budget.used() == 1


# ---------- waterfall integration ----------


def hit(url: str, text: str) -> SearchResult:
    return SearchResult(hits=(PageText(url, None, text),))


class FakeSearch:
    def __init__(self, name: str, result: SearchResult | Exception) -> None:
        self.name = name
        self.result = result
        self.queries: list[str] = []

    def search(self, query: str) -> SearchResult:
        self.queries.append(query)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _setup(
    *,
    primary_text: str = "",
    fallback: list[FakeResearcher] | None = None,
    searchers: list[FakeSearch] | None = None,
) -> tuple[EmailWaterfall, InMemoryStore, str]:
    store = InMemoryStore()
    c = store.create_company(
        Company(
            name="Example Co",
            yc_url="https://www.ycombinator.com/companies/example-co",
            website="https://example.com/",
            stage=Stage.RESEARCH,
        )
    )
    assert c.id is not None
    f = store.create_founder(Founder(company_id=c.id, name="Ada Example", stage=Stage.RESEARCH))
    assert f.id is not None
    primary = FakeResearcher(
        ExtractResult(pages=(PageText("https://example.com/", None, primary_text),))
    )
    wf = EmailWaterfall(store, FakeVerifier({}), primary, None,
                        fallback_fetchers=fallback or [], searchers=searchers or [])  # fmt: skip
    return wf, store, f.id


def test_unlocker_fallback_finds_mailto() -> None:
    unlocker = FakeResearcher(
        ExtractResult(pages=(PageText("https://example.com/", None, "mailto:ada@example.com"),))
    )
    search = FakeSearch("tavily", SearchResult())
    wf, store, fid = _setup(primary_text="Contact hello@example.com", fallback=[unlocker],
                            searchers=[search])  # fmt: skip
    res = wf.process_founder(fid)
    f = store.get_founder(fid)
    assert (f.email, f.email_source, f.confidence) == (
        "ada@example.com", EmailSource.PUBLISHED, Confidence.CONFIRMED,
    )  # fmt: skip
    assert res.data["evidence_url"] == "https://example.com/"
    assert search.queries == []  # page evidence was enough


def test_web_search_company_page_is_published_other_page_is_finder() -> None:
    own = FakeSearch(
        "tavily",
        hit("https://www.example.com/team", "ada@example.com"),
    )
    wf, store, fid = _setup(searchers=[own])
    wf.process_founder(fid)
    assert store.get_founder(fid).email_source is EmailSource.PUBLISHED

    other = FakeSearch(
        "tavily",
        hit("https://news.example.org/x", "ada@example.com"),
    )
    wf2, store2, fid2 = _setup(searchers=[other])
    res = wf2.process_founder(fid2)
    f = store2.get_founder(fid2)
    assert (f.email_source, f.confidence) == (EmailSource.FINDER, Confidence.MEDIUM)
    assert res.data["evidence_url"] == "https://news.example.org/x"
    assert other.queries == ['"@example.com"']


def test_social_hits_ignored_and_failing_searchers_skipped() -> None:
    social = FakeSearch(
        "tavily",
        hit("https://www.linkedin.com/in/ada", "ada@example.com"),
    )
    broken = FakeSearch("brightdata_serp", ConfigError('bright data zone "serp_api1" not found'))
    out = FakeSearch("exa", SearchResult(skipped=True, note="exa out of credits"))
    wf, store, fid = _setup(searchers=[social, out, broken])
    res = wf.process_founder(fid)
    assert res.ok
    assert store.get_founder(fid).email is None
    notes = " ".join(res.data["notes"])
    assert "exa: exa out of credits" in notes
    assert "brightdata_serp failed" in notes


def test_search_stops_at_first_hit() -> None:
    first = FakeSearch("tavily", hit("https://example.com/", "ada@example.com"))
    second = FakeSearch("exa", SearchResult())
    wf, _, fid = _setup(searchers=[first, second])
    wf.process_founder(fid)
    assert second.queries == []
