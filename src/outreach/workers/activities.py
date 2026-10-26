"""Temporal activities: thin wrappers, one existing action call each (all I/O lives here).

Actions stay vendor-free and unchanged; this module builds them with services.factory, the
same way the CLI does, sharing one Store per worker. Each new action object is built per
call (some keep per-run state), the store is shared. Every finished stage is still skipped
by its idempotency key `record_id:stage`, so a retried activity never repeats work.
Activities return ids and reason codes only (history lives on Temporal Cloud).
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from outreach.actions.brief import BriefAndPlan
from outreach.actions.draft import Drafter, channels_for, first_name
from outreach.actions.email_waterfall import EmailWaterfall
from outreach.actions.gate import Gate
from outreach.actions.research import Research
from outreach.actions.revise import Reviser
from outreach.actions.send import Sender
from outreach.adapters.llm import LLM
from outreach.adapters.mailer import (
    DraftReview,
    DraftReviewNotifier,
    Notifier,
)
from outreach.adapters.research import Researcher
from outreach.adapters.store import Store
from outreach.config import AppConfig, EnvSettings
from outreach.domain.enums import Channel, ReviewStatus, Stage
from outreach.domain.failures import FAILURE_KINDS, failure_text
from outreach.domain.models import Company, Draft, Founder, StageResult
from outreach.domain.review import (
    MAX_CHANGE_ROUNDS,
    RECHECK_BLOCKING,
    REVISE_FAILED,
    content_hash,
    draft_value,
    founder_readiness,
    gate_codes,
    is_sent,
    needs_review,
    recheck_update,
    revise_failed_text,
)
from outreach.domain.stages import is_done
from outreach.errors import ConfigError, OutreachError
from outreach.log import attempt_context, log_context
from outreach.sandbox.policy import sandbox_target
from outreach.services import factory
from outreach.workers.errors import to_application_error
from outreach.workflows.contract import (
    ACT_ALERT,
    ACT_BRIEF,
    ACT_DRAFT,
    ACT_EMAIL_FIND,
    ACT_GATE,
    ACT_LOAD_SETTINGS,
    ACT_PLAN,
    ACT_RESEARCH,
    ACT_REVIEW_STATE,
    ACT_REVISE_DRAFT,
    ACT_REVISE_FAILED,
    ACT_SELECT_BATCH,
    ACT_SEND_EMAIL,
    ACT_SOCIAL_STEP,
    ACT_VERIFY,
    ALERT_APPROVAL_NEEDED,
    BATCH_CANDIDATE_WINDOW,
    ERR_SEND_STOPPED,
    ERR_STAGE_FAILED,
    ERR_STAGE_PENDING,
    NON_RETRYABLE_TYPES,
    RETRY_POLICY,
    AlertInput,
    BatchPlan,
    ReviewState,
    ReviewStateInput,
    ReviseInput,
    ReviseOutcome,
    SendInput,
    SendOutcome,
    SequenceSettings,
    SocialInput,
    StageOutcome,
)

log = logging.getLogger(__name__)
_UNSET: Any = object()  # error_notifier not given: build it from env on first use

_EMAIL = re.compile(r"\S+@\S+")
_MAX_ERROR = 300
# A founder-stage failure of one of these types never gets better on retry.
_FATAL_TYPES = frozenset({*NON_RETRYABLE_TYPES, "ConfigError", "LLMParseError"})


def _short(error: str | None) -> str:
    """Error text safe for workflow history: emails redacted, length capped."""
    return _EMAIL.sub("[email]", error or "error")[:_MAX_ERROR]


def _workflow_id() -> str | None:
    try:
        return activity.info().workflow_id
    except RuntimeError:  # called outside an activity (plain unit tests)
        return None


@contextmanager
def _context(stage: str, company_id: str | None, founder_id: str | None = None) -> Iterator[None]:
    """JSON log context + exception mapping for one activity call."""
    with log_context(company_id=company_id, founder_id=founder_id, stage=stage,
                     workflow_id=_workflow_id()), attempt_context(_attempt()):  # fmt: skip
        try:
            yield
        except OutreachError as exc:
            log.error("activity_failed", extra={"error": type(exc).__name__})
            raise to_application_error(exc) from exc


def _company_outcome(stage: str, company_id: str, res: StageResult) -> StageOutcome:
    """Company stage: a failed result is retryable (a finished stage is skipped on retry)."""
    if not res.ok:
        raise ApplicationError(f"{stage} failed: {_short(res.error)}", type=ERR_STAGE_FAILED)
    out = StageOutcome(stage=stage)
    (out.skipped if res.data.get("skipped") else out.ok).append(company_id)
    return out


def _attempt() -> int:
    """The activity's attempt number (1 outside an activity: plain unit tests)."""
    try:
        return activity.info().attempt
    except RuntimeError:
        return 1


def _last_attempt() -> bool:
    """True on the activity's final attempt (also outside an activity: plain unit tests)."""
    try:
        info = activity.info()
    except RuntimeError:
        return True
    policy = info.retry_policy or RETRY_POLICY
    maximum = policy.maximum_attempts or RETRY_POLICY.maximum_attempts
    return info.attempt >= maximum


def _founder_outcome(stage: str, results: Mapping[str, StageResult]) -> StageOutcome:
    """Founder stage: all founders failing raises. A partial failure that a retry can fix
    raises a retryable error (finished founders are skipped on the retry by record_id:stage)
    until the last attempt, which returns the partial outcome for the workflow to alert."""
    out = StageOutcome(stage=stage)
    for rid, res in results.items():
        if not res.ok:
            out.failed[rid] = _short(res.error)
        elif res.data.get("skipped"):
            out.skipped.append(rid)
        else:
            out.ok.append(rid)
    if not out.failed:
        return out
    kinds = {e.split(":", 1)[0].strip() for e in out.failed.values()}
    if not out.ok and not out.skipped:
        fatal = len(kinds) == 1 and next(iter(kinds)) in _FATAL_TYPES
        raise ApplicationError(
            f"{stage} failed for all {len(out.failed)} founder(s): {sorted(kinds)}",
            type=next(iter(kinds)) if fatal else ERR_STAGE_FAILED,
            non_retryable=fatal,
        )
    if not kinds <= _FATAL_TYPES and not _last_attempt():
        raise ApplicationError(
            f"{stage} failed for {len(out.failed)} of {len(results)} founder(s): "
            f"{sorted(kinds)}",
            type=ERR_STAGE_FAILED,
        )  # fmt: skip
    return out


class PipelineActivities:
    """Activities on queue `pipeline`. Unset builders use services.factory like the CLI."""

    def __init__(
        self,
        cfg: AppConfig,
        env: EnvSettings,
        *,
        store: Store | None = None,
        research: Callable[[Store], Research] | None = None,
        waterfall: Callable[[Store], EmailWaterfall] | None = None,
        brief: Callable[[Store], BriefAndPlan] | None = None,
        drafter: Callable[[Store], Drafter] | None = None,
        gate: Callable[[Store], Gate] | None = None,
        sender: Callable[[Store], Sender] | None = None,
        notifier: Notifier | None = None,
        reviser: Callable[[Store], Reviser] | None = None,
        error_notifier: Notifier | None = _UNSET,
    ) -> None:
        self._cfg = cfg
        self._env = env
        self._store = store
        self._store_lock = threading.Lock()
        self._research = research or self._build_research
        self._waterfall = waterfall or self._build_waterfall
        self._brief = brief or self._build_brief
        self._drafter = drafter or self._build_drafter
        self._gate = gate or self._build_gate
        self._sender = sender or self._build_sender
        self._reviser = reviser or self._build_reviser
        self._notifier = notifier
        self._error_notifier = error_notifier  # _UNSET: built from env on first use

    # ---------- builders (same wiring as cli.get_*) ----------

    def store(self) -> Store:
        with self._store_lock:
            if self._store is None:
                self._store = factory.build_store(self._cfg, self._env)
            return self._store

    def _build_research(self, store: Store) -> Research:
        cfg, env = self._cfg, self._env
        researcher: Researcher | None = None
        llm: LLM | None = None
        try:
            researcher, llm = factory.build_researcher(cfg, env), factory.build_llm(cfg, env)
        except ConfigError as exc:
            log.warning("website_facts_disabled", extra={"error": str(exc)})
            researcher = llm = None
        return Research(store, factory.build_directory(cfg), factory.build_page_reader(cfg),
                        researcher, llm)  # fmt: skip

    def _build_waterfall(self, store: Store) -> EmailWaterfall:
        cfg, env = self._cfg, self._env
        verifier, _ = factory.build_verifier(cfg, env)
        researcher: Researcher | None
        try:
            researcher = factory.build_researcher(cfg, env)
        except ConfigError:
            researcher = None
        fetchers, searchers, _ = factory.build_email_sources(cfg, env)
        finders, _ = factory.build_finders(cfg, env)
        guess = factory.build_guess_verifier(cfg, env)
        return EmailWaterfall(
            store, verifier, researcher, finders, fallback_fetchers=fetchers,
            searchers=searchers, guess=guess is not None, guess_verifier=guess,
        )  # fmt: skip

    def _build_brief(self, store: Store) -> BriefAndPlan:
        return BriefAndPlan(store, factory.build_llm(self._cfg, self._env))

    def _build_drafter(self, store: Store) -> Drafter:
        cfg = self._cfg
        return Drafter(store, factory.build_llm(cfg, self._env), cfg.settings.copy_, cfg.playbook)

    def _build_gate(self, store: Store) -> Gate:
        cfg = self._cfg
        llm: LLM | None
        try:
            llm = factory.build_llm(cfg, self._env)
        except ConfigError:
            llm = None
        return Gate(store, llm, cfg.settings.copy_, cfg.playbook,
                    judge=factory.build_judge(cfg, self._env),
                    jev_threshold=cfg.settings.jev.gate_threshold)  # fmt: skip

    def _build_reviser(self, store: Store) -> Reviser:
        """Same LLM wiring as the Drafter; the gate is the one the `gate` activity uses."""
        cfg = self._cfg
        return Reviser(store, factory.build_llm(cfg, self._env), cfg.settings.copy_,
                       cfg.playbook, self._gate(store), now=lambda: datetime.now(UTC))  # fmt: skip

    def _build_sender(self, store: Store) -> Sender:
        """A real send always needs the verifier (ConfigError when its key is missing)."""
        cfg, env = self._cfg, self._env
        verifier, warnings = factory.build_verifier(cfg, env)
        return Sender(
            store, factory.build_mailer(env), cfg.guardrails,
            sender_name=cfg.settings.copy_.sender_name, verifier=verifier,
            dns=factory.build_dns(), lock=factory.build_run_lock(), warnings=warnings,
            crm=factory.build_crm(cfg, env),
        )  # fmt: skip

    def notifier(self) -> Notifier:
        # Activities run on a thread pool: guard the lazy init like store().
        with self._store_lock:
            if self._notifier is None:
                self._notifier = factory.build_notifier(self._env)
            return self._notifier

    def error_notifier(self) -> Notifier | None:
        """The failure alerts channel (SLACK_ERROR_CHANNEL), or None to use the main one."""
        with self._store_lock:
            if self._error_notifier is _UNSET:
                self._error_notifier = factory.build_error_notifier(self._env)
            return self._error_notifier

    def _post_failure(self, inp: AlertInput) -> None:
        info = activity.info()
        text = failure_text(inp.kind, inp.company_id, inp.founder_id, inp.detail,
                            info.workflow_id, info.workflow_namespace)  # fmt: skip
        errors = self.error_notifier()
        if errors is not None:
            try:
                errors.post(text)
                return
            except Exception as exc:  # the main channel still gets it
                log.warning("error_alert_failed", extra={"error": type(exc).__name__})
        self.notifier().post(text)

    # ---------- activities ----------

    @activity.defn(name=ACT_LOAD_SETTINGS)
    def load_sequence_settings(self) -> SequenceSettings:
        seq, g = self._cfg.settings.sequence, self._cfg.guardrails
        return SequenceSettings(
            # sandbox: never LinkedIn or X
            social_enabled=bool(self._env.SOCIAL_ENABLED) and sandbox_target(self._env) is None,
            founder_gap_days=seq.founder_gap_days,
            not_now_pause_days=seq.not_now_pause_days,
            stop_classes=tuple(g.stop_contact_on_reply),
            pause_classes=tuple(g.pause_on_reply),
        )

    @activity.defn(name=ACT_SELECT_BATCH)
    def select_batch(self, limit: int | None) -> BatchPlan:
        """Intake candidates in store order (up to BATCH_CANDIDATE_WINDOW) and the quota:
        at most sequence.companies_per_day. The workflow skips companies whose sequence
        already ran, so failed ones left at intake never use up the quota."""
        cap = self._cfg.settings.sequence.companies_per_day
        n = cap if limit is None else max(0, min(limit, cap))
        with _context(ACT_SELECT_BATCH, None):
            ids = [c.id for c in self.store().list_companies(Stage.INTAKE) if c.id] if n else []
        if len(ids) > BATCH_CANDIDATE_WINDOW:
            extra = {"count": len(ids), "window": BATCH_CANDIDATE_WINDOW}
            log.warning("batch_window_truncated", extra=extra)
            ids = ids[:BATCH_CANDIDATE_WINDOW]
        log.info("batch_selected", extra={"count": len(ids), "limit": n})
        return BatchPlan(company_ids=ids, limit=n, settings=self.load_sequence_settings())

    @activity.defn(name=ACT_RESEARCH)
    def research(self, company_id: str) -> StageOutcome:
        with _context(ACT_RESEARCH, company_id):
            store = self.store()
            res = self._research(store).research_company(company_id)
            return _company_outcome(ACT_RESEARCH, company_id, res)

    @activity.defn(name=ACT_EMAIL_FIND)
    def email_find(self, company_id: str) -> StageOutcome:
        """The waterfall finds and verifies in one pass (founder stage -> verify)."""
        with _context(ACT_EMAIL_FIND, company_id):
            store = self.store()
            return _founder_outcome(ACT_EMAIL_FIND, self._waterfall(store).run([company_id]))

    @activity.defn(name=ACT_VERIFY)
    def verify(self, company_id: str) -> StageOutcome:
        """Read-only: every founder of the company finished the lookup (stage verify)."""
        with _context(ACT_VERIFY, company_id):
            founders = [f for f in self.store().list_founders(company_id) if f.id]
            pending = [f.id for f in founders if f.id and not is_done(f.stage, Stage.VERIFY)]
            if pending:
                raise ApplicationError(
                    f"{len(pending)} of {len(founders)} founder(s) not verified",
                    type=ERR_STAGE_PENDING, non_retryable=True,
                )  # fmt: skip
            return StageOutcome(stage=ACT_VERIFY, skipped=[f.id for f in founders if f.id])

    @activity.defn(name=ACT_BRIEF)
    def brief(self, company_id: str) -> StageOutcome:
        with _context(ACT_BRIEF, company_id):
            store = self.store()
            res = self._brief(store).brief_company(company_id)
            return _company_outcome(ACT_BRIEF, company_id, res)

    @activity.defn(name=ACT_PLAN)
    def plan(self, company_id: str) -> StageOutcome:
        """Pitch order: founder ids by pitch_rank (also when plan was done earlier)."""
        with _context(ACT_PLAN, company_id):
            store = self.store()
            res = self._brief(store).plan_company(company_id)
            out = _company_outcome(ACT_PLAN, company_id, res)
            founders = sorted((f for f in store.list_founders(company_id) if f.id),
                              key=lambda f: f.pitch_rank or 99)  # fmt: skip
            out.founder_ids = [f.id for f in founders if f.id]
            return out

    @activity.defn(name=ACT_DRAFT)
    def draft(self, company_id: str) -> StageOutcome:
        with _context(ACT_DRAFT, company_id):
            store = self.store()
            return _founder_outcome(ACT_DRAFT, self._drafter(store).run([company_id]))

    @activity.defn(name=ACT_GATE)
    def gate(self, company_id: str) -> StageOutcome:
        with _context(ACT_GATE, company_id):
            store = self.store()
            return _founder_outcome(ACT_GATE, self._gate(store).run([company_id]))

    @activity.defn(name=ACT_SEND_EMAIL)
    def send_email(self, inp: SendInput) -> SendOutcome:
        """Sender stays the authority: approval, gate, caps, one founder per company per day,
        suppression re-check, re-verify and the durable claim all run inside Sender.run."""
        with _context("send", inp.company_id, inp.founder_id):
            report = self._sender(self.store()).run(founder_ids=[inp.founder_id])
            if report.error:
                log.error("send_stopped", extra={"sent": len(report.sent)})
                raise ApplicationError(
                    f"send stopped after {len(report.sent)} sent: "
                    f"{_short(report.error.split(':', 1)[0])}",
                    type=ERR_SEND_STOPPED, non_retryable=True,
                )  # fmt: skip
            log.info("send_done", extra={"sent": len(report.sent),
                                         "blocked": len(report.blocked)})  # fmt: skip
            return SendOutcome(sent=list(report.sent), blocked=dict(report.blocked),
                               unresolved=list(report.unresolved))  # fmt: skip

    @activity.defn(name=ACT_ALERT)
    def alert_operator(self, inp: AlertInput) -> None:
        """Ids, kind and reason codes only: never names, emails or bodies."""
        with _context("alert", inp.company_id, inp.founder_id):
            if inp.kind in FAILURE_KINDS:
                self._post_failure(inp)
                return
            parts = [f"[{inp.kind}] company {inp.company_id}"]
            if inp.founder_id:
                parts.append(f"founder {inp.founder_id}")
            if inp.detail:
                parts.append(inp.detail)
            text = " | ".join(parts)
            notifier = self.notifier()
            notifier.post(text)  # a plain line: the per-draft messages carry the buttons
            if inp.kind == ALERT_APPROVAL_NEEDED and isinstance(notifier, DraftReviewNotifier):
                self._post_draft_reviews(notifier, inp.company_id)

    @activity.defn(name=ACT_REVIEW_STATE)
    def review_state(self, inp: ReviewStateInput) -> ReviewState:
        """Is this founder's email ready to send, still under review, or closed? Read from the
        store on every call (Slack and Airtable decisions both count). Before `ready`, every
        approved unsent email draft is re-checked with the gate rules: a hand edit or a removed
        offer that adds a new blocking code voids the approval and posts the draft again."""
        with _context(ACT_REVIEW_STATE, inp.company_id, inp.founder_id):
            store = self.store()
            founder = store.get_founder(inp.founder_id)
            suppressed = store.is_suppressed(
                email=founder.email, founder_id=founder.id,
                linkedin_url=founder.linkedin_url, x_handle=founder.x_handle,
            )  # fmt: skip
            emails = [d for d in store.list_drafts(founder_id=inp.founder_id)
                      if d.channel is Channel.EMAIL]  # fmt: skip
            state, rule = founder_readiness(
                emails, suppressed=suppressed,
                email_expected=Channel.EMAIL in channels_for(founder),
            )  # fmt: skip
            if rule == "no_draft":
                ids = {"company_id": inp.company_id, "founder_id": inp.founder_id}
                log.warning("review_state_no_draft", extra=ids)
            if state == "ready":
                approved = [d for d in emails if d.approved is True and not is_sent(d)]
                if self._recheck(store, founder, approved):
                    return ReviewState("waiting", "recheck_failed")
            return ReviewState(state, rule)

    def _recheck(self, store: Store, founder: Founder, drafts: list[Draft]) -> bool:
        """Void every approved draft whose text now fails a blocking gate rule it did not fail
        when the operator saw it. Write first, then post (a post failure is logged; the
        workflow's review_blocked alert is the backup). True when any approval was voided."""
        if not drafts:
            return False
        company = store.get_company(founder.company_id)
        gate = self._gate(store)
        voided_any = False
        for d in drafts:
            reasons = gate.check(d, company, founder)
            known = set(gate_codes(d))
            new = [r for r in reasons if r in RECHECK_BLOCKING and r not in known]
            if not new:
                continue
            voided = store.update_draft(recheck_update(d, reasons))
            voided_any = True
            log.warning("review_recheck_failed", extra={
                "company_id": company.id, "founder_id": founder.id, "draft_id": d.id,
                "reasons": sorted(set(new)),
            })  # fmt: skip
            notifier = self.notifier()
            if isinstance(notifier, DraftReviewNotifier):
                try:
                    notifier.post_draft_review(self._review_for(voided, founder, company))
                except Exception as exc:  # the alert in the workflow says so too
                    log.warning("review_post_failed", extra={
                        "company_id": company.id, "draft_id": d.id,
                        "error": type(exc).__name__})  # fmt: skip
        return voided_any

    @activity.defn(name=ACT_REVISE_DRAFT)
    def revise_draft(self, inp: ReviseInput) -> ReviseOutcome:
        """Redraft one draft with the stored change request, then post it for review.
        A failed post is returned as `failed:ReviewPostFailed` (never raised: a retry would
        not redraft again, the Reviser skips). A retry that finds a revision written by an
        earlier attempt (crash before the post) posts it."""
        with _context(ACT_REVISE_DRAFT, inp.company_id):
            store = self.store()
            res = self._reviser(store).revise(inp.draft_id, company_id=inp.company_id)
            result, draft = res.outcome, res.draft
            if result == "skipped:not_requested" and _attempt() > 1:
                again = store.get_draft(inp.draft_id)
                fresh = again.review_round > 0 and not again.approved
                if fresh and needs_review(again, suppressed=False):
                    log.info("revise_repost", extra={"draft_id": inp.draft_id,
                                                     "attempt": _attempt()})  # fmt: skip
                    result, draft = "revised", again
            if result in ("revised", "human_queue") and draft is not None:
                result = self._post_revision(store, inp.company_id, draft, result)
            return ReviseOutcome(
                draft_id=inp.draft_id, result=result,
                round=draft.review_round if draft is not None else 0,
                gate_result=draft.gate_result.value if draft and draft.gate_result else None,
            )  # fmt: skip

    def _post_revision(self, store: Store, company_id: str, draft: Draft, result: str) -> str:
        gate = draft.gate_result.value if draft.gate_result else None
        if not needs_review(draft, suppressed=False):  # unchecked (Jev on): not for review
            log.info("review_not_posted", extra={"draft_id": draft.id, "gate_result": gate})
            return result
        notifier = self.notifier()
        if not isinstance(notifier, DraftReviewNotifier):
            log.info("review_not_posted", extra={"draft_id": draft.id, "gate_result": gate})
            return result
        try:
            founder = store.get_founder(draft.founder_id)
            company = store.get_company(company_id)
        except Exception as exc:  # same result as a failed post: the revision is saved
            log.warning("review_load_failed", extra={"company_id": company_id,
                                                     "draft_id": draft.id,
                                                     "error": type(exc).__name__})  # fmt: skip
            return "failed:ReviewPostFailed"
        try:
            notifier.post_draft_review(self._review_for(draft, founder, company))
        except Exception as exc:  # the revision is saved; the workflow alerts the operator
            log.warning("review_post_failed", extra={"company_id": company_id,
                                                     "draft_id": draft.id,
                                                     "error": type(exc).__name__})  # fmt: skip
            return "failed:ReviewPostFailed"
        return result

    @activity.defn(name=ACT_REVISE_FAILED)
    def revise_failed(self, inp: ReviseInput) -> None:
        """A redraft that did not happen: mark the draft (human queue) and tell Slack once.
        Writes only an unsent changes_requested draft without the marker; posts only when it
        wrote, so a retried call or a draft that changed meanwhile never double-posts."""
        with _context(ACT_REVISE_FAILED, inp.company_id):
            store = self.store()
            d = store.get_draft(inp.draft_id)
            founder = store.get_founder(d.founder_id)
            writable = (
                founder.company_id == inp.company_id
                and not is_sent(d)
                and d.review_status is ReviewStatus.CHANGES_REQUESTED
                and REVISE_FAILED not in gate_codes(d)
            )
            log.info("revise_failed_marked", extra={"draft_id": inp.draft_id,
                                                    "written": writable})  # fmt: skip
            if not writable:
                return
            notes = ", ".join(x for x in (d.gate_notes, REVISE_FAILED) if x)
            marked = store.update_draft(d.model_copy(update={"gate_notes": notes}))
            notifier = self.notifier()
            value = draft_value(inp.company_id, inp.draft_id, content_hash(marked))
            can_retry = marked.review_round < MAX_CHANGE_ROUNDS
            try:
                if isinstance(notifier, DraftReviewNotifier):
                    notifier.post_revise_failed(inp.company_id, inp.draft_id, value, can_retry)
                else:
                    notifier.post(revise_failed_text(inp.company_id, inp.draft_id))
            except Exception as exc:  # the workflow's stage_failed alert still goes out
                log.warning("review_post_failed", extra={"company_id": inp.company_id,
                                                         "draft_id": inp.draft_id,
                                                         "error": type(exc).__name__})  # fmt: skip

    @staticmethod
    def _review_for(draft: Draft, founder: Founder, company: Company) -> DraftReview:
        """The Slack review of one draft (text goes only to the private channel)."""
        return DraftReview(
            company_id=company.id or "", company_name=company.name,
            founder_first_name=first_name(founder.name).strip() or "there",
            draft_id=draft.id or "", channel=draft.channel, subject=draft.subject,
            body=draft.body, gate_result=draft.gate_result, gate_notes=draft.gate_notes,
            content_hash=content_hash(draft), round=draft.review_round,
        )  # fmt: skip

    def _post_draft_reviews(self, notifier: DraftReviewNotifier, company_id: str) -> None:
        """One Slack message per draft that needs review. A failed post never stops the rest.
        Draft text goes only through the notifier; logs carry ids and counts."""
        store = self.store()
        company = store.get_company(company_id)
        posted = failed = 0
        for founder in store.list_founders(company_id):
            if founder.id is None:
                continue
            suppressed = store.is_suppressed(
                email=founder.email, founder_id=founder.id,
                linkedin_url=founder.linkedin_url, x_handle=founder.x_handle,
            )  # fmt: skip
            for draft in store.list_drafts(founder_id=founder.id, sent=False):
                if draft.id is None or not needs_review(draft, suppressed=suppressed):
                    continue
                try:  # building or posting one review must never hide the other drafts
                    notifier.post_draft_review(self._review_for(draft, founder, company))
                    posted += 1
                except Exception as exc:  # one bad draft or Slack error: log ids only
                    failed += 1
                    log.warning("review_post_failed", extra={
                        "draft_id": draft.id, "error": type(exc).__name__})  # fmt: skip
        log.info("review_posted", extra={"posted": posted, "failed": failed})

    def all(self) -> list[Callable[..., Any]]:
        return [
            self.load_sequence_settings, self.select_batch, self.research, self.email_find,
            self.verify, self.brief, self.plan, self.draft, self.gate, self.send_email,
            self.alert_operator, self.review_state, self.revise_draft, self.revise_failed,
        ]  # fmt: skip


class SocialActivities:
    """Activities on queue `social` (opt-in InstaBox worker)."""

    @activity.defn(name=ACT_SOCIAL_STEP)
    def social_step(self, inp: SocialInput) -> str:
        """Stub: T20 builds the LinkedIn/X step. It never contacts anyone."""
        with _context(ACT_SOCIAL_STEP, inp.company_id, inp.founder_id):
            log.info("social_step_stub")
            return "not_implemented"

    def all(self) -> list[Callable[..., Any]]:
        return [self.social_step]
