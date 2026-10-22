"""Stage research with fakes. Synthetic data only (Example Co page fixture)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from outreach.actions.research import Research, website_urls, yc_facts
from outreach.adapters.research import ExtractResult, PageText
from outreach.domain import (
    Company,
    Fact,
    FactKind,
    ModelRole,
    RecordKind,
    Stage,
    SuppressionReason,
    suppression_for,
)
from outreach.errors import AuthError, LLMParseError, VendorError
from outreach.services.airtable import from_record, to_fields
from outreach.services.budget import DailyBudget
from outreach.services.memory_store import InMemoryStore
from outreach.services.tavily import TavilyResearcher
from tests.conftest import make_founder
from tests.unit.test_airtable import Recorder
from tests.unit.test_intake import EXAMPLE, FakeDirectory, FakeLLM, FakePages, entry

IST = ZoneInfo("Asia/Kolkata")
YC_URL = "https://www.ycombinator.com/companies/example-co"


class FakeResearcher:
    def __init__(self, result: ExtractResult) -> None:
        self.result = result
        self.calls: list[list[str]] = []

    def extract(self, urls: list[str]) -> ExtractResult:
        self.calls.append(urls)
        return self.result


HOME = PageText(
    url="https://example.com/", title="Example Co", text="Example Co sells to ops teams."
)
SITE_FACTS = {
    "facts": [
        {"kind": "icp", "text": "Built for operations teams", "source_url": "https://example.com"},
        {
            "kind": "pricing",
            "text": "Free plan, then per seat",
            "source_url": "https://example.com/",
        },
        {"kind": "signal", "text": "Raised $9B", "source_url": "https://evil.example.org/"},
    ]
}


def setup(
    *, researcher: Any = None, llm: Any = None, directory: Any = None, **company: Any
) -> tuple[Research, InMemoryStore, str]:
    store = InMemoryStore()
    data: dict[str, Any] = {"name": "Example Co", "yc_url": YC_URL, "stage": Stage.INTAKE}
    data.update(company)
    c = store.create_company(Company(**data))
    assert c.id is not None
    directory = directory or FakeDirectory(entry("example-co", "Example Co", is_hiring=True))
    research = Research(store, directory, FakePages(EXAMPLE), researcher, llm)
    return research, store, c.id


def test_website_urls() -> None:
    assert website_urls("https://Example.com/") == [
        "https://example.com/",
        "https://example.com/about",
    ]
    assert website_urls("example.com") == ["https://example.com/", "https://example.com/about"]
    assert website_urls(None) == []
    assert website_urls("ftp://example.com") == []


def test_yc_facts_are_deterministic_and_capped() -> None:
    facts = yc_facts(EXAMPLE, entry("example-co", "Example Co", is_hiring=True))
    assert [k for k, _, _ in facts] == [FactKind.PRODUCT, FactKind.STAGE, FactKind.SIGNAL]
    assert facts[1][1] == "YC Winter 2027, team of 4, founded 2026"
    assert all(u.startswith("https://") for _, _, u in facts)


def test_full_research() -> None:
    researcher = FakeResearcher(ExtractResult(pages=(HOME,), failed=("https://example.com/about",)))
    llm = FakeLLM(SITE_FACTS)
    research, store, cid = setup(researcher=researcher, llm=llm)
    res = research.research_company(cid)
    assert res.ok, res.error
    founders = store.list_founders(cid)
    assert [f.title for f in founders] == [
        "Founder/CEO", "Founder/COO", "Founder/COO + President", "Founder/CTO",
    ]  # fmt: skip
    assert all(f.stage is Stage.RESEARCH for f in founders)
    assert founders[2].x_handle == "cy_example"
    assert founders[0].email is None  # emails come later, never from research
    company = store.get_company(cid)
    assert company.stage is Stage.RESEARCH
    assert company.website == "https://example.com/"  # filled from the YC page
    ids = [f.id for f in company.facts]
    assert ids == ["f1", "f2", "f3", "f4", "f5"]
    texts = [f.text for f in company.facts]
    assert "Built for operations teams" in texts
    assert "Raised $9B" not in texts  # cited a page we never fetched -> dropped
    assert researcher.calls == [["https://example.com/", "https://example.com/about"]]
    assert llm.calls[0][0] is ModelRole.BRAIN_CHEAP
    assert res.data["founders_created"] == 4


def test_rerun_skips_and_partial_rerun_does_not_duplicate() -> None:
    research, store, cid = setup()
    assert research.research_company(cid).ok
    assert research.research_company(cid).data == {"skipped": True}
    # simulate a crash after founders were stored but before the stage was marked
    company = store.get_company(cid)
    research2 = Research(store, FakeDirectory(), FakePages(EXAMPLE), None, None)
    store._companies[cid] = company.model_copy(update={"stage": Stage.INTAKE})
    res = research2.research_company(cid)
    assert res.data["founders_created"] == 0
    assert res.data["founders_existing"] == 4
    assert len(store.list_founders(cid)) == 4


def test_suppressed_founder_not_stored() -> None:
    research, store, cid = setup()
    cy = make_founder(
        id=None, email=None, linkedin_url="https://linkedin.com/in/cy-oexample", x_handle=None
    )
    store.add_suppression(suppression_for(cy, SuppressionReason.NOT_INTERESTED, datetime.now(UTC)))
    res = research.research_company(cid)
    assert res.data["founders_suppressed"] == 1
    assert "Cy O'Example" not in [f.name for f in store.list_founders(cid)]


def test_without_researcher_still_gets_yc_facts() -> None:
    research, store, cid = setup()
    res = research.research_company(cid)
    assert res.ok
    assert len(store.get_company(cid).facts) == 3
    assert "website facts skipped" in res.data["notes"][0]


@pytest.mark.parametrize(
    ("result", "note"),
    [
        (ExtractResult(skipped_budget=True), "budget"),
        (ExtractResult(failed=("https://example.com/",)), "not fetchable"),
    ],
)
def test_website_problems_are_notes_not_failures(result: ExtractResult, note: str) -> None:
    research, _, cid = setup(researcher=FakeResearcher(result), llm=FakeLLM({"facts": []}))
    res = research.research_company(cid)
    assert res.ok
    assert note in " ".join(res.data["notes"])


def test_llm_parse_failure_is_a_note() -> None:
    class BadLLM(FakeLLM):
        def complete_json(self, *a: Any, **kw: Any) -> Any:
            raise LLMParseError("brain-cheap", "m", ["x"], "")

    research, store, cid = setup(
        researcher=FakeResearcher(ExtractResult(pages=(HOME,))), llm=BadLLM({})
    )
    res = research.research_company(cid)
    assert res.ok
    assert "human review" in res.data["notes"][0]
    assert store.get_stage(RecordKind.COMPANY, cid) is Stage.RESEARCH


def test_page_missing_fails_stage_and_batch_continues() -> None:
    research, store, cid = setup(yc_url="https://www.ycombinator.com/companies/ghost")
    other = store.create_company(Company(name="Example Co 2", yc_url=YC_URL, stage=Stage.INTAKE))
    results = research.run()
    assert not results[cid].ok
    assert results[cid].error == "YC company page not found"
    assert other.id is not None
    assert results[other.id].ok
    assert store.get_stage(RecordKind.COMPANY, cid) is Stage.INTAKE


def test_vendor_error_reported_per_company() -> None:
    class Boom(FakeResearcher):
        def extract(self, urls: list[str]) -> ExtractResult:
            raise AuthError("tavily rejected the API key (401)")

    research, _, cid = setup(researcher=Boom(ExtractResult()), llm=FakeLLM({"facts": []}))
    results = research.run([cid])
    assert not results[cid].ok
    assert "AuthError" in (results[cid].error or "")


def test_facts_roundtrip_airtable_json() -> None:
    c = Company(
        id="recCOMPANY0000001", name="Example Co", yc_url=YC_URL,
        facts=[Fact(id="f1", kind=FactKind.ICP, text="Ops teams", source_url="https://example.com/")],
    )  # fmt: skip
    fields = to_fields(c, for_update=False)
    assert json.loads(fields["facts"]) == [
        {"id": "f1", "kind": "icp", "text": "Ops teams", "source_url": "https://example.com/"}
    ]
    back = from_record(Company, {"id": c.id, "fields": fields})
    assert back.facts == c.facts
    assert "facts" not in to_fields(c.model_copy(update={"facts": []}), for_update=False)
    assert from_record(Company, {"id": c.id, "fields": {"name": "X", "yc_url": YC_URL}}).facts == []


# ---------- budget ----------


def test_daily_budget_resets_at_ist_midnight(tmp_path: Path) -> None:
    now = [datetime(2026, 10, 21, 18, 0, tzinfo=UTC)]  # 23:30 IST
    b = DailyBudget("t", 5, tz=IST, directory=tmp_path, now=lambda: now[0])
    b.consume(4)
    assert b.remaining() == 1
    now[0] += timedelta(minutes=31)  # 00:01 IST next day
    assert b.remaining() == 5


# ---------- tavily ----------


def _tavily(rec: Recorder, tmp_path: Path, limit: float = 32) -> TavilyResearcher:
    budget = DailyBudget("tavily", limit, tz=IST, directory=tmp_path)
    return TavilyResearcher(
        "tvly-test", budget, client=httpx.Client(transport=httpx.MockTransport(rec)),
        sleep=lambda _s: None,
    )  # fmt: skip


def test_tavily_extract(tmp_path: Path) -> None:
    rec = Recorder(
        httpx.Response(
            200,
            json={
                "results": [{"url": "https://example.com/", "title": "Ex", "raw_content": "hi"}],
                "failed_results": [{"url": "https://example.com/about", "error": "404"}],
                "usage": {"credits": 1},
            },
        )
    )
    t = _tavily(rec, tmp_path)
    out = t.extract(["https://example.com/", "https://example.com/about", "https://example.com/"])
    assert [p.url for p in out.pages] == ["https://example.com/"]
    assert out.failed == ("https://example.com/about",)
    body = rec.body()
    assert body["urls"] == ["https://example.com/", "https://example.com/about"]
    assert body["extract_depth"] == "basic"
    assert rec.requests[0].headers["Authorization"] == "Bearer tvly-test"
    assert DailyBudget("tavily", 32, tz=IST, directory=tmp_path).used() == 1


def test_tavily_budget_refuses_before_request(tmp_path: Path) -> None:
    rec = Recorder()
    out = _tavily(rec, tmp_path, limit=0).extract(["https://example.com/"])
    assert out.skipped_budget
    assert rec.requests == []


def test_tavily_errors(tmp_path: Path) -> None:
    with pytest.raises(AuthError):
        _tavily(Recorder(httpx.Response(401)), tmp_path).extract(["https://example.com/"])
    with pytest.raises(VendorError):
        _tavily(Recorder(httpx.Response(400)), tmp_path).extract(["https://example.com/"])
