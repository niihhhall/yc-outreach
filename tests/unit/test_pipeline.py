"""`outreach run`: pasted Airtable rows + every stage in order, with fakes. Synthetic data."""

from __future__ import annotations

import httpx

from outreach.actions.brief import BriefAndPlan
from outreach.actions.email_waterfall import EmailWaterfall
from outreach.actions.intake import Intake
from outreach.actions.pipeline import Pipeline
from outreach.actions.research import Research
from outreach.domain import Stage
from outreach.domain.yc import YCDirectoryEntry
from outreach.services.airtable import AirtableStore
from outreach.services.http import RateLimiter
from outreach.services.memory_store import InMemoryStore
from tests.unit.test_airtable import Recorder
from tests.unit.test_brief import GOOD as GOOD_BRIEF
from tests.unit.test_email_waterfall import FakeVerifier
from tests.unit.test_intake import EXAMPLE, PLYXL, FakeDirectory, FakeLLM, FakePages

YC = "https://www.ycombinator.com/companies/"


def intake(store: InMemoryStore) -> Intake:
    return Intake(store, FakeDirectory(PLYXL), FakePages(EXAMPLE))


def test_pasted_rows_filled_in_place_and_reported() -> None:
    store = InMemoryStore()
    good = store.paste_company("ycombinator.com/companies/Example-Co/?utm=x")
    bad = store.paste_company("https://example.com/not-yc")
    ghost = store.paste_company(YC + "ghost-co")
    report = intake(store).adopt_pasted()
    assert [c.id for c in report.created] == [good]  # same row, no duplicate
    c = store.get_company(good)
    assert (c.name, c.yc_url, c.stage) == ("Example Co", YC + "example-co", Stage.INTAKE)
    assert report.invalid == [f"{bad}: https://example.com/not-yc"]
    assert report.not_found == [f"{ghost}: {YC}ghost-co"]
    assert store.list_pasted_companies() == [
        (bad, "https://example.com/not-yc"),
        (ghost, YC + "ghost-co"),
    ]  # left for the operator


def test_pasted_canonical_url_is_adopted() -> None:
    # The pasted row is itself visible to find_company_by_yc_url (as on Airtable).
    store = InMemoryStore()
    rid = store.paste_company(YC + "example-co")
    report = intake(store).adopt_pasted()
    assert [c.id for c in report.created] == [rid]
    assert report.duplicates == []


def test_pasted_duplicate_left_untouched() -> None:
    store = InMemoryStore()
    intake(store).run([YC + "plyxl"])
    dup = store.paste_company(YC + "plyxl")
    report = intake(store).adopt_pasted()
    assert report.duplicates == [f"{dup}: {YC}plyxl"]
    assert len(store.list_companies()) == 1
    assert store.list_pasted_companies() == [(dup, YC + "plyxl")]


def test_pasted_renamed_slug_duplicate_left_untouched() -> None:
    store = InMemoryStore()
    renamed = YCDirectoryEntry(slug="plyxl-old", name="Plyxl", yc_url=YC + "plyxl")
    directory = FakeDirectory(PLYXL, renamed)
    Intake(store, directory, FakePages(EXAMPLE)).run([YC + "plyxl"])
    rid = store.paste_company(YC + "plyxl-old")
    report = Intake(store, directory, FakePages(EXAMPLE)).adopt_pasted()
    assert report.duplicates == [f"{rid}: {YC}plyxl-old"]  # old slug resolves to a stored one
    assert report.created == []
    assert len(store.list_companies()) == 1
    assert store.list_pasted_companies() == [(rid, YC + "plyxl-old")]


def test_run_chains_stages_and_rerun_continues() -> None:
    store = InMemoryStore()
    store.paste_company(YC + "example-co")
    research = Research(store, FakeDirectory(), FakePages(EXAMPLE), None, None)
    emails = EmailWaterfall(store, FakeVerifier({}))
    llm = FakeLLM(GOOD_BRIEF)
    p = Pipeline(store, intake(store), research, emails, BriefAndPlan(store, llm))
    report = p.run([YC + "plyxl"])
    assert len(report.intake.created) == 2
    assert report.stages["research"]["ok"] == 1  # Example Co (Plyxl has no fake page)
    assert report.stages["emails"]["ok"] == 4  # four active synthetic founders
    stages = {c.name: c.stage for c in store.list_companies()}
    assert stages["Example Co"] is Stage.PLAN
    assert stages["Plyxl"] is Stage.INTAKE  # research failed: page not found, reported
    assert any("YC company page not found" in f for f in report.failures)
    again = p.run()
    assert again.stages["research"] == {"ok": 0, "skipped": 0, "failed": 1}  # only Plyxl retried
    assert again.stages.get("emails", {}).get("ok", 0) == 0


def test_missing_keys_skip_stages() -> None:
    store = InMemoryStore()
    research = Research(store, FakeDirectory(), FakePages(EXAMPLE), None, None)
    p = Pipeline(store, intake(store), research, None, None)
    report = p.run([], draft=True)
    assert report.skipped_stages == ["emails (no verifier key)", "brief (no LLM key)",
                                     "draft + gate (no LLM key)"]  # fmt: skip


def test_airtable_pasted_rows_query_and_patch_in_place() -> None:
    rec = Recorder(
        httpx.Response(200, json={"records": [
            {"id": "recPASTED00000001", "fields": {"yc_url": "ycombinator.com/companies/a"}},
            {"id": "recPASTED00000002", "fields": {}},
        ]}),
        httpx.Response(200, json={"id": "recPASTED00000001", "fields": {
            "name": "A", "yc_url": YC + "a", "stage": "intake"}}),
    )  # fmt: skip
    store = AirtableStore("patTEST", "appBASE0000000001",
                          client=httpx.Client(transport=httpx.MockTransport(rec)),
                          limiter=RateLimiter(rate=1e9), sleep=lambda _s: None)  # fmt: skip
    rows = store.list_pasted_companies()
    assert rows == [("recPASTED00000001", "ycombinator.com/companies/a")]
    assert rec.param("filterByFormula", 0) == "AND({stage}='', {yc_url}!='')"
    from outreach.domain import Company

    adopted = store.adopt_pasted_company(
        "recPASTED00000001", Company(name="A", yc_url=YC + "a", stage=Stage.INTAKE)
    )
    assert adopted.id == "recPASTED00000001"
    assert rec.requests[1].method == "PATCH"
    assert rec.body(1)["fields"]["name"] == "A"
