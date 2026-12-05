"""founder_sequence + daily_batch on the Temporal time-skipping test server, with fake activities.

The server binary is downloaded once into TEMPORAL_TEST_SERVER_DIR (default
~/.cache/temporal-test-server) or taken from TEMPORAL_TEST_SERVER_PATH. When it cannot be
started (offline, no cached binary) these tests skip with the reason, unless
TEMPORAL_TESTS_REQUIRED=1 (CI), which turns that into a failure.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError, WorkflowHandle
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from outreach.config import load_config
from outreach.workflows.contract import (
    ACT_ALERT,
    ACT_EMAIL_FIND,
    ACT_LOAD_SETTINGS,
    ACT_PLAN,
    ACT_RESEARCH,
    ACT_REVIEW_STATE,
    ACT_REVISE_DRAFT,
    ACT_REVISE_FAILED,
    ACT_SELECT_BATCH,
    ACT_SEND_EMAIL,
    ACT_SOCIAL_STEP,
    LOCK_RETRY_MAX,
    PIPELINE_STAGES,
    SOCIAL_QUEUE,
    AlertInput,
    BatchPlan,
    BatchResult,
    DailyBatchInput,
    FounderSequenceInput,
    ReviewState,
    ReviewStateInput,
    ReviseInput,
    ReviseOutcome,
    SendInput,
    SendOutcome,
    SequenceSettings,
    SequenceState,
    SocialInput,
    StageOutcome,
    founder_sequence_id,
)
from outreach.workflows.daily_batch import DailyBatch
from outreach.workflows.founder_sequence import FounderSequence
from tests.conftest import REPO_CONFIG
from tests.unit.test_temporal_contract import env_with

pytestmark = [
    pytest.mark.temporal,
    pytest.mark.asyncio(loop_scope="module"),
    # A hang (WorkflowHangError) is rerun once on a fresh server; any real failure is not.
    pytest.mark.flaky(reruns=1, only_rerun=["WorkflowHangError"]),
]

SETTINGS = SequenceSettings(social_enabled=False, founder_gap_days=1, not_now_pause_days=30,
                            stop_classes=("not_interested", "unsubscribe"),
                            pause_classes=("not_now",))  # fmt: skip
FOUNDERS = ["f1", "f2", "f3"]


# One time-skipping server per test (MARKEYE-80): a stuck server never carries over to the next
# test, and the rerun of a hung test (pytestmark) gets a fresh one. Costs about 0.3 s per test.
@pytest_asyncio.fixture(scope="function", loop_scope="module")
async def wf_env() -> AsyncIterator[WorkflowEnvironment]:
    dest = Path(os.environ.get("TEMPORAL_TEST_SERVER_DIR")
                or Path.home() / ".cache" / "temporal-test-server")  # fmt: skip
    dest.mkdir(parents=True, exist_ok=True)  # the SDK download fails if it is missing
    existing = os.environ.get("TEMPORAL_TEST_SERVER_PATH") or None
    try:
        env = await WorkflowEnvironment.start_time_skipping(
            download_dest_dir=str(dest), test_server_existing_path=existing
        )
    except RuntimeError as exc:
        if os.environ.get("TEMPORAL_TESTS_REQUIRED") == "1":
            raise
        pytest.skip(f"Temporal test server unavailable: {exc}. Set TEMPORAL_TEST_SERVER_PATH "
                    "or allow the one-time download")  # fmt: skip
    try:
        yield env
    finally:
        await env.shutdown()


class Fakes:
    """Fake activities under the real names; every call is recorded (name, arg)."""

    def __init__(self, *, research_fail: int = 0, research_error_type: str | None = None,
                 send_blocks: dict[str, list[list[str]]] | None = None,
                 batch: list[str] | None = None, lock_held: int = 0,
                 stage_failed: dict[str, dict[str, str]] | None = None) -> None:  # fmt: skip
        self.calls: list[tuple[str, Any]] = []
        self.lock_held = lock_held  # send_email raises LockHeldError this many times
        self.stage_failed = stage_failed or {}  # stage -> founder id -> error (partial)
        self.research_fail = research_fail  # fail this many times (-1: always)
        self.research_error_type = research_error_type
        self.send_blocks = send_blocks or {}  # founder id -> queued block reason lists
        self.batch = batch or []
        # review_state: founders in `ready` are ready, every other one waits (in_review);
        # `review_script` (founder id -> states, the last one sticks) takes priority.
        self.ready: set[str] = set()
        self.review_script: dict[str, list[ReviewState]] = {}
        self.review_returns: list[tuple[str, str]] = []  # (founder id, rule) per call
        self.revise_results: list[str | Exception] = []  # popped per call; default revised
        self.revise_hold: asyncio.Event | None = None  # revise_draft waits for it
        self.stage_hold: dict[str, asyncio.Event] = {}  # pipeline stage waits for it
        self.revise_failed_raises = False
        self.alert_fail_kinds: set[str] = set()
        self.review_hold_once: asyncio.Event | None = None  # the first review_state waits

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]

    def sends(self) -> list[str]:
        return [a.founder_id for n, a in self.calls if n == ACT_SEND_EMAIL]

    def alerts(self) -> list[AlertInput]:
        return [a for n, a in self.calls if n == ACT_ALERT]

    def kinds(self, kind: str) -> list[AlertInput]:
        return [a for a in self.alerts() if a.kind == kind]

    def revised(self) -> list[str]:
        return [a.draft_id for n, a in self.calls if n == ACT_REVISE_DRAFT]

    def revise_failures(self) -> list[str]:
        return [a.draft_id for n, a in self.calls if n == ACT_REVISE_FAILED]

    def review_calls(self) -> int:
        return sum(1 for n, _ in self.calls if n == ACT_REVIEW_STATE)

    def pipeline(self) -> list[Callable[..., Awaitable[Any]]]:
        def stage(name: str) -> Callable[..., Awaitable[StageOutcome]]:
            @activity.defn(name=name)
            async def run(company_id: str) -> StageOutcome:
                self.calls.append((name, company_id))
                if name in self.stage_hold:
                    await self.stage_hold[name].wait()
                if name == ACT_RESEARCH and self.research_fail:
                    self.research_fail -= 1 if self.research_fail > 0 else 0
                    raise ApplicationError("research down", type=self.research_error_type)
                founders = list(FOUNDERS) if name == ACT_PLAN else []
                return StageOutcome(stage=name, ok=[company_id], founder_ids=founders,
                                    failed=dict(self.stage_failed.get(name, {})))  # fmt: skip

            return run

        @activity.defn(name=ACT_SEND_EMAIL)
        async def send(inp: SendInput) -> SendOutcome:
            self.calls.append((ACT_SEND_EMAIL, inp))
            if self.lock_held:
                self.lock_held -= 1
                raise ApplicationError("send lock held", type="LockHeldError",
                                       non_retryable=True)  # fmt: skip
            queued = self.send_blocks.get(inp.founder_id)
            if queued:
                return SendOutcome(blocked={f"d-{inp.founder_id}": queued.pop(0)})
            return SendOutcome(sent=[f"d-{inp.founder_id}"])

        @activity.defn(name=ACT_ALERT)
        async def alert(inp: AlertInput) -> None:
            self.calls.append((ACT_ALERT, inp))
            if inp.kind in self.alert_fail_kinds:
                raise ApplicationError("slack down", non_retryable=True)

        @activity.defn(name=ACT_REVIEW_STATE)
        async def review_state(inp: ReviewStateInput) -> ReviewState:
            self.calls.append((ACT_REVIEW_STATE, inp))
            if self.review_hold_once is not None:
                hold, self.review_hold_once = self.review_hold_once, None
                await hold.wait()
            script = self.review_script.get(inp.founder_id)
            if script:
                rs = script.pop(0) if len(script) > 1 else script[0]
            elif inp.founder_id in self.ready:
                rs = ReviewState("ready", "approved")
            else:
                rs = ReviewState("waiting", "in_review")
            self.review_returns.append((inp.founder_id, rs.rule))
            return rs

        @activity.defn(name=ACT_REVISE_DRAFT)
        async def revise_draft(inp: ReviseInput) -> ReviseOutcome:
            self.calls.append((ACT_REVISE_DRAFT, inp))
            if self.revise_hold is not None:
                await self.revise_hold.wait()
            result = self.revise_results.pop(0) if self.revise_results else "revised"
            if isinstance(result, Exception):
                raise result
            return ReviseOutcome(inp.draft_id, result, 1, "pass")

        @activity.defn(name=ACT_REVISE_FAILED)
        async def revise_failed(inp: ReviseInput) -> None:
            self.calls.append((ACT_REVISE_FAILED, inp))
            if self.revise_failed_raises:
                raise ApplicationError("airtable down", non_retryable=True)

        @activity.defn(name=ACT_LOAD_SETTINGS)
        async def load() -> SequenceSettings:
            self.calls.append((ACT_LOAD_SETTINGS, None))
            return SETTINGS

        @activity.defn(name=ACT_SELECT_BATCH)
        async def select(limit: int | None) -> BatchPlan:
            self.calls.append((ACT_SELECT_BATCH, limit))
            quota = 20 if limit is None else limit  # like select_batch: all candidates + quota
            return BatchPlan(company_ids=list(self.batch), limit=quota, settings=SETTINGS)

        return [
            *(stage(n) for n in PIPELINE_STAGES),
            send,
            alert,
            load,
            select,
            review_state,
            revise_draft,
            revise_failed,
        ]

    def social(self) -> list[Callable[..., Awaitable[Any]]]:
        @activity.defn(name=ACT_SOCIAL_STEP)
        async def social(inp: SocialInput) -> str:
            self.calls.append((ACT_SOCIAL_STEP, inp))
            return "not_implemented"

        return [social]


@asynccontextmanager
async def running(env: WorkflowEnvironment, fakes: Fakes, *, social: bool = False
                  ) -> AsyncIterator[str]:  # fmt: skip
    queue = f"test-{uuid.uuid4()}"
    workers = [Worker(env.client, task_queue=queue, workflows=[FounderSequence, DailyBatch],
                      activities=fakes.pipeline())]  # fmt: skip
    if social:
        workers.append(Worker(env.client, task_queue=SOCIAL_QUEUE, activities=fakes.social()))
    for w in workers:
        await w.__aenter__()
    try:
        yield queue
    finally:
        for w in reversed(workers):
            await w.__aexit__(None, None, None)


async def start(env: WorkflowEnvironment, queue: str, settings: SequenceSettings | None = SETTINGS,
                company_id: str | None = None) -> WorkflowHandle[Any, SequenceState]:  # fmt: skip
    cid = company_id or f"rec{uuid.uuid4().hex[:10]}"
    return await env.client.start_workflow(
        FounderSequence.run, FounderSequenceInput(cid, settings),
        id=founder_sequence_id(cid), task_queue=queue,
    )  # fmt: skip


class WorkflowHangError(AssertionError):
    """The time-skipping test server stopped skipping time and a workflow never finished
    (MARKEYE-80: about 1 run in 10 on Windows, also seen in CI). The test fails fast with this
    error and is rerun once on a fresh server, instead of holding the suite until CI kills it."""


RESULT_TIMEOUT_S = 60.0  # real seconds; a healthy test finishes in well under 5


async def wait_result(handle: WorkflowHandle[Any, Any], timeout: float = RESULT_TIMEOUT_S) -> Any:
    """`handle.result()` with a time limit (it lets the server skip workflow time)."""
    try:
        return await asyncio.wait_for(handle.result(), timeout)
    except TimeoutError:
        raise WorkflowHangError(f"workflow {handle.id} did not finish in {timeout:.0f}s") from None


async def until(handle: WorkflowHandle[Any, Any], check: Callable[[SequenceState], bool],
                timeout: float = 20.0) -> SequenceState:  # fmt: skip
    """Poll the `state` query (real time: the server only skips time while awaiting result)."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        state: SequenceState = await handle.query(FounderSequence.state)
        if check(state):
            return state
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"state never matched: {state}")
        await asyncio.sleep(0.05)


async def settle_and_terminate(env: WorkflowEnvironment, company_ids: list[str]) -> None:
    """Terminate batch children once idle (awaiting approval). Terminating one with an
    activity still in flight leaves the test server unable to skip time for later tests."""
    for cid in company_ids:
        handle = env.client.get_workflow_handle(founder_sequence_id(cid))
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.terminate()


async def approve_all(handle: WorkflowHandle[Any, Any], fakes: Fakes) -> None:
    """Every founder's email is approved in the store, then the sequence is woken up."""
    fakes.ready.update(FOUNDERS)
    await handle.signal(FounderSequence.approve)


async def eventually(check: Callable[[], bool], timeout: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "condition never held"
        await asyncio.sleep(0.05)


def _times(state: SequenceState) -> list[datetime]:
    return [datetime.fromisoformat(state.sent[f]) for f in FOUNDERS if f in state.sent]


async def test_manual_start_loads_settings(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue, settings=None)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.signal(FounderSequence.reply, "unsubscribe")
        result = await wait_result(handle)
    assert fakes.names()[0] == ACT_LOAD_SETTINGS
    assert (result.status, result.stop_reason) == ("stopped", "reply:unsubscribe")


async def test_social_step_runs_only_when_enabled(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    social = SequenceSettings(**{**SETTINGS.__dict__, "social_enabled": True})
    async with running(wf_env, fakes, social=True) as queue:
        handle = await start(wf_env, queue, settings=social)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await approve_all(handle, fakes)
        result = await wait_result(handle)
    assert result.status == "completed"
    assert [a.founder_id for n, a in fakes.calls if n == ACT_SOCIAL_STEP] == FOUNDERS


async def _first_send_then_reply(env: WorkflowEnvironment, fakes: Fakes, reply: str
                                 ) -> SequenceState:  # fmt: skip
    async with running(env, fakes) as queue:
        handle = await start(env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await approve_all(handle, fakes)
        await until(handle, lambda s: len(s.sent) == 1 and s.status == "waiting")
        await handle.signal(FounderSequence.reply, reply)
        return await wait_result(handle)


@pytest.mark.parametrize("reply", ["not_interested", "unsubscribe"])
async def test_stop_classes_stop_all(wf_env: WorkflowEnvironment, reply: str) -> None:
    fakes = Fakes()
    result = await _first_send_then_reply(wf_env, fakes, reply)
    assert (result.status, result.stop_reason) == ("stopped", f"reply:{reply}")
    assert fakes.sends() == ["f1"]
    assert [a.kind for a in fakes.alerts()] == ["approval_needed"]  # no reply alert


@pytest.mark.parametrize("reply", ["interested", "referral"])
async def test_interested_stops_and_alerts(wf_env: WorkflowEnvironment, reply: str) -> None:
    fakes = Fakes()
    result = await _first_send_then_reply(wf_env, fakes, reply)
    assert result.status == "stopped"
    assert fakes.sends() == ["f1"]
    replies = [a for a in fakes.alerts() if a.kind == "reply"]
    assert len(replies) == 1
    assert reply in replies[0].detail


async def test_other_reply_classes_are_ignored(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    result = await _first_send_then_reply(wf_env, fakes, "auto_reply")
    assert (result.status, result.last_reply_class) == ("completed", "auto_reply")
    assert fakes.sends() == FOUNDERS


async def test_not_now_pauses_30_days(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await approve_all(handle, fakes)
        await until(handle, lambda s: len(s.sent) == 1 and s.status == "waiting")
        await handle.signal(FounderSequence.reply, "not_now")
        signaled = await wf_env.get_current_time()
        await wf_env.sleep(timedelta(days=2))
        state = await until(handle, lambda s: s.status == "paused")
        assert fakes.sends() == ["f1"]
        assert state.paused_until is not None
        until_at = datetime.fromisoformat(state.paused_until)
        assert abs(until_at - (signaled + timedelta(days=30))) < timedelta(minutes=1)
        await wf_env.sleep(timedelta(days=29))
        await until(handle, lambda s: len(s.sent) >= 2)
        result = await wait_result(handle)
    assert result.status == "completed"
    assert fakes.sends() == FOUNDERS
    assert datetime.fromisoformat(result.sent["f2"]) >= until_at


async def test_stop_before_approval_sends_nothing(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.signal(FounderSequence.reply, "unsubscribe")
        result = await wait_result(handle)
    assert result.status == "stopped"
    assert fakes.sends() == []


async def test_non_retryable_error_fails_without_retry(wf_env: WorkflowEnvironment) -> None:
    # type only: RETRY_POLICY.non_retryable_error_types makes AuthError final
    fakes = Fakes(research_fail=-1, research_error_type="AuthError")
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        with pytest.raises(WorkflowFailureError):
            await wait_result(handle)
    assert fakes.names().count(ACT_RESEARCH) == 1
    assert ACT_EMAIL_FIND not in fakes.names()
    (alert,) = fakes.alerts()
    assert alert.kind == "stage_failed"
    assert "AuthError" in alert.detail


async def test_retry_policy_three_attempts(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes(research_fail=-1)
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        with pytest.raises(WorkflowFailureError):
            await wait_result(handle)
    assert fakes.names().count(ACT_RESEARCH) == 3
    flaky = Fakes(research_fail=2)
    async with running(wf_env, flaky) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.terminate()
    assert flaky.names().count(ACT_RESEARCH) == 3
    assert ACT_EMAIL_FIND in flaky.names()


async def test_transient_block_retries_same_founder_next_day(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes(send_blocks={"f1": [["company_already_emailed_today"]], "f2": [["suppressed"]]})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await approve_all(handle, fakes)
        result = await wait_result(handle)
    assert fakes.sends() == ["f1", "f1", "f2", "f3"]
    assert set(result.sent) == {"f1", "f3"}
    assert result.blocked == {"f2": ["suppressed"]}
    t = [datetime.fromisoformat(result.sent[f]) for f in ("f1", "f3")]
    assert t[1] - t[0] >= timedelta(days=1)


async def test_reverify_skipped_retries_same_founder_later(wf_env: WorkflowEnvironment) -> None:
    """Review (Greptile P1): the daily verification budget running out (reverify_skipped)
    clears the next day; the approved founder must be retried, not dropped."""
    fakes = Fakes(send_blocks={"f1": [["reverify_skipped"]]})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await approve_all(handle, fakes)
        result = await wait_result(handle)
    assert fakes.sends() == ["f1", "f1", "f2", "f3"]
    assert set(result.sent) == set(FOUNDERS)
    assert result.blocked == {}


async def _lock_held_then_reply(env: WorkflowEnvironment, fakes: Fakes, reply: str
                                ) -> tuple[SequenceState, datetime]:  # fmt: skip
    """First send_email hits a held send lock; `reply` arrives during the lock wait."""
    async with running(env, fakes) as queue:
        handle = await start(env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await approve_all(handle, fakes)
        deadline = asyncio.get_running_loop().time() + 20
        while fakes.sends() != ["f1"] or fakes.lock_held:
            assert asyncio.get_running_loop().time() < deadline, fakes.calls
            await asyncio.sleep(0.05)
        await handle.signal(FounderSequence.reply, reply)
        signaled = await env.get_current_time()
        return await wait_result(handle), signaled


@pytest.mark.parametrize("reply", ["unsubscribe", "interested"])
async def test_stop_reply_during_lock_wait_sends_nothing(
    wf_env: WorkflowEnvironment, reply: str
) -> None:
    """Review (Greptile P1, Alex P2): a stop reply while waiting out another run's send lock
    must end the sequence; no further send_email attempt."""
    fakes = Fakes(lock_held=1)
    result, _ = await _lock_held_then_reply(wf_env, fakes, reply)
    assert (result.status, result.stop_reason) == ("stopped", f"reply:{reply}")
    assert fakes.sends() == ["f1"]  # only the attempt that hit the lock
    assert result.sent == {}


async def test_not_now_during_lock_wait_holds_the_retry(wf_env: WorkflowEnvironment) -> None:
    """Review (Greptile P1): not_now during the lock wait pauses the retry for 30 days."""
    fakes = Fakes(lock_held=1)
    result, signaled = await _lock_held_then_reply(wf_env, fakes, "not_now")
    assert result.status == "completed"
    assert fakes.sends() == ["f1", *FOUNDERS]
    assert datetime.fromisoformat(result.sent["f1"]) >= signaled + timedelta(days=30)


async def test_partial_founder_failure_alerts_operator(wf_env: WorkflowEnvironment) -> None:
    """Review (Greptile P1): founders still failing after the retries are surfaced."""
    fakes = Fakes(stage_failed={"draft": {"f2": "VendorError: llm 503"}})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.terminate()
    failed = [a for a in fakes.alerts() if a.kind == "stage_failed"]
    assert len(failed) == 1
    assert failed[0].detail == "draft failed for f2 (VendorError)"


async def test_daily_batch_dedupes_children(wf_env: WorkflowEnvironment) -> None:
    c1, c2 = f"recA{uuid.uuid4().hex[:8]}", f"recB{uuid.uuid4().hex[:8]}"
    fakes = Fakes(batch=[c1, c2, c1])
    async with running(wf_env, fakes) as queue:
        first: BatchResult = await wf_env.client.execute_workflow(
            DailyBatch.run, DailyBatchInput(), id=f"daily-batch-{uuid.uuid4()}", task_queue=queue
        )
        second: BatchResult = await wf_env.client.execute_workflow(
            DailyBatch.run, DailyBatchInput(limit=3), id=f"daily-batch-{uuid.uuid4()}",
            task_queue=queue)  # fmt: skip
        child = wf_env.client.get_workflow_handle(founder_sequence_id(c1))
        await until(child, lambda s: s.status == "awaiting_approval")
        desc = await child.describe()
        for cid in (c1, c2):
            await wf_env.client.get_workflow_handle(founder_sequence_id(cid)).terminate()
    assert (first.started, first.already_started) == ([c1, c2], [])
    assert (second.started, second.already_started) == ([], [c1, c2])
    assert desc.status is WorkflowExecutionStatus.RUNNING  # ABANDON: outlives the batch
    assert fakes.names().count(ACT_RESEARCH) == 2  # one sequence per company, not three


async def test_daily_batch_refused_starts_do_not_use_quota(wf_env: WorkflowEnvironment) -> None:
    """Regression (review B1): companies whose sequence already ran (a failed one stays at
    intake) are refused but must not block the next candidates."""
    c1, c2, c3, c4 = (f"rec{n}{uuid.uuid4().hex[:8]}" for n in "WXYZ")
    fakes = Fakes(batch=[c1, c2])
    async with running(wf_env, fakes) as queue:
        first: BatchResult = await wf_env.client.execute_workflow(
            DailyBatch.run, DailyBatchInput(limit=2), id=f"daily-batch-{uuid.uuid4()}",
            task_queue=queue)  # fmt: skip
        fakes.batch = [c1, c2, c3, c4]  # c1, c2 still at intake
        second: BatchResult = await wf_env.client.execute_workflow(
            DailyBatch.run, DailyBatchInput(limit=2), id=f"daily-batch-{uuid.uuid4()}",
            task_queue=queue)  # fmt: skip
        await settle_and_terminate(wf_env, [c1, c2, c3, c4])
    assert (first.started, first.already_started) == ([c1, c2], [])
    assert (second.started, second.already_started) == ([c3, c4], [c1, c2])


async def test_daily_batch_stops_at_quota(wf_env: WorkflowEnvironment) -> None:
    ids = [f"rec{n}{uuid.uuid4().hex[:8]}" for n in "PQRS"]
    fakes = Fakes(batch=ids)
    async with running(wf_env, fakes) as queue:
        result: BatchResult = await wf_env.client.execute_workflow(
            DailyBatch.run, DailyBatchInput(limit=2), id=f"daily-batch-{uuid.uuid4()}",
            task_queue=queue)  # fmt: skip
        await settle_and_terminate(wf_env, ids[:2])
    assert (result.started, result.already_started) == (ids[:2], [])


async def test_replay_is_deterministic(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes(batch=[])
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.signal(FounderSequence.reply, "not_now")
        await handle.signal(FounderSequence.revise, "d-f1")
        await eventually(lambda: fakes.revised() == ["d-f1"])
        await handle.signal(FounderSequence.review, "d-f1")
        await approve_all(handle, fakes)
        await wait_result(handle)
        batch = await wf_env.client.start_workflow(
            DailyBatch.run, DailyBatchInput(), id=f"daily-batch-{uuid.uuid4()}", task_queue=queue
        )
        await wait_result(batch)
    replayer = Replayer(workflows=[FounderSequence, DailyBatch])
    for h in (handle, batch):
        await replayer.replay_workflow(await h.fetch_history())


async def test_real_worker_passes_sandbox(
    wf_env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.workers.worker import build_worker

    client: Client = wf_env.client
    cfg, env = load_config(REPO_CONFIG), env_with(monkeypatch)
    with ThreadPoolExecutor(2) as ex:
        for queue in ("pipeline", "social"):
            build_worker(client, queue, cfg, env, executor=ex)  # validates both workflows


# ---------- slice C: per-founder review wait, redrafts ----------

READY = ReviewState("ready", "approved")
WAIT = ReviewState("waiting", "in_review")


async def test_review_waits_per_founder_and_sends_in_pitch_order(
    wf_env: WorkflowEnvironment,
) -> None:
    fakes = Fakes()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval" and s.waiting_for == "f1")
        assert fakes.names()[:7] == list(PIPELINE_STAGES)
        assert fakes.sends() == []
        fakes.ready.add("f1")
        await handle.signal(FounderSequence.review, "d-f1")
        await until(handle, lambda s: len(s.sent) == 1 and s.status == "waiting")
        await wf_env.sleep(timedelta(days=1, hours=1))
        await until(handle, lambda s: s.status == "awaiting_approval" and s.waiting_for == "f2")
        assert fakes.sends() == ["f1"]
        fakes.ready.update({"f2", "f3"})
        await handle.signal(FounderSequence.review, "d-f2")
        result = await wait_result(handle)
    assert result.status == "completed"
    assert fakes.sends() == FOUNDERS
    assert all(b - a >= timedelta(days=1) for a, b in itertools.pairwise(_times(result)))
    assert [a.kind for a in fakes.alerts()] == ["approval_needed"]
    assert fakes.alerts()[0].detail == "drafts gated: review each draft below"


async def test_late_approval_after_the_gap_is_sent_not_passed_over(
    wf_env: WorkflowEnvironment,
) -> None:
    fakes = Fakes()
    fakes.ready.add("f1")
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: len(s.sent) == 1)
        await wf_env.sleep(timedelta(days=3))
        state = await until(handle, lambda s: s.waiting_for == "f2")
        assert state.status == "awaiting_approval"
        assert fakes.sends() == ["f1"]
        fakes.ready.update({"f2", "f3"})
        await handle.signal(FounderSequence.review, "d-f2")
        result = await wait_result(handle)
    assert fakes.sends() == FOUNDERS
    assert result.blocked == {}
    t = _times(result)
    assert t[1] - t[0] >= timedelta(days=3)
    assert t[2] - t[1] >= timedelta(days=1)


async def test_reject_holds_next_founder_then_redraft_and_approve_sends(
    wf_env: WorkflowEnvironment,
) -> None:
    fakes = Fakes()
    fakes.ready.update({"f2", "f3"})  # f1 rejected below the limit: waiting / in_review
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.waiting_for == "f1")
        await wf_env.sleep(timedelta(days=2))
        await until(handle, lambda s: s.waiting_for == "f1")
        assert fakes.sends() == []
        await handle.signal(FounderSequence.revise, "d-f1")
        await eventually(lambda: fakes.revised() == ["d-f1"])
        fakes.ready.add("f1")
        await handle.signal(FounderSequence.review, "d-f1")
        result = await wait_result(handle)
    assert fakes.sends() == FOUNDERS
    assert result.status == "completed"


async def test_revise_signal_runs_revise_draft_while_waiting(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    fakes.revise_hold = asyncio.Event()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.signal(FounderSequence.revise, "d-f1")
        await eventually(lambda: fakes.revised() == ["d-f1"])
        await handle.signal(FounderSequence.revise, "d-f2")
        await handle.signal(FounderSequence.revise, "d-f2")  # queued once
        fakes.revise_hold.set()
        await eventually(lambda: fakes.revised() == ["d-f1", "d-f2"])
        await asyncio.sleep(0.3)
        state = await handle.query(FounderSequence.state)
        assert state.status == "awaiting_approval"
        await handle.terminate()
    assert fakes.revised() == ["d-f1", "d-f2"]
    assert fakes.revise_failures() == []


async def test_revise_before_pipeline_ends_runs_after_it(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    fakes.stage_hold["gate"] = asyncio.Event()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await eventually(lambda: "gate" in fakes.names())
        await handle.signal(FounderSequence.revise, "d-f1")
        await asyncio.sleep(0.3)
        assert fakes.revised() == []  # never alongside the gate stage
        fakes.stage_hold["gate"].set()
        await eventually(lambda: fakes.revised() == ["d-f1"])
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.terminate()
    names = fakes.names()
    assert names.index(ACT_REVISE_DRAFT) > names.index("gate")


async def _one_revise(env: WorkflowEnvironment, fakes: Fakes) -> SequenceState:
    """Signal one revise while waiting; return the state once the loop has finished it."""
    async with running(env, fakes) as queue:
        handle = await start(env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        before = fakes.review_calls()
        await handle.signal(FounderSequence.revise, "d-f1")
        # the loop wakes the review wait after each redraft: one more review_state call
        await eventually(lambda: fakes.review_calls() > before and bool(fakes.revised()))
        await asyncio.sleep(0.2)
        state = await handle.query(FounderSequence.state)
        await handle.terminate()
    return state


async def test_revise_failure_marks_alerts_and_keeps_waiting(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    fakes.revise_results = [ApplicationError("llm down", type="VendorError", non_retryable=True)]
    state = await _one_revise(wf_env, fakes)
    assert state.status == "awaiting_approval"
    assert fakes.revise_failures() == ["d-f1"]
    (alert,) = fakes.kinds("stage_failed")
    assert alert.detail == "revise failed for d-f1 (failed:VendorError)"


@pytest.mark.parametrize(
    ("result", "alerted"),
    [("failed:LLMParseError", True), ("skipped:no_offer", True), ("skipped:stale", True),
     ("failed:ReviewPostFailed", True), ("skipped:not_requested", False),
     ("skipped:sent", False), ("skipped:suppressed", False), ("skipped:round_limit", False),
     ("skipped:wrong_company", False)],
)  # fmt: skip
async def test_revise_parse_failure_posts_retry_and_alerts(
    wf_env: WorkflowEnvironment, result: str, alerted: bool
) -> None:
    fakes = Fakes()
    fakes.revise_results = [result]
    state = await _one_revise(wf_env, fakes)
    assert state.status == "awaiting_approval"
    assert fakes.revise_failures() == (["d-f1"] if alerted else [])
    failed = fakes.kinds("stage_failed")
    assert len(failed) == int(alerted)
    if alerted:
        assert f"revise failed for d-f1 ({result})" in failed[0].detail
        hint = "the revised draft is saved" in failed[0].detail
        assert hint is (result == "failed:ReviewPostFailed")


async def test_revise_failed_activity_error_still_alerts(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    fakes.revise_results = ["failed:LLMParseError"]
    fakes.revise_failed_raises = True
    state = await _one_revise(wf_env, fakes)
    assert state.status == "awaiting_approval"
    assert len(fakes.kinds("stage_failed")) == 1


@pytest.mark.parametrize("alert_fails", [False, True])
async def test_no_draft_founder_alerts_once_and_keeps_waiting(
    wf_env: WorkflowEnvironment, alert_fails: bool
) -> None:
    fakes = Fakes()
    no_draft = ReviewState("waiting", "no_draft")
    fakes.review_script = {"f1": [no_draft, no_draft, no_draft, READY]}
    fakes.ready.update({"f2", "f3"})
    if alert_fails:
        fakes.alert_fail_kinds = {"review_blocked"}
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        result = await wait_result(handle)
    assert result.status == "completed"
    assert fakes.sends() == FOUNDERS
    (blocked,) = fakes.kinds("review_blocked")
    assert (blocked.founder_id, "no readable email draft" in blocked.detail) == ("f1", True)


async def test_stop_answers_queued_revisions(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    fakes.revise_hold = asyncio.Event()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.signal(FounderSequence.revise, "d-f1")
        await eventually(lambda: fakes.revised() == ["d-f1"])
        await handle.signal(FounderSequence.revise, "d-f2")
        await handle.signal(FounderSequence.reply, "unsubscribe")
        await asyncio.sleep(0.3)  # run() now waits for the redraft in flight (closing)
        await handle.signal(FounderSequence.revise, "d-f3")
        await asyncio.sleep(0.2)
        fakes.revise_hold.set()
        result = await wait_result(handle)
    assert result.status == "stopped"
    assert fakes.revised() == ["d-f1"]
    assert sorted(fakes.revise_failures()) == ["d-f2", "d-f3"]
    details = [a.detail for a in fakes.kinds("stage_failed")]
    assert sorted(details) == ["revise failed for d-f2 (skipped:closed)",
                               "revise failed for d-f3 (skipped:closed)"]  # fmt: skip
    assert fakes.sends() == []


async def test_recheck_failed_alerts_and_keeps_waiting(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    fakes.review_script = {"f1": [ReviewState("waiting", "recheck_failed"), WAIT, READY]}
    fakes.ready.update({"f2", "f3"})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        result = await wait_result(handle)
    assert fakes.sends() == FOUNDERS
    assert result.status == "completed"
    (blocked,) = fakes.kinds("review_blocked")
    assert "failed the gate re-check" in blocked.detail
    first_send = next(i for i, (n, _) in enumerate(fakes.calls) if n == ACT_SEND_EMAIL)
    reviews_before = [r for f, r in fakes.review_returns[:first_send] if f == "f1"]
    assert reviews_before[-1] == "approved"


async def test_existing_tests_wait_for_awaiting_approval_with_default_fake(
    wf_env: WorkflowEnvironment,
) -> None:
    fakes = Fakes()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await asyncio.sleep(0.2)
        assert fakes.sends() == []
        await approve_all(handle, fakes)
        result = await wait_result(handle)
    assert fakes.sends() == FOUNDERS
    assert result.approved is True


async def test_pause_during_review_wait_holds_the_send(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.signal(FounderSequence.reply, "not_now")
        signaled = await wf_env.get_current_time()
        await approve_all(handle, fakes)
        result = await wait_result(handle)
    assert fakes.sends() == FOUNDERS
    assert datetime.fromisoformat(result.sent["f1"]) >= signaled + timedelta(days=30)


async def test_poll_picks_up_airtable_tick_without_signal(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        waited = await wf_env.get_current_time()
        fakes.ready.update(FOUNDERS)  # ticked in Airtable: no signal at all
        result = await wait_result(handle)
    assert fakes.sends() == FOUNDERS
    sent = datetime.fromisoformat(result.sent["f1"])
    assert timedelta(hours=5) <= sent - waited <= timedelta(hours=7)


async def test_review_timeout_blocks_founder_and_moves_on(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    fakes.ready.update({"f2", "f3"})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        waited = await wf_env.get_current_time()
        result = await wait_result(handle)
    assert result.blocked == {"f1": ["review_timeout"]}
    assert fakes.sends() == ["f2", "f3"]
    # `waited` is read a moment after the wait began: allow a minute of clock slack
    assert datetime.fromisoformat(result.sent["f2"]) - waited >= timedelta(days=14, minutes=-1)


def _f1_reviews_before_sends(fakes: Fakes) -> list[list[str]]:
    """f1's review_state rules between f1's sends (one list per send_email call)."""
    out: list[list[str]] = []
    current: list[str] = []
    returns = iter(fakes.review_returns)
    for name, arg in fakes.calls:
        if name == ACT_REVIEW_STATE:
            founder, rule = next(returns)
            if founder == "f1":
                current.append(rule)
        elif name == ACT_SEND_EMAIL and arg.founder_id == "f1":
            out.append(current)
            current = []
    return out


async def test_pause_after_passing_recheck_rechecks_before_send(
    wf_env: WorkflowEnvironment,
) -> None:
    fakes = Fakes()
    fakes.review_hold_once = hold = asyncio.Event()
    fakes.review_script = {"f1": [READY, ReviewState("waiting", "recheck_failed"), READY]}
    fakes.ready.update({"f2", "f3"})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await eventually(lambda: fakes.review_calls() == 1)
        await handle.signal(FounderSequence.reply, "not_now")  # while review_state runs
        await asyncio.sleep(0.2)
        hold.set()
        result = await wait_result(handle)
    assert fakes.sends() == FOUNDERS
    assert _f1_reviews_before_sends(fakes) == [["approved", "recheck_failed", "approved"]]
    assert result.status == "completed"


async def test_lock_retry_rechecks_before_send(wf_env: WorkflowEnvironment) -> None:
    fakes = Fakes(lock_held=1)
    fakes.review_script = {"f1": [READY, ReviewState("waiting", "recheck_failed"), READY]}
    fakes.ready.update({"f2", "f3"})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        result = await wait_result(handle)
    assert fakes.sends() == ["f1", *FOUNDERS]
    assert _f1_reviews_before_sends(fakes) == [["approved"], ["recheck_failed", "approved"]]
    assert result.status == "completed"


async def test_review_timeout_resets_the_lock_waits_for_the_next_founder(
    wf_env: WorkflowEnvironment,
) -> None:
    """Review (Macroscope): f1 used one lock wait, then timed out in review; f2 must get the
    full LOCK_RETRY_MAX waits of its own, not inherit f1's count and fail the sequence."""
    fakes = Fakes(lock_held=1 + LOCK_RETRY_MAX)  # 1 for f1, LOCK_RETRY_MAX for f2
    fakes.review_script = {"f1": [READY, WAIT]}  # after the lock wait f1 is under review
    fakes.ready.update({"f2", "f3"})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        result = await wait_result(handle)
    assert result.status == "completed"
    assert result.blocked == {"f1": ["review_timeout"]}
    assert fakes.sends() == ["f1", *["f2"] * (LOCK_RETRY_MAX + 1), "f3"]


async def test_wake_up_during_review_state_read_is_not_lost(wf_env: WorkflowEnvironment) -> None:
    """Review (Macroscope): an approval signal that lands while review_state runs (the read
    returns the older `waiting`) must re-read at once, not sleep until the 6 hour poll."""
    fakes = Fakes()
    fakes.review_hold_once = hold = asyncio.Event()
    fakes.review_script = {"f1": [WAIT, READY]}
    fakes.ready.update({"f2", "f3"})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await eventually(lambda: fakes.review_calls() == 1)
        await handle.signal(FounderSequence.review, "d-f1")  # while the read is in flight
        await asyncio.sleep(0.2)
        released = await wf_env.get_current_time()
        hold.set()
        result = await wait_result(handle)
    assert fakes.sends() == FOUNDERS
    assert datetime.fromisoformat(result.sent["f1"]) - released < timedelta(hours=1)


async def test_closed_founder_goes_through_the_sender(wf_env: WorkflowEnvironment) -> None:
    """Design (c), pinned after review (Alex P1, disputed): a `closed` founder (here no email
    channel) is not skipped. The Sender decides and records the block reason (and the social
    step, when enabled, runs after it like for every founder)."""
    fakes = Fakes(send_blocks={"f2": [["nothing_to_send"]]})
    fakes.review_script = {"f2": [ReviewState("closed", "no_email_channel")]}
    fakes.ready.update({"f1", "f3"})
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        result = await wait_result(handle)
    assert result.status == "completed"
    assert fakes.sends() == FOUNDERS
    assert result.blocked == {"f2": ["nothing_to_send"]}
    assert set(result.sent) == {"f1", "f3"}


async def test_revise_while_closing_for_a_queued_draft_is_answered_once(
    wf_env: WorkflowEnvironment,
) -> None:
    """Review (Alex P2): a revise for a draft already queued, arriving while the sequence
    closes, must not queue it twice (one revise_failed, one stage_failed alert)."""
    fakes = Fakes()
    fakes.revise_hold = asyncio.Event()
    async with running(wf_env, fakes) as queue:
        handle = await start(wf_env, queue)
        await until(handle, lambda s: s.status == "awaiting_approval")
        await handle.signal(FounderSequence.revise, "d-f1")
        await eventually(lambda: fakes.revised() == ["d-f1"])
        await handle.signal(FounderSequence.revise, "d-f2")
        await handle.signal(FounderSequence.reply, "unsubscribe")
        await asyncio.sleep(0.3)  # closing: run() waits for the redraft in flight
        await handle.signal(FounderSequence.revise, "d-f2")  # already queued
        await asyncio.sleep(0.2)
        fakes.revise_hold.set()
        result = await wait_result(handle)
    assert result.status == "stopped"
    assert fakes.revise_failures() == ["d-f2"]
    details = [a.detail for a in fakes.kinds("stage_failed")]
    assert details == ["revise failed for d-f2 (skipped:closed)"]
