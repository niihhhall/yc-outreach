"""Stage send (R9, R10): email only the drafts the operator approved, and only if every
guardrail passes. Nothing else ever sends.

Order of checks per run:
  1. sending domain: a valid sender address, warmed (guardrails.yaml), not agentmail.to,
     SPF + DMARC records exist (DKIM too when `email.dkim_selector` is set). Any failure ->
     nothing is sent (a dry run blocks the same way and counts its previews against caps).
Per approved, unsent email draft (founders in pitch order):
  2. guardrails.can_send_email (approved, gate run, placeholders, dashes, confidence,
     suppression, per-domain cap, one founder per company per day, footer, counters fresh;
     the counters treat unresolved claims as sent)
  3. re-verify the address right before sending; invalid -> blocked, founder marked invalid;
     no verifier or a skipped check -> blocked (no_verifier / reverify_skipped)
  3b. re-read the draft and the founder, re-check suppression and can_send_email: an
     opt-out saved by sync-replies during the verifier call blocks the send. A changed
     address blocks too (email_changed_since_verify): it was never verified.
  4. claim: write send_key (`record_id:send`) + send_attempt_at to the store
  5. send exactly compose_email_body(body + sign-off) with the List-Unsubscribe header and
     an Idempotency-Key derived from send_key
  6. record sent_at, sent_from, message_id; founder stage -> send
A store or mailer error stops the whole run (no retry loop). A claimed draft without sent_at
is "unresolved" and is blocked on every later run until the operator resolves it.

Counters: the day's rows are read once per local day (Asia/Kolkata) and updated in memory
after each claim. Every row of one local day is at or after local midnight, which is inside
`build_now - 24h`, so one build per day sees all an every-draft rebuild would.

sync-replies does not take the `send` lock: suppressions are add-only and are re-read right
before the claim, and the lock is non-blocking, so sharing it would make sync-replies fail
(and opt-outs wait) whenever a send run is in progress. Phase 2 serializes via Temporal.
Phase 2 calls run(founder_ids=[id]) per founder; every check above still applies.

Sandbox (docs/sandbox.md): only when the mailer is a SandboxMailer (built by the factory when
SANDBOX_EMAIL is set), the agentmail.to sender is allowed, the warmed domain and DNS checks
are skipped and the footer uses compliance.sandbox_postal_address. Every other check above
still applies, and the SandboxMailer sends to the sandbox inbox only.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from outreach.actions.crm_sync import sync_crm
from outreach.adapters.crm import CRM
from outreach.adapters.email import Verifier
from outreach.adapters.lock import RunLock
from outreach.adapters.mailer import DnsResolver, Mailer
from outreach.adapters.store import Store
from outreach.config import GuardrailsConfig
from outreach.domain.crm import contacted_update
from outreach.domain.enums import Channel, EmailStatus, RecordKind, Stage
from outreach.domain.models import Draft, Founder
from outreach.domain.stages import idempotency_key
from outreach.errors import NotFoundError, OutreachError
from outreach.guardrails import (
    build_email_counters,
    can_send_email,
    compose_email_body,
    is_agentmail,
    list_unsubscribe_headers,
    local_day,
    sandbox_guardrails,
    sending_domain,
)
from outreach.log import log_context
from outreach.sandbox.mailer import SandboxIntent, SandboxMailer

log = logging.getLogger(__name__)


def check_sending_domain(
    domain: str, cfg: GuardrailsConfig, dns: DnsResolver | None, *, sandbox: bool = False
) -> list[str]:
    """Reasons the sending domain is not ready (empty list = ready). `sandbox` (a
    SandboxMailer only) skips the agentmail, warmed and DNS checks."""
    reasons: list[str] = []
    if sandbox:
        return reasons
    if is_agentmail(domain):
        reasons.append("agentmail_domain")
    if domain not in cfg.email.warmed_domains:
        reasons.append("domain_not_warmed")
    if dns is None:
        reasons.append("dns_not_checked")
        return reasons
    try:
        if not any(t.lower().startswith("v=spf1") for t in dns.txt(domain)):
            reasons.append("no_spf")
        if not any(t.lower().startswith("v=dmarc1") for t in dns.txt(f"_dmarc.{domain}")):
            reasons.append("no_dmarc")
        selector = cfg.email.dkim_selector
        if selector and not any(
            "p=" in t.lower() for t in dns.txt(f"{selector}._domainkey.{domain}")
        ):
            reasons.append("no_dkim")
    except OutreachError as exc:
        reasons.append(f"dns_error:{type(exc).__name__}")
    return reasons


@dataclass
class _Day:
    """Rows counted toward one local day: sent drafts, unresolved claims (as sent at
    send_attempt_at), this run's claims and dry-run previews."""

    day: date
    rows: list[Draft]


@dataclass
class SendReport:
    domain_problems: list[str] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)  # draft ids
    blocked: dict[str, list[str]] = field(default_factory=dict)  # draft id -> reasons
    previewed: list[str] = field(default_factory=list)  # dry run: would send
    # claimed earlier but never recorded as sent: the operator checks the AgentMail sent folder
    unresolved: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


class Sender:
    def __init__(
        self,
        store: Store,
        mailer: Mailer,
        cfg: GuardrailsConfig,
        *,
        sender_name: str,
        verifier: Verifier | None,
        dns: DnsResolver | None,
        lock: RunLock,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        warnings: Sequence[str] = (),
        crm: CRM | None = None,
    ) -> None:
        self._setup_warnings = list(warnings)  # e.g. verifier setup notes, shown in each report
        self._crm = crm  # MARKEYE-85: a write-only view, best-effort
        self._store = store
        self._mailer = mailer
        # sandbox relaxations are unlocked by the SandboxMailer type only, never by a flag
        # one source of truth: the flag, the relaxed guardrails and the send call all follow it
        self._sandbox_mailer: SandboxMailer | None = (
            mailer if isinstance(mailer, SandboxMailer) else None
        )
        self._sandbox = self._sandbox_mailer is not None
        self._cfg = sandbox_guardrails(cfg) if self._sandbox else cfg
        self._sender_name = sender_name.strip()
        self._verifier = verifier
        self._dns = dns
        self._lock = lock
        self._now = now

    def _queue(
        self, founder_ids: Collection[str] | None = None
    ) -> tuple[list[tuple[Draft, Founder]], list[Draft]]:
        """Approved unsent email drafts in pitch order, plus drafts whose founder is gone.
        With `founder_ids`, only drafts of those founders (counters still read every row)."""
        drafts = self._store.list_drafts(approved=True, sent=False)
        rows: list[tuple[Draft, Founder]] = []
        orphans: list[Draft] = []
        for d in drafts:
            if d.channel is not Channel.EMAIL:
                continue
            if founder_ids is not None and d.founder_id not in founder_ids:
                continue
            try:
                rows.append((d, self._store.get_founder(d.founder_id)))
            except NotFoundError:
                orphans.append(d)
        rows.sort(key=lambda r: (r[1].company_id, r[1].pitch_rank or 99))
        return rows, orphans

    def _load_day(self, now: datetime, founders: dict[str, Founder]) -> _Day:
        """The rows that count toward the local day of `now`, read once per day.
        A sent draft whose founder record is gone still counts against the domain cap
        (company UNKNOWN_COMPANY). An unresolved claim (send_attempt_at set, sent_at empty)
        may have been delivered, so it counts as sent at send_attempt_at from the current
        sender address. Founders come from the shared cache first; missing ones are fetched."""
        since = now - timedelta(days=1)
        rows = self._store.list_drafts(sent=True, sent_since=since)
        sender = self._mailer.sender_address
        for d in self._store.list_drafts(sent=False):
            if d.channel is Channel.EMAIL and d.send_attempt_at and d.send_attempt_at > since:
                rows.append(d.model_copy(update={"sent_at": d.send_attempt_at,
                                                 "sent_from": d.sent_from or sender}))  # fmt: skip
        for d in rows:
            if d.founder_id in founders:
                continue
            try:
                founders[d.founder_id] = self._store.get_founder(d.founder_id)
            except NotFoundError:
                continue
        return _Day(day=local_day(now, self._cfg), rows=rows)

    def text_for(self, d: Draft) -> str:
        body = d.body.rstrip()
        if self._sender_name:
            body = f"{body}\n\n{self._sender_name}"
        return compose_email_body(body, self._cfg.compliance)

    def run(
        self, *, dry_run: bool = False, founder_ids: Collection[str] | None = None
    ) -> SendReport:
        """Real runs hold the `send` run lock across selection, caps and sending (raises
        LockHeldError when another run holds it). Dry runs change nothing and do not lock.
        `founder_ids` limits the queue to those founders' drafts; every check still applies."""
        if dry_run:
            return self._run(dry_run=True, founder_ids=founder_ids)
        with self._lock.hold("send"):
            return self._run(dry_run=False, founder_ids=founder_ids)

    def _run(self, *, dry_run: bool, founder_ids: Collection[str] | None = None) -> SendReport:
        report = SendReport(warnings=list(self._setup_warnings))
        run_token = uuid.uuid4().hex[:12]  # sandbox only: one key per run, stable inside it
        if self._sandbox:
            report.warnings.append("sandbox: every message goes to the sandbox inbox")
        if dry_run and self._verifier is None:
            report.warnings.append("no_verifier: a real send will block")
        sender = self._mailer.sender_address
        try:
            domain = sending_domain(sender)
        except ValueError:
            report.domain_problems = ["bad_sender_address"]
        else:
            report.domain_problems = check_sending_domain(domain, self._cfg, self._dns,
                                                          sandbox=self._sandbox)  # fmt: skip
        queue, orphans = self._queue(founder_ids)
        for d in orphans:
            report.blocked[d.id or "?"] = ["founder_not_found"]
        if report.domain_problems:  # dry runs too: a preview must match a real run
            for d, _ in queue:
                report.blocked[d.id or "?"] = ["sending_domain_not_ready"]
            return report
        previewed: list[Draft] = []  # dry run: counted as if sent, in memory only
        founders: dict[str, Founder] = {f.id: f for _, f in queue if f.id}
        day: _Day | None = None
        for d, founder in queue:
            did = d.id or "?"
            # Fresh clock for every decision: a run that crosses local midnight counts
            # against the new day. The day's rows are read once per local day and updated
            # in memory after each claim / preview, so caps include everything so far.
            now = self._now()
            if day is None or local_day(now, self._cfg) != day.day:
                day = self._load_day(now, founders)
                # previews are never stored: re-add only those of this new local day
                today = day.day
                day.rows.extend(
                    p for p in previewed if p.sent_at and local_day(p.sent_at, self._cfg) == today
                )
            counters = build_email_counters(day.rows, founders, now, self._cfg)
            with log_context(founder_id=founder.id, company_id=founder.company_id, stage="send"):
                suppressed = self._store.is_suppressed(
                    email=founder.email, founder_id=founder.id,
                    linkedin_url=founder.linkedin_url, x_handle=founder.x_handle,
                )  # fmt: skip
                decision = can_send_email(d, founder, counters, now, cfg=self._cfg,
                                          sender_address=sender, suppressed=suppressed,
                                          sandbox=self._sandbox)  # fmt: skip
                if not decision.allowed:
                    report.blocked[did] = list(decision.reasons)
                    if "send_attempt_unresolved" in decision.reasons:
                        report.unresolved.append(did)
                    continue
                if dry_run:
                    report.previewed.append(did)
                    shown = d.model_copy(update={"sent_at": now, "sent_from": sender})
                    previewed.append(shown)  # in memory only, never stored
                    day.rows.append(shown)
                    continue
                if not founder.email or d.id is None:  # can_send_email blocks no_email
                    continue
                if self._verifier is None:  # a real send always re-verifies first
                    report.blocked[did] = ["no_verifier"]
                    continue
                check = self._verifier.verify(founder.email)
                if check.status is EmailStatus.INVALID:
                    founder.email_status = EmailStatus.INVALID
                    self._store.update_founder(founder)
                    report.blocked[did] = ["reverify_invalid"]
                    continue
                if check.skipped:  # not checked (budget used up / not configured)
                    report.blocked[did] = ["reverify_skipped"]
                    continue
                # Re-read draft and founder right before the claim: the verifier call can take
                # minutes, and meanwhile another run (or the operator) may have claimed, sent
                # or un-approved the draft, or sync-replies may have saved an opt-out.
                verified = founder.email
                try:
                    d = self._store.get_draft(d.id)
                except OutreachError as exc:
                    report.error = f"could not re-read {did} before sending: {type(exc).__name__}"
                    log.error("send_reread_failed_stopping", extra={"error": type(exc).__name__})
                    return report
                try:
                    founder = self._store.get_founder(d.founder_id)
                except NotFoundError:
                    report.blocked[did] = ["founder_not_found"]
                    continue
                except OutreachError as exc:
                    report.error = (f"could not re-read founder for {did} before sending: "
                                    f"{type(exc).__name__}")  # fmt: skip
                    log.error("send_reread_failed_stopping", extra={"error": type(exc).__name__})
                    return report
                if (founder.email or "").lower() != verified.lower():
                    report.blocked[did] = ["email_changed_since_verify"]  # never re-verified
                    continue
                suppressed = self._store.is_suppressed(
                    email=founder.email, founder_id=founder.id,
                    linkedin_url=founder.linkedin_url, x_handle=founder.x_handle,
                )  # fmt: skip
                decision = can_send_email(d, founder, counters, now, cfg=self._cfg,
                                          sender_address=sender, suppressed=suppressed,
                                          sandbox=self._sandbox)  # fmt: skip
                if not decision.allowed or d.id is None or not founder.email:
                    report.blocked[did] = list(decision.reasons)
                    if "send_attempt_unresolved" in decision.reasons:
                        report.unresolved.append(did)
                    continue
                # Durable claim BEFORE the mailer: if anything fails from here on, the draft
                # stays unresolved (send_attempt_unresolved) and is never sent automatically.
                d.send_key = idempotency_key(d.id, Stage.SEND)
                d.send_attempt_at = now
                try:
                    self._store.update_draft(d)
                except OutreachError as exc:
                    report.error = f"could not claim {did} before sending: {type(exc).__name__}"
                    log.error("send_claim_failed_stopping", extra={"error": type(exc).__name__})
                    return report  # nothing was mailed for this draft
                # the claim counts as sent from now on (an unresolved claim counts the same)
                day.rows.append(d.model_copy(update={"sent_at": now, "sent_from": sender}))
                if founder.id:
                    founders[founder.id] = founder
                headers = list_unsubscribe_headers(self._cfg.compliance, sender)
                key = d.send_key.replace(":", ".")
                if self._sandbox:  # cleanup restores drafts: a repeated key would replay
                    key = f"{key}.{run_token}"  # the first message instead of sending
                try:
                    if self._sandbox_mailer is not None:  # to: replaced by the sandbox
                        msg = self._sandbox_mailer.send(
                            to=founder.email, subject=d.subject or "", text=self.text_for(d),
                            headers=headers, labels=["yc-outreach"], idempotency_key=key,
                            intended=SandboxIntent(founder.id, founder.name),
                        )  # fmt: skip
                    else:
                        msg = self._mailer.send(
                            to=founder.email, subject=d.subject or "", text=self.text_for(d),
                            headers=headers, labels=["yc-outreach"], idempotency_key=key,
                        )  # fmt: skip
                except OutreachError as exc:
                    report.error = f"{type(exc).__name__}: {exc}"
                    log.error("send_failed_stopping", extra={"error": type(exc).__name__})
                    return report  # stop everything: never risk a duplicate or a loop
                d.sent_from, d.message_id = sender, msg.message_id  # before sent_at (validator)
                d.sent_at = now  # the decision's clock, so the counters match the caps checked
                try:
                    self._store.update_draft(d)
                except OutreachError as exc:
                    report.sent.append(did)  # the mailer accepted it
                    report.error = (f"sent {did} but could not record it "
                                    f"({type(exc).__name__}): set sent_at by hand")  # fmt: skip
                    sync_crm(self._crm, self._store, founder, contacted_update(d.channel, now))
                    log.error("send_record_failed_stopping", extra={"error": type(exc).__name__})
                    return report  # the claim stays: the next run blocks this draft
                if founder.id:
                    self._store.mark_stage(RecordKind.FOUNDER, founder.id, Stage.SEND)
                report.sent.append(did)
                sync_crm(self._crm, self._store, founder, contacted_update(d.channel, now))
        return report
