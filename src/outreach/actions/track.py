"""Tracking: pull replies + bounces from the inbox into `events`, act on opt-outs, report.

sync (idempotent, keyed by the inbox message id in events.payload_ref):
  - bounce (mailer-daemon / "undeliverable") that names a founder we emailed ->
    event `bounce`, founder email_status=invalid, suppression reason `bounce`
  - reply (in_reply_to one of our message ids, or from a founder we emailed) ->
    event `reply` with class from the P1 keyword rules (opt-outs win)
  - class in guardrails.stop_contact_on_reply (unsubscribe, not_interested) ->
    suppression for every identity of that founder: no more email, LinkedIn or X, ever
Reply text is classified in memory and never stored.

report: sent / replies / bounces / opt-outs / reply rate, grouped by company, by founder
role, and by copy_source (which offer + proof), so the playbook can be tuned on evidence.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from outreach.adapters.mailer import InboxReader
from outreach.adapters.store import Store
from outreach.config import GuardrailsConfig
from outreach.domain.enums import EmailStatus, EventType, SuppressionReason
from outreach.domain.models import Draft, Event, Founder, identity_hashes, suppression_for
from outreach.domain.pitch import role_group
from outreach.domain.replies import address_of, classify_reply, is_bounce
from outreach.guardrails import reply_policy

log = logging.getLogger(__name__)


@dataclass
class SyncReport:
    replies: dict[str, int] = field(default_factory=lambda: defaultdict(int))  # class -> n
    bounces: int = 0
    suppressed: int = 0
    skipped_seen: int = 0
    unmatched: int = 0


class Tracker:
    def __init__(
        self,
        store: Store,
        inbox: InboxReader | None,
        cfg: GuardrailsConfig,
        *,
        sender_address: str = "",
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._inbox = inbox
        self._cfg = cfg
        self._sender = sender_address.lower()
        self._now = now

    def _sent(self) -> list[tuple[Draft, Founder]]:
        rows = []
        for d in self._store.list_drafts(sent=True):
            rows.append((d, self._store.get_founder(d.founder_id)))
        return rows

    def _at(self, timestamp: str | None) -> datetime:
        """The inbox message time when it parses to an aware datetime, else now."""
        if timestamp:
            try:
                at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            except ValueError:
                return self._now()
            if at.tzinfo is not None:
                return at
        return self._now()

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

    def sync(self) -> SyncReport:
        report = SyncReport()
        if self._inbox is None:
            return report
        sent = self._sent()
        if not sent:
            return report
        by_msg = {d.message_id: f for d, f in sent if d.message_id}
        by_email = {f.email: f for _, f in sent if f.email}
        earliest = min(d.sent_at for d, _ in sent if d.sent_at) - timedelta(minutes=5)
        for m in self._inbox.list_messages(after=earliest):
            sender = address_of(m.sender)
            if sender == self._sender:
                continue  # our own outgoing message
            if is_bounce(m.sender, m.subject):
                founder = next((f for e, f in by_email.items() if e in m.preview.lower()), None)
                founder = founder or by_msg.get(m.in_reply_to or "")
                if founder is None or founder.id is None:
                    report.unmatched += 1
                    continue
                if m.message_id in self._seen(founder.id):
                    report.skipped_seen += 1
                    continue
                # effects first, event last: a failed effect leaves no event, so the next
                # sync sees the message as new and retries. Each effect is idempotent.
                if founder.email_status is not EmailStatus.INVALID:
                    founder.email_status = EmailStatus.INVALID
                    self._store.update_founder(founder)
                self._stop(founder, SuppressionReason.BOUNCE)
                cited = m.in_reply_to if m.in_reply_to in by_msg else None
                self._store.add_event(Event(founder_id=founder.id, type=EventType.BOUNCE,
                                            payload_ref=m.message_id, sent_message_id=cited,
                                            at=self._at(m.timestamp)))  # fmt: skip
                report.bounces += 1
                continue
            thread = m.in_reply_to if m.in_reply_to in by_msg else None
            founder = by_msg.get(thread or "") or by_email.get(sender)
            if founder is None or founder.id is None:
                report.unmatched += 1
                continue
            if m.message_id in self._seen(founder.id):
                report.skipped_seen += 1
                continue
            cls = classify_reply(f"{m.subject or ''}\n{m.preview}")
            if reply_policy(cls, self._cfg) == "stop":  # effect before the event (retry-safe)
                reason = (SuppressionReason.UNSUBSCRIBE if cls == "unsubscribe"
                          else SuppressionReason.NOT_INTERESTED)  # fmt: skip
                self._stop(founder, reason)
                report.suppressed += 1
            self._store.add_event(Event(founder_id=founder.id, type=EventType.REPLY,
                                        reply_class=cls, payload_ref=m.message_id,
                                        sent_message_id=thread,
                                        at=self._at(m.timestamp)))  # fmt: skip
            report.replies[cls] += 1
            log.info("reply_recorded", extra={"reply_class": cls})
        return report

    def report(self) -> dict[str, list[dict[str, Any]]]:
        """Rows grouped by company, role and copy_source (no names or emails)."""
        groups: dict[str, dict[str, dict[str, int]]] = {
            "company": defaultdict(lambda: defaultdict(int)),
            "role": defaultdict(lambda: defaultdict(int)),
            "copy_source": defaultdict(lambda: defaultdict(int)),
        }
        companies = {c.id: c.name for c in self._store.list_companies()}
        for d, f in self._sent():
            events = [e for e in self._store.list_events(f.id or "")
                      if d.sent_at and e.at >= d.sent_at]  # fmt: skip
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
