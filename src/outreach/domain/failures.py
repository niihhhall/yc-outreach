"""Failure alerts (MARKEYE-91): which alert kinds are failures, and the text they carry.

Pure: no I/O. The text has ids, the step, error class names, one fix line per known class
(the same lines as docs/troubleshooting.md) and a link to the Temporal run. Never founder
names, emails or message bodies: the detail it is given is already ids and codes only.
"""

from __future__ import annotations

import re
from typing import Final

FAILURE_KINDS: Final = frozenset({"stage_failed", "send_stopped"})
GUIDE: Final = "docs/troubleshooting.md"
TEMPORAL_UI: Final = "https://cloud.temporal.io/namespaces/{ns}/workflows/{wid}"

# Error class (ApplicationError.type or exception class name) -> one fix line.
FIX_HINTS: Final[dict[str, str]] = {
    "AuthError": "a vendor key was refused (401 or 403): check the key on Render, rotate it "
    "if needed, redeploy, then start a fresh sequence.",
    "ConfigError": "a setting or env name is missing or wrong: run `outreach check-config` "
    "locally and compare the Render env names with render.yaml.",
    "VendorError": "a vendor call failed after retries (429, 5xx or timeout): check the "
    "vendor status and daily quota, then start a fresh sequence.",
    "LLMParseError": "the model answer did not parse twice: the item is in the human queue; "
    "retry later or fix the draft by hand in Airtable.",
    "GuardrailError": "a guardrail blocked the action (cap, suppression, domain): read the "
    "reason codes; it is working as designed unless a code is wrong.",
    "CheckpointError": "LinkedIn or X showed a security page: all social tasks stopped; log "
    "in by hand, clear it, and never retry automatically.",
    "LockHeldError": "another send run holds the lock: wait for it; if no run is active, "
    "remove the stale lock file on the worker.",
    "StateError": "a local state file could not be read or written: check the worker disk "
    "and restart the worker.",
    "NotFoundError": "a record is missing in Airtable (deleted or renamed): check the "
    "company and founder rows, then start a fresh sequence.",
    "StageFailed": "a pipeline stage failed after retries: open the Temporal link for the "
    "cause, fix it, then start a fresh sequence (finished stages are skipped).",
    "SendStopped": "the send stage stopped: read the blocked reason codes; fix the cause "
    "(approval, gate, caps, sender) and start a fresh sequence.",
    "ReviewPostFailed": "the revised draft was saved but not posted to Slack: check "
    "SLACK_BOT_TOKEN and the channel, then press Retry redraft.",
    "TimeoutError": "a step ran past its time limit: check the vendor and worker logs at "
    "that time, then start a fresh sequence.",
}

_WORD = re.compile(r"[A-Za-z]+")


def error_classes(detail: str) -> list[str]:
    """Known error class names in `detail`, first seen first, no duplicates."""
    seen: list[str] = []
    for word in _WORD.findall(detail):
        if word in FIX_HINTS and word not in seen:
            seen.append(word)
    return seen


def temporal_link(workflow_id: str | None, namespace: str | None) -> str | None:
    if not workflow_id or not namespace:
        return None
    return TEMPORAL_UI.format(ns=namespace, wid=workflow_id)


def failure_text(
    kind: str,
    company_id: str,
    founder_id: str | None,
    detail: str,
    workflow_id: str | None,
    namespace: str | None,
) -> str:
    """One Slack message: header line, a fix line per known class, the guide, the link."""
    head = [f"[{kind}] company {company_id}"]
    if founder_id:
        head.append(f"founder {founder_id}")
    if detail:
        head.append(detail)
    lines = [" | ".join(head)]
    lines += [f"Fix ({name}): {FIX_HINTS[name]}" for name in error_classes(detail)]
    lines.append(f"Guide: {GUIDE}")
    link = temporal_link(workflow_id, namespace)
    if link:
        lines.append(f"Temporal: {link}")
    return "\n".join(lines)
