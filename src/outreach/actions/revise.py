"""Redraft ONE draft with the operator's change request (MARKEYE-92 slice C).

Run by the `revise_draft` activity after a `revise` signal. Steps:
  1. load the draft, its founder and company; skip (no write) when the founder belongs to
     another company, the draft is sent, the founder is suppressed, the draft is not waiting
     for a redraft (changes_requested) or it reached the round limit;
  1b. a draft marked revise_failed is a new attempt (Retry redraft): the marker is removed
     first (one write), so a second failure marks it again and posts a new Retry;
  2. resolve the founder's copy (no offer: skip);
  3. recompute the earlier contacts now, so "I also reached out to X" stays true;
  4. ask `brain-writer` for one message with the note as an instruction (fenced as data);
     a parse failure is returned as `failed:LLMParseError` without a text write (the client
     already retried once; the workflow then puts the draft in the human queue);
  5. sanitize dashes;
  6. re-read the draft and skip when it changed meanwhile (Airtable has no conditional
     update and the web lock is in another process, so this read is the guard);
  7. apply the revision and gate it (`Gate.evaluate`, no write), read the draft once more
     (the gate may call the LLM) and skip when it changed; then the one store write.
The gate checks facts and the offer/proof only; it never sees the note, so the note cannot
add a claim, a number or an offer term. Logs carry ids, codes and token counts only.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from outreach.actions.copy_select import resolve_copy
from outreach.actions.draft import RevisedDraft, build_revise_prompt, earlier_contacts
from outreach.actions.draft import revise_system as _revise_system
from outreach.actions.gate import Gate
from outreach.adapters.llm import LLM, Message, Usage
from outreach.adapters.store import Store
from outreach.config import CopyConfig, PlaybookConfig
from outreach.domain.enums import GateResult, ModelRole, ReviewStatus
from outreach.domain.models import Draft
from outreach.domain.review import (
    MAX_CHANGE_ROUNDS,
    REVISE_FAILED,
    content_hash,
    gate_codes,
    is_sent,
    retry_update,
    revised_update,
)
from outreach.domain.text import sanitize_dashes
from outreach.errors import LLMParseError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RevisionResult:
    """`outcome`: revised, human_queue (gated human), skipped:<code> or failed:<ErrorType>."""

    draft: Draft | None
    outcome: str
    usage: Usage | None = None
    model: str | None = None


def _seen(d: Draft) -> tuple[object, ...]:
    """What a change under the redraft is judged by (the note too: a newer one is kept)."""
    return (d.review_status, d.review_round, content_hash(d), d.review_note)


class Reviser:
    def __init__(
        self,
        store: Store,
        llm: LLM,
        defaults: CopyConfig,
        playbook: PlaybookConfig,
        gate: Gate,
        *,
        now: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._llm = llm
        self._defaults = defaults
        self._playbook = playbook
        self._gate = gate
        self._now = now

    def _skip(self, draft: Draft | None, code: str, draft_id: str) -> RevisionResult:
        log.info("revise_skipped", extra={"draft_id": draft_id, "code": code})
        return RevisionResult(draft, f"skipped:{code}")

    def revise(self, draft_id: str, *, company_id: str) -> RevisionResult:
        d = self._store.get_draft(draft_id)
        founder = self._store.get_founder(d.founder_id)
        if founder.company_id != company_id:
            return self._skip(d, "wrong_company", draft_id)
        if is_sent(d):
            return self._skip(d, "sent", draft_id)
        if self._store.is_suppressed(
            email=founder.email, founder_id=founder.id,
            linkedin_url=founder.linkedin_url, x_handle=founder.x_handle,
        ):  # fmt: skip
            return self._skip(d, "suppressed", draft_id)
        if d.review_status is not ReviewStatus.CHANGES_REQUESTED:
            return self._skip(d, "not_requested", draft_id)
        if d.review_round >= MAX_CHANGE_ROUNDS:
            return self._skip(d, "round_limit", draft_id)
        if REVISE_FAILED in gate_codes(d):  # a new attempt (Retry): a new failure marks again
            d = self._store.update_draft(retry_update(d))
            log.info("revise_marker_cleared", extra={"draft_id": draft_id})
        company = self._store.get_company(company_id)
        copy = resolve_copy(founder, company, self._playbook, self._defaults)
        if copy.offer is None:
            return self._skip(d, "no_offer", draft_id)
        team = self._store.list_founders(company_id)
        earlier = earlier_contacts(self._store, team, founder, self._now())
        prompt = build_revise_prompt(company, founder, earlier, self._defaults.sender_name,
                                     copy, d)  # fmt: skip
        messages: list[Message] = [
            {"role": "system", "content": _revise_system(d.channel)},
            {"role": "user", "content": prompt},
        ]
        key = f"{draft_id}:revise:{d.review_round + 1}"
        try:
            out = self._llm.complete_json(ModelRole.BRAIN_WRITER, messages, RevisedDraft,
                                          temperature=0.4)  # fmt: skip
        except LLMParseError:
            log.warning("revise_parse_failed", extra={"draft_id": draft_id,
                                                      "idempotency_key": key})  # fmt: skip
            return RevisionResult(d, "failed:LLMParseError")
        subject = sanitize_dashes(out.value.subject.strip()) if out.value.subject else None
        body = sanitize_dashes(out.value.body.strip())
        again = self._store.get_draft(draft_id)
        if _seen(again) != _seen(d) or is_sent(again):
            return self._skip(again, "stale", draft_id)
        revised = revised_update(again, subject, body)
        result, _reasons, _rewritten = self._gate.evaluate(revised, company, founder)
        latest = self._store.get_draft(draft_id)  # the gate may call the LLM: read again
        if _seen(latest) != _seen(d) or is_sent(latest):
            return self._skip(latest, "stale", draft_id)
        self._store.update_draft(revised)
        outcome = "human_queue" if result is GateResult.HUMAN else "revised"
        log.info("revise_done", extra={
            "company_id": company_id, "founder_id": founder.id, "draft_id": draft_id,
            "round": revised.review_round, "gate_result": result.value, "model": out.model,
            "prompt_tokens": out.usage.prompt_tokens,
            "completion_tokens": out.usage.completion_tokens, "idempotency_key": key,
        })  # fmt: skip
        return RevisionResult(revised, outcome, out.usage, out.model)
