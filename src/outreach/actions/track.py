"""Tracking: pull replies + bounces from the inbox into `events`, act on opt-outs, report.

sync (idempotent, keyed by the inbox message id in events.payload_ref):
  - verified bounce: a DSN (sender mailer-daemon / postmaster, or multipart/report with
    report-type=delivery-status) that cites one of our sent message ids -> event `bounce`
    for the owner of that message, email_status=invalid, suppression reason `bounce`
  - reply (in_reply_to / references cite our message id, or From is a founder we emailed,
    including one whose only email is an unresolved claim that may have been delivered)
    -> event `reply` with class from the P1 keyword rules (opt-outs win)
  - class in guardrails.stop_contact_on_reply (unsubscribe, not_interested) ->
    suppression for every identity of that founder: no more email, LinkedIn or X, ever.
    This holds for a From-only match too: suppression is the fail-safe direction.
  - unverified bounce-looking mail, or an opt-out from a stranger, that names a founder
    we emailed -> event `error` class `human` for operator review; never marks invalid
Effects run before the event is recorded, so a failed effect is retried next sync.
Reply text is classified in memory and never stored or logged.
P2 (providers.replies: jev): the keyword class of a matched founder's reply is refined by
Jev (domain.replies.merge_reply_class): a rules opt-out always wins and is never sent to
Jev, a Jev failure keeps the rules class, low confidence is `human`, and Jev alone never
creates an opt-out. Alert classes get a Slack alert (class and ids only).

ingest / ingest_bounce (Phase 2 webhook, outreach.web): the same rules for one pushed
message, with targeted Store lookups instead of a full scan; sync stays the backstop.

Scan window (inbox listed oldest first, capped per sync): a cursor in the StateStore
(`inbox_cursor`: inbox, `after` = newest message time processed, `resume` = that sync was
capped) moves the start forward so successive syncs read all mail. A capped sync resumes
from `after - 1s`; after a complete sync the next one re-reads 24 h (late-listed mail).
Never earlier than the earliest send minus 5 minutes. `full_rescan` ignores the cursor.
  - crash while listing or processing: the cursor is not written; the next sync rescans
    from the old one, and payload_ref dedupe + effects-before-event make the replay safe
  - the cursor is a time filter, not a message reference, so deleted mail is harmless
  - a bad, foreign, naive or future cursor is ignored (warning): full rescan from earliest
  - two concurrent syncs: each writes only a frontier it read contiguously, never moving
    the cursor back past what it loaded, so the worst case is rework, never a skip
  - mail listed more than 24 h after its own timestamp can be missed after a complete
    sync: `sync-replies --full-rescan` (or deleting `.state/inbox_cursor.json`) rereads all

report: sent / replies / bounces / opt-outs / reply rate, grouped by company, by founder
role, and by copy_source (which offer + proof), so the playbook can be tuned on evidence.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, Literal

from outreach.actions.crm_sync import sync_crm
from outreach.adapters.crm import CRM
from outreach.adapters.judge import ReplyClassifier
from outreach.adapters.mailer import InboxMessage, InboxMessageBody, InboxReader, Notifier
from outreach.adapters.state import StateStore
from outreach.adapters.store import Store
from outreach.config import GuardrailsConfig
from outreach.domain.crm import bounce_update, reply_update
from outreach.domain.enums import Channel, EmailStatus, EventType, SuppressionReason
from outreach.domain.models import Draft, Event, Founder, identity_hashes, suppression_for
from outreach.domain.pitch import role_group
from outreach.domain.replies import (
    OPT_OUT_CLASSES,
    address_of,
    cites,
    classify_reply,
    is_bounce,
    is_dsn_content,
    is_dsn_sender,
    merge_reply_class,
    reply_text,
    return_date,
)
from outreach.errors import NotFoundError, StateError
from outreach.guardrails import reply_policy

log = logging.getLogger(__name__)

CURSOR_KEY: Final = "inbox_cursor"
CURSOR_OVERLAP: Final = timedelta(hours=24)  # after a complete sync: re-read late-listed mail
RESUME_OVERLAP: Final = timedelta(seconds=1)  # after a capped sync: timestamp ties
SEND_SLACK: Final = timedelta(minutes=5)  # before the earliest send; future-cursor tolerance
INGEST_REFERENCES: Final = 10  # webhook path: newest References ids looked up
BOUNCE_EVENT_PREFIX: Final = "agentmail-event:"  # payload_ref of a webhook bounce event
# A bounce for an unknown message id while the recipient has an email claim this recent
# (send_attempt_at set, sent_at not yet) is pending: the Sender may still be recording it.
BOUNCE_PENDING: Final = timedelta(minutes=30)
MIN_CONFIDENCE: Final = 0.6  # Jev reply class below this -> `human` (floor of settings.jev)


def _parse_time(timestamp: object) -> datetime | None:
    """An aware datetime, or None when missing, unparseable or naive."""
    if not isinstance(timestamp, str) or not timestamp:
        return None
    try:
        at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


@dataclass(frozen=True)
class _Cursor:
    after: datetime  # newest message time a sync processed
    resume: bool  # that sync was capped (incomplete)


@dataclass
class SyncReport:
    replies: dict[str, int] = field(default_factory=lambda: defaultdict(int))  # class -> n
    bounces: int = 0
    suppressed: int = 0
    skipped_seen: int = 0
    unmatched: int = 0
    review: int = 0  # unverified bounce / opt-out naming a founder: error event, no effect
    incomplete: bool = False  # the inbox scan stopped early: re-run sync


# pending: a bounce for a send still being recorded (webhook only, the caller retries)
TriageKind = Literal["reply", "bounce", "review", "unmatched", "own", "seen", "pending"]


@dataclass(frozen=True)
class Triage:
    """What one message did: ids and the class only (never text)."""

    kind: TriageKind
    founder_id: str | None = None
    company_id: str | None = None
    reply_class: str | None = None
    stop: bool = False  # a stop class: every identity of the founder is suppressed
    retry_on: date | None = None  # auto_reply: the return date it gave, if any (not stored)


@dataclass
class _Index:
    by_msg: dict[str, Founder]  # our sent message id -> founder
    by_email: dict[str, Founder]  # contacted founder address (lowercase) -> founder
    seen: set[str]  # payload_refs already recorded (sync only)


def _stop_reason(cls: str) -> SuppressionReason:
    if cls == "unsubscribe":
        return SuppressionReason.UNSUBSCRIBE
    return SuppressionReason.NOT_INTERESTED


def _cited(ids: Iterable[str], by_msg: Mapping[str, Founder]) -> str | None:
    """First id that is one of our sent message ids."""
    return next((i for i in ids if i and i in by_msg), None)


def _named(text: str, by_email: Mapping[str, Founder]) -> Founder | None:
    """A founder we emailed whose address appears in `text` (review only, never an effect)."""
    low = text.lower()
    return next((f for e, f in by_email.items() if e in low), None)


class Tracker:
    def __init__(
        self,
        store: Store,
        inbox: InboxReader | None,
        cfg: GuardrailsConfig,
        *,
        sender_address: str = "",
        state: StateStore | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        classifier: ReplyClassifier | None = None,
        min_confidence: float = 0.6,
        notifier: Notifier | None = None,
        alert_classes: Iterable[str] = (),
        crm: CRM | None = None,
    ) -> None:
        """`classifier` (providers.replies: jev) refines the keyword class of a matched
        founder's reply (see merge_reply_class); a rules opt-out never reaches it.
        `notifier` + `alert_classes`: a Slack alert (class and ids only) per new reply."""
        self._store = store
        self._inbox = inbox
        self._cfg = cfg
        self._sender = sender_address.strip().lower()
        self._state = state
        self._now = now
        self._classifier = classifier
        self._min_confidence = max(min_confidence, MIN_CONFIDENCE)  # never looser
        self._notifier = notifier
        self._alert_classes = frozenset(alert_classes)
        self._crm = crm  # MARKEYE-85: written after each new event, best-effort

    def _load_cursor(self) -> _Cursor | None:
        """The stored cursor for this inbox, or None (then the scan starts at the earliest
        send). Anything unusable is ignored: rescanning is always the safe direction."""
        if self._state is None or not self._sender:
            return None
        try:
            raw = self._state.get(CURSOR_KEY)
        except StateError:
            log.warning("inbox_cursor_ignored", extra={"stage": "triage"})
            return None
        if raw is None:
            return None
        cursor = self._parse_cursor(raw)
        if cursor is None:
            log.warning("inbox_cursor_ignored", extra={"stage": "triage"})
        return cursor

    def _parse_cursor(self, raw: str) -> _Cursor | None:
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("v") != 1 or data.get("inbox") != self._sender:
            return None
        after, resume = _parse_time(data.get("after")), data.get("resume")
        if after is None or not isinstance(resume, bool) or after > self._now() + SEND_SLACK:
            return None
        return _Cursor(after=after, resume=resume)

    def _advance(
        self, loaded: _Cursor | None, frontier: datetime | None, complete: bool, ordered: bool
    ) -> None:
        """Store the frontier only when every message up to it was read: a complete scan,
        or a capped one listed oldest first. Never moves back past the loaded cursor.
        A StateError propagates: what was applied is idempotent, the next sync redoes it."""
        if self._state is None or not self._sender:
            return
        if frontier is None or not (complete or ordered):
            level = logging.INFO if complete else logging.WARNING
            log.log(level, "inbox_cursor_not_advanced", extra={"stage": "triage"})
            return
        after = max(frontier, loaded.after) if loaded is not None else frontier
        self._state.put(CURSOR_KEY, json.dumps({
            "v": 1, "inbox": self._sender, "after": after.astimezone(UTC).isoformat(),
            "resume": not complete,
        }))  # fmt: skip

    def _sent(self) -> list[tuple[Draft, Founder]]:
        """Sent drafts with their founder. A draft whose founder record is gone is skipped
        (as in send), so one orphan never stops opt-out processing for everyone else."""
        rows = []
        for d in self._store.list_drafts(sent=True):
            try:
                rows.append((d, self._store.get_founder(d.founder_id)))
            except NotFoundError:
                log.warning("sent_draft_founder_missing",
                            extra={"founder_id": d.founder_id, "stage": "triage"})  # fmt: skip
        return rows

    def _claimed(self) -> list[tuple[Draft, Founder]]:
        """Unresolved email claims (send_attempt_at set, sent_at empty) with their founder.
        The mail may have been delivered, so the founder's own replies (opt-outs above all)
        are matched by From; there is no message id to thread on. Not counted in the report."""
        rows = []
        for d in self._store.list_drafts(sent=False):
            if d.channel is not Channel.EMAIL or d.send_attempt_at is None:
                continue
            try:
                rows.append((d, self._store.get_founder(d.founder_id)))
            except NotFoundError:
                log.warning("sent_draft_founder_missing",
                            extra={"founder_id": d.founder_id, "stage": "triage"})  # fmt: skip
        return rows

    def _at(self, timestamp: str | None) -> datetime:
        """The inbox message time when it parses to an aware datetime, else now."""
        return _parse_time(timestamp) or self._now()

    def _seen(self, founder_id: str) -> set[str]:
        return {e.payload_ref for e in self._store.list_events(founder_id) if e.payload_ref}

    def _stop(self, founder: Founder, reason: SuppressionReason) -> None:
        """Suppress every identity the founder has; each one is checked on its own, so a
        prior suppression of one identity never hides a missing one."""
        checks = [self._store.is_suppressed(email=None, founder_id=founder.id)]
        identities = {"email": founder.email, "linkedin_url": founder.linkedin_url,
                      "x_handle": founder.x_handle}  # fmt: skip
        for name, value in identities.items():
            if value and identity_hashes(**{name: value}):  # only identities that normalize
                kw = {"email": None, "founder_id": None, name: value}
                checks.append(self._store.is_suppressed(**kw))
        if not all(checks):
            self._store.add_suppression(suppression_for(founder, reason, self._now()))

    def _review(self, founder: Founder, m: InboxMessage, report: SyncReport) -> None:
        """Unverified bounce or opt-out naming a founder: an error event for the operator,
        no effect on the founder (never marked invalid on unverified mail)."""
        self._store.add_event(Event(founder_id=founder.id, type=EventType.ERROR,
                                    reply_class="human", payload_ref=m.message_id,
                                    at=self._at(m.timestamp)))  # fmt: skip
        report.review += 1
        log.warning("reply_needs_review", extra={"founder_id": founder.id, "stage": "triage"})

    def _invalidate(self, founder: Founder) -> None:
        """Bounce effects (idempotent): email_status invalid + suppression on every identity."""
        if founder.email_status is not EmailStatus.INVALID:
            founder.email_status = EmailStatus.INVALID
            self._store.update_founder(founder)
        self._stop(founder, SuppressionReason.BOUNCE)

    def _bounce(self, founder: Founder, payload_ref: str, at: datetime, cited: str,
                report: SyncReport) -> None:  # fmt: skip
        # effects first, event last: a failed effect leaves no event, so the next
        # sync sees the message as new and retries. Each effect is idempotent.
        self._invalidate(founder)
        self._store.add_event(Event(founder_id=founder.id, type=EventType.BOUNCE,
                                    payload_ref=payload_ref, sent_message_id=cited,
                                    at=at))  # fmt: skip
        report.bounces += 1
        sync_crm(self._crm, self._store, founder, bounce_update())

    def _process(
        self, m: InboxMessage, idx: _Index, report: SyncReport,
        get_body: Callable[[str], InboxMessageBody],
    ) -> Triage:  # fmt: skip
        """The reply/bounce rules for one new message (not ours, not seen). Effects before
        the event row, so a failure part way is retried with nothing lost."""
        by_msg, by_email = idx.by_msg, idx.by_email
        sender = address_of(m.sender)
        # thread match (in_reply_to / references cite our message) is trusted
        thread = _cited((m.in_reply_to or "", *m.references), by_msg)
        from_founder = by_email.get(sender)  # From can be forged: never destructive
        looks_bounce = is_bounce(m.sender, m.subject)
        body = None
        if looks_bounce or thread or from_founder:  # a candidate: read the full text
            body = get_body(m.message_id)
            text = reply_text(m.subject, body.text, self._cfg.compliance.unsubscribe_text)
        else:
            text = f"{m.subject or ''}\n{m.preview}"
        if looks_bounce and body is not None:
            dsn = is_dsn_sender(m.sender) or is_dsn_content(body.content_type)
            full = body.full_text or body.text  # the cited id may sit in a DSN part
            in_text = next((mid for mid in by_msg if cites(full, mid)), None)
            cited = thread or _cited(body.references, by_msg) or in_text
            if dsn and cited:
                owner = by_msg[cited]
                self._bounce(owner, m.message_id, self._at(m.timestamp), cited, report)
                return Triage("bounce", owner.id, owner.company_id)
            # unverified bounce-looking mail outside our thread. A stop class from the
            # founder's own address still suppresses (fail-safe); else review only.
            own_stop = bool(from_founder) and reply_policy(
                classify_reply(text), self._cfg) == "stop"  # fmt: skip
            if thread is None and not own_stop:
                raw = f"{m.subject or ''}\n{m.preview}\n{full}"
                named = from_founder or _named(raw, by_email)
                if named is None:
                    report.unmatched += 1
                    return Triage("unmatched")
                self._review(named, m, report)
                return Triage("review", named.id, named.company_id)
        founder = by_msg[thread] if thread else from_founder
        cls = classify_reply(text)
        stop = reply_policy(cls, self._cfg) == "stop"
        if founder is None:
            named = _named(text, by_email) if stop else None
            if named is None:
                report.unmatched += 1
                return Triage("unmatched")
            self._review(named, m, report)  # opt-out from a stranger naming a founder
            return Triage("review", named.id, named.company_id)
        cls = self._refine(cls, text, founder)  # Jev (opt-in); a rules opt-out never changes
        stop = stop or reply_policy(cls, self._cfg) == "stop"
        at = self._at(m.timestamp)
        retry_on = return_date(text, at.date()) if cls == "auto_reply" else None
        if retry_on is not None:
            log.info("auto_reply_return_date", extra={"founder_id": founder.id,
                                                      "retry_on": retry_on.isoformat(),
                                                      "stage": "triage"})  # fmt: skip
        if stop:  # effect before the event (retry-safe)
            self._stop(founder, _stop_reason(cls))
            report.suppressed += 1
        self._store.add_event(Event(founder_id=founder.id, type=EventType.REPLY,
                                    reply_class=cls, payload_ref=m.message_id,
                                    sent_message_id=thread, at=at))  # fmt: skip
        report.replies[cls] += 1
        log.info("reply_recorded", extra={"reply_class": cls, "founder_id": founder.id,
                                          "stage": "triage"})  # fmt: skip
        self._alert(cls, founder)
        sync_crm(self._crm, self._store, founder, reply_update(cls, at))
        return Triage("reply", founder.id, founder.company_id, cls, stop, retry_on)

    def _refine(self, rules_cls: str, text: str, founder: Founder) -> str:
        """The Jev class merged with the rules class. Jev is not asked for a rules opt-out;
        any Jev failure keeps the rules class. `text` stays in memory (never logged)."""
        if self._classifier is None or rules_cls in OPT_OUT_CLASSES:
            return rules_cls
        try:
            verdict = self._classifier.classify(text)
            cls = merge_reply_class(rules_cls, verdict.reply_class, verdict.confidence,
                                    self._min_confidence)  # fmt: skip
        except Exception as exc:  # any doubt -> the rules class
            log.warning("jev_reply_unavailable", extra={"error": type(exc).__name__,
                                                        "founder_id": founder.id,
                                                        "stage": "triage"})  # fmt: skip
            return rules_cls
        log.info("reply_jev", extra={"rules_class": rules_cls, "reply_class": cls,
                                     "founder_id": founder.id, "stage": "triage"})  # fmt: skip
        return cls

    def _alert(self, cls: str, founder: Founder) -> None:
        """Slack alert for an alert class: class and ids only, never reply text. A notifier
        failure never breaks tracking (the event is already recorded)."""
        if self._notifier is None or cls not in self._alert_classes:
            return
        try:
            self._notifier.post(f"Reply needs you: class {cls}, company {founder.company_id}, "
                                f"founder {founder.id}")  # fmt: skip
        except Exception as exc:  # never breaks tracking
            log.warning("reply_alert_failed", extra={"error": type(exc).__name__,
                                                     "founder_id": founder.id})  # fmt: skip

    # ---------- webhook path (one message at a time, targeted lookups) ----------

    def _contacted_email(self, founder: Founder) -> bool:
        """The founder has an email draft that was sent or claimed (may have been sent)."""
        if founder.id is None:
            return False
        return any(d.channel is Channel.EMAIL and (d.sent_at or d.send_attempt_at)
                   for d in self._store.list_drafts(founder_id=founder.id))  # fmt: skip

    def _founder_or_none(self, founder_id: str) -> Founder | None:
        try:
            return self._store.get_founder(founder_id)
        except NotFoundError:
            log.warning("sent_draft_founder_missing",
                        extra={"founder_id": founder_id, "stage": "triage"})  # fmt: skip
            return None

    def _sent_draft(self, message_id: str) -> Draft | None:
        """Our sent draft with this message id, or None (also for ids no draft could have)."""
        d = self._store.find_draft_by_message_id(message_id)  # None for impossible ids too
        return d if d is not None and d.sent_at is not None and d.message_id else None

    def _webhook_index(self, m: InboxMessage, sender: str) -> _Index:
        by_msg: dict[str, Founder] = {}
        ids = [m.in_reply_to or "", *m.references[-INGEST_REFERENCES:]]
        for mid in dict.fromkeys(i for i in ids if i):
            d = self._sent_draft(mid)
            f = self._founder_or_none(d.founder_id) if d is not None else None
            if f is not None and f.id:
                by_msg[mid] = f
        by_email = {f.email.lower(): f for f in by_msg.values() if f.email}
        if "@" in sender:
            for f in self._store.find_founders_by_email(sender):
                if f.id and f.email and self._contacted_email(f):
                    by_email.setdefault(f.email.lower(), f)
        return _Index(by_msg=by_msg, by_email=by_email, seen=set())

    def _stored(
        self, founders: Iterable[Founder], payload_ref: str
    ) -> tuple[Founder, Event] | None:
        """The founder + event already recorded for `payload_ref`, if any."""
        for f in {f.id: f for f in founders if f.id}.values():
            for e in self._store.list_events(f.id or ""):
                if e.payload_ref == payload_ref:
                    return f, e
        return None

    def ingest(self, m: InboxMessage, get_body: Callable[[str], InboxMessageBody]) -> Triage:
        """One inbox message pushed by the AgentMail webhook: same rules as sync, but only
        the drafts and founders the message points at are read (in_reply_to, the last
        references, the From address). A stranger's opt-out that only names a founder in
        its text is left to `sync-replies` (the backstop). A message already recorded
        returns kind `seen` with its stored class; a stop class is re-applied (fail-safe)."""
        sender = address_of(m.sender)
        if sender == self._sender:
            return Triage("own")
        idx = self._webhook_index(m, sender)
        founders = [*idx.by_msg.values(), *idx.by_email.values()]
        stored = self._stored(founders, m.message_id)
        if stored is not None:
            f, e = stored
            cls = e.reply_class
            stop = e.type is EventType.REPLY and cls is not None and reply_policy(
                cls, self._cfg) == "stop"  # fmt: skip
            if stop and cls is not None:
                self._stop(f, _stop_reason(cls))
            elif e.type is EventType.BOUNCE:
                self._invalidate(f)
            kind_cls = cls if e.type is EventType.REPLY else None
            return Triage("seen", f.id, f.company_id, kind_cls, stop)
        return self._process(m, idx, SyncReport(), get_body)

    def _pending_claim(self, addresses: Iterable[str]) -> Founder | None:
        """A founder at one of `addresses` with an email claim newer than BOUNCE_PENDING
        that has no sent_at yet: the provider accepted the mail, the Sender has not stored
        its message id. Older claims are not waited on (bounded)."""
        since = self._now() - BOUNCE_PENDING
        for addr in sorted(a for a in addresses if "@" in a):
            for f in self._store.find_founders_by_email(addr):
                if f.id is None:
                    continue
                if any(d.channel is Channel.EMAIL and d.sent_at is None
                       and d.send_attempt_at is not None and d.send_attempt_at >= since
                       for d in self._store.list_drafts(founder_id=f.id)):  # fmt: skip
                    return f
        return None

    def ingest_bounce(self, event_id: str, sent_message_id: str, recipients: Iterable[str],
                      at: datetime | None = None) -> Triage:  # fmt: skip
        """AgentMail message.bounced (a signed event): marks the founder invalid and
        suppresses every identity, only when the bounced recipient is the address of the
        founder who owns the draft sent as `sent_message_id`. No draft has that id yet but
        a recipient has a recent unresolved claim: kind `pending` (no effect; the webhook
        answers 503 so the event is redelivered after the Sender records the send)."""
        bounced = {address_of(r) for r in recipients if r}
        d = self._sent_draft(sent_message_id)
        if d is None:
            pending = self._pending_claim(bounced)
            if pending is not None:
                log.info("bounce_pending", extra={"founder_id": pending.id, "stage": "triage"})
                return Triage("pending", pending.id, pending.company_id)
            return Triage("unmatched")
        founder = self._founder_or_none(d.founder_id)
        if founder is None or not founder.email:
            return Triage("unmatched")
        if founder.email.lower() not in bounced:
            return Triage("unmatched")
        payload_ref = BOUNCE_EVENT_PREFIX + event_id
        if payload_ref in self._seen(founder.id or ""):
            self._invalidate(founder)  # idempotent re-check, never a second event
            return Triage("seen", founder.id, founder.company_id)
        self._bounce(founder, payload_ref, at or self._now(), sent_message_id, SyncReport())
        log.info("bounce_recorded", extra={"founder_id": founder.id, "stage": "triage"})
        return Triage("bounce", founder.id, founder.company_id)

    def sync(self, *, full_rescan: bool = False) -> SyncReport:
        """Read new inbox mail (see the scan window above). `full_rescan` ignores the
        cursor once and scans from the earliest send."""
        report = SyncReport()
        if self._inbox is None:
            return report
        sent = self._sent()
        contacted = sent + self._claimed()  # unresolved claims may have been delivered
        if not contacted:
            return report
        by_msg = {d.message_id: f for d, f in sent if d.message_id and f.id}
        by_email = {f.email.lower(): f for _, f in contacted if f.email and f.id}
        seen: set[str] = set()
        for fid in {f.id for _, f in contacted if f.id}:
            seen |= self._seen(fid)
        idx = _Index(by_msg=by_msg, by_email=by_email, seen=seen)
        times = (d.sent_at or d.send_attempt_at for d, _ in contacted)
        earliest = min(t for t in times if t is not None) - SEND_SLACK
        cursor = None if full_rescan else self._load_cursor()
        after = earliest
        if cursor is not None:
            back = RESUME_OVERLAP if cursor.resume else CURSOR_OVERLAP
            after = max(earliest, cursor.after - back)
        scan = self._inbox.list_messages(after=after)
        report.incomplete = not scan.complete
        frontier: datetime | None = None
        ordered = True
        for m in scan.messages:
            at = _parse_time(m.timestamp)
            if at is not None:
                ordered = ordered and (frontier is None or at >= frontier)
                frontier = at if frontier is None else max(frontier, at)
            sender = address_of(m.sender)
            if sender == self._sender:
                continue  # our own outgoing message
            if m.message_id in idx.seen:
                report.skipped_seen += 1
                continue
            self._process(m, idx, report, self._inbox.get_message)
        self._advance(cursor, frontier, scan.complete, ordered)  # only after every message
        return report

    def report(self) -> dict[str, list[dict[str, Any]]]:
        """Rows grouped by company, role and copy_source (no names or emails)."""
        groups: dict[str, dict[str, dict[str, int]]] = {
            "company": defaultdict(lambda: defaultdict(int)),
            "role": defaultdict(lambda: defaultdict(int)),
            "copy_source": defaultdict(lambda: defaultdict(int)),
        }
        companies = {c.id: c.name for c in self._store.list_companies()}
        sent = self._sent()
        by_founder: dict[str, list[Draft]] = defaultdict(list)
        for d, f in sent:
            if f.id and d.sent_at:
                by_founder[f.id].append(d)

        def credited(e: Event, d: Draft, founder_id: str) -> bool:
            """Via the matched message; a From-only event goes to the founder's latest
            send at or before it."""
            if e.sent_message_id is not None:
                return e.sent_message_id == d.message_id
            before = [x for x in by_founder[founder_id] if x.sent_at and x.sent_at <= e.at]
            latest = max(before, key=lambda x: x.sent_at or e.at, default=None)
            return latest is not None and latest.id == d.id

        for d, f in sent:
            events = [e for e in self._store.list_events(f.id or "")
                      if f.id and credited(e, d, f.id)]  # fmt: skip
            replied = [e for e in events if e.type is EventType.REPLY]
            keys = {
                "company": companies.get(f.company_id, f.company_id),
                "role": role_group(f.title),
                "copy_source": d.copy_source or "unknown",
            }
            for group, key in keys.items():
                row = groups[group][key]
                row["sent"] += 1
                row["replied"] += 1 if replied else 0
                row["bounced"] += 1 if any(e.type is EventType.BOUNCE for e in events) else 0
                row["opt_out"] += (
                    1
                    if any(e.reply_class in ("unsubscribe", "not_interested") for e in replied)
                    else 0
                )
                row["interested"] += 1 if any(e.reply_class == "interested" for e in replied) else 0
        out: dict[str, list[dict[str, Any]]] = {}
        for group, rows in groups.items():
            out[group] = sorted(
                ({"key": k, **v, "reply_rate": round(v["replied"] / v["sent"], 3)}
                 for k, v in rows.items()),
                key=lambda r: (-r["sent"], r["key"]),
            )  # fmt: skip
        return out
