"""Sandbox mode rules (pure): the sandbox address, subject and body markers, ledger names.

Sandbox mode (env SANDBOX_EMAIL) sends every email to one test inbox and records every
Store write in a ledger so `outreach sandbox cleanup` can undo it (docs/sandbox.md).
"""

from __future__ import annotations

import re
from typing import Final

from outreach.domain.text import sanitize_dashes

SANDBOX_PREFIX: Final = "[SANDBOX] "
DEFAULT_SANDBOX_POSTAL: Final = "Sandbox test, not a real send"
LEDGER_KEY: Final = "sandbox-ledger"  # StateStore key: .state/sandbox-ledger.json
LEDGER_TABLES: Final = ("companies", "founders", "drafts", "events", "suppressions", "runs")
UPDATABLE_TABLES: Final = ("companies", "founders", "drafts")
MAX_ADDRESS: Final = 254
_ADDRESS = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+")
_SPACES = re.compile(r"\s+")


def parse_sandbox_email(raw: str | None) -> str | None:
    """None (sandbox OFF) when unset or blank, else ONE plain lowercase address.
    Anything else (display name, list, spaces, no domain dot) raises ValueError; the
    message never echoes the value."""
    if raw is None or not raw.strip():
        return None
    value = raw.strip().lower()
    if len(value) > MAX_ADDRESS or not _ADDRESS.fullmatch(value):
        raise ValueError("SANDBOX_EMAIL must be one plain email address")
    return value


def prefixed_subject(subject: str) -> str:
    """`[SANDBOX] <subject>`, never prefixed twice."""
    if subject.startswith(SANDBOX_PREFIX):
        return subject
    return SANDBOX_PREFIX + subject


def intent_line(founder_id: str | None, name: str | None) -> str:
    """First body line of a sandbox email: who it was meant for (record id and name, never
    an email address). Dash free."""
    if not founder_id:
        return "SANDBOX: intended recipient not given. Sent to the sandbox inbox only."
    shown = _SPACES.sub(" ", name or "").strip()[:200]
    if "@" in shown:  # a name never carries an address into the mail
        shown = ""
    who = f"founder record {founder_id}" + (f" ({shown})" if shown else "")
    return sanitize_dashes(f"SANDBOX: intended for {who}. Sent to the sandbox inbox only.")
