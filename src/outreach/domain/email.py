"""Pure email-waterfall rules: name patterns, published-address matching, confidence table.

See .kiro/skills/email-waterfall/SKILL.md. No I/O here.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from typing import Final

from outreach.domain.enums import Confidence, EmailSource, EmailStatus

GENERIC_LOCALS: Final = frozenset(
    {
        "hello", "hi", "hey", "info", "contact", "support", "help", "team", "founders",
        "founder", "sales", "press", "media", "careers", "jobs", "hr", "admin", "office",
        "privacy", "legal", "security", "billing", "accounts", "noreply", "no-reply",
        "partners", "partnerships", "marketing", "ops", "general", "mail", "inquiries",
    }
)  # fmt: skip

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# "ada [at] example [dot] com", "ada(at)example.com"
_OBFUSCATED = re.compile(
    r"([A-Za-z0-9._%+-]+)\s*[\[\(\{]\s*at\s*[\]\)\}]\s*"
    r"([A-Za-z0-9-]+(?:(?:\.|\s*[\[\(\{]\s*dot\s*[\]\)\}]\s*)[A-Za-z0-9-]+)+)",
    re.IGNORECASE,
)


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def name_parts(full_name: str) -> tuple[str, str] | None:
    """(first, last) as lowercase ascii letters; None if the name has < 2 usable parts."""
    tokens = [re.sub(r"[^a-z]", "", t) for t in _ascii(full_name).lower().split()]
    tokens = [t for t in tokens if t]
    if len(tokens) < 2:
        return None
    return tokens[0], tokens[-1]


PATTERNS: Final[dict[str, Callable[[str, str], str]]] = {
    "first": lambda f, last: f,
    "first.last": lambda f, last: f"{f}.{last}",
    "firstlast": lambda f, last: f"{f}{last}",
    "flast": lambda f, last: f"{f[0]}{last}",
    "f.last": lambda f, last: f"{f[0]}.{last}",
    "first_last": lambda f, last: f"{f}_{last}",
    "firstl": lambda f, last: f"{f}{last[0]}",
    "last": lambda f, last: last,
}


def pattern_of(local: str, full_name: str) -> str | None:
    """Which name pattern produces `local` for this person (most specific first)."""
    parts = name_parts(full_name)
    if parts is None:
        return None
    local = local.lower()
    for name in ("first.last", "first_last", "firstlast", "f.last", "flast", "firstl",
                 "first", "last"):  # fmt: skip
        if PATTERNS[name](*parts) == local:
            return name
    return None


# Most common formats for small companies first (Prospeo, 5M companies: 1-10 staff -> first@).
GUESS_PATTERNS: Final = ("first", "first.last", "flast")


def apply_pattern(pattern: str, full_name: str, domain: str) -> str | None:
    parts = name_parts(full_name)
    if parts is None or pattern not in PATTERNS:
        return None
    return f"{PATTERNS[pattern](*parts)}@{domain}"


def domain_of(website: str | None) -> str | None:
    """Registrable-ish host of the company website: lowercase, no www, no port."""
    if not website:
        return None
    host = re.sub(r"^[a-z]+://", "", website.strip().lower()).split("/")[0].split(":")[0]
    host = host.removeprefix("www.")
    return host if "." in host else None


def find_emails(text: str, domain: str) -> set[str]:
    """Addresses on `domain` (or its subdomains) in page text, incl. simple [at]/[dot] forms."""
    found = {m.lower().rstrip(".") for m in _EMAIL.findall(text)}
    for local, host in _OBFUSCATED.findall(text):
        host = re.sub(r"\s*(?:[\[\(\{]\s*dot\s*[\]\)\}]|\.)\s*", ".", host, flags=re.IGNORECASE)
        found.add(f"{local}@{host}".lower())
    return {e for e in found if e.split("@", 1)[1] == domain or e.endswith("." + domain)}


def match_published(emails: Iterable[str], full_name: str) -> str | None:
    """A published address that clearly belongs to this person (by name pattern)."""
    for email in sorted(emails):
        local = email.split("@", 1)[0]
        if local in GENERIC_LOCALS:
            continue
        if pattern_of(local, full_name) in ("first.last", "first_last", "firstlast", "f.last",
                                            "flast", "first", "firstl"):  # fmt: skip
            return email
    return None


_TABLE: Final[dict[tuple[EmailSource, EmailStatus], Confidence]] = {
    (EmailSource.PUBLISHED, EmailStatus.VALID): Confidence.CONFIRMED,
    (EmailSource.PUBLISHED, EmailStatus.CATCH_ALL): Confidence.CONFIRMED,
    (EmailSource.PUBLISHED, EmailStatus.UNKNOWN): Confidence.CONFIRMED,
    (EmailSource.PATTERN, EmailStatus.VALID): Confidence.HIGH,
    (EmailSource.PATTERN, EmailStatus.CATCH_ALL): Confidence.HIGH,
    (EmailSource.PATTERN, EmailStatus.UNKNOWN): Confidence.LOW,
    (EmailSource.FINDER, EmailStatus.VALID): Confidence.MEDIUM,
    (EmailSource.FINDER, EmailStatus.CATCH_ALL): Confidence.MEDIUM,
    (EmailSource.FINDER, EmailStatus.UNKNOWN): Confidence.LOW,
    # Operator decision 2026-10-22: a guess the verifier proves `valid` on a domain that
    # is NOT catch-all counts as medium. The waterfall only accepts guesses that are valid.
    (EmailSource.GUESS, EmailStatus.VALID): Confidence.MEDIUM,
    (EmailSource.GUESS, EmailStatus.CATCH_ALL): Confidence.LOW,
    (EmailSource.GUESS, EmailStatus.UNKNOWN): Confidence.LOW,
}


def mask_email(email: str | None) -> str:
    """`ada@example.com` -> `a***@example.com` (one-char local part -> `*@example.com`);
    missing or not an address -> `-`. For display: the full address is never shown."""
    if not email:
        return "-"
    local, sep, domain = email.strip().partition("@")
    if not sep or not local or not domain or "@" in domain:
        return "-"
    return ("*" if len(local) == 1 else local[0] + "***") + "@" + domain.lower()


def confidence_for(source: EmailSource, status: EmailStatus) -> Confidence | None:
    """email-waterfall confidence table; None = drop (invalid)."""
    if status is EmailStatus.INVALID:
        return None
    return _TABLE[(source, status)]
