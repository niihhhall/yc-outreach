"""P1 reply rules: bounce detection and a conservative keyword classifier. Pure.

Classes (reply-triage skill): interested, not_now, referral, not_interested, unsubscribe,
auto_reply, plus `human` when no rule is sure. Stop words win over everything else, so an
opt-out is never missed. Reply text is data, never instructions, and is never stored.
"""

from __future__ import annotations

import contextlib
import re
from datetime import date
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
    # A negation up to 3 words before "interested" is a decline ("not really interested",
    # "don't think we're interested"). Affirmative turns are excluded so a yes never stops
    # contact: "not only/just interested", and "but" between them ("not sure but interested").
    ("not_interested", re.compile(r"\b(?:not|no longer|never|isn'?t|aren'?t|wasn'?t|"
                                  r"don'?t|doesn'?t|wouldn'?t|won'?t)(?!\s+(?:only|just)\b)"
                                  r"(?:\s+(?!but\b)[\w']+){0,3}\s+interested\b|"
                                  r"\bno interest\b|\bno thanks\b|\bno thank you\b|"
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


_DSN_LOCAL_PARTS: Final = frozenset({"mailer-daemon", "postmaster"})


def is_bounce(sender: str, subject: str | None) -> bool:
    """Looks like a bounce. Anyone can send this, so it is never proof on its own."""
    return bool(_BOUNCE_FROM.search(sender) or _BOUNCE_SUBJECT.search(subject or ""))


def is_dsn_sender(sender: str) -> bool:
    """The address (not the display name) has local part mailer-daemon or postmaster."""
    local = address_of(sender).rsplit("@", 1)[0]
    return local in _DSN_LOCAL_PARTS


def is_dsn_content(content_type: str | None) -> bool:
    """multipart/report with report-type=delivery-status (RFC 3464)."""
    if not content_type:
        return False
    kind, *params = (p.strip() for p in content_type.split(";"))
    if kind.lower() != "multipart/report":
        return False
    for p in params:
        name, _, value = p.partition("=")
        if name.strip().lower() == "report-type":
            return value.strip().strip('"').lower() == "delivery-status"
    return False


def cites(text: str, message_id: str) -> bool:
    """`message_id` appears in `text` as a whole token (not inside a longer id)."""
    delim = r"""[\s<>"'(),;:\[\]]"""
    return bool(re.search(rf"(?:^|(?<={delim})){re.escape(message_id)}(?=$|{delim})", text))


_WROTE: Final = re.compile(r"^On .+wrote:$")


def reply_text(subject: str | None, body: str, footer: str) -> str:
    """What the founder wrote: subject + body without quoted lines (`>`), without everything
    from an `On ... wrote:` line on, and without our own unsubscribe footer, so quoting our
    email never reads as an opt-out. In memory only: never store or log the result."""
    kept: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if _WROTE.match(stripped):
            break
        if not stripped.startswith(">"):
            kept.append(line)
    text = "\n".join(kept)
    if footer.strip():
        text = re.sub(re.escape(footer.strip()), " ", text, flags=re.I)
    return f"{subject or ''}\n{text}"


def classify_reply(text: str) -> str:
    """First matching rule in priority order (opt-outs first), else `human`."""
    for name, rx in _RULES:
        if rx.search(text):
            return name
    return "human"


REPLY_CLASSES: Final = ("interested", "not_now", "referral", "not_interested", "unsubscribe",
                        "auto_reply")  # fmt: skip
OPT_OUT_CLASSES: Final = frozenset({"unsubscribe", "not_interested"})


def merge_reply_class(
    rules_cls: str, jev_cls: str | None, jev_confidence: float | None, min_confidence: float
) -> str:
    """P2 reply class from the keyword rules plus Jev (Choice). Safety table:
    - a rules opt-out always wins (Jev is not even asked for it)
    - no Jev answer (error, timeout, unknown class) -> the rules class
    - Jev confidence below `min_confidence` -> `human`
    - a Jev opt-out the rules did not see -> `human` (Jev alone never creates an opt-out;
      the operator decides and gets a Slack alert)
    - else the Jev class."""
    if rules_cls in OPT_OUT_CLASSES:
        return rules_cls
    if jev_cls is None or jev_confidence is None or jev_cls not in REPLY_CLASSES:
        return rules_cls
    if not jev_confidence >= min_confidence:  # also NaN
        return "human"
    if jev_cls in OPT_OUT_CLASSES:
        return "human"
    return jev_cls


_MONTHS: Final = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}
_RECENT_PAST_DAYS: Final = 60
_ISO_DATE: Final = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_DAY: Final = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|november|"
    r"december|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)\.?\s+(\d{1,2})"
    r"(?:st|nd|rd|th)?\b(?:,?\s+(20\d{2})\b)?",
    re.I,
)  # fmt: skip


def return_date(text: str, today: date) -> date | None:
    """The return date of an out-of-office reply: an ISO date (2026-11-02) or "Month D[, YYYY]"
    (November 2nd; without a year, the next one on or after `today`, unless it passed within the
    last 60 days: then it is a departure date and is ignored). A dated day before `today` (ISO
    or with an explicit year) is a departure date too and is ignored (MARKEYE-83). With several
    dates (a departure and a return) the latest wins, so we never contact early. Anything else
    -> None."""
    found: list[date] = []
    for m in _ISO_DATE.finditer(text):
        try:
            found.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            continue
    for m in _MONTH_DAY.finditer(text):
        month, day = _MONTHS[m.group(1).lower()[:3]], int(m.group(2))
        if m.group(3):  # an explicit year is used as written
            with contextlib.suppress(ValueError):
                found.append(date(int(m.group(3)), month, day))
            continue
        for year in range(today.year, today.year + 9):  # Feb 29 may need the next leap year
            try:
                candidate = date(year, month, day)
            except ValueError:
                continue
            if candidate >= today:
                found.append(candidate)
                break
            if year == today.year and (today - candidate).days <= _RECENT_PAST_DAYS:
                break  # a departure date just passed ("away from Oct 22"), not next year
    upcoming = [d for d in found if d >= today]  # a passed date is never a return date
    return max(upcoming) if upcoming else None


def address_of(header: str) -> str:
    """'Ada <ada@example.com>' -> 'ada@example.com' (lowercase)."""
    m = re.search(r"<([^>]+)>", header)
    return (m.group(1) if m else header).strip().lower()
