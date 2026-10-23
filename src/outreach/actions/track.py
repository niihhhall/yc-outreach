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
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from outreach.adapters.mailer import InboxMessage, InboxReader
from outreach.adapters.state import StateStore
from outreach.adapters.store import Store
from outreach.config import GuardrailsConfig
from outreach.domain.enums import Channel, EmailStatus, EventType, SuppressionReason
from outreach.domain.models import Draft, Event, Founder, identity_hashes, suppression_for
from outreach.domain.pitch import role_group
from outreach.domain.replies import (
    address_of,
    cites,
    classify_reply,
    is_bounce,
    is_dsn_content,
    is_dsn_sender,
    reply_text,
)
from outreach.errors import NotFoundError, StateError
from outreach.guardrails import reply_policy

log = logging.getLogger(__name__)

CURSOR_KEY: Final = "inbox_cursor"
CURSOR_OVERLAP: Final = timedelta(hours=24)  # after a complete sync: re-read late-listed mail
RESUME_OVERLAP: Final = timedelta(seconds=1)  # after a capped sync: timestamp ties
SEND_SLACK: Final = timedelta(minutes=5)  # before the earliest send; future-cursor tolerance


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
    ) -> None:
        self._store = store
        self._inbox = inbox
        self._cfg = cfg
        self._sender = sender_address.strip().lower()
        self._state = state
        self._now = now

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

    def _bounce(self, founder: Founder, m: InboxMessage, cited: str, report: SyncReport) -> None:
        # effects first, event last: a failed effect leaves no event, so the next
        # sync sees the message as new and retries. Each effect is idempotent.
        if founder.email_status is not EmailStatus.INVALID:
            founder.email_status = EmailStatus.INVALID
            self._store.update_founder(founder)
        self._stop(founder, SuppressionReason.BOUNCE)
        self._store.add_event(Event(founder_id=founder.id, type=EventType.BOUNCE,
                                    payload_ref=m.message_id, sent_message_id=cited,
                                    at=self._at(m.timestamp)))  # fmt: skip
        report.bounces += 1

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
            if m.message_id in seen:
                report.skipped_seen += 1
                continue
            # thread match (in_reply_to / references cite our message) is trusted
            thread = _cited((m.in_reply_to or "", *m.references), by_msg)
            from_founder = by_email.get(sender)  # From can be forged: never destructive
            looks_bounce = is_bounce(m.sender, m.subject)
            body = None
            if looks_bounce or thread or from_founder:  # a candidate: read the full text
                body = self._inbox.get_message(m.message_id)
                text = reply_text(m.subject, body.text, self._cfg.compliance.unsubscribe_text)
            else:
                text = f"{m.subject or ''}\n{m.preview}"
            if looks_bounce and body is not None:
                dsn = is_dsn_sender(m.sender) or is_dsn_content(body.content_type)
                full = body.full_text or body.text  # the cited id may sit in a DSN part
                in_text = next((mid for mid in by_msg if cites(full, mid)), None)
                cited = thread or _cited(body.references, by_msg) or in_text
                if dsn and cited:
                    self._bounce(by_msg[cited], m, cited, report)
                    continue
                # unverified bounce-looking mail outside our thread. A stop class from the
                # founder's own address still suppresses (fail-safe); else review only.
                own_stop = bool(from_founder) and reply_policy(
                    classify_reply(text), self._cfg) == "stop"  # fmt: skip
                if thread is None and not own_stop:
                    raw = f"{m.subject or ''}\n{m.preview}\n{full}"
                    named = from_founder or _named(raw, by_email)
                    if named is None:
                        report.unmatched += 1
                    else:
                        self._review(named, m, report)
                    continue
            founder = by_msg[thread] if thread else from_founder
            cls = classify_reply(text)
            stop = reply_policy(cls, self._cfg) == "stop"
            if founder is None:
                named = _named(text, by_email) if stop else None
                if named is None:
                    report.unmatched += 1
                else:
                    self._review(named, m, report)  # opt-out from a stranger naming a founder
                continue
            if stop:  # effect before the event (retry-safe)
                reason = (SuppressionReason.UNSUBSCRIBE if cls == "unsubscribe"
                          else SuppressionReason.NOT_INTERESTED)  # fmt: skip
                self._stop(founder, reason)
                report.suppressed += 1
            self._store.add_event(Event(founder_id=founder.id, type=EventType.REPLY,
                                        reply_class=cls, payload_ref=m.message_id,
                                        sent_message_id=thread,
                                        at=self._at(m.timestamp)))  # fmt: skip
            report.replies[cls] += 1
            log.info("reply_recorded", extra={"reply_class": cls, "founder_id": founder.id,
                                              "stage": "triage"})  # fmt: skip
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
