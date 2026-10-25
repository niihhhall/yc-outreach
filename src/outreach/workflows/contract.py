"""Pure contract shared by workflows, activities, worker and client (stdlib + temporalio only).

Workflow code imports only this module, so the workflow sandbox never loads config, env,
httpx or vendor clients. Payloads carry record ids only (no names, emails or bodies):
workflow history lives on Temporal Cloud.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Final

from temporalio.common import RetryPolicy

PIPELINE_QUEUE: Final = "pipeline"
SOCIAL_QUEUE: Final = "social"

WORKFLOW_FOUNDER_SEQUENCE: Final = "founder_sequence"
WORKFLOW_DAILY_BATCH: Final = "daily_batch"
SCHEDULE_ID: Final = "daily-batch"
DAILY_BATCH_WORKFLOW_ID: Final = "daily-batch"  # the Schedule appends the fire time

SIGNAL_APPROVE: Final = "approve"  # wake-up only (no argument); drafts.approved decides
SIGNAL_REVIEW: Final = "review"  # draft id: a review decision was stored, re-read the store
SIGNAL_REVISE: Final = "revise"  # draft id: redraft it with the stored change request
SIGNAL_REPLY: Final = "reply"
QUERY_STATE: Final = "state"

# Activity names (workflows call activities by name; see workers/activities.py).
ACT_LOAD_SETTINGS: Final = "load_sequence_settings"
ACT_SELECT_BATCH: Final = "select_batch"
ACT_RESEARCH: Final = "research"
ACT_EMAIL_FIND: Final = "email_find"
ACT_VERIFY: Final = "verify"
ACT_BRIEF: Final = "brief"
ACT_PLAN: Final = "plan"
ACT_DRAFT: Final = "draft"
ACT_GATE: Final = "gate"
ACT_SEND_EMAIL: Final = "send_email"
ACT_SOCIAL_STEP: Final = "social_step"
ACT_ALERT: Final = "alert_operator"
ACT_REVIEW_STATE: Final = "review_state"
ACT_REVISE_DRAFT: Final = "revise_draft"
ACT_REVISE_FAILED: Final = "revise_failed"

PIPELINE_STAGES: Final = (
    ACT_RESEARCH, ACT_EMAIL_FIND, ACT_VERIFY, ACT_BRIEF, ACT_PLAN, ACT_DRAFT, ACT_GATE,
)  # fmt: skip
PIPELINE_ACTIVITIES: Final = (
    ACT_LOAD_SETTINGS, ACT_SELECT_BATCH, *PIPELINE_STAGES, ACT_SEND_EMAIL, ACT_ALERT,
    ACT_REVIEW_STATE, ACT_REVISE_DRAFT, ACT_REVISE_FAILED,
)  # fmt: skip
SOCIAL_ACTIVITIES: Final = (ACT_SOCIAL_STEP,)

# ApplicationError.type values (class names of outreach.errors) that never retry.
NON_RETRYABLE_TYPES: Final = ("AuthError", "GuardrailError", "CheckpointError")
ACTIVITY_TIMEOUT: Final = timedelta(seconds=120)
RETRY_POLICY: Final = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_attempts=3,
    non_retryable_error_types=list(NON_RETRYABLE_TYPES),
)

# Error types raised by activities (ApplicationError.type).
ERR_STAGE_FAILED: Final = "StageFailed"
ERR_STAGE_PENDING: Final = "StagePending"
ERR_SEND_STOPPED: Final = "SendStopped"
ERR_LOCK_HELD: Final = "LockHeldError"

# Reply classes that stop the sequence AND alert the operator (a human takes over).
ALERT_CLASSES: Final = ("interested", "referral")
# Send block reasons that clear on a later day: same founder is retried after the gap.
# reverify_skipped: the daily verification budget ran out (it resets the next day).
TRANSIENT_BLOCKS: Final = ("company_already_emailed_today", "domain_cap", "reverify_skipped")
MAX_SEND_DEFERRALS: Final = 3
# Another send run holds the send lock: wait and try again, a bounded number of times.
LOCK_RETRY_DELAY: Final = timedelta(minutes=10)
LOCK_RETRY_MAX: Final = 6
# select_batch returns at most this many intake candidates (ids only, keeps history small);
# daily_batch walks them in order until `limit` new sequences started.
BATCH_CANDIDATE_WINDOW: Final = 1000
# Per-founder review wait: re-read the store at least this often (an Airtable tick needs no
# signal), and give up on one founder after REVIEW_WAIT_MAX (it is blocked, the next goes).
REVIEW_POLL: Final = timedelta(hours=6)
REVIEW_WAIT_MAX: Final = timedelta(days=14)
# revise_draft: worst case of one attempt is two LLM calls (redraft + gate rewrite), each a
# parse retry over the primary and fallback chains (test_revise_timeout_covers_worst_llm_case).
REVISE_TIMEOUT: Final = timedelta(minutes=40)

# Alert kinds (AlertInput.kind).
ALERT_APPROVAL_NEEDED: Final = "approval_needed"
ALERT_REPLY: Final = "reply"
ALERT_STAGE_FAILED: Final = "stage_failed"
ALERT_SEND_STOPPED: Final = "send_stopped"
ALERT_REVIEW_BLOCKED: Final = "review_blocked"


def founder_sequence_id(company_id: str) -> str:
    """Workflow id of a company's sequence: one per company (daily_batch dedupes on it)."""
    return f"founder-sequence-{company_id}"


@dataclass(frozen=True)
class SequenceSettings:
    """Everything config-driven the workflow needs, fetched by an activity (in history)."""

    social_enabled: bool
    founder_gap_days: int
    not_now_pause_days: int
    stop_classes: tuple[str, ...]
    pause_classes: tuple[str, ...]


@dataclass(frozen=True)
class FounderSequenceInput:
    company_id: str
    settings: SequenceSettings | None = None  # None: loaded by an activity (manual start)


@dataclass(frozen=True)
class DailyBatchInput:
    limit: int | None = None  # at most sequence.companies_per_day either way


@dataclass(frozen=True)
class BatchPlan:
    """Candidates in store order (window up to BATCH_CANDIDATE_WINDOW) and the quota.

    More candidates than `limit`: a company whose sequence already ran (for example one that
    failed at research and so stays at intake) is refused by REJECT_DUPLICATE and must not
    use up a slot, or the same failed companies would block every later batch.
    """

    company_ids: list[str]
    limit: int  # start at most this many new sequences
    settings: SequenceSettings


@dataclass
class BatchResult:
    started: list[str] = field(default_factory=list)
    already_started: list[str] = field(default_factory=list)


@dataclass
class StageOutcome:
    stage: str
    ok: list[str] = field(default_factory=list)  # record ids done this run
    skipped: list[str] = field(default_factory=list)  # already done earlier (record_id:stage)
    failed: dict[str, str] = field(default_factory=dict)  # record id -> error type/short text
    founder_ids: list[str] = field(default_factory=list)  # plan: founders in pitch order


@dataclass(frozen=True)
class SendInput:
    company_id: str
    founder_id: str


@dataclass
class SendOutcome:
    sent: list[str] = field(default_factory=list)  # draft ids
    blocked: dict[str, list[str]] = field(default_factory=dict)  # draft id -> reasons
    unresolved: list[str] = field(default_factory=list)  # draft ids


@dataclass(frozen=True)
class SocialInput:
    company_id: str
    founder_id: str


@dataclass(frozen=True)
class AlertInput:
    kind: str  # approval_needed | reply | stage_failed | send_stopped | review_blocked
    company_id: str
    founder_id: str | None = None
    detail: str = ""  # ids, stage names, reason codes or error types only


@dataclass(frozen=True)
class ReviewStateInput:
    company_id: str
    founder_id: str


@dataclass(frozen=True)
class ReviewState:
    """One founder's review readiness: `ready`, `waiting` or `closed`, and the rule code."""

    state: str
    rule: str


@dataclass(frozen=True)
class ReviseInput:
    company_id: str
    draft_id: str


@dataclass(frozen=True)
class ReviseOutcome:
    """`result`: revised | human_queue | skipped:<code> | failed:<ErrorType>."""

    draft_id: str
    result: str
    round: int = 0
    gate_result: str | None = None


@dataclass
class SequenceState:
    """Result of the `state` query and of the workflow."""

    company_id: str
    # pipeline | awaiting_approval | sending | waiting | paused | stopped | completed | failed
    status: str = "pipeline"
    stage: str | None = None
    approved: bool = False
    founder_ids: list[str] = field(default_factory=list)
    next_index: int = 0
    sent: dict[str, str] = field(default_factory=dict)  # founder id -> ISO time of the send
    blocked: dict[str, list[str]] = field(default_factory=dict)  # founder id -> reasons
    stop_reason: str | None = None
    paused_until: str | None = None  # ISO
    last_reply_class: str | None = None
    waiting_for: str | None = None  # founder id whose email review the sequence waits for
