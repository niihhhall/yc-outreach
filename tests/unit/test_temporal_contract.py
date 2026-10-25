"""Temporal contract, error mapping, client settings, schedule and worker wiring (no server)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from temporalio.client import ScheduleActionStartWorkflow, ScheduleOverlapPolicy
from temporalio.exceptions import ApplicationError

from outreach.config import EnvSettings, load_config
from outreach.errors import (
    AuthError,
    CheckpointError,
    ConfigError,
    GuardrailError,
    LLMParseError,
    LockHeldError,
    NotFoundError,
    OutreachError,
    StateError,
    VendorError,
)
from outreach.workers import client as client_mod
from outreach.workers.client import TemporalSettings, connect
from outreach.workers.errors import to_application_error
from outreach.workers.schedule import apply_schedule, build_daily_batch_schedule
from outreach.workflows.contract import (
    ACTIVITY_TIMEOUT,
    PIPELINE_QUEUE,
    RETRY_POLICY,
    SCHEDULE_ID,
    WORKFLOW_DAILY_BATCH,
    founder_sequence_id,
)
from tests.conftest import REPO_CONFIG

FAKE_KEY = "tmprl-fake-key-value-123"


def env_with(monkeypatch: pytest.MonkeyPatch, **values: str) -> EnvSettings:
    for name in EnvSettings.model_fields:
        monkeypatch.delenv(name, raising=False)
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    return EnvSettings(_env_file=None)  # type: ignore[call-arg]


FULL = {"TEMPORAL_ADDRESS": "ns.acct.tmprl.cloud:7233", "TEMPORAL_NAMESPACE": "ns.acct",
        "TEMPORAL_API_KEY": FAKE_KEY}  # fmt: skip


# ---------- contract ----------


def test_retry_policy_and_timeout() -> None:
    assert RETRY_POLICY.maximum_attempts == 3
    assert RETRY_POLICY.backoff_coefficient == 2.0
    assert RETRY_POLICY.non_retryable_error_types == [
        "AuthError", "GuardrailError", "CheckpointError",
    ]  # fmt: skip
    assert timedelta(seconds=120) == ACTIVITY_TIMEOUT
    assert founder_sequence_id("recX") == "founder-sequence-recX"


def test_slice_c_contract_names() -> None:
    from outreach.workflows import contract as c

    assert (c.SIGNAL_REVIEW, c.SIGNAL_REVISE, c.SIGNAL_APPROVE) == ("review", "revise", "approve")
    assert c.ACT_REVIEW_STATE in c.PIPELINE_ACTIVITIES
    assert c.ALERT_REVIEW_BLOCKED == "review_blocked"
    assert timedelta(hours=6) == c.REVIEW_POLL
    assert timedelta(days=14) == c.REVIEW_WAIT_MAX
    assert timedelta(minutes=40) == c.REVISE_TIMEOUT
    assert c.ReviewState("ready", "approved").state == "ready"
    assert c.SequenceState("recC").waiting_for is None


# ---------- error mapping ----------


@pytest.mark.parametrize(
    ("exc", "non_retryable"),
    [
        (AuthError("bad key"), True),
        (GuardrailError(("suppressed",)), True),
        (CheckpointError("captcha"), True),
        (ConfigError("missing environment variables: X"), True),
        (LLMParseError("brain-fast", "m", ["e"], "raw ada@example.com"), True),
        (NotFoundError("rec"), True),
        (StateError("x"), True),
        (VendorError("tavily", 503, "ada@example.com down", retryable=True), False),
        (VendorError("tavily", 400, "bad", retryable=False), True),
        (LockHeldError("held"), False),
        (OutreachError("other"), True),
    ],
)
def test_to_application_error(exc: OutreachError, non_retryable: bool) -> None:
    err = to_application_error(exc)
    assert isinstance(err, ApplicationError)
    assert err.type == type(exc).__name__
    assert err.non_retryable is non_retryable
    assert "@" not in err.message


def test_guardrail_message_lists_reasons() -> None:
    assert to_application_error(GuardrailError(("suppressed",))).message == (
        "guardrail blocked: suppressed"
    )
    assert to_application_error(VendorError("exa", 502, "x", retryable=True)).message == (
        "exa status=502"
    )


# ---------- client ----------


@pytest.mark.parametrize("missing", list(FULL))
def test_temporal_settings_fail_fast(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    env = env_with(monkeypatch, **{k: v for k, v in FULL.items() if k != missing})
    with pytest.raises(ConfigError, match=missing) as info:
        TemporalSettings.from_env(env)
    assert FAKE_KEY not in str(info.value)


def test_temporal_settings_hide_key(monkeypatch: pytest.MonkeyPatch) -> None:
    s = TemporalSettings.from_env(env_with(monkeypatch, **FULL))
    assert FAKE_KEY not in repr(s)
    assert FAKE_KEY not in str(s)
    assert s.api_key.get_secret_value() == FAKE_KEY


@pytest.mark.asyncio
async def test_connect_uses_api_key_and_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_connect(target: str, **kw: Any) -> str:
        seen.update(kw, target=target)
        return "client"

    monkeypatch.setattr(client_mod.Client, "connect", fake_connect)
    s = TemporalSettings.from_env(env_with(monkeypatch, **FULL))
    assert await connect(s) == "client"
    assert seen == {"target": "ns.acct.tmprl.cloud:7233", "namespace": "ns.acct",
                    "api_key": FAKE_KEY, "tls": True}  # fmt: skip


# ---------- schedule ----------


def test_daily_batch_schedule_shape() -> None:
    schedule = build_daily_batch_schedule(load_config(REPO_CONFIG))
    cal = schedule.spec.calendars[0]
    assert [r.start for r in cal.hour] == [19]
    assert [r.start for r in cal.minute] == [0]
    assert schedule.spec.time_zone_name == "Asia/Kolkata"
    action = schedule.action
    assert isinstance(action, ScheduleActionStartWorkflow)
    assert action.workflow == WORKFLOW_DAILY_BATCH
    assert action.task_queue == PIPELINE_QUEUE
    assert schedule.policy.overlap is ScheduleOverlapPolicy.SKIP


def test_schedule_time_from_config(config_dir: Path) -> None:
    from tests.conftest import edit_yaml

    edit_yaml(config_dir / "settings.yaml", **{"sequence.schedule_time": "07:45"})
    cal = build_daily_batch_schedule(load_config(config_dir)).spec.calendars[0]
    assert ([r.start for r in cal.hour], [r.start for r in cal.minute]) == ([7], [45])


class FakeHandle:
    def __init__(self) -> None:
        self.updates: list[Any] = []

    async def update(self, updater: Any) -> None:
        self.updates.append(updater(None))


class FakeScheduleClient:
    def __init__(self, exists: bool) -> None:
        self.exists = exists
        self.created: list[str] = []
        self.handle = FakeHandle()

    async def create_schedule(self, id: str, schedule: Any) -> None:
        from temporalio.client import ScheduleAlreadyRunningError

        if self.exists:
            raise ScheduleAlreadyRunningError()
        self.created.append(id)

    def get_schedule_handle(self, id: str) -> FakeHandle:
        assert id == SCHEDULE_ID
        return self.handle


@pytest.mark.asyncio
async def test_apply_schedule_create_then_update() -> None:
    cfg = load_config(REPO_CONFIG)
    fresh = FakeScheduleClient(exists=False)
    assert await apply_schedule(fresh, cfg) == "created"  # type: ignore[arg-type]
    assert fresh.created == [SCHEDULE_ID]
    existing = FakeScheduleClient(exists=True)
    assert await apply_schedule(existing, cfg) == "updated"  # type: ignore[arg-type]
    (update,) = existing.handle.updates
    assert update.schedule.spec.time_zone_name == "Asia/Kolkata"


# ---------- worker ----------


def test_build_worker_rejects_unknown_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    from outreach.workers.worker import build_worker

    with ThreadPoolExecutor(1) as ex, pytest.raises(ValueError, match="unknown queue"):
        build_worker(object(), "bogus", load_config(REPO_CONFIG), env_with(monkeypatch),  # type: ignore[arg-type]
                     executor=ex)  # fmt: skip


def test_founder_sequence_run_must_take_the_init_input() -> None:
    """Review (Alex P2): FounderSequence.run keeps `inp` unused because the SDK rejects a
    @workflow.run whose parameters differ from @workflow.init. Pins that SDK rule."""
    import inspect

    from outreach.workflows.founder_sequence import FounderSequence

    init = list(inspect.signature(FounderSequence.__init__).parameters)
    run = list(inspect.signature(FounderSequence.run).parameters)
    assert init == run == ["self", "inp"]
    import importlib
    import sys

    sys.modules.pop("tests.unit._workflow_without_run_input", None)
    with pytest.raises(ValueError, match="parameters do not match"):
        importlib.import_module("tests.unit._workflow_without_run_input")
