"""Activities in temporalio's ActivityEnvironment (no server), with fakes. Synthetic data only."""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from outreach.actions.brief import BriefAndPlan
from outreach.actions.gate import Gate
from outreach.actions.revise import RevisionResult
from outreach.config import AppConfig, CopyConfig, EnvSettings, PlaybookConfig, load_config
from outreach.domain import (
    Channel,
    Fact,
    FactKind,
    GateResult,
    ReviewStatus,
    Stage,
    StageResult,
    SuppressionReason,
    suppression_for,
)
from outreach.domain.review import (
    approved_update,
    changes_requested_update,
    content_hash,
    rejected_update,
    revised_update,
)
from outreach.errors import AuthError, VendorError
from outreach.guardrails import EmailCounters, can_send_email, reply_policy
from outreach.services.memory_store import InMemoryStore
from outreach.workers import activities as activities_module
from outreach.workers.activities import PipelineActivities, SocialActivities
from outreach.workflows.contract import (
    ACTIVITY_TIMEOUT,
    PIPELINE_ACTIVITIES,
    RETRY_POLICY,
    REVISE_TIMEOUT,
    SOCIAL_ACTIVITIES,
    AlertInput,
    ReviewState,
    ReviewStateInput,
    ReviseInput,
    SendInput,
    SocialInput,
)
from tests.conftest import REPO_CONFIG, edit_yaml, make_company, make_draft, make_founder
from tests.unit.test_send import FakeMailer, sender, setup
from tests.unit.test_temporal_contract import env_with

ENV = ActivityEnvironment()
NOW_UTC = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)


class FakeStage:
    """Stands in for Research / BriefAndPlan / Drafter / Gate / EmailWaterfall."""

    def __init__(self, result: StageResult | Exception, per_founder: dict[str, Any] | None = None):
        self.result = result
        self.per_founder = per_founder or {}
        self.calls: list[Any] = []

    def _go(self, arg: Any) -> StageResult:
        self.calls.append(arg)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    research_company = brief_company = plan_company = _go

    def run(self, ids: list[str]) -> dict[str, StageResult]:
        self.calls.append(ids)
        return self.per_founder


class FakeNotifier:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, text: str) -> None:
        self.posts.append(text)


def acts(cfg: AppConfig, env: EnvSettings, store: InMemoryStore, **kw: Any) -> PipelineActivities:
    return PipelineActivities(cfg, env, store=store, **kw)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> EnvSettings:
    return env_with(monkeypatch)


@pytest.fixture
def cfg() -> AppConfig:
    return load_config(REPO_CONFIG)


def _company_with_founders(store: InMemoryStore, n: int, stage: Stage = Stage.VERIFY) -> str:
    c = store.create_company(make_company(stage=Stage.BRIEF))
    assert c.id is not None
    titles = ["CTO", "Founder & CEO", "COO"]
    for i in range(n):
        store.create_founder(make_founder(id=None, company_id=c.id, name=f"Ada{i} Example",
                                          title=titles[i % 3], email=f"ada{i}@example.com",
                                          stage=stage))  # fmt: skip
    return c.id


def test_registry_matches_contract(cfg: AppConfig, env: EnvSettings) -> None:
    pipe = {activity._Definition.must_from_callable(f).name
            for f in acts(cfg, env, InMemoryStore()).all()}  # fmt: skip
    assert pipe == set(PIPELINE_ACTIVITIES)
    social = {activity._Definition.must_from_callable(f).name for f in SocialActivities().all()}
    assert social == set(SOCIAL_ACTIVITIES)


@pytest.mark.parametrize("social", [False, True])
def test_load_settings_agree_with_reply_policy(
    cfg: AppConfig, monkeypatch: pytest.MonkeyPatch, social: bool
) -> None:
    env = env_with(monkeypatch, **({"SOCIAL_ENABLED": "true"} if social else {}))
    s = ENV.run(acts(cfg, env, InMemoryStore()).load_sequence_settings)
    assert s.social_enabled is social
    assert (s.founder_gap_days, s.not_now_pause_days) == (1, 30)
    for cls in ("interested", "not_now", "referral", "not_interested", "unsubscribe",
                "auto_reply", "human"):  # fmt: skip
        policy = reply_policy(cls, cfg.guardrails)
        assert (cls in s.stop_classes) is (policy == "stop")
        assert (cls in s.pause_classes) is (policy == "pause")


def test_select_batch_caps_and_limit(config_dir: Path, env: EnvSettings) -> None:
    edit_yaml(config_dir / "settings.yaml", **{"sequence.companies_per_day": 2})
    cfg = load_config(config_dir)
    store = InMemoryStore()
    ids = []
    for i in range(4):
        c = store.create_company(make_company(
            yc_url=f"https://www.ycombinator.com/companies/c{i}", stage=Stage.INTAKE))  # fmt: skip
        ids.append(c.id)
    store.create_company(make_company(yc_url="https://www.ycombinator.com/companies/done",
                                      stage=Stage.RESEARCH))  # fmt: skip
    a = acts(cfg, env, store)
    # Every intake candidate in store order; the quota is capped by companies_per_day.
    for limit, quota in ((None, 2), (1, 1), (50, 2)):
        plan = ENV.run(a.select_batch, limit)
        assert (plan.company_ids, plan.limit) == (ids, quota)
    zero = ENV.run(a.select_batch, 0)
    assert (zero.company_ids, zero.limit) == ([], 0)


def test_select_batch_window_is_bounded(cfg: AppConfig, env: EnvSettings,
                                        monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(activities_module, "BATCH_CANDIDATE_WINDOW", 3)
    store = InMemoryStore()
    ids = [store.create_company(make_company(
        yc_url=f"https://www.ycombinator.com/companies/w{i}", stage=Stage.INTAKE)).id
        for i in range(5)]  # fmt: skip
    plan = ENV.run(acts(cfg, env, store).select_batch, None)
    assert plan.company_ids == ids[:3]


def test_plan_returns_pitch_order_also_when_done(cfg: AppConfig, env: EnvSettings) -> None:
    store = InMemoryStore()
    cid = _company_with_founders(store, 3)
    a = acts(cfg, env, store, brief=lambda s: BriefAndPlan(s, None))  # type: ignore[arg-type]
    first = ENV.run(a.plan, cid)
    ranked = sorted(store.list_founders(cid), key=lambda f: f.pitch_rank or 99)
    assert first.founder_ids == [f.id for f in ranked]
    assert first.ok == [cid]
    again = ENV.run(a.plan, cid)
    assert (again.skipped, again.founder_ids) == ([cid], first.founder_ids)


def test_verify_pending_is_non_retryable(cfg: AppConfig, env: EnvSettings) -> None:
    store = InMemoryStore()
    cid = _company_with_founders(store, 2, stage=Stage.RESEARCH)
    with pytest.raises(ApplicationError) as info:
        ENV.run(acts(cfg, env, store).verify, cid)
    assert (info.value.type, info.value.non_retryable) == ("StagePending", True)
    ok = _company_with_founders(store, 1)
    assert len(ENV.run(acts(cfg, env, store).verify, ok).skipped) == 1


def test_auth_error_maps_to_non_retryable(cfg: AppConfig, env: EnvSettings) -> None:
    a = acts(cfg, env, InMemoryStore(), research=lambda s: FakeStage(AuthError("401")))
    with pytest.raises(ApplicationError) as info:
        ENV.run(a.research, "recC")
    assert (info.value.type, info.value.non_retryable) == ("AuthError", True)


def test_failed_company_stage_is_retryable(cfg: AppConfig, env: EnvSettings) -> None:
    fake = FakeStage(StageResult(ok=False, error="tavily down for ada@example.com"))
    with pytest.raises(ApplicationError) as info:
        ENV.run(acts(cfg, env, InMemoryStore(), research=lambda s: fake).research, "recC")
    assert (info.value.type, info.value.non_retryable) == ("StageFailed", False)
    assert "@" not in info.value.message


def _env_at_attempt(attempt: int) -> ActivityEnvironment:
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, attempt=attempt, retry_policy=RETRY_POLICY)
    return env


def _partial() -> FakeStage:
    return FakeStage(StageResult(ok=True), {
        "f1": StageResult(ok=True), "f2": StageResult(ok=False, error="VendorError: x"),
        "f3": StageResult(ok=True, data={"skipped": True}),
    })  # fmt: skip


def test_founder_stage_partial_failure_retries_until_last_attempt(
    cfg: AppConfig, env: EnvSettings
) -> None:
    """Review (Greptile P1): one founder failing among finished ones must get the retries,
    not be returned as done on the first attempt."""
    for attempt in (1, 2):
        with pytest.raises(ApplicationError) as info:
            _env_at_attempt(attempt).run(
                acts(cfg, env, InMemoryStore(), drafter=lambda s: _partial()).draft, "recC"
            )
        assert (info.value.type, info.value.non_retryable) == ("StageFailed", False)
        assert "1 of 3" in info.value.message
    last = _env_at_attempt(RETRY_POLICY.maximum_attempts or 3)
    out = last.run(acts(cfg, env, InMemoryStore(), drafter=lambda s: _partial()).draft, "recC")
    assert list(out.failed) == ["f2"]
    fatal = FakeStage(StageResult(ok=True), {
        "f1": StageResult(ok=True), "f2": StageResult(ok=False, error="LLMParseError: bad"),
    })  # fmt: skip
    out = _env_at_attempt(1).run(acts(cfg, env, InMemoryStore(), gate=lambda s: fatal).gate,
                                 "recC")  # fmt: skip
    assert list(out.failed) == ["f2"]  # a retry cannot fix it: returned at once


def test_founder_stage_partial_and_total_failure(cfg: AppConfig, env: EnvSettings) -> None:
    partial = _partial()
    last = _env_at_attempt(RETRY_POLICY.maximum_attempts or 3)
    out = last.run(acts(cfg, env, InMemoryStore(), drafter=lambda s: partial).draft, "recC")
    assert (out.ok, out.skipped, list(out.failed)) == (["f1"], ["f3"], ["f2"])
    assert partial.calls == [["recC"]]
    dead = FakeStage(StageResult(ok=True), {"f1": StageResult(ok=False, error="AuthError: 401")})
    with pytest.raises(ApplicationError) as info:
        ENV.run(acts(cfg, env, InMemoryStore(), gate=lambda s: dead).gate, "recC")
    assert (info.value.type, info.value.non_retryable) == ("AuthError", True)


def test_send_email_only_that_founder(sendable_config: AppConfig, env: EnvSettings) -> None:
    gcfg = sendable_config.guardrails
    store, (d1, d2) = setup(gcfg, n_founders=2, same_company=False)
    f2 = store.get_draft(d2).founder_id
    mailer = FakeMailer()
    a = acts(sendable_config, env, store, sender=lambda s: sender(store, gcfg, mailer))
    out = ENV.run(a.send_email, SendInput("recC", f2))
    assert out.sent == [d2]
    assert store.get_draft(d1).sent_at is None
    assert len(mailer.sent) == 1


def test_send_email_unapproved_is_blocked(sendable_config: AppConfig, env: EnvSettings) -> None:
    gcfg = sendable_config.guardrails
    store, (did,) = setup(gcfg)
    d = store.get_draft(did)
    d.approved = False
    store.update_draft(d)
    # an unapproved draft is not even queued: nothing sent, nothing claimed
    a = acts(sendable_config, env, store, sender=lambda s: sender(store, gcfg))
    out = ENV.run(a.send_email, SendInput("recC", d.founder_id))
    assert out.sent == []
    assert store.get_draft(did).send_attempt_at is None


def test_send_email_mailer_failure_stops(sendable_config: AppConfig, env: EnvSettings) -> None:
    gcfg = sendable_config.guardrails
    store, (did,) = setup(gcfg)
    fid = store.get_draft(did).founder_id
    a = acts(sendable_config, env, store,
             sender=lambda s: sender(store, gcfg, FakeMailer(fail=True)))  # fmt: skip
    with pytest.raises(ApplicationError) as info:
        ENV.run(a.send_email, SendInput("recC", fid))
    assert (info.value.type, info.value.non_retryable) == ("SendStopped", True)
    assert store.get_draft(did).send_attempt_at is not None  # claim stays: unresolved
    retry = acts(sendable_config, env, store, sender=lambda s: sender(store, gcfg))
    again = ENV.run(retry.send_email, SendInput("recC", fid))
    assert again.sent == []
    assert again.unresolved == [did]
    assert "send_attempt_unresolved" in again.blocked[did]


def test_alert_posts_ids_only(cfg: AppConfig, env: EnvSettings) -> None:
    n = FakeNotifier()
    ENV.run(acts(cfg, env, InMemoryStore(), notifier=n).alert_operator,
            AlertInput("reply", "recC", "recF", "reply interested"))  # fmt: skip
    assert n.posts == ["[reply] company recC | founder recF | reply interested"]


def test_social_step_is_a_stub() -> None:
    assert ENV.run(SocialActivities().social_step, SocialInput("recC", "recF")) == (
        "not_implemented"
    )


def test_notifier_lazy_init_builds_once_across_threads(
    cfg: AppConfig, env: EnvSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Activities run on a thread pool; parallel alert_operator calls must share one notifier.
    import threading
    import time

    from outreach.services import factory as factory_mod

    built: list[FakeNotifier] = []

    def slow_build(_env: EnvSettings) -> FakeNotifier:
        time.sleep(0.05)  # widen the check-then-act window
        n = FakeNotifier()
        built.append(n)
        return n

    monkeypatch.setattr(factory_mod, "build_notifier", slow_build)
    a = acts(cfg, env, InMemoryStore())
    got: list[object] = []
    threads = [threading.Thread(target=lambda: got.append(a.notifier())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(built) == 1
    assert all(n is built[0] for n in got)


def test_alert_approval_needed_posts_the_plain_line(cfg: AppConfig, env: EnvSettings) -> None:
    n = FakeNotifier()
    a = acts(cfg, env, InMemoryStore(), notifier=n)
    ENV.run(a.alert_operator, AlertInput("approval_needed", "recC", detail="drafts gated"))
    assert n.posts == ["[approval_needed] company recC | drafts gated"]
    n.posts.clear()
    ENV.run(a.alert_operator, AlertInput("reply", "recC", "recF", "reply interested"))
    assert n.posts == ["[reply] company recC | founder recF | reply interested"]


def test_alert_approval_needed_plain_notifier_posts(cfg: AppConfig, env: EnvSettings) -> None:
    n = FakeNotifier()
    ENV.run(acts(cfg, env, InMemoryStore(), notifier=n).alert_operator,
            AlertInput("approval_needed", "recC"))  # fmt: skip
    assert n.posts == ["[approval_needed] company recC"]


# ---------- per-draft review messages (MARKEYE-92 slice B) ----------


class FakeReviewNotifier(FakeNotifier):
    def __init__(self) -> None:
        super().__init__()
        self.reviews: list[Any] = []
        self.fail_for: set[str] = set()
        self.revise_failed: list[tuple[str, str, bool]] = []

    def post_draft_review(self, review: Any) -> None:
        if review.draft_id in self.fail_for:
            raise RuntimeError("slack down")
        self.reviews.append(review)

    def post_revise_failed(self, company_id: str, draft_id: str, value: str, can_retry: bool,
                           *, banner: str = "") -> None:  # fmt: skip
        self.revise_failed.append((company_id, draft_id, can_retry))


def _review_setup(store: InMemoryStore, **draft_kw: Any) -> tuple[str, str, dict[Channel, str]]:
    company = store.create_company(make_company())
    assert company.id is not None
    founder = store.create_founder(make_founder(id=None, company_id=company.id))
    assert founder.id is not None
    ids: dict[Channel, str] = {}
    for channel in Channel:
        d = store.create_draft(make_draft(
            id=None, founder_id=founder.id, channel=channel,
            subject="Hello" if channel is Channel.EMAIL else None,
            **{"approved": False, **draft_kw}))  # fmt: skip
        assert d.id is not None
        ids[channel] = d.id
    return company.id, founder.id, ids


def _approval(a: PipelineActivities, company_id: str) -> None:
    ENV.run(a.alert_operator, AlertInput("approval_needed", company_id, detail="drafts gated"))


def test_approval_alert_posts_one_message_per_eligible_draft(
    cfg: AppConfig, env: EnvSettings
) -> None:
    store = InMemoryStore()
    company_id, _, ids = _review_setup(store)
    n = FakeReviewNotifier()
    _approval(acts(cfg, env, store, notifier=n), company_id)
    assert n.posts == ["[approval_needed] company " + company_id + " | drafts gated"]
    assert {r.channel for r in n.reviews} == set(Channel)
    assert {r.draft_id for r in n.reviews} == set(ids.values())
    email = next(r for r in n.reviews if r.channel is Channel.EMAIL)
    assert (email.company_name, email.founder_first_name, email.subject) == (
        "Example Co", "Ada", "Hello")  # fmt: skip
    assert email.content_hash
    assert "actions" not in str(n.posts)  # a plain line, no company button


@pytest.mark.parametrize(
    "kw",
    [
        {"gate_result": None},
        {"gate_result": GateResult.UNCHECKED},
        {"sent_at": NOW_UTC, "sent_from": "a@b.co"},
        {
            "review_status": ReviewStatus.APPROVED,
            "approved": True,
            "reviewed_by": "U1AAA",
            "reviewed_at": NOW_UTC,
        },
        {
            "review_status": ReviewStatus.REJECTED,
            "review_note": "no",
            "reviewed_by": "U1AAA",
            "reviewed_at": NOW_UTC,
        },
        {
            "review_status": ReviewStatus.CHANGES_REQUESTED,
            "review_note": "no",
            "reviewed_by": "U1AAA",
            "reviewed_at": NOW_UTC,
        },
    ],
    ids=["ungated", "unchecked", "sent", "approved", "rejected", "changes"],
)
def test_approval_alert_skips_ineligible_drafts(
    cfg: AppConfig, env: EnvSettings, kw: dict[str, Any]
) -> None:
    store = InMemoryStore()
    company_id, _, _ = _review_setup(store, **kw)
    n = FakeReviewNotifier()
    _approval(acts(cfg, env, store, notifier=n), company_id)
    assert n.reviews == []
    assert n.posts == ["[approval_needed] company " + company_id + " | drafts gated"]


def test_approval_alert_skips_suppressed_founders(cfg: AppConfig, env: EnvSettings) -> None:
    store = InMemoryStore()
    company_id, founder_id, _ = _review_setup(store)
    store.add_suppression(
        suppression_for(store.get_founder(founder_id), SuppressionReason.MANUAL, NOW_UTC)
    )
    n = FakeReviewNotifier()
    _approval(acts(cfg, env, store, notifier=n), company_id)
    assert n.reviews == []


def test_one_failed_review_post_does_not_stop_the_others(
    cfg: AppConfig, env: EnvSettings, caplog: pytest.LogCaptureFixture
) -> None:
    store = InMemoryStore()
    company_id, _, ids = _review_setup(store)
    n = FakeReviewNotifier()
    n.fail_for = {ids[Channel.EMAIL]}
    with caplog.at_level(logging.WARNING):
        _approval(acts(cfg, env, store, notifier=n), company_id)
    assert len(n.reviews) == 3
    assert "Hello" not in caplog.text
    assert "slack down" not in caplog.text


def test_other_alert_kinds_post_no_reviews(cfg: AppConfig, env: EnvSettings) -> None:
    store = InMemoryStore()
    company_id, founder_id, _ = _review_setup(store)
    n = FakeReviewNotifier()
    ENV.run(acts(cfg, env, store, notifier=n).alert_operator,
            AlertInput("reply", company_id, founder_id, "reply interested"))  # fmt: skip
    assert n.reviews == []


def test_approval_alert_without_review_support_posts_plain_text(
    cfg: AppConfig, env: EnvSettings
) -> None:
    store = InMemoryStore()
    company_id, _, _ = _review_setup(store)
    n = FakeNotifier()
    _approval(acts(cfg, env, store, notifier=n), company_id)
    assert n.posts == ["[approval_needed] company " + company_id + " | drafts gated"]


def test_approval_line_is_posted_when_every_review_post_fails(
    cfg: AppConfig, env: EnvSettings
) -> None:
    store = InMemoryStore()
    company_id, _, ids = _review_setup(store)
    n = FakeReviewNotifier()
    n.fail_for = set(ids.values())
    _approval(acts(cfg, env, store, notifier=n), company_id)
    assert n.posts == ["[approval_needed] company " + company_id + " | drafts gated"]
    assert n.reviews == []


def test_review_blocked_posts_its_plain_line(cfg: AppConfig, env: EnvSettings) -> None:
    n = FakeReviewNotifier()
    ENV.run(acts(cfg, env, InMemoryStore(), notifier=n).alert_operator,
            AlertInput("review_blocked", "recC", "recF", "no readable email draft"))  # fmt: skip
    assert n.posts == ["[review_blocked] company recC | founder recF | no readable email draft"]
    assert n.reviews == []


def test_blank_founder_name_still_gets_a_review_and_later_drafts_post(
    cfg: AppConfig, env: EnvSettings, caplog: pytest.LogCaptureFixture
) -> None:
    store = InMemoryStore()
    company_id, founder_id, ids = _review_setup(store)
    blank = store.get_founder(founder_id).model_copy(update={"name": "   "})
    store.update_founder(blank)
    n = FakeReviewNotifier()
    n.fail_for = {ids[Channel.EMAIL]}
    with caplog.at_level(logging.WARNING):
        _approval(acts(cfg, env, store, notifier=n), company_id)
    assert len(n.reviews) == len(Channel) - 1
    assert all(r.founder_first_name == "there" for r in n.reviews)


def test_failure_on_a_middle_draft_neither_raises_nor_reposts_the_others(
    cfg: AppConfig, env: EnvSettings
) -> None:
    """A raise fails the activity; the Temporal retry would post the sent drafts twice."""
    store = InMemoryStore()
    company_id, _, ids = _review_setup(store)
    n = FakeReviewNotifier()
    n.fail_for = {ids[Channel.LI_NOTE]}
    _approval(acts(cfg, env, store, notifier=n), company_id)  # must not raise
    posted = [r.draft_id for r in n.reviews]
    assert len(posted) == len(set(posted)) == len(Channel) - 1
    assert ids[Channel.LI_NOTE] not in posted


# ---------- review_state: per-founder readiness and the approval re-check (slice C) ----------

RS_COPY = CopyConfig(sender_name="Sam", offer="We run outbound for you", gift_url="", proof="")
RS_FACTS = [Fact(id="f1", kind=FactKind.PRODUCT, source_url="https://example.com/",
                 text="Example Co connects with 200+ tools including Gmail and Slack")]  # fmt: skip
RS_GOOD = ("Hi Ada,\n\nExample Co connects with 200+ tools like Gmail and Slack.\n\n"
           "We run outbound for you.\n\n15 min Thu or Fri?")  # fmt: skip


class RS:
    """A company, one founder and one gated, Slack-approved email draft."""

    def __init__(self, cfg: AppConfig, env: EnvSettings, *, n_emails: int = 1) -> None:
        self.store = InMemoryStore()
        c = self.store.create_company(make_company(facts=RS_FACTS, founder_count=2))
        assert c.id is not None
        self.company_id = c.id
        f = self.store.create_founder(make_founder(id=None, company_id=c.id))
        assert f.id is not None
        self.founder_id = f.id
        self.gate = Gate(self.store, None, RS_COPY, PlaybookConfig())
        self.draft_ids: list[str] = []
        for _ in range(n_emails):
            new = make_draft(id=None, founder_id=f.id, approved=False,
                             subject="Example Co idea", body=RS_GOOD)  # fmt: skip
            d = self.store.create_draft(new)
            assert d.id is not None
            self.gate.gate_draft(d, c, f)
            self.store.update_draft(approved_update(self.store.get_draft(d.id), "U1AAA", NOW_UTC))
            self.draft_ids.append(d.id)
        self.notifier = FakeReviewNotifier()
        self.acts = acts(cfg, env, self.store, notifier=self.notifier, gate=lambda s: self.gate)

    def run(self) -> ReviewState:
        return ENV.run(self.acts.review_state, ReviewStateInput(self.company_id, self.founder_id))

    def edit(self, draft_id: str, **update: Any) -> None:
        self.store.update_draft(self.store.get_draft(draft_id).model_copy(update=update))


def test_review_state_unchanged_approval_is_ready(cfg: AppConfig, env: EnvSettings) -> None:
    w = RS(cfg, env)
    writes: list[Any] = []
    real = w.store.update_draft
    w.store.update_draft = lambda d: (writes.append(d), real(d))[1]  # type: ignore[method-assign]
    assert w.run() == ReviewState("ready", "approved")
    assert writes == []
    assert w.notifier.reviews == []
    # a quality-only new code (cta_count) does not void the approval
    w.store.update_draft = real  # type: ignore[method-assign]
    w.edit(w.draft_ids[0], body=RS_GOOD.replace("15 min", "Want it? 15 min"))
    assert w.run() == ReviewState("ready", "approved")


def test_review_state_voids_hand_edited_approval(
    cfg: AppConfig, env: EnvSettings, caplog: pytest.LogCaptureFixture
) -> None:
    w = RS(cfg, env)
    (did,) = w.draft_ids
    secret = RS_GOOD.replace("15 min", "Try a 7-day pilot first. 15 min")
    w.edit(did, body=secret)
    with caplog.at_level(logging.INFO):
        assert w.run() == ReviewState("waiting", "recheck_failed")
    d = w.store.get_draft(did)
    assert (d.approved, d.review_status, d.reviewed_by, d.gate_result) == (
        False, None, None, GateResult.HUMAN)  # fmt: skip
    assert "invented_number" in (d.gate_notes or "")
    assert "unsupported_claim" in (d.gate_notes or "")
    (review,) = w.notifier.reviews
    assert review.content_hash == content_hash(d)
    assert any(r.message == "review_recheck_failed" for r in caplog.records)
    assert secret not in caplog.text
    # the Sender's first check: an unapproved draft is never sent
    decision = can_send_email(d, w.store.get_founder(w.founder_id),
                              EmailCounters(day=NOW_UTC.date()), NOW_UTC, cfg=cfg.guardrails,
                              sender_address="sam@example.net", suppressed=False)  # fmt: skip
    assert decision.allowed is False
    assert "not_approved" in decision.reasons


def test_review_state_recheck_post_failure_still_voids(cfg: AppConfig, env: EnvSettings) -> None:
    w = RS(cfg, env)
    (did,) = w.draft_ids
    w.edit(did, body=RS_GOOD.replace("15 min", "Our price is low. 15 min"))
    w.notifier.fail_for = {did}
    assert w.run() == ReviewState("waiting", "recheck_failed")
    assert w.store.get_draft(did).approved is False


def test_review_state_write_failure_posts_nothing_and_raises(
    cfg: AppConfig, env: EnvSettings
) -> None:
    w = RS(cfg, env)
    (did,) = w.draft_ids
    w.edit(did, body=RS_GOOD.replace("15 min", "Our price is low. 15 min"))

    def boom(_d: Any) -> Any:
        raise VendorError("airtable", 500, "down", retryable=True)

    w.store.update_draft = boom  # type: ignore[method-assign]
    with pytest.raises(ApplicationError):
        w.run()
    assert w.notifier.reviews == []


def test_review_state_rechecks_every_approved_email_draft(cfg: AppConfig, env: EnvSettings) -> None:
    w = RS(cfg, env, n_emails=2)
    first, second = w.draft_ids
    w.edit(second, body=RS_GOOD.replace("15 min", "A 9 day trial. 15 min"))
    assert w.run() == ReviewState("waiting", "recheck_failed")
    assert w.store.get_draft(first).approved is True
    assert w.store.get_draft(second).approved is False


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("pending", ("waiting", "in_review")),
        ("suppressed", ("closed", "suppressed")),
        ("sent", ("closed", "sent")),
        ("rejected_final", ("closed", "rejected_final")),
    ],
)
def test_review_state_readiness_values(
    cfg: AppConfig, env: EnvSettings, case: str, expected: tuple[str, str]
) -> None:
    w = RS(cfg, env)
    (did,) = w.draft_ids
    d = w.store.get_draft(did)
    if case == "pending":
        clear = {"approved": False, "review_status": None, "reviewed_by": None,
                 "reviewed_at": None}  # fmt: skip
        w.store.update_draft(d.model_copy(update=clear))
    elif case == "suppressed":
        w.store.add_suppression(suppression_for(w.store.get_founder(w.founder_id),
                                                SuppressionReason.MANUAL, NOW_UTC))  # fmt: skip
    elif case == "sent":
        w.edit(did, sent_at=NOW_UTC, sent_from="a@b.co")
    else:
        w.store.update_draft(rejected_update(d, "U1AAA", NOW_UTC, "no").model_copy(
            update={"review_round": 3}))  # fmt: skip
    assert w.run() == ReviewState(*expected)


def test_review_state_waits_when_the_email_row_is_skipped(
    cfg: AppConfig, env: EnvSettings, caplog: pytest.LogCaptureFixture
) -> None:
    w = RS(cfg, env, n_emails=0)
    with caplog.at_level(logging.WARNING):
        assert w.run() == ReviewState("waiting", "no_draft")
    (rec,) = [r for r in caplog.records if r.message == "review_state_no_draft"]
    assert getattr(rec, "founder_id", None) == w.founder_id
    assert "Ada" not in caplog.text


# ---------- revise_draft and revise_failed (slice C) ----------


class FakeReviser:
    """Writes a revision like the Reviser would (or not), and returns the given outcome."""

    def __init__(self, store: InMemoryStore, outcome: str = "revised",
                 gate: GateResult = GateResult.PASS, write: bool = True) -> None:  # fmt: skip
        self.store, self.outcome, self.gate, self.write = store, outcome, gate, write
        self.calls: list[tuple[str, str]] = []

    def revise(self, draft_id: str, *, company_id: str) -> RevisionResult:
        self.calls.append((draft_id, company_id))
        d = self.store.get_draft(draft_id)
        if self.write:
            d = revised_update(d, None, "Revised body. 15 min Thu?")
            d.gate_result = self.gate
            d = self.store.update_draft(d)
        return RevisionResult(d, self.outcome)


def _changes_setup(store: InMemoryStore, **kw: Any) -> tuple[str, str]:
    company_id, _, ids = _review_setup(store)
    did = ids[Channel.EMAIL]
    d = changes_requested_update(store.get_draft(did), "U1AAA", NOW_UTC, "shorter")
    store.update_draft(d.model_copy(update=kw) if kw else d)
    return company_id, did


def _revise_acts(cfg: AppConfig, env: EnvSettings, store: InMemoryStore,
                 reviser: Any) -> tuple[PipelineActivities, FakeReviewNotifier]:  # fmt: skip
    n = FakeReviewNotifier()
    return acts(cfg, env, store, notifier=n, reviser=lambda s: reviser), n


def test_revise_draft_posts_one_review_with_its_round(cfg: AppConfig, env: EnvSettings) -> None:
    store = InMemoryStore()
    company_id, did = _changes_setup(store)
    a, n = _revise_acts(cfg, env, store, FakeReviser(store))
    out = ENV.run(a.revise_draft, ReviseInput(company_id, did))
    assert (out.draft_id, out.result, out.round, out.gate_result) == (did, "revised", 1, "pass")
    (review,) = n.reviews
    assert (review.draft_id, review.round) == (did, 1)


def test_revise_draft_unchecked_is_not_posted(
    cfg: AppConfig, env: EnvSettings, caplog: pytest.LogCaptureFixture
) -> None:
    store = InMemoryStore()
    company_id, did = _changes_setup(store)
    a, n = _revise_acts(cfg, env, store, FakeReviser(store, gate=GateResult.UNCHECKED))
    with caplog.at_level(logging.INFO):
        out = ENV.run(a.revise_draft, ReviseInput(company_id, did))
    assert out.result == "revised"
    assert n.reviews == []
    assert any(r.message == "review_not_posted" for r in caplog.records)


def test_revise_draft_plain_notifier_logs_the_real_gate_result(
    cfg: AppConfig, env: EnvSettings, caplog: pytest.LogCaptureFixture
) -> None:
    """Review (Alex P2): review_not_posted carries the draft's gate result, never a None."""
    store = InMemoryStore()
    company_id, did = _changes_setup(store)
    a = acts(cfg, env, store, notifier=FakeNotifier(), reviser=lambda s: FakeReviser(store))
    with caplog.at_level(logging.INFO):
        out = ENV.run(a.revise_draft, ReviseInput(company_id, did))
    assert out.result == "revised"
    (rec,) = [r for r in caplog.records if r.message == "review_not_posted"]
    assert getattr(rec, "gate_result", None) == "pass"


def test_revise_draft_load_failure_is_logged_as_a_load(
    cfg: AppConfig, env: EnvSettings, caplog: pytest.LogCaptureFixture
) -> None:
    """Review (Alex P2): a store read failing before the post is logged as a load failure,
    not as a Slack post failure (same result code: the revision is saved)."""
    store = InMemoryStore()
    company_id, did = _changes_setup(store)
    a, n = _revise_acts(cfg, env, store, FakeReviser(store))

    def down(founder_id: str) -> Any:
        raise VendorError("airtable", 503, "down", retryable=True)

    store.get_founder = down  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        out = ENV.run(a.revise_draft, ReviseInput(company_id, did))
    assert out.result == "failed:ReviewPostFailed"
    assert n.reviews == []
    messages = [r.message for r in caplog.records]
    assert "review_load_failed" in messages
    assert "review_post_failed" not in messages


def test_revise_draft_post_failure_returns_failed(cfg: AppConfig, env: EnvSettings) -> None:
    store = InMemoryStore()
    company_id, did = _changes_setup(store)
    a, n = _revise_acts(cfg, env, store, FakeReviser(store))
    n.fail_for = {did}
    out = ENV.run(a.revise_draft, ReviseInput(company_id, did))  # does not raise
    assert out.result == "failed:ReviewPostFailed"


@pytest.mark.parametrize(
    ("attempt", "kw", "posted"),
    [
        (2, {}, True),
        (1, {}, False),
        (2, {"review_round": 0}, False),
        (2, {"approved": True}, False),
    ],
)
def test_revise_draft_retry_posts_revision_written_by_earlier_attempt(
    cfg: AppConfig, env: EnvSettings, attempt: int, kw: dict[str, Any], posted: bool
) -> None:
    store = InMemoryStore()
    company_id, did = _changes_setup(store)
    revised = revised_update(store.get_draft(did), None, "Revised. 15 min Thu?")
    revised.gate_result = GateResult.PASS
    store.update_draft(revised.model_copy(update=kw))
    a, n = _revise_acts(cfg, env, store, FakeReviser(store, "skipped:not_requested",
                                                     write=False))  # fmt: skip
    out = _env_at_attempt(attempt).run(a.revise_draft, ReviseInput(company_id, did))
    assert out.result == ("revised" if posted else "skipped:not_requested")
    assert len(n.reviews) == int(posted)
    if posted:
        assert n.reviews[0].round == 1


def test_build_reviser_uses_the_gate_builder(
    cfg: AppConfig, env: EnvSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.services import factory as factory_mod

    monkeypatch.setattr(factory_mod, "build_llm", lambda *_a: object())
    store = InMemoryStore()
    gate = Gate(store, None, RS_COPY, PlaybookConfig())
    a = acts(cfg, env, store, gate=lambda s: gate)
    assert a._build_reviser(store)._gate is gate


@pytest.mark.parametrize(("notes", "expected"), [(None, "revise_failed"),
                         ("unsupported_claim", "unsupported_claim, revise_failed")])  # fmt: skip
def test_revise_failed_appends_the_marker_and_posts_once(
    cfg: AppConfig, env: EnvSettings, notes: str | None, expected: str
) -> None:
    store = InMemoryStore()
    company_id, did = _changes_setup(store, gate_notes=notes, review_round=1)
    a, n = _revise_acts(cfg, env, store, FakeReviser(store))
    ENV.run(a.revise_failed, ReviseInput(company_id, did))
    d = store.get_draft(did)
    assert d.gate_notes == expected
    assert (d.review_status, d.review_note, d.review_round) == (
        ReviewStatus.CHANGES_REQUESTED, "shorter", 1)  # fmt: skip
    assert n.revise_failed == [(company_id, did, True)]
    ENV.run(a.revise_failed, ReviseInput(company_id, did))  # retried: no second write or post
    assert store.get_draft(did).gate_notes == expected
    assert len(n.revise_failed) == 1


def test_second_failed_redraft_after_retry_posts_again(cfg: AppConfig, env: EnvSettings) -> None:
    """Review (Macroscope Medium): Retry, then a second failed redraft, gives a new Redraft
    failed message with a Retry button (the marker of the first failure does not hide it)."""
    from outreach.actions.revise import Reviser
    from outreach.errors import LLMParseError

    class FailingLLM:
        def complete_json(self, role: Any, *_a: Any, **_k: Any) -> Any:
            raise LLMParseError(role.value, "fake-writer", ["bad json"], "")

    store = InMemoryStore()
    company_id, did = _changes_setup(store, gate_notes="revise_failed", review_round=1)
    gate = Gate(store, None, RS_COPY, PlaybookConfig())
    llm: Any = FailingLLM()
    reviser = Reviser(store, llm, RS_COPY, PlaybookConfig(), gate, now=lambda: NOW_UTC)
    a, n = _revise_acts(cfg, env, store, reviser)
    out = ENV.run(a.revise_draft, ReviseInput(company_id, did))
    assert out.result == "failed:LLMParseError"
    ENV.run(a.revise_failed, ReviseInput(company_id, did))
    assert n.revise_failed == [(company_id, did, True)]
    assert store.get_draft(did).gate_notes == "revise_failed"


def test_revise_failed_at_the_limit_has_no_retry(cfg: AppConfig, env: EnvSettings) -> None:
    store = InMemoryStore()
    company_id, did = _changes_setup(store, review_round=3)
    a, n = _revise_acts(cfg, env, store, FakeReviser(store))
    ENV.run(a.revise_failed, ReviseInput(company_id, did))
    assert n.revise_failed == [(company_id, did, False)]


@pytest.mark.parametrize("case", ["pending", "sent"])
def test_revise_failed_on_a_changed_draft_does_nothing(
    cfg: AppConfig, env: EnvSettings, case: str
) -> None:
    store = InMemoryStore()
    company_id, _, ids = _review_setup(store)
    did = ids[Channel.EMAIL]
    if case == "sent":
        d = changes_requested_update(store.get_draft(did), "U1AAA", NOW_UTC, "x")
        store.update_draft(d.model_copy(update={"sent_at": NOW_UTC, "sent_from": "a@b.co"}))
    before = store.get_draft(did)
    a, n = _revise_acts(cfg, env, store, FakeReviser(store))
    ENV.run(a.revise_failed, ReviseInput(company_id, did))
    assert store.get_draft(did) == before
    assert n.revise_failed == []


def test_revise_timeout_covers_worst_llm_case(cfg: AppConfig) -> None:
    from outreach.services.http import RetryPolicy as HttpRetry

    llm, p = cfg.settings.llm, HttpRetry()
    sleeps = sum(min(p.cap, p.base * p.factor**i) * (1 + p.jitter) for i in range(llm.max_retries))
    chain = (llm.max_retries + 1) * llm.timeout_s + sleeps
    per_call = 2 * chain * (2 if llm.fallback_model else 1)
    worst = 2 * per_call  # the redraft call and the gate's rewrite call
    assert REVISE_TIMEOUT.total_seconds() >= worst
    assert worst > ACTIVITY_TIMEOUT.total_seconds()  # the default 120 s would cut it


# ---------- failure alerts (MARKEYE-91) ----------


def _wf_env() -> ActivityEnvironment:
    e = ActivityEnvironment()
    e.info = dataclasses.replace(e.info, workflow_id="founder-sequence-recC",
                                 workflow_namespace="yc-outreach.ujpgd")  # fmt: skip
    return e


class BrokenNotifier:
    def post(self, text: str) -> None:
        raise RuntimeError("slack down")


@pytest.mark.parametrize("kind", ["stage_failed", "send_stopped"])
def test_failure_alert_goes_to_the_error_channel_with_fix_and_link(
    cfg: AppConfig, env: EnvSettings, kind: str
) -> None:
    main, errors = FakeNotifier(), FakeNotifier()
    a = acts(cfg, env, InMemoryStore(), notifier=main, error_notifier=errors)
    _wf_env().run(a.alert_operator, AlertInput(kind, "recC", "recF", "draft failed: VendorError"))
    assert main.posts == []
    [text] = errors.posts
    assert text.startswith(f"[{kind}] company recC | founder recF | draft failed: VendorError\n")
    assert "Fix (VendorError): " in text
    assert text.endswith("/namespaces/yc-outreach.ujpgd/workflows/founder-sequence-recC")


def test_failure_alert_without_error_channel_uses_the_main_channel(
    cfg: AppConfig, env: EnvSettings
) -> None:
    main = FakeNotifier()
    a = acts(cfg, env, InMemoryStore(), notifier=main, error_notifier=None)
    _wf_env().run(a.alert_operator, AlertInput("stage_failed", "recC", detail="brief failed: X"))
    [text] = main.posts
    assert text.startswith("[stage_failed] company recC | brief failed: X\n")
    assert "Temporal: " in text


def test_failure_alert_falls_back_when_the_error_channel_fails(
    cfg: AppConfig, env: EnvSettings, caplog: pytest.LogCaptureFixture
) -> None:
    main = FakeNotifier()
    a = acts(cfg, env, InMemoryStore(), notifier=main, error_notifier=BrokenNotifier())
    with caplog.at_level(logging.WARNING):
        _wf_env().run(a.alert_operator, AlertInput("stage_failed", "recC", detail="x: AuthError"))
    [text] = main.posts
    assert "Fix (AuthError): " in text
    assert any(r.getMessage() == "error_alert_failed" for r in caplog.records)


def test_non_failure_alerts_never_go_to_the_error_channel(cfg: AppConfig, env: EnvSettings) -> None:
    main, errors = FakeNotifier(), FakeNotifier()
    a = acts(cfg, env, InMemoryStore(), notifier=main, error_notifier=errors)
    for kind in ("reply", "review_blocked", "approval_needed"):
        _wf_env().run(a.alert_operator, AlertInput(kind, "recC", "recF", "d"))
    assert errors.posts == []
    assert len(main.posts) == 3


def test_activity_context_carries_the_temporal_attempt() -> None:
    from outreach.log import current_attempt

    e = ActivityEnvironment()
    e.info = dataclasses.replace(e.info, attempt=3)

    def inside() -> int:
        with activities_module._context("draft", "recC"):
            return current_attempt()

    assert e.run(inside) == 3
    assert current_attempt() == 1
