"""Action Reviser (MARKEYE-92 slice C): redraft one draft with the operator's note.

Fixture unit test for the action. Fake LLM, in-memory store, synthetic data only.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from outreach.actions.gate import Gate
from outreach.actions.revise import Reviser
from outreach.adapters.llm import LLMResult, Message, Usage
from outreach.config import CopyConfig, PlaybookConfig, RoleCopy
from outreach.domain import (
    Channel,
    Company,
    Draft,
    Fact,
    FactKind,
    GateResult,
    ModelRole,
    ReviewStatus,
    Stage,
    SuppressionReason,
)
from outreach.domain.models import suppression_for
from outreach.domain.review import REVISE_FAILED, content_hash
from outreach.errors import LLMParseError
from outreach.services.memory_store import InMemoryStore
from tests.conftest import make_draft, make_founder

NOW = datetime(2027, 3, 10, 12, tzinfo=UTC)
NOTE = "Shorter please, and mention that they ship weekly."
COPY = CopyConfig(sender_name="Sam Sender", offer="{{one-line offer}}", gift_url="", proof="")
PLAY = PlaybookConfig(
    ceo=RoleCopy(offer="We book your first enterprise meetings"),
    cto=RoleCopy(offer="We handle outbound so engineering stays on product"),
)
FACTS = [Fact(id="f1", kind=FactKind.PRODUCT, text="Example Co ships weekly releases",
              source_url="https://example.com/")]  # fmt: skip
GOOD = ("Hi Bo,\n\nExample Co ships weekly releases.\n\n"
        "We handle outbound so engineering stays on product.\n\n15 min Thu or Fri?")  # fmt: skip
REVISED = {"subject": "Example Co outbound", "body": GOOD}


class FakeLLM:
    """Mimics the client: the output is validated, a failure is an LLMParseError."""

    def __init__(self, payload: dict[str, Any] | None = None, *, fail: bool = False) -> None:
        self.payload = payload if payload is not None else REVISED
        self.fail = fail
        self.calls: list[tuple[ModelRole, Sequence[Message]]] = []

    def complete_json[T: BaseModel](
        self,
        role: ModelRole,
        messages: Sequence[Message],
        schema: type[T],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResult[T]:
        self.calls.append((role, messages))
        if self.fail:
            raise LLMParseError(role.value, "fake-writer", ["bad json"], "")
        try:
            value = schema.model_validate(self.payload)
        except ValidationError as exc:
            raise LLMParseError(role.value, "fake-writer", ["schema"], "") from exc
        return LLMResult(value, "fake-writer", Usage(11, 22), 1)


class SpyStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.writes: list[Draft] = []

    def update_draft(self, draft: Draft) -> Draft:
        self.writes.append(draft)
        return super().update_draft(draft)


class World:
    def __init__(self, *, channel: Channel = Channel.EMAIL, llm: FakeLLM | None = None,
                 **draft_kw: Any) -> None:  # fmt: skip
        self.store = SpyStore()
        c = self.store.create_company(Company(
            name="Example Co", yc_url="https://www.ycombinator.com/companies/example-co",
            summary="Example Co builds release tooling.", stage=Stage.PLAN,
            brief="ICP: dev teams [f1]\nHook: ships weekly [f1]", facts=FACTS,
        ))  # fmt: skip
        assert c.id is not None
        self.company_id = c.id
        ada = self.store.create_founder(
            make_founder(id=None, company_id=c.id, name="Ada Example", title="Founder/CEO",
                         pitch_rank=1)
        )  # fmt: skip
        bo = self.store.create_founder(make_founder(id=None, company_id=c.id, name="Bo Example",
                                                    title="Founder/CTO", pitch_rank=2,
                                                    email="bo@example.com"))  # fmt: skip
        assert ada.id is not None
        assert bo.id is not None
        self.ada_id, self.bo_id = ada.id, bo.id
        kw: dict[str, Any] = {
            "id": None, "founder_id": bo.id, "channel": channel, "approved": False,
            "subject": "Old subject" if channel is Channel.EMAIL else None,
            "body": "Hi Bo, old text. 15 min Thu?",
            "review_status": ReviewStatus.CHANGES_REQUESTED, "review_note": NOTE,
            "reviewed_by": "U1AAA", "reviewed_at": NOW, **draft_kw,
        }  # fmt: skip
        d = self.store.create_draft(make_draft(**kw))
        other = self.store.create_draft(make_draft(id=None, founder_id=bo.id,
                                                   channel=Channel.X_DM, subject=None,
                                                   approved=False))  # fmt: skip
        assert d.id is not None
        assert other.id is not None
        self.draft_id, self.other_id = d.id, other.id
        self.store.writes.clear()
        self.llm = llm or FakeLLM()
        self.gate = Gate(self.store, None, COPY, PLAY)
        self.reviser = Reviser(self.store, self.llm, COPY, PLAY, self.gate, now=lambda: NOW)

    @property
    def draft(self) -> Draft:
        return self.store.get_draft(self.draft_id)

    def revise(self, company_id: str | None = None) -> Any:
        return self.reviser.revise(self.draft_id, company_id=company_id or self.company_id)


def test_happy_path_changes_only_the_target_draft() -> None:
    w = World()
    before = w.store.get_draft(w.other_id)
    gates: list[str] = []
    real = w.gate.evaluate
    w.gate.evaluate = lambda d, c, f: (gates.append(d.id or ""), real(d, c, f))[1]  # type: ignore[method-assign]
    result = w.revise()
    assert result.outcome == "revised"
    d = w.draft
    assert (d.subject, d.body, d.review_round) == ("Example Co outbound", GOOD, 1)
    assert (d.review_status, d.review_note, d.reviewed_by, d.approved) == (
        ReviewStatus.PENDING, None, None, False)  # fmt: skip
    assert d.gate_result is GateResult.PASS
    assert gates == [w.draft_id]
    assert len(w.store.writes) == 1
    assert w.store.get_draft(w.other_id) == before
    assert len(w.llm.calls) == 1
    assert w.llm.calls[0][0] is ModelRole.BRAIN_WRITER


def test_note_cannot_add_an_unsupported_pilot() -> None:
    body = GOOD.replace("15 min", "Try a 7-day pilot first. 15 min")
    w = World(llm=FakeLLM({"subject": "Example Co pilot", "body": body}),
              review_note="Offer them a 7-day pilot")  # fmt: skip
    result = w.revise()
    d = w.draft
    assert d.gate_result is GateResult.HUMAN
    assert result.outcome == "human_queue"
    notes = d.gate_notes or ""
    assert "invented_number" in notes or "unsupported_claim" in notes


def test_retry_safety_second_revise_is_skipped() -> None:
    w = World()
    assert w.revise().outcome == "revised"
    calls = len(w.llm.calls)
    writes = len(w.store.writes)
    assert w.revise().outcome == "skipped:not_requested"
    assert (len(w.llm.calls), len(w.store.writes)) == (calls, writes)


def test_failed_marker_below_the_limit_is_revised() -> None:
    w = World(gate_result=GateResult.HUMAN, gate_notes=f"no_fact, {REVISE_FAILED}",
              review_round=1)  # fmt: skip
    result = w.revise()
    assert result.outcome == "revised"
    assert w.draft.review_round == 2
    assert w.draft.gate_notes is None


def test_a_new_attempt_clears_the_failed_marker() -> None:
    """Review (Macroscope Medium): a Retry starts a new attempt, so the marker of the last
    failure is cleared first; a second failure then marks the draft and posts again."""
    w = World(llm=FakeLLM(fail=True), gate_result=GateResult.HUMAN,
              gate_notes=f"no_fact, {REVISE_FAILED}", review_round=1)  # fmt: skip
    result = w.revise()
    assert result.outcome == "failed:LLMParseError"
    d = w.draft
    assert (d.review_status, d.review_note, d.review_round, d.gate_notes) == (
        ReviewStatus.CHANGES_REQUESTED, NOTE, 1, "no_fact")  # fmt: skip
    assert len(w.store.writes) == 1


def test_parse_failure_writes_nothing() -> None:
    w = World(llm=FakeLLM(fail=True), gate_notes="unsupported_claim")
    result = w.revise()
    assert result.outcome == "failed:LLMParseError"
    assert w.store.writes == []
    d = w.draft
    assert (d.review_status, d.gate_notes) == (ReviewStatus.CHANGES_REQUESTED, "unsupported_claim")


def test_empty_body_takes_parse_failure_path() -> None:
    w = World(llm=FakeLLM({"subject": "x", "body": ""}))
    assert w.revise().outcome == "failed:LLMParseError"
    assert w.store.writes == []


def test_stale_between_reads_is_skipped() -> None:
    w = World()
    real = w.store.get_draft
    reads: list[int] = []

    def edited_on_second_read(draft_id: str) -> Draft:
        d = real(draft_id)
        reads.append(1)
        if draft_id == w.draft_id and len(reads) == 2:
            return d.model_copy(update={"body": "Edited in Airtable meanwhile."})
        return d

    w.store.get_draft = edited_on_second_read  # type: ignore[method-assign]
    assert w.revise().outcome == "skipped:stale"
    assert w.store.writes == []


def test_edit_during_the_gate_is_kept_and_the_redraft_is_stale() -> None:
    """Review (Macroscope): the gate can call the LLM again before it writes; an Airtable edit
    made meanwhile must survive (the stale check guards the write itself)."""
    w = World()
    real_check = w.gate._check
    edited: list[int] = []

    def check_with_operator_edit(d: Draft, company: Company, founder: Any) -> tuple[str, ...]:
        if not edited:
            edited.append(1)
            now = w.store.get_draft(w.draft_id)
            InMemoryStore.update_draft(w.store, now.model_copy(
                update={"body": "Edited in Airtable meanwhile."}))  # fmt: skip
        return real_check(d, company, founder)

    w.gate._check = check_with_operator_edit  # type: ignore[method-assign]
    assert w.revise().outcome == "skipped:stale"
    assert w.store.writes == []
    assert w.draft.body == "Edited in Airtable meanwhile."


def test_note_edited_during_the_llm_call_is_stale() -> None:
    """Review (Macroscope): a newer review_note typed in Airtable while the LLM runs must not
    be cleared by a redraft made from the older note."""
    w = World()
    real = w.store.get_draft
    reads: list[int] = []

    def note_edited_on_second_read(draft_id: str) -> Draft:
        d = real(draft_id)
        reads.append(1)
        if draft_id == w.draft_id and len(reads) == 2:
            return d.model_copy(update={"review_note": "Actually keep it long."})
        return d

    w.store.get_draft = note_edited_on_second_read  # type: ignore[method-assign]
    assert w.revise().outcome == "skipped:stale"
    assert w.store.writes == []


@pytest.mark.parametrize("case", ["sent", "suppressed", "round_limit", "no_offer",
                                  "not_requested"])  # fmt: skip
def test_skips_write_nothing(case: str) -> None:
    kw: dict[str, Any] = {}
    if case == "sent":
        kw = {"send_attempt_at": NOW}
    elif case == "round_limit":
        kw = {"review_round": 3}
    elif case == "not_requested":
        kw = {"review_status": None, "review_note": None, "reviewed_by": None,
              "reviewed_at": None}  # fmt: skip
    w = World(**kw)
    if case == "suppressed":
        bo = w.store.get_founder(w.bo_id)
        w.store.add_suppression(suppression_for(bo, SuppressionReason.MANUAL, NOW))
    elif case == "no_offer":
        bo = w.store.get_founder(w.bo_id)
        w.store.update_founder(bo.model_copy(update={"title": "Advisor"}))
    w.store.writes.clear()
    assert w.revise().outcome == f"skipped:{case}"
    assert w.store.writes == []
    assert w.llm.calls == []


def test_wrong_company_skips_without_write() -> None:
    w = World()
    assert w.revise(company_id="recOTHERCO0000001").outcome == "skipped:wrong_company"
    assert w.store.writes == []
    assert w.llm.calls == []


def test_linkedin_dm_ignores_a_subject() -> None:
    w = World(channel=Channel.LI_DM,
              llm=FakeLLM({"subject": "made up", "body": "Bo, Example Co ships weekly releases. "
                                                         "15 min Thu?"}))  # fmt: skip
    result = w.revise()
    assert result.outcome in ("revised", "human_queue")
    assert w.draft.subject is None
    assert w.draft.review_round == 1


def test_prompt_and_gate_never_see_the_note_outside_the_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from outreach.actions import gate as gate_mod

    w = World()
    # Ada was emailed after Bo's first draft: the redraft must say so (true at redraft time)
    w.store.create_draft(make_draft(id=None, founder_id=w.ada_id, sent_from="sam@example.net",
                                    sent_at=NOW - timedelta(days=1)))  # fmt: skip
    seen: list[str] = []
    real = gate_mod.check_draft

    def spy(*a: Any, **kw: Any) -> Any:
        seen.append(str(kw.get("copy_text")) + " " + str(a))
        return real(*a, **kw)

    monkeypatch.setattr(gate_mod, "check_draft", spy)
    w.revise()
    prompt = str(w.llm.calls[0][1][1]["content"])
    head, fence = prompt.split("<<<", 1)
    assert NOTE not in head
    assert NOTE in fence
    assert "Earlier contacts at this company: Ada" in prompt
    assert seen
    assert all(NOTE not in s for s in seen)
    system = str(w.llm.calls[0][1][0]["content"])
    assert "email" in system.lower()
    assert "150 words" in system
    assert content_hash(w.draft)  # the revised draft hashes fine
