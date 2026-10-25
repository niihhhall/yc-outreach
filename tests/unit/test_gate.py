"""Gate rules (pure) and the gate action with a fake LLM. Synthetic data only."""

from __future__ import annotations

from typing import Any

import pytest

from outreach.actions.gate import Gate
from outreach.config import CopyConfig
from outreach.domain import Channel, Company, Draft, Fact, FactKind, GateResult, Stage
from outreach.domain.gate import check_draft, has_fact, invented_numbers
from outreach.services.memory_store import InMemoryStore
from tests.conftest import make_founder
from tests.unit.test_intake import FakeLLM

FACTS = [
    Fact(id="f1", kind=FactKind.PRODUCT, source_url="https://example.com/",
         text="Example Co connects with 200+ tools including Gmail and Slack"),
    Fact(id="f2", kind=FactKind.STAGE, source_url="https://example.com/",
         text="YC Winter 2027, team of 4"),
]  # fmt: skip
GOOD = ("Hi Ada,\n\nExample Co connects with 200+ tools like Gmail and Slack.\n\n"
        "A short piece for Example Co: https://example.org/gift\n\n15 min Thu or Fri?")  # fmt: skip
COPY = CopyConfig(
    sender_name="Sam",
    offer="We run outbound for you",
    gift_url="https://example.org/gift",
    proof="Booked 12 calls in 3 weeks",
)


def check(
    body: str, channel: Channel = Channel.EMAIL, subject: str | None = "Example Co idea"
) -> tuple[str, ...]:
    return check_draft(
        channel, subject, body, FACTS, copy_text="Booked 12 calls in 3 weeks"
    ).reasons


def test_good_draft_passes() -> None:
    assert check(GOOD) == ()


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("Hi Ada,\n\nQuick idea for you.\n\n15 min Thu or Fri?", "no_fact"),
        (GOOD.replace("Fri?", "Fri."), "cta_count"),
        (GOOD + " Or next week?", "cta_count"),
        (GOOD + "\n\nI also reached out to Bo.", "cta_not_last"),
        (GOOD + " {{proof}}", "placeholder"),
        (GOOD.replace("Gmail and", "Gmail \u2014"), "dash"),
        (GOOD.replace("200+", "500+"), "invented_number"),
        (GOOD.replace("Hi Ada,", "Hi Ada! Huge fan."), "banned_phrase"),
        (GOOD.replace("like", "like " + "word " * 140), "over_cap"),
    ],
)
def test_each_rule(body: str, reason: str) -> None:
    assert reason in check(body)


def test_subject_rules() -> None:
    assert "over_cap" in check(GOOD, subject="one two three four five six seven eight")
    assert "no_subject" in check(GOOD, subject=None)


def test_li_note_char_cap() -> None:
    note = "Ada, Example Co connects with 200+ tools like Gmail and Slack. Open to connect?"
    assert check(note, Channel.LI_NOTE, None) == ()
    assert "over_cap" in check(note + " x" * 70, Channel.LI_NOTE, None)


def test_numbers_and_facts_helpers() -> None:
    assert invented_numbers("team of four, 200+ tools", FACTS, "") == set()  # four == 4
    assert invented_numbers("we booked 40 calls", FACTS, "") == {"40"}
    assert (
        invented_numbers("booked 12 calls in 3 weeks", FACTS, "Booked 12 calls in 3 weeks") == set()
    )
    assert has_fact("connects with 200+ tools like Gmail", FACTS)
    assert not has_fact("a great product", FACTS)


def test_has_fact_ignores_facts_without_content_words() -> None:
    empty = [Fact(id="f9", kind=FactKind.STAGE, source_url="https://example.com/", text="YC W27")]
    assert not has_fact("anything at all here", empty)
    both = empty + FACTS[:1]
    assert not has_fact("anything at all here", both)
    assert has_fact("connects with 200+ tools like Gmail", both)


def _fact(text: str) -> list[Fact]:
    return [Fact(id="f8", kind=FactKind.SIGNAL, source_url="https://example.com/", text=text)]


def test_plus_numbers_match_their_base() -> None:
    teams = _fact("Used by 10 teams and 1000 users")
    assert invented_numbers("used by 10+ teams", teams, "") == set()
    assert invented_numbers("over 1,000+ users", teams, "") == set()
    assert invented_numbers("used by 12+ teams", teams, "") == {"12"}


def test_number_formats_normalized() -> None:
    assert invented_numbers("now 1000 users", _fact("1,000 users signed up"), "") == set()
    assert invented_numbers("now 1,000 users", _fact("1000 users signed up"), "") == set()
    assert invented_numbers("costs 1.50 per seat", _fact("costs 1.5 per seat"), "") == set()
    assert invented_numbers("cut churn 40%", _fact("cut churn by 40"), "") == set()
    assert invented_numbers("cut churn 40", _fact("cut churn by 40%"), "") == set()
    assert invented_numbers("cut churn 45%", _fact("cut churn by 40%"), "") == {"45"}


def test_question_mark_inside_url_is_not_a_cta() -> None:
    body = GOOD.replace("https://example.org/gift", "https://example.org/gift?view=public")
    assert "?view" in body
    reasons = check(body)
    assert "cta_count" not in reasons
    assert "cta_not_last" not in reasons
    assert reasons == ()


# ---------- action ----------


def _setup(body: str, llm: Any = None) -> tuple[Gate, InMemoryStore, str, str]:
    store = InMemoryStore()
    c = store.create_company(Company(name="Example Co", founder_count=4,
                                     yc_url="https://www.ycombinator.com/companies/example-co",
                                     facts=FACTS, stage=Stage.PLAN))  # fmt: skip
    assert c.id is not None
    f = store.create_founder(make_founder(id=None, company_id=c.id, stage=Stage.DRAFT))
    assert f.id is not None
    d = store.create_draft(Draft(founder_id=f.id, channel=Channel.EMAIL,
                                 subject="Example Co idea", body=body))  # fmt: skip
    assert d.id is not None
    return Gate(store, llm, COPY), store, f.id, d.id


def test_pass_marks_gate_and_never_approves() -> None:
    g, store, fid, did = _setup(GOOD)
    res = g.gate_founder(fid)
    assert res.data["drafts"][0] == {"channel": "email", "result": "pass", "reasons": [],
                                     "rewritten": False}  # fmt: skip
    d = store.get_draft(did)
    assert d.gate_result is GateResult.PASS
    assert d.approved is False
    assert store.get_founder(fid).stage is Stage.GATE


def test_regate_clears_an_approved_review() -> None:
    from datetime import UTC, datetime

    from outreach.domain import ReviewStatus

    g, store, fid, did = _setup(GOOD)
    store.update_draft(
        store.get_draft(did).model_copy(
            update={
                "approved": True,
                "review_status": ReviewStatus.APPROVED,
                "reviewed_by": "U0123ABCD",
                "reviewed_at": datetime(2026, 10, 21, tzinfo=UTC),
                "review_note": "keep",
                "review_round": 2,
            }
        )
    )
    g.gate_founder(fid)
    d = store.get_draft(did)
    assert d.approved is False
    assert d.review_status is None
    assert d.reviewed_by is None
    assert d.reviewed_at is None
    assert d.review_note == "keep"
    assert d.review_round == 2


def test_fail_rewrite_once_then_pass() -> None:
    llm = FakeLLM({"subject": "Example Co idea", "body": GOOD})
    g, store, fid, did = _setup(GOOD + "\n\nI also reached out to Bo.", llm)
    row = g.gate_founder(fid).data["drafts"][0]
    assert row["result"] == "pass"
    assert row["rewritten"] is True
    assert len(llm.calls) == 1
    assert "End with the call to action" in str(llm.calls[0][1][1]["content"])
    assert store.get_draft(did).body == GOOD


def test_rewrite_prompt_includes_founder_copy_values() -> None:
    llm = FakeLLM({"subject": "Example Co idea", "body": GOOD})
    g, store, fid, _did = _setup(GOOD + "\n\nI also reached out to Bo.", llm)
    f = store.get_founder(fid)
    f.proof, f.gift_url = "Saved 20 hours a week", "https://example.org/ada-gift"
    store.update_founder(f)
    c = store.get_company(f.company_id)
    c.batch = "Winter 2027"
    store.update_company(c)
    g.gate_founder(fid)
    assert len(llm.calls) == 1
    user = str(llm.calls[0][1][1]["content"])
    assert "Offer: We run outbound for you" in user
    assert "Proof: Saved 20 hours a week" in user
    assert "Gift link: https://example.org/ada-gift" in user
    assert "Allowed numbers: 15, 1, 4, Winter 2027" in user


def test_fail_after_rewrite_goes_to_human_with_notes() -> None:
    llm = FakeLLM({"body": "Hi Ada, great product!"})
    g, store, fid, did = _setup("Hi Ada, nice.", llm)
    row = g.gate_founder(fid).data["drafts"][0]
    assert row["result"] == "human"
    d = store.get_draft(did)
    assert d.gate_result is GateResult.HUMAN
    assert d.gate_notes is not None
    assert "no_fact" in d.gate_notes


def test_placeholder_only_is_not_rewritten() -> None:
    llm = FakeLLM({"body": GOOD})
    g, store, fid, did = _setup(GOOD.replace("https://example.org/gift", "{{gift_url}}"), llm)
    row = g.gate_founder(fid).data["drafts"][0]
    assert row["reasons"] == ["placeholder"]
    assert llm.calls == []
    assert store.get_draft(did).gate_result is GateResult.HUMAN


def test_gate_fails_when_founder_not_drafted() -> None:
    store = InMemoryStore()
    c = store.create_company(Company(name="Example Co", facts=FACTS, stage=Stage.PLAN,
                                     yc_url="https://www.ycombinator.com/companies/x"))  # fmt: skip
    assert c.id is not None
    undrafted = store.create_founder(make_founder(id=None, company_id=c.id, stage=Stage.VERIFY))
    no_channel = store.create_founder(make_founder(id=None, company_id=c.id, stage=Stage.DRAFT))
    assert undrafted.id is not None
    assert no_channel.id is not None
    g = Gate(store, None, COPY)
    res = g.gate_founder(undrafted.id)
    assert res.ok is False
    assert "outreach draft" in (res.error or "")
    assert store.get_founder(undrafted.id).stage is Stage.VERIFY
    ok = g.gate_founder(no_channel.id)
    assert ok.ok is True
    assert ok.data == {"drafts": []}
    assert store.get_founder(no_channel.id).stage is Stage.GATE


def test_no_llm_still_checks() -> None:
    g, store, fid, did = _setup("Hi Ada, nice.")
    assert g.gate_founder(fid).data["drafts"][0]["rewritten"] is False
    assert store.get_draft(did).gate_result is GateResult.HUMAN


# ---- MARKEYE-86: no invented promises or market claims ----


@pytest.mark.parametrize(
    ("sentence", "term"),
    [
        ("Free 2 week trial, stop if there is no result.", "trial"),
        ("It comes with a money back guarantee.", "guarantee"),
        ("Odds tables are something collectors rarely get to see up front.", "rare"),
        ("We are the best way to reach collectors.", "best"),
        ("Founders usually miss this channel.", "usual"),
        ("This is rare in the market.", "rare"),
        ("The usual approach is slower.", "usual"),
        ("The first tool to do this.", "first"),
        ("Risk free for you.", "risk-free"),
        ("A discount for YC companies.", "discount"),
    ],
)
def test_unsupported_claims_are_flagged(sentence: str, term: str) -> None:
    from outreach.domain.gate import unsupported_claims

    assert term in unsupported_claims(sentence, FACTS, "We run outbound for you")
    assert "unsupported_claim" in check(GOOD.replace("Slack.", "Slack. " + sentence))


def test_a_claim_is_allowed_when_a_fact_or_the_offer_says_it() -> None:
    from outreach.domain.gate import unsupported_claims

    facts = [
        Fact(id="f1", kind=FactKind.GTM, source_url="https://example.com/",
             text="Free accounts via Apple, Google or email, plus a free demo"),
    ]  # fmt: skip
    # "free" is in a fact, so "free accounts" is fine; a "trial" is not in any fact
    assert unsupported_claims("Free accounts and a free demo.", facts, "") == set()
    assert unsupported_claims("Free 2 week trial.", facts, "") == {"trial"}
    # the operator's own offer may promise a trial: then the draft may say so
    assert unsupported_claims("A 2 week trial.", facts, "Offer: a 2 week trial") == set()


def test_good_draft_still_passes_and_claims_check_is_pure() -> None:
    from outreach.domain.gate import describe, unsupported_claims

    assert check(GOOD) == ()
    assert unsupported_claims("", [], "") == set()
    assert describe(["unsupported_claim"], Channel.EMAIL)


def test_gate_patterns_cover_every_claim_the_writer_prompt_forbids() -> None:
    """The prompt says: never rare, usual, first, best or fastest, never promise a result. The
    gate must catch each of those words (any form), or the rule is only a request."""
    from outreach.actions.draft import SYSTEM
    from outreach.domain.gate import unsupported_claims

    assert "rare, usual, first, best or fastest" in SYSTEM
    for word in ("rare", "rarely", "usual", "usually", "first", "best", "fastest"):
        assert unsupported_claims(f"It is {word} here.", [], ""), word


def test_words_inside_a_link_are_not_claims() -> None:
    """The operator's gift link can contain a claim word (free-guide, best-practices). Only the
    prose is checked, as the call to action check already does for its question mark."""
    gift = "https://example.org/free-guide/best-practices?first=1"
    body = GOOD.replace("https://example.org/gift", gift)
    assert gift in body
    assert "unsupported_claim" not in check(body)
    # the same words as prose still fail
    assert "unsupported_claim" in check(GOOD.replace("Slack.", "Slack. The best way."))
    # and a claim next to a link is still found
    assert "unsupported_claim" in check(body.replace("A short piece", "A free short piece"))


# ---------- slice C: pilot and price claims, public Gate.check ----------


def test_pilot_and_price_need_a_source() -> None:
    pilot = GOOD.replace("A short piece", "We can run a short pilot. A short piece")
    price = GOOD.replace("A short piece", "Our price is fair. A short piece")
    assert "unsupported_claim" in check(pilot)
    assert "unsupported_claim" in check(price)
    with_offer = check_draft(Channel.EMAIL, "Example Co idea", pilot, FACTS,
                             copy_text="A short pilot for your team").reasons  # fmt: skip
    assert "unsupported_claim" not in with_offer
    with_fact = check_draft(Channel.EMAIL, "Example Co idea", price,
                            [*FACTS, *_fact("Example Co lists the price on its site")],
                            copy_text="").reasons  # fmt: skip
    assert "unsupported_claim" not in with_fact
    seven = GOOD.replace("A short piece", "Try a 7-day pilot. A short piece")
    reasons = check_draft(Channel.EMAIL, "Example Co idea", seven, FACTS,
                          copy_text="A pilot for your team").reasons  # fmt: skip
    assert "invented_number" in reasons


def test_gate_check_matches_gate_draft_reasons_without_writes() -> None:
    llm = FakeLLM({"subject": "Example Co idea", "body": GOOD})
    bad = GOOD.replace("200+", "500+")
    g, store, fid, did = _setup(bad, llm)
    writes: list[Draft] = []
    real = store.update_draft
    store.update_draft = lambda d: (writes.append(d), real(d))[1]  # type: ignore[method-assign]
    d = store.get_draft(did)
    f = store.get_founder(fid)
    c = store.get_company(f.company_id)
    reasons = g.check(d, c, f)
    assert "invented_number" in reasons
    assert writes == []
    assert llm.calls == []
    assert reasons == g._check(d, c, f)
