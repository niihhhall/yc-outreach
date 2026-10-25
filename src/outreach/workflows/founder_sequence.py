"""founder_sequence(company_id): pipeline stages, per-founder review, then one founder a day.

Deterministic: no I/O, clock, random, env or settings reads here. Time is workflow.now();
everything config-driven arrives as input or from the load_sequence_settings activity.
Signals only change state; activities run in the main coroutine and in one revision task.

Review: before each founder (pitch order) the review_state activity reads the store: ready
(the email draft is approved and passes the gate re-check), waiting (still under review) or
closed. While waiting, the sequence sleeps until a `review` / `approve` wake-up signal, a
finished redraft, or the 6 hour poll (an Airtable tick needs no signal), at most 14 days per
founder. A founder approved late is sent when it is approved, never passed over.

Redrafts: a `revise` signal (draft id only) queues the draft; after the pipeline a concurrent
task runs revise_draft for each, one at a time. A redraft that fails or cannot run is marked
by revise_failed (Slack: Retry redraft) and alerted; it never fails the sequence.

Sending: the send_email activity runs Sender.run for one founder, so every guardrail
(approval, gate, caps, one founder per company per day, suppression re-check, re-verify,
durable claim) still decides.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, NoReturn

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError

from outreach.workflows.contract import (
    ACT_ALERT,
    ACT_LOAD_SETTINGS,
    ACT_PLAN,
    ACT_REVIEW_STATE,
    ACT_REVISE_DRAFT,
    ACT_REVISE_FAILED,
    ACT_SEND_EMAIL,
    ACT_SOCIAL_STEP,
    ACTIVITY_TIMEOUT,
    ALERT_APPROVAL_NEEDED,
    ALERT_CLASSES,
    ALERT_REPLY,
    ALERT_REVIEW_BLOCKED,
    ALERT_SEND_STOPPED,
    ALERT_STAGE_FAILED,
    ERR_LOCK_HELD,
    ERR_STAGE_FAILED,
    LOCK_RETRY_DELAY,
    LOCK_RETRY_MAX,
    MAX_SEND_DEFERRALS,
    PIPELINE_STAGES,
    QUERY_STATE,
    RETRY_POLICY,
    REVIEW_POLL,
    REVIEW_WAIT_MAX,
    REVISE_TIMEOUT,
    SIGNAL_APPROVE,
    SIGNAL_REPLY,
    SIGNAL_REVIEW,
    SIGNAL_REVISE,
    SOCIAL_QUEUE,
    TRANSIENT_BLOCKS,
    WORKFLOW_FOUNDER_SEQUENCE,
    AlertInput,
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
)

# revise_draft results that need no alert: the request is handled or no longer matters.
SILENT_SKIPS = frozenset({"skipped:not_requested", "skipped:sent", "skipped:suppressed",
                          "skipped:round_limit", "skipped:wrong_company"})  # fmt: skip
RECHECK = "recheck"  # _send: the lock wait is over, re-read the review state first
REVISE_DONE = frozenset({"revised", "human_queue"})
POST_FAILED_HINT = (
    ": the revised draft is saved, review it in Airtable or wait for the next Slack wake"
)
NO_DRAFT_DETAIL = ("no readable email draft: check the Airtable row "
                   "(clear review_status before ticking approved)")  # fmt: skip
RECHECK_DETAIL = ("the approved email failed the gate re-check and needs review again: "
                  "see the new draft message")  # fmt: skip


def _cause_type(err: ActivityError) -> str | None:
    cause = err.cause
    return cause.type if isinstance(cause, ApplicationError) else None


def _error_code(err: ActivityError) -> str:
    return f"failed:{_cause_type(err) or type(err.cause).__name__}"


@workflow.defn(name=WORKFLOW_FOUNDER_SEQUENCE)
class FounderSequence:
    @workflow.init
    def __init__(self, inp: FounderSequenceInput) -> None:
        self._state = SequenceState(company_id=inp.company_id)
        self._settings: SequenceSettings | None = inp.settings
        self._buffered: list[str] = []  # replies received before settings were loaded
        self._stopped = False
        self._alert_class: str | None = None
        self._paused_until: datetime | None = None
        self._review_seq = 0  # bumped by every wake-up: re-read the store
        self._revisions: list[str] = []  # draft ids waiting for a redraft (each once)
        self._dropped: list[str] = []  # revise signals that arrived while closing
        self._closing = False
        self._blocked_alerted: set[str] = set()  # founders already alerted for no_draft
        self._revision_task: asyncio.Task[None] | None = None

    # ---------- signals and query (state only, no activities) ----------

    @workflow.signal(name=SIGNAL_APPROVE)
    def approve(self) -> None:
        """Wake-up only (Temporal UI or CLI): drafts.approved in the store decides."""
        self._review_seq += 1

    @workflow.signal(name=SIGNAL_REVIEW)
    def review(self, draft_id: str) -> None:
        """A review decision for `draft_id` was stored (Slack): re-read the store."""
        self._review_seq += 1

    @workflow.signal(name=SIGNAL_REVISE)
    def revise(self, draft_id: str) -> None:
        """Redraft `draft_id` with its stored change request (queued once)."""
        if self._closing:
            if draft_id not in self._dropped and draft_id not in self._revisions:
                self._dropped.append(draft_id)
            self._log("revise_dropped", draft_id=draft_id)
            return
        if draft_id not in self._revisions:
            self._revisions.append(draft_id)

    @workflow.signal(name=SIGNAL_REPLY)
    def reply(self, reply_class: str) -> None:
        self._state.last_reply_class = reply_class
        if self._settings is None:
            self._buffered.append(reply_class)
            return
        self._apply_reply(reply_class)

    @workflow.query(name=QUERY_STATE)
    def state(self) -> SequenceState:
        return dataclasses.replace(self._state)

    def _apply_reply(self, reply_class: str) -> None:
        settings = self._settings
        if settings is None or self._stopped:
            return
        if reply_class in settings.stop_classes:
            self._stop(f"reply:{reply_class}")
        elif reply_class in ALERT_CLASSES:
            self._stop(f"reply:{reply_class}")
            self._alert_class = reply_class
        elif reply_class in settings.pause_classes:
            until = workflow.now() + timedelta(days=settings.not_now_pause_days)
            self._paused_until = until
            self._state.paused_until = until.isoformat()
        self._log("reply_signal", reply_class=reply_class)

    def _stop(self, reason: str) -> None:
        self._stopped = True
        self._state.stop_reason = reason

    # ---------- helpers ----------

    def _log(self, event: str, founder_id: str | None = None, **extra: Any) -> None:
        workflow.logger.info(event, extra={
            "company_id": self._state.company_id, "founder_id": founder_id,
            "stage": self._state.stage, "workflow_id": workflow.info().workflow_id, **extra,
        })  # fmt: skip

    async def _act(
        self,
        name: str,
        *args: Any,
        result_type: type | None = None,
        task_queue: str | None = None,
        timeout: timedelta = ACTIVITY_TIMEOUT,
    ) -> Any:
        return await workflow.execute_activity(
            name,
            args=list(args),
            result_type=result_type,
            task_queue=task_queue,  # None: this workflow's queue (`pipeline` in production)
            start_to_close_timeout=timeout,
            retry_policy=RETRY_POLICY,
        )

    async def _alert(self, kind: str, founder_id: str | None = None, detail: str = "") -> None:
        await self._act(ACT_ALERT, AlertInput(kind, self._state.company_id, founder_id, detail))

    async def _soft_alert(self, kind: str, founder_id: str | None = None, detail: str = "") -> None:
        """An alert whose loss must never fail the sequence (logged instead)."""
        try:
            await self._alert(kind, founder_id, detail)
        except ActivityError as err:
            self._log("alert_failed", founder_id, kind=kind, error=_error_code(err))

    # ---------- redrafts ----------

    async def _revision_loop(self) -> None:
        """Run queued redrafts one at a time, until the sequence closes."""
        while True:
            await workflow.wait_condition(lambda: bool(self._revisions) or self._closing)
            if self._closing:
                return  # leftovers are answered by _close_revisions
            inp = ReviseInput(self._state.company_id, self._revisions.pop(0))
            code: str | None
            try:
                out: ReviseOutcome = await self._act(ACT_REVISE_DRAFT, inp,
                                                     result_type=ReviseOutcome,
                                                     timeout=REVISE_TIMEOUT)  # fmt: skip
                ok = out.result in REVISE_DONE or out.result in SILENT_SKIPS
                code = None if ok else out.result
                self._log("revise_done", draft_id=inp.draft_id, result=out.result)
            except ActivityError as err:
                code = _error_code(err)
            if code is not None:
                await self._revise_failed(inp, code)
            self._review_seq += 1

    async def _revise_failed(self, inp: ReviseInput, code: str) -> None:
        """Mark the draft and post Redraft failed (Retry), then alert. Never raises."""
        try:
            await self._act(ACT_REVISE_FAILED, inp)
        except ActivityError as err:
            self._log("revise_failed_activity_failed", draft_id=inp.draft_id,
                      error=_error_code(err))  # fmt: skip
        detail = f"revise failed for {inp.draft_id} ({code})"
        if code == "failed:ReviewPostFailed":
            detail += POST_FAILED_HINT
        await self._soft_alert(ALERT_STAGE_FAILED, detail=detail)

    async def _close_revisions(self) -> None:
        """The sequence ends: let a redraft in flight finish, answer every queued one."""
        self._closing = True
        if self._revision_task is not None:
            await self._revision_task
        while self._revisions or self._dropped:
            draft_id = (self._revisions or self._dropped).pop(0)
            await self._revise_failed(ReviseInput(self._state.company_id, draft_id),
                                      "skipped:closed")  # fmt: skip

    # ---------- per-founder review ----------

    def _woken(self, seen: int) -> Callable[[], bool]:
        """True after a wake-up since `seen`, or on stop."""
        return lambda: self._review_seq != seen or self._stopped

    async def _await_review(self, founder_id: str) -> str:
        """ready | closed | review_timeout | stopped. Re-reads the store on every wake-up."""
        deadline = workflow.now() + REVIEW_WAIT_MAX
        while not self._stopped:
            seen = self._review_seq  # before the read: a wake-up during it re-reads at once
            try:
                rs: ReviewState = await self._act(
                    ACT_REVIEW_STATE, ReviewStateInput(self._state.company_id, founder_id),
                    result_type=ReviewState,
                )  # fmt: skip
            except ActivityError as err:
                await self._fail(ACT_REVIEW_STATE, err, ALERT_STAGE_FAILED)
            self._log("review_state", founder_id, state=rs.state, rule=rs.rule)
            if rs.state != "waiting":
                self._state.waiting_for = None
                return rs.state
            if rs.rule == "no_draft" and founder_id not in self._blocked_alerted:
                self._blocked_alerted.add(founder_id)  # before the call: never every poll
                await self._soft_alert(ALERT_REVIEW_BLOCKED, founder_id, NO_DRAFT_DETAIL)
            if rs.rule == "recheck_failed":  # each one is a new voided approval
                await self._soft_alert(ALERT_REVIEW_BLOCKED, founder_id, RECHECK_DETAIL)
            remaining = deadline - workflow.now()
            if remaining <= timedelta(0):
                self._state.waiting_for = None
                return "review_timeout"
            self._state.status = "awaiting_approval"
            self._state.waiting_for = founder_id
            with contextlib.suppress(TimeoutError):
                await workflow.wait_condition(self._woken(seen),
                                              timeout=min(REVIEW_POLL, remaining))  # fmt: skip
        self._state.waiting_for = None
        return "stopped"

    async def _fail(self, step: str, err: ActivityError, kind: str) -> NoReturn:
        """Alert the operator (ids, step, error type only), then fail the run."""
        error_type = _cause_type(err) or type(err.cause).__name__
        self._state.status = "failed"
        self._log("sequence_failed", failed_step=step, error=error_type)
        await self._alert(kind, detail=f"{step} failed: {error_type}")
        raise ApplicationError(
            f"{step} failed: {error_type}", type=ERR_STAGE_FAILED, non_retryable=True
        ) from err

    async def _wait_stopped(self, timeout: timedelta) -> None:
        """Wait `timeout`, ending early on stop (same as sleep then check stopped)."""
        with contextlib.suppress(TimeoutError):
            await workflow.wait_condition(lambda: self._stopped, timeout=timeout)

    @property
    def _cfg(self) -> SequenceSettings:
        if self._settings is None:  # run() loads settings before any step needs them
            raise ApplicationError("settings not loaded", non_retryable=True)
        return self._settings

    async def _gap(self) -> None:
        self._state.status = "waiting"
        await self._wait_stopped(timedelta(days=self._cfg.founder_gap_days))

    async def _hold_while_paused(self) -> None:
        """A later not_now extends the pause, so re-check after every wake-up."""
        while self._paused_until is not None and not self._stopped:
            remaining = self._paused_until - workflow.now()
            if remaining <= timedelta(0):
                self._paused_until = None
                self._state.paused_until = None
                return
            self._state.status = "paused"
            await self._wait_stopped(remaining)

    # ---------- run ----------

    @workflow.run
    async def run(self, inp: FounderSequenceInput) -> SequenceState:
        # `inp` is unused here (__init__ read it), but the SDK requires @workflow.run to take
        # the same parameters as @workflow.init: removing it fails at @workflow.defn.
        if self._settings is None:
            try:
                self._settings = await self._act(ACT_LOAD_SETTINGS, result_type=SequenceSettings)
            except ActivityError as err:
                await self._fail(ACT_LOAD_SETTINGS, err, ALERT_STAGE_FAILED)
        for reply_class in self._buffered:
            self._apply_reply(reply_class)
        self._buffered.clear()

        try:
            await self._pipeline()
            # after the pipeline: a redraft never runs alongside the draft or gate stage
            self._revision_task = asyncio.create_task(self._revision_loop())
            if not self._stopped:
                await self._alert(ALERT_APPROVAL_NEEDED,
                                  detail="drafts gated: review each draft below")  # fmt: skip
                self._log("awaiting_approval")
                await self._send_all()  # awaiting_approval is set by each founder's review wait
        finally:  # also on a failure: queued redrafts are answered, never silent
            await self._close_revisions()

        if self._alert_class is not None:
            await self._alert(ALERT_REPLY, detail=f"reply {self._alert_class}: sequence "
                              "stopped, a human takes over")  # fmt: skip
        self._state.status = "stopped" if self._stopped else "completed"
        self._log("sequence_done", status=self._state.status)
        return dataclasses.replace(self._state)

    async def _pipeline(self) -> None:
        for stage in PIPELINE_STAGES:
            if self._stopped:
                return
            self._state.stage = stage
            try:
                out: StageOutcome = await self._act(
                    stage, self._state.company_id, result_type=StageOutcome
                )
            except ActivityError as err:
                await self._fail(stage, err, ALERT_STAGE_FAILED)
            self._log("stage_done", ok=len(out.ok), skipped=len(out.skipped),
                      failed=len(out.failed))  # fmt: skip
            if out.failed:  # still failing after the activity's retries: tell the operator
                failed = ", ".join(f"{rid} ({err.split(':', 1)[0].strip()})"
                                   for rid, err in sorted(out.failed.items()))  # fmt: skip
                await self._alert(ALERT_STAGE_FAILED, detail=f"{stage} failed for {failed}")
            if stage == ACT_PLAN:
                self._state.founder_ids = list(out.founder_ids)

    async def _send(self, founder_id: str, lock_waits: int) -> SendOutcome | str | None:
        """One send_email. When another send run holds the lock (at most LOCK_RETRY_MAX
        times per founder), wait, hold through a pause, then return RECHECK: the caller
        re-reads the review state before it tries again. A stop during the wait gives None."""
        arg = SendInput(self._state.company_id, founder_id)
        try:
            out: SendOutcome = await self._act(ACT_SEND_EMAIL, arg, result_type=SendOutcome)
            return out
        except ActivityError as err:
            if _cause_type(err) == ERR_LOCK_HELD and lock_waits < LOCK_RETRY_MAX:
                self._log("send_lock_held_waiting", founder_id, attempt=lock_waits + 1)
                await self._wait_stopped(LOCK_RETRY_DELAY)
                await self._hold_while_paused()
                return None if self._stopped else RECHECK
            await self._fail(ACT_SEND_EMAIL, err, ALERT_SEND_STOPPED)

    async def _review_then_hold(self, founder_id: str) -> str:
        """The review state, re-read after every wait: a pause that began after the re-check
        passed (a not_now reply) means the store is read again before anything is sent."""
        while True:
            review = await self._await_review(founder_id)
            waited = self._paused_until is not None
            await self._hold_while_paused()
            if self._stopped:
                return "stopped"
            if not waited or review == "review_timeout":
                return review

    async def _send_all(self) -> None:
        settings = self._cfg
        founders = self._state.founder_ids
        deferrals = lock_waits = 0
        while self._state.next_index < len(founders):
            await self._hold_while_paused()
            if self._stopped:
                return
            founder_id = founders[self._state.next_index]
            review = await self._review_then_hold(founder_id)
            if review == "stopped":
                return
            if review == "review_timeout":  # nobody reviewed it: the next founder goes
                self._state.blocked[founder_id] = ["review_timeout"]
                self._log("review_timeout", founder_id)
                self._state.next_index += 1
                deferrals = lock_waits = 0  # the counters are per founder
                continue
            self._state.approved = True
            self._state.status = "sending"
            self._state.stage = "send"
            out = await self._send(founder_id, lock_waits)
            if out is None:  # stopped by a reply while waiting for the send lock
                return
            if isinstance(out, str):  # lock wait over: re-check the review, then send
                lock_waits += 1
                continue
            acted = bool(out.sent)
            if out.sent:
                self._state.sent[founder_id] = workflow.now().isoformat()
                self._state.blocked.pop(founder_id, None)
            else:
                reasons = sorted({r for rs in out.blocked.values() for r in rs})
                reasons = reasons or ["nothing_to_send"]
                if deferrals < MAX_SEND_DEFERRALS and any(r in TRANSIENT_BLOCKS for r in reasons):
                    deferrals += 1  # e.g. a co-founder was emailed today: same founder later
                    self._log("send_deferred", founder_id, reasons=reasons)
                    await self._gap()
                    continue
                self._state.blocked[founder_id] = reasons
            self._log("send_step", founder_id, sent=len(out.sent))
            if settings.social_enabled and not self._stopped:
                self._state.stage = "social"
                social = SocialInput(self._state.company_id, founder_id)
                try:
                    await self._act(ACT_SOCIAL_STEP, social, result_type=str,
                                    task_queue=SOCIAL_QUEUE)  # fmt: skip
                except ActivityError as err:  # e.g. CheckpointError: never retried
                    await self._fail(ACT_SOCIAL_STEP, err, ALERT_STAGE_FAILED)
                acted = True
            self._state.next_index += 1
            deferrals = lock_waits = 0
            if acted and self._state.next_index < len(founders):
                await self._gap()
