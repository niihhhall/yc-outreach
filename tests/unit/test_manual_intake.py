"""Manual intake (MARKEYE-89): a company with no YC page, typed by the operator (name, role,
email, website). The YC page is never read for it. Synthetic data only."""

from __future__ import annotations

from typing import Any

import pytest
from typer.testing import CliRunner

from outreach import cli
from outreach.actions.intake import ManualIntake
from outreach.actions.research import Research
from outreach.adapters.research import ExtractResult, PageText
from outreach.domain import Company, Confidence, EmailSource, Stage, SuppressionReason
from outreach.domain.manual import MANUAL_BATCH, is_manual, manual_slug, manual_yc_url
from outreach.domain.models import suppression_for
from outreach.services.memory_store import InMemoryStore
from tests.conftest import REPO_CONFIG, make_founder
from tests.unit.test_intake import FakeDirectory, FakeLLM, FakePages
from tests.unit.test_research import FakeResearcher

WEBSITE = "https://operator.example.com"
EMAIL = "operator@example.com"

HOME = PageText(url="https://operator.example.com/", title="Operator Co",
                text="Operator Co runs outbound for early-stage startups.")  # fmt: skip
FACTS = {
    "facts": [
        {"kind": "product", "text": "Runs outbound for early-stage startups",
         "source_url": "https://operator.example.com/"},
        {"kind": "icp", "text": "Early-stage startups", "source_url": "https://operator.example.com"},
    ]
}  # fmt: skip


def manual(store: InMemoryStore) -> ManualIntake:
    return ManualIntake(store)


def add(m: ManualIntake, **kw: Any) -> Any:
    args: dict[str, Any] = {"company": "Operator Co", "website": WEBSITE, "name": "Ada Operator",
                            "role": "Founder/CEO", "email": EMAIL}  # fmt: skip
    args.update(kw)
    return m.add(**args)


def test_slug_and_url() -> None:
    assert manual_slug("Operator Co!") == "operator-co"
    url = manual_yc_url("Operator Co", WEBSITE)
    assert url.startswith("https://www.ycombinator.com/companies/manual-operator-co-")
    assert url == manual_yc_url("  operator   co ", "https://www.operator.example.com/")  # same
    with pytest.raises(ValueError, match="company name"):
        manual_slug("!!!")


def test_creates_company_and_founder_ready_for_research() -> None:
    store = InMemoryStore()
    report = add(manual(store))
    assert report.ok
    (company,) = store.list_companies()
    assert (company.name, company.website, company.batch) == ("Operator Co", WEBSITE, MANUAL_BATCH)
    assert company.stage is Stage.INTAKE  # the normal research stage picks it up
    assert is_manual(company)
    (founder,) = store.list_founders(company.id or "")
    assert (founder.name, founder.title, founder.email) == ("Ada Operator", "Founder/CEO", EMAIL)
    # an address the operator typed is the strongest source we can have
    assert founder.email_source is EmailSource.PUBLISHED
    assert founder.confidence is Confidence.CONFIRMED
    assert founder.stage is Stage.VERIFY  # the email stages are skipped, send re-verifies it


def test_same_person_twice_is_a_duplicate_not_a_second_company() -> None:
    """A person is the same when the email is the same (case and spaces ignored)."""
    store = InMemoryStore()
    m = manual(store)
    assert add(m).ok
    again = add(m, email="  OPERATOR@Example.com ")
    assert again.duplicate_founder
    assert len(store.list_companies()) == 1
    assert len(store.list_founders(store.list_companies()[0].id or "")) == 1


def test_two_different_people_with_the_same_name_can_both_be_added() -> None:
    """Two 'Alex Kim' at one company are two people: the email tells them apart."""
    store = InMemoryStore()
    m = manual(store)
    assert add(m, name="Alex Kim", email="alex.one@example.com").ok
    second = add(m, name="Alex Kim", email="alex.two@example.com")
    assert second.ok
    assert not second.duplicate_founder
    (company,) = store.list_companies()
    assert len(store.list_founders(company.id or "")) == 2


def test_the_same_email_on_another_company_is_not_a_duplicate_here() -> None:
    store = InMemoryStore()
    m = manual(store)
    assert add(m).ok
    other = add(m, company="Second Co", website="https://second.example.org")
    assert other.ok
    assert len(store.list_companies()) == 2


def test_second_founder_joins_the_same_company() -> None:
    store = InMemoryStore()
    m = manual(store)
    add(m)
    second = add(m, name="Bo Operator", role="Founder/CTO", email="bo@example.com")
    assert second.ok
    (company,) = store.list_companies()
    assert sorted(f.name for f in store.list_founders(company.id or "")) == [
        "Ada Operator", "Bo Operator",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"website": "operator"}, "website"),
        ({"website": "ftp://operator.example.com"}, "website"),
        ({"email": "not-an-email"}, "email"),
        ({"name": "  "}, "name"),
        ({"company": "!!!"}, "company name"),
    ],
)
def test_bad_input_is_refused_before_anything_is_stored(kw: dict[str, Any], message: str) -> None:
    store = InMemoryStore()
    with pytest.raises(ValueError, match=message):
        add(manual(store), **kw)
    assert store.list_companies() == []


def test_a_suppressed_address_is_not_added() -> None:
    from datetime import UTC, datetime

    store = InMemoryStore()
    seed = store.create_company(
        Company(
            name="Seed", yc_url="https://www.ycombinator.com/companies/seed", stage=Stage.INTAKE
        )
    )
    f = store.create_founder(make_founder(id=None, company_id=seed.id or "", email=EMAIL))
    store.add_suppression(suppression_for(f, SuppressionReason.UNSUBSCRIBE, datetime.now(UTC)))
    report = add(manual(store))
    assert report.suppressed
    assert not [c for c in store.list_companies() if is_manual(c)]


# ---- research for a manual company: website only, the YC page is never read ----


def research_for(store: InMemoryStore, researcher: Any, llm: Any) -> tuple[Research, FakePages]:
    pages = FakePages()
    return Research(store, FakeDirectory(), pages, researcher, llm), pages


def test_research_reads_only_the_website() -> None:
    store = InMemoryStore()
    add(manual(store))
    (company,) = store.list_companies()
    researcher = FakeResearcher(ExtractResult(pages=(HOME,), failed=()))
    research, pages = research_for(store, researcher, FakeLLM(FACTS))
    res = research.research_company(company.id or "")
    assert res.ok, res.error
    assert pages.reads == []  # no YC page for a company that has none
    assert researcher.calls
    assert researcher.calls[0][0] == "https://operator.example.com/"
    done = store.get_company(company.id or "")
    assert done.stage is Stage.RESEARCH
    assert [f.kind.value for f in done.facts] == ["product", "icp"]
    assert all(f.source_url.startswith("https://operator.example.com") for f in done.facts)
    assert len(store.list_founders(company.id or "")) == 1  # founders stay as typed


def test_research_without_a_readable_website_fails_instead_of_inventing_facts() -> None:
    store = InMemoryStore()
    add(manual(store))
    (company,) = store.list_companies()
    research, pages = research_for(
        store, FakeResearcher(ExtractResult(pages=(), failed=("https://operator.example.com/",))),
        FakeLLM(FACTS),
    )  # fmt: skip
    res = research.research_company(company.id or "")
    assert not res.ok
    assert "no facts" in (res.error or "")
    assert pages.reads == []
    assert store.get_company(company.id or "").stage is Stage.INTAKE  # stage not marked done


def test_research_without_researcher_configured_fails_for_a_manual_company() -> None:
    store = InMemoryStore()
    add(manual(store))
    (company,) = store.list_companies()
    research, _ = research_for(store, None, None)
    assert not research.research_company(company.id or "").ok


# ---- the command ----

runner = CliRunner()
CFG = ["--config-dir", str(REPO_CONFIG)]


def test_cli_intake_manual(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryStore()
    monkeypatch.setattr(cli, "get_store", lambda cfg, env: store)
    result = runner.invoke(cli.app, [
        "intake-manual", "--company", "Operator Co", "--website", WEBSITE,
        "--name", "Ada Operator", "--role", "Founder/CEO", "--email", EMAIL, *CFG,
    ])  # fmt: skip
    assert result.exit_code == 0, result.output
    assert "created" in result.output
    assert EMAIL not in result.output  # addresses are not printed
    assert len(store.list_companies()) == 1


def test_cli_intake_manual_rejects_bad_input(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryStore()
    monkeypatch.setattr(cli, "get_store", lambda cfg, env: store)
    result = runner.invoke(cli.app, [
        "intake-manual", "--company", "Operator Co", "--website", "nope",
        "--name", "Ada Operator", "--role", "Founder/CEO", "--email", EMAIL, *CFG,
    ])  # fmt: skip
    assert result.exit_code == 2
    assert store.list_companies() == []


# ---- review fixes (PR 17) ----

BAD_EMAIL = "typo.person@@host.example"


def test_a_rejected_email_is_never_echoed_by_add() -> None:
    store = InMemoryStore()
    with pytest.raises(ValueError, match="email") as info:
        add(manual(store), email=BAD_EMAIL)
    assert "typo.person" not in str(info.value)
    assert "host.example" not in str(info.value)
    assert info.value.__cause__ is None  # the pydantic error that holds the input is not chained
    assert store.list_companies() == []


def test_cli_does_not_print_a_rejected_email(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryStore()
    monkeypatch.setattr(cli, "get_store", lambda cfg, env: store)
    result = runner.invoke(cli.app, [
        "intake-manual", "--company", "Operator Co", "--website", WEBSITE,
        "--name", "Ada Operator", "--role", "Founder/CEO", "--email", BAD_EMAIL, *CFG,
    ])  # fmt: skip
    assert result.exit_code == 2
    assert "typo.person" not in result.output
    assert "host.example" not in result.output
    assert "email" in result.output


def test_only_https_websites_are_accepted_and_the_message_says_so() -> None:
    """Facts must cite an https page, so an http site could only ever give zero facts."""
    store = InMemoryStore()
    with pytest.raises(ValueError, match="https://") as info:
        add(manual(store), website="http://operator.example.com")
    assert "http" in str(info.value)
    assert store.list_companies() == []
    assert add(manual(store), website="https://operator.example.com").ok


# ---- different companies never share a record (PR 17) ----


def test_names_that_slug_alike_are_different_companies() -> None:
    """`A+B` and `A B` both slug to a-b, and a 60 character cut can hide a difference."""
    store = InMemoryStore()
    m = manual(store)
    assert add(m, company="A+B").created_company
    assert add(m, company="A B", name="Bo Other", email="bo@example.com").created_company
    long_a = "Very Long Company Name " * 4 + "Alpha"
    long_b = "Very Long Company Name " * 4 + "Beta"
    assert manual_slug(long_a) == manual_slug(long_b)  # the 60 character cut
    assert add(m, company=long_a, name="C One", email="c1@example.com").created_company
    assert add(m, company=long_b, name="C Two", email="c2@example.com").created_company
    assert len(store.list_companies()) == 4
    assert len({c.yc_url for c in store.list_companies()}) == 4


def test_same_name_on_a_different_website_is_a_different_company() -> None:
    store = InMemoryStore()
    m = manual(store)
    add(m)
    other = add(m, website="https://other.example.org", name="Bo Operator", email="bo@example.com")
    assert other.created_company
    assert len(store.list_companies()) == 2


def test_same_company_typed_twice_is_one_company() -> None:
    """Case, spaces, www and a trailing slash do not make a new company."""
    store = InMemoryStore()
    m = manual(store)
    add(m)
    again = add(m, company="  OPERATOR   co ", website="https://WWW.operator.example.com/",
                name="Bo Operator", email="bo@example.com")  # fmt: skip
    assert not again.created_company
    assert len(store.list_companies()) == 1
    assert len(store.list_founders(store.list_companies()[0].id or "")) == 2


# ---- a founder cannot join a company that is already planned (PR 17) ----


@pytest.mark.parametrize("stage", [Stage.PLAN, Stage.DRAFT, Stage.GATE, Stage.SEND])
def test_a_founder_cannot_be_added_after_the_plan_stage(stage: Stage) -> None:
    """The plan fixes the pitch order and the founder list the workflow works through. A later
    founder would have no rank and never enter the sequence, so it is refused with a reason."""
    store = InMemoryStore()
    m = manual(store)
    add(m)
    (company,) = store.list_companies()
    company.stage = stage
    store.update_company(company)
    late = add(m, name="Bo Operator", email="bo@example.com")
    assert late.too_late
    assert not late.ok
    assert late.founder is None
    assert len(store.list_founders(company.id or "")) == 1


@pytest.mark.parametrize("stage", [Stage.INTAKE, Stage.RESEARCH, Stage.EMAIL_FIND, Stage.BRIEF])
def test_a_founder_can_still_be_added_before_the_plan_stage(stage: Stage) -> None:
    store = InMemoryStore()
    m = manual(store)
    add(m)
    (company,) = store.list_companies()
    company.stage = stage
    store.update_company(company)
    assert add(m, name="Bo Operator", email="bo@example.com").ok


def test_cli_explains_a_late_founder(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryStore()
    monkeypatch.setattr(cli, "get_store", lambda cfg, env: store)
    add(manual(store))
    (company,) = store.list_companies()
    company.stage = Stage.PLAN
    store.update_company(company)
    result = runner.invoke(cli.app, [
        "intake-manual", "--company", "Operator Co", "--website", WEBSITE,
        "--name", "Bo Operator", "--role", "Founder/CTO", "--email", "bo@example.com", *CFG,
    ])  # fmt: skip
    assert result.exit_code == 1
    assert "already planned" in result.output
    assert "bo@example.com" not in result.output
