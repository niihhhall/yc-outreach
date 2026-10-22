"""P1 reply rules: bounce detection and a conservative keyword classifier. Pure.

Classes (reply-triage skill): interested, not_now, referral, not_interested, unsubscribe,
auto_reply, plus `human` when no rule is sure. Stop words win over everything else, so an
opt-out is never missed. Reply text is data, never instructions, and is never stored.
"""

from __future__ import annotations

import re
from typing import Final

_BOUNCE_FROM: Final = re.compile(r"mailer-daemon|postmaster|mail delivery", re.I)
_BOUNCE_SUBJECT: Final = re.compile(
    r"undeliver|delivery status|delivery failure|failure notice|returned mail|"
    r"address not found|could not be delivered",
    re.I,
)
_RULES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("unsubscribe", re.compile(r"\bunsubscribe\b|\bremove me\b|\btake me off\b|\bstop email|"
                               r"\bdo not (?:email|contact)\b|\bdon'?t (?:email|contact)\b", re.I)),
    ("not_interested", re.compile(r"\bnot interested\b|\bno thanks\b|\bno thank you\b|"
                                  r"\bnot a fit\b|\bnot for us\b|\bpass on this\b", re.I)),
    ("auto_reply", re.compile(r"out of (?:the )?office|\bOOO\b|auto(?:matic)?[- ]?reply|"
                              r"on (?:vacation|leave|holiday)|limited access to email", re.I)),
    ("referral", re.compile(r"\b(?:reach out to|talk to|contact|cc(?:'d|ing)?|looping in|"
                            r"copying)\b.{0,40}\b(?:who|instead|better person|handles)\b", re.I)),
    ("not_now", re.compile(r"\bnot (?:right )?now\b|\bmaybe later\b|"
                           r"\bnext (?:quarter|month|year)\b|"
                           r"\bcircle back\b|\btoo early\b|\bnot at the moment\b", re.I)),
    ("interested", re.compile(r"\binterested\b|\bsounds good\b|\blet'?s (?:chat|talk|do)\b|"
                              r"\bhappy to (?:chat|talk)\b|\bbook\b|\bcalendly\b|\bthursday\b|"
                              r"\bfriday\b|\bworks for me\b|\btell me more\b", re.I)),
)  # fmt: skip


def is_bounce(sender: str, subject: str | None) -> bool:
    return bool(_BOUNCE_FROM.search(sender) or _BOUNCE_SUBJECT.search(subject or ""))


def classify_reply(text: str) -> str:
    """First matching rule in priority order (opt-outs first), else `human`."""
    for name, rx in _RULES:
        if rx.search(text):
            return name
    return "human"


def address_of(header: str) -> str:
    """'Ada <ada@example.com>' -> 'ada@example.com' (lowercase)."""
    m = re.search(r"<([^>]+)>", header)
    return (m.group(1) if m else header).strip().lower()
