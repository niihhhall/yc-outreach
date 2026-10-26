"""CRM view rules (MARKEYE-85): what one pipeline event writes on the Attio list entry.

Pure: no I/O. Attio is a view only: nothing read from it ever drives contact.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Final

from outreach.domain.enums import Channel

CONTACTED: Final = "Contacted"
BOUNCED: Final = "Bounced"
REPLIED: Final = "Replied"
NOT_NOW_FOLLOW_UP: Final = timedelta(days=30)

# Reply class -> founder_outreach status (the option titles in Attio).
REPLY_STATUS: Final[dict[str, str]] = {
    "interested": "Interested",
    "referral": "Referral",
    "not_now": "Not now",
    "not_interested": "Not interested",
    "unsubscribe": "Unsubscribed",
    "auto_reply": REPLIED,
    "human": REPLIED,
}
# Options of the founder_outreach.reply_class select (checked against the workspace).
REPLY_CLASS_OPTIONS: Final = frozenset(REPLY_STATUS)
CHANNEL_OPTION: Final[dict[Channel, str]] = {
    Channel.EMAIL: "email",
    Channel.LI_NOTE: "linkedin",
    Channel.LI_DM: "linkedin",
    Channel.X_DM: "x",
}


@dataclass(frozen=True)
class CrmUpdate:
    status: str
    last_contacted: date | None = None
    next_follow_up: date | None = None
    last_channel: str | None = None
    reply_class: str | None = None

    def entry_values(self, *, sandbox: bool) -> dict[str, Any]:
        """Attio entry_values with only the fields this event sets."""
        out: dict[str, Any] = {"status": self.status}
        for name in ("last_contacted", "next_follow_up"):
            value = getattr(self, name)
            if value is not None:
                out[name] = value.isoformat()
        if self.last_channel is not None:
            out["last_channel"] = self.last_channel
        if self.reply_class is not None:
            out["reply_class"] = self.reply_class
        if sandbox:
            out["sandbox"] = True
        return out


def contacted_update(channel: Channel, at: datetime) -> CrmUpdate:
    return CrmUpdate(status=CONTACTED, last_contacted=at.date(),
                     last_channel=CHANNEL_OPTION[channel])  # fmt: skip


def reply_update(reply_class: str, at: datetime) -> CrmUpdate:
    follow_up = at.date() + NOT_NOW_FOLLOW_UP if reply_class == "not_now" else None
    known = reply_class if reply_class in REPLY_CLASS_OPTIONS else None  # Attio rejects others
    return CrmUpdate(status=REPLY_STATUS.get(reply_class, REPLIED), next_follow_up=follow_up,
                     reply_class=known)  # fmt: skip


def bounce_update() -> CrmUpdate:
    return CrmUpdate(status=BOUNCED)
