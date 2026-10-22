"""`outreach run`: pasted Airtable rows + every stage in order, with fakes. Synthetic data."""

from __future__ import annotations

import httpx

from outreach.actions.brief import BriefAndPlan
from outreach.actions.email_waterfall import EmailWaterfall
from outreach.actions.intake import Intake
from outreach.actions.pipeline import Pipeline
from outreach.actions.research import Research
from outreach.adapters.email import Verification
from outreach.adapters.research import ExtractResult, PageText
from outreach.domain import Company, RecordKind, Stage
from outreach.domain.yc import YCDirectoryEntry
from outreach.errors import VendorError
from outreach.services.airtable import AirtableStore
from outreach.services.http import RateLimiter
from outreach.services.memory_store import InMemoryStore
from tests.unit.test_airtable import Recorder
from tests.unit.test_brief import GOOD as GOOD_BRIEF
from tests.unit.test_email_waterfall import FakeVerifier
from tests.unit.test_intake import EXAMPLE, PLYXL, FakeDirectory, FakeLLM, FakePages
from tests.unit.test_research import FakeResearcher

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


class PartialRowsAirtable:
    """Airtable fake: companies rows with a canonical yc_url and no name (half-filled pasted
    rows). Answers the yc_url lookup (honouring RECORD_ID()!= exclusion) and the pasted list."""

    def __init__(self, rows: dict[str, str]) -> None:
        self.rows = rows  # record id -> yc_url
        self.writes: list[httpx.Request] = []

    def __call__(self, r: httpx.Request) -> httpx.Response:
        if r.method != "GET":
            self.writes.append(r)
            return httpx.Response(500)
        formula = r.url.params.get("filterByFormula") or ""
        out = []
        for rid, url in self.rows.items():
            pasted_list = formula.startswith("AND({stage}=''")
            lookup = f"{{yc_url}}='{url}'" in formula and f"RECORD_ID()!='{rid}'" not in formula
            if pasted_list or lookup:
                out.append({"id": rid, "fields": {"yc_url": url}})
        return httpx.Response(200, json={"records": out})


def test_partial_airtable_row_is_a_match_not_absent() -> None:
    # A matching row that fails Company validation (no name) must never read as "absent".
    fake = PartialRowsAirtable({"recPARTIAL0000001": YC + "plyxl"})
    store = AirtableStore("patTEST", "appBASE0000000001",
                          client=httpx.Client(transport=httpx.MockTransport(fake)),
                          limiter=RateLimiter(rate=1e9), sleep=lambda _s: None)  # fmt: skip
    found = store.find_company_by_yc_url(YC + "plyxl")
    assert found is not None
    assert (found.id, found.yc_url, found.stage) == ("recPARTIAL0000001", YC + "plyxl", None)
    # file path: intake.run must report a duplicate, never create a second row
    report = Intake(store, FakeDirectory(PLYXL), FakePages(EXAMPLE)).run([YC + "plyxl"])
    assert report.duplicates == [YC + "plyxl"]
    assert report.created == []
    # pasted path: two half-filled rows of one company, each sees the other as a duplicate
    fake.rows["recPASTED00000001"] = YC + "plyxl"
    pasted = Intake(store, FakeDirectory(PLYXL), FakePages(EXAMPLE)).adopt_pasted()
    assert sorted(pasted.duplicates) == [f"recPARTIAL0000001: {YC}plyxl",
                                         f"recPASTED00000001: {YC}plyxl"]  # fmt: skip
    assert pasted.created == []
    assert fake.writes == []  # no POST (create) and no PATCH (adopt)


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


TEAM_PAGE = ExtractResult(pages=(PageText("https://example.com/team", "Team", "ada@example.com"),))


def _company(store: InMemoryStore) -> Company:
    (company,) = store.list_companies()
    return company


def _founder_stages(store: InMemoryStore) -> set[Stage | None]:
    return {f.stage for f in store.list_founders(_company(store).id or "")}


def test_missing_email_key_then_next_run_finds_emails_and_plans() -> None:
    # G4 (a): run 1 has no verifier key. Brief runs (facts only); plan waits for the email
    # lookup. Run 2 has the key: founders get emails although the company is past research.
    store = InMemoryStore()
    research = Research(store, FakeDirectory(), FakePages(EXAMPLE), None, None)
    llm = FakeLLM(GOOD_BRIEF)
    first = Pipeline(store, intake(store), research, None, BriefAndPlan(store, llm)).run(
        [YC + "example-co"]
    )
    assert _company(store).stage is Stage.BRIEF
    assert any("waiting for email lookup" in f for f in first.failures)
    pages, verifier = FakeResearcher(TEAM_PAGE), FakeVerifier({})
    emails = EmailWaterfall(store, verifier, pages)
    p = Pipeline(store, intake(store), research, emails, BriefAndPlan(store, llm))
    second = p.run()
    assert second.stages["emails"] == {"ok": 4, "skipped": 0, "failed": 0}
    assert _founder_stages(store) == {Stage.VERIFY}
    assert _company(store).stage is Stage.PLAN
    assert len(llm.calls) == 1  # brief finished in run 1: not re-called
    spent = (len(pages.calls), len(verifier.calls))
    assert spent[0] == 1
    assert spent[1] >= 1
    p.run()
    assert (len(pages.calls), len(verifier.calls)) == spent  # no credits spent twice
    assert len(llm.calls) == 1


def test_failed_email_lookup_is_retried_next_run() -> None:
    # G4 (a): run 1 has a key but the verifier is down; run 2 completes the lookup.
    class Down:
        def __init__(self) -> None:
            self.calls = 0

        def verify(self, email: str) -> Verification:
            self.calls += 1
            raise VendorError("reoon", 503, "down", retryable=True)

    store = InMemoryStore()
    research = Research(store, FakeDirectory(), FakePages(EXAMPLE), None, None)
    llm = FakeLLM(GOOD_BRIEF)
    down = Down()
    brief = BriefAndPlan(store, llm)
    first = Pipeline(
        store, intake(store), research, EmailWaterfall(store, down, FakeResearcher(TEAM_PAGE)),
        brief,
    ).run([YC + "example-co"])  # fmt: skip
    assert first.stages["emails"]["failed"] == 4
    assert _company(store).stage is Stage.BRIEF  # plan waits: pitch order needs emails
    pages, verifier = FakeResearcher(TEAM_PAGE), FakeVerifier({})
    p = Pipeline(store, intake(store), research, EmailWaterfall(store, verifier, pages), brief)
    second = p.run()
    assert second.stages["emails"]["ok"] == 4
    assert _founder_stages(store) == {Stage.VERIFY}
    assert _company(store).stage is Stage.PLAN
    assert len(llm.calls) == 1
    spent = (len(pages.calls), len(verifier.calls), down.calls)
    p.run()
    assert (len(pages.calls), len(verifier.calls), down.calls) == spent


def test_failed_plan_is_retried_next_run() -> None:
    # G4 (b): brief succeeds, plan fails. The next run plans it without re-briefing.
    class PlanFailsOnce(InMemoryStore):
        def __init__(self) -> None:
            super().__init__()
            self.fail_plan = True

        def mark_stage(self, kind: RecordKind, record_id: str, stage: Stage) -> None:
            if stage is Stage.PLAN and self.fail_plan:
                self.fail_plan = False
                raise VendorError("airtable", 503, "down", retryable=True)
            super().mark_stage(kind, record_id, stage)

    store = PlanFailsOnce()
    research = Research(store, FakeDirectory(), FakePages(EXAMPLE), None, None)
    llm = FakeLLM(GOOD_BRIEF)
    verifier = FakeVerifier({})
    p = Pipeline(store, intake(store), research, EmailWaterfall(store, verifier),
                 BriefAndPlan(store, llm))  # fmt: skip
    first = p.run([YC + "example-co"])
    assert _company(store).stage is Stage.BRIEF
    assert any(f.startswith("brief ") for f in first.failures)
    second = p.run()
    assert _company(store).stage is Stage.PLAN
    assert second.stages["brief"] == {"ok": 1, "skipped": 1, "failed": 0}
    assert len(llm.calls) == 1  # brief not re-called
    p.run()
    assert len(llm.calls) == 1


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
