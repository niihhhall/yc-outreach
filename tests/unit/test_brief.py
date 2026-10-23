"""Stages brief + plan with a fake LLM. Synthetic data only."""

from __future__ import annotations

from typing import Any

import pytest

from outreach.actions.brief import BriefAndPlan, BriefDraft, finalize, parse_brief, render
from outreach.domain import (
    Company,
    Confidence,
    EmailSource,
    Fact,
    FactKind,
    Founder,
    ModelRole,
    RecordKind,
    Stage,
)
from outreach.domain.pitch import pitch_order, role_group
from outreach.domain.text import find_dashes
from outreach.errors import LLMParseError
from outreach.services.memory_store import InMemoryStore
from tests.unit.test_intake import FakeLLM

FACTS = [
    Fact(id="f1", kind=FactKind.PRODUCT, text="Example Co builds automations for ops teams",
         source_url="https://www.ycombinator.com/companies/example-co"),
    Fact(id="f2", kind=FactKind.STAGE, text="YC Winter 2027, team of 4",
         source_url="https://www.ycombinator.com/companies/example-co"),
    Fact(id="f3", kind=FactKind.GTM, text="Free sign-up and founder demo calls",
         source_url="https://example.com/"),
]  # fmt: skip


def line(text: str, *ids: str) -> dict[str, Any]:
    return {"text": text, "fact_ids": list(ids)}


GOOD = {
    "summary": line("Example Co builds automations for operations teams.", "f1"),
    "icp": line("Operations teams", "f1"),
    "gtm": line("Free sign-up plus founder demo calls", "f3"),
    "stage": line("YC W27, team of 4", "f2"),
    "signal": line("Raised $10M", "f9"),  # cites a fact that doesn't exist
    "hook": line("unknown"),
}


def company(**kw: Any) -> Company:
    data: dict[str, Any] = {
        "id": "recCOMPANY0000001", "name": "Example Co",
        "yc_url": "https://www.ycombinator.com/companies/example-co",
        "facts": FACTS, "stage": Stage.RESEARCH,
    }  # fmt: skip
    data.update(kw)
    return Company(**data)


# ---------- pure ----------


def test_finalize_drops_invented_and_fills_hook() -> None:
    summary, lines = finalize(BriefDraft.model_validate(GOOD), company())
    assert summary == "Example Co builds automations for operations teams."
    assert lines["signal"].text == "none found"  # invented "$10M" removed
    assert lines["hook"].text == FACTS[0].text  # falls back to the product fact
    assert lines["hook"].fact_ids == ["f1"]


def test_fallback_hook_is_dash_sanitized() -> None:
    dashed = Fact(id="f1", kind=FactKind.PRODUCT, text="Example\u2014AI for  teams",
                  source_url="https://example.com/")  # fmt: skip
    _, lines = finalize(BriefDraft.model_validate(GOOD), company(facts=[dashed, *FACTS[1:]]))
    assert lines["hook"].fact_ids == ["f1"]
    assert find_dashes(lines["hook"].text) == []
    assert lines["hook"].text == "Example-AI for teams"


def test_summary_rules() -> None:
    long = {**GOOD, "summary": line("Example Co " + "very " * 30 + "good.", "f1")}
    s, _ = finalize(BriefDraft.model_validate(long), company())
    assert len(s.split()) == 25
    assert s.endswith(".")
    uncited = {**GOOD, "summary": line("Example Co does things for people.")}
    assert finalize(BriefDraft.model_validate(uncited), company())[0] == ""
    other_name = {**GOOD, "summary": line("Acme does X for Y.", "f1")}
    assert finalize(BriefDraft.model_validate(other_name), company())[0] == ""


def test_render_and_parse_roundtrip() -> None:
    _, lines = finalize(BriefDraft.model_validate(GOOD), company())
    text = render(lines)
    assert text.splitlines()[0] == "ICP: Operations teams [f1]"
    assert "Signal: none found" in text
    parsed = parse_brief(text)
    assert parsed["gtm"] == ("Free sign-up plus founder demo calls", ["f3"])
    assert parsed["signal"] == ("none found", [])


@pytest.mark.parametrize(
    ("title", "group"),
    [
        ("Founder & Head GTM", "gtm"),
        ("Founder/CEO", "ceo"),
        ("Founder/COO + President", "president_coo"),
        ("Founder/COO", "president_coo"),
        ("Founder/CTO", "cto"),
        ("Co-founder, Chief Technology Officer", "cto"),
        ("Founder", "other"),
        (None, "other"),
    ],
)
def test_role_group(title: str | None, group: str) -> None:
    assert role_group(title) == group


def test_pitch_order_with_tie_breaks() -> None:
    def f(name: str, title: str, **kw: Any) -> Founder:
        return Founder(company_id="recC", name=name, title=title, **kw)

    ranked = pitch_order([
        f("Di", "Founder/CTO"),
        f("Bo", "Founder/COO"),
        f("Ada", "Founder/CEO", email_source=EmailSource.FINDER, confidence=Confidence.MEDIUM),
        f("Cy", "Founder/CEO", email_source=EmailSource.PUBLISHED, confidence=Confidence.CONFIRMED),
        f("Ed", "Founder & Head of Growth"),
    ])  # fmt: skip
    assert [x.name for x in ranked] == ["Ed", "Cy", "Ada", "Bo", "Di"]


# ---------- action ----------


def setup(llm: Any) -> tuple[BriefAndPlan, InMemoryStore, str]:
    store = InMemoryStore()
    c = store.create_company(company(id=None))
    assert c.id is not None
    for name, title in (("Di Example", "Founder/CTO"), ("Ada Example", "Founder/CEO"),
                        ("Bo Example", "Founder/COO + President")):  # fmt: skip
        store.create_founder(Founder(company_id=c.id, name=name, title=title, stage=Stage.VERIFY))
    return BriefAndPlan(store, llm), store, c.id


def test_brief_and_plan_stored() -> None:
    llm = FakeLLM(GOOD)
    bp, store, cid = setup(llm)
    steps = bp.run()[cid]
    assert all(s.ok for s in steps)
    c = store.get_company(cid)
    assert c.summary == "Example Co builds automations for operations teams."
    assert c.brief is not None
    assert c.brief.count("\n") == 4
    assert c.founder_count == 3
    assert c.stage is Stage.PLAN
    ranks = {f.title: f.pitch_rank for f in store.list_founders(cid)}
    assert ranks == {"Founder/CEO": 1, "Founder/COO + President": 2, "Founder/CTO": 3}
    role, messages = llm.calls[0]
    assert role is ModelRole.BRAIN_FAST
    assert "f3 [gtm] Free sign-up" in str(messages[1]["content"])
    assert steps[0].data["unknown"] == ["signal"]


def test_rerun_skips() -> None:
    llm = FakeLLM(GOOD)
    bp, _, cid = setup(llm)
    bp.run()
    again = bp.run([cid])[cid]
    assert again[0].data == {"skipped": True}
    assert len(llm.calls) == 1


def test_failures_leave_stage() -> None:
    class Bad(FakeLLM):
        def complete_json(self, *a: Any, **kw: Any) -> Any:
            raise LLMParseError("brain-fast", "m", ["x"], "")

    bp, store, cid = setup(Bad({}))
    steps = bp.run()[cid]
    assert not steps[0].ok
    assert "human review" in (steps[0].error or "")
    assert store.get_stage(RecordKind.COMPANY, cid) is Stage.RESEARCH

    bp2, store2, cid2 = setup(FakeLLM(GOOD))
    c = store2.get_company(cid2)
    c.facts = []
    store2.update_company(c)
    assert "run research first" in (bp2.run()[cid2][0].error or "")
