"""founder_sequence(company_id): pipeline stages, operator approval, then one founder a day.

Deterministic: no I/O, clock, random, env or settings reads here. Time is workflow.now();
everything config-driven arrives as input or from the load_sequence_settings activity.
Signals only change state; the main coroutine runs every activity.

Sending: the send_email activity runs Sender.run for one founder, so every guardrail
(approval, gate, caps, one founder per company per day, suppression re-check, re-verify,
durable claim) still decides. The `approve` signal is in addition to drafts.approved.
"""

from __future__ import annotations

import contextlib
import dataclasses
from datetime import datetime, timedelta
from typing import Any, NoReturn

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError

from outreach.workflows.contract import (
    ACT_ALERT,
    ACT_LOAD_SETTINGS,
    ACT_PLAN,
    ACT_SEND_EMAIL,
    ACT_SOCIAL_STEP,
    ACTIVITY_TIMEOUT,
    ALERT_APPROVAL_NEEDED,
    ALERT_CLASSES,
    ALERT_REPLY,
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
    SIGNAL_APPROVE,
    SIGNAL_REPLY,
    SOCIAL_QUEUE,
    TRANSIENT_BLOCKS,
    WORKFLOW_FOUNDER_SEQUENCE,
    AlertInput,
    FounderSequenceInput,
    SendInput,
    SendOutcome,
    SequenceSettings,
    SequenceState,
    SocialInput,
    StageOutcome,
)


def _cause_type(err: ActivityError) -> str | None:
    cause = err.cause
    return cause.type if isinstance(cause, ApplicationError) else None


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

    # ---------- signals and query (state only, no activities) ----------

    @workflow.signal(name=SIGNAL_APPROVE)
    def approve(self) -> None:
        self._state.approved = True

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
        self, name: str, *args: Any, result_type: type | None = None, task_queue: str | None = None
    ) -> Any:
        return await workflow.execute_activity(
            name,
            args=list(args),
            result_type=result_type,
            task_queue=task_queue,  # None: this workflow's queue (`pipeline` in production)
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RETRY_POLICY,
        )

    async def _alert(self, kind: str, founder_id: str | None = None, detail: str = "") -> None:
        await self._act(ACT_ALERT, AlertInput(kind, self._state.company_id, founder_id, detail))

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

        await self._pipeline()
        if not self._stopped:
            await self._alert(ALERT_APPROVAL_NEEDED, detail="drafts gated: approve in Airtable, "
                              "then signal approve")  # fmt: skip
            self._state.status = "awaiting_approval"
            self._log("awaiting_approval")
            await workflow.wait_condition(lambda: self._state.approved or self._stopped)
        if not self._stopped:
            await self._send_all()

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

    async def _send(self, founder_id: str) -> SendOutcome | None:
        """send_email; when another send run holds the lock, wait and try again (bounded).
        Replies during the wait count: a stop returns None (no retry), a pause holds the
        retry until it ends."""
        arg = SendInput(self._state.company_id, founder_id)
        attempt = 0
        while True:
            try:
                out: SendOutcome = await self._act(ACT_SEND_EMAIL, arg, result_type=SendOutcome)
                return out
            except ActivityError as err:
                if _cause_type(err) == ERR_LOCK_HELD and attempt < LOCK_RETRY_MAX:
                    attempt += 1
                    self._log("send_lock_held_waiting", founder_id, attempt=attempt)
                    await self._wait_stopped(LOCK_RETRY_DELAY)
                    await self._hold_while_paused()
                    if self._stopped:
                        return None
                    self._state.status = "sending"
                    continue
                await self._fail(ACT_SEND_EMAIL, err, ALERT_SEND_STOPPED)

    async def _send_all(self) -> None:
        settings = self._cfg
        founders = self._state.founder_ids
        deferrals = 0
        while self._state.next_index < len(founders):
            await self._hold_while_paused()
            if self._stopped:
                return
            founder_id = founders[self._state.next_index]
            self._state.status = "sending"
            self._state.stage = "send"
            out = await self._send(founder_id)
            if out is None:  # stopped by a reply while waiting for the send lock
                return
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
            deferrals = 0
            if acted and self._state.next_index < len(founders):
                await self._gap()
