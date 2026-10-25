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
from outreach.config import AppConfig, EnvSettings, load_config
from outreach.domain import (
    Channel,
    GateResult,
    ReviewStatus,
    Stage,
    StageResult,
    SuppressionReason,
    suppression_for,
)
from outreach.errors import AuthError
from outreach.guardrails import reply_policy
from outreach.services.memory_store import InMemoryStore
from outreach.workers import activities as activities_module
from outreach.workers.activities import PipelineActivities, SocialActivities
from outreach.workflows.contract import (
    PIPELINE_ACTIVITIES,
    RETRY_POLICY,
    SOCIAL_ACTIVITIES,
    AlertInput,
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


class FakeApprovalNotifier(FakeNotifier):
    def __init__(self) -> None:
        super().__init__()
        self.approvals: list[tuple[str, str]] = []

    def post_approval(self, text: str, company_id: str) -> None:
        self.approvals.append((text, company_id))


def test_alert_approval_needed_uses_the_button(cfg: AppConfig, env: EnvSettings) -> None:
    n = FakeApprovalNotifier()
    a = acts(cfg, env, InMemoryStore(), notifier=n)
    ENV.run(a.alert_operator, AlertInput("approval_needed", "recC", detail="drafts gated"))
    assert n.approvals == [("[approval_needed] company recC | drafts gated", "recC")]
    assert n.posts == []
    ENV.run(a.alert_operator, AlertInput("reply", "recC", "recF", "reply interested"))
    assert n.posts == ["[reply] company recC | founder recF | reply interested"]


def test_alert_approval_needed_plain_notifier_posts(cfg: AppConfig, env: EnvSettings) -> None:
    n = FakeNotifier()
    ENV.run(acts(cfg, env, InMemoryStore(), notifier=n).alert_operator,
            AlertInput("approval_needed", "recC"))  # fmt: skip
    assert n.posts == ["[approval_needed] company recC"]


# ---------- per-draft review messages (MARKEYE-92 slice B) ----------


class FakeReviewNotifier(FakeApprovalNotifier):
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
    assert len(n.approvals) == 1  # the company message is kept
    assert {r.channel for r in n.reviews} == set(Channel)
    assert {r.draft_id for r in n.reviews} == set(ids.values())
    email = next(r for r in n.reviews if r.channel is Channel.EMAIL)
    assert (email.company_name, email.founder_first_name, email.subject) == (
        "Example Co", "Ada", "Hello")  # fmt: skip
    assert email.content_hash
    assert n.posts == []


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
    assert len(n.approvals) == 1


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


def test_approval_alert_without_review_support_posts_company_message(
    cfg: AppConfig, env: EnvSettings
) -> None:
    store = InMemoryStore()
    company_id, _, _ = _review_setup(store)
    n = FakeApprovalNotifier()
    _approval(acts(cfg, env, store, notifier=n), company_id)
    assert len(n.approvals) == 1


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
