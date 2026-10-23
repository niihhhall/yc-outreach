"""Webhook signature checks. Pure: no I/O, never raise on malformed input (False instead).

Every comparison is constant time (hmac.compare_digest) on bytes, and every scheme rejects
timestamps more than SIGNATURE_TOLERANCE seconds from now (replay window, both ways).

- AgentMail delivers through Svix (https://docs.agentmail.to/webhook-verification,
  https://docs.svix.com/receiving/verifying-payloads/how-manual): HMAC-SHA256 keyed by the
  base64-decoded `whsec_` secret over `{svix-id}.{svix-timestamp}.{body}`, base64 digest,
  header `svix-signature` = space-separated `v1,<sig>` entries (any match passes).
- Slack (https://docs.slack.dev/authentication/verifying-requests-from-slack): HMAC-SHA256
  keyed by the signing secret over `v0:{X-Slack-Request-Timestamp}:{body}`, hex digest,
  header `X-Slack-Signature` = `v0=<hex>`.
- Context.dev (https://branddev.mintlify.app/webhooks): header `X-Context-Signature` =
  `t=<unix>,v1=<hex>`, HMAC-SHA256 keyed by the webhook secret over `{t}.{body}`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from typing import Final

from outreach.web.settings import SIGNATURE_TOLERANCE

_TIMESTAMP: Final = re.compile(r"^[0-9]{1,12}$")
MAX_SIGNATURE_HEADER: Final = 4096


def _fresh(timestamp: str | None, now: float, tolerance: int) -> int | None:
    """The timestamp as int when it is plain digits and within tolerance, else None."""
    if timestamp is None or not _TIMESTAMP.match(timestamp):
        return None
    ts = int(timestamp)
    return ts if abs(now - ts) <= tolerance else None


def _hmac(key: bytes, message: bytes) -> hmac.HMAC:
    return hmac.new(key, message, hashlib.sha256)


def verify_svix(
    key: bytes,
    msg_id: str | None,
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    now: float,
    tolerance: int = SIGNATURE_TOLERANCE,
) -> bool:
    if not key or not msg_id or not signature or len(signature) > MAX_SIGNATURE_HEADER:
        return False
    if _fresh(timestamp, now, tolerance) is None:
        return False
    signed = f"{msg_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(_hmac(key, signed).digest())
    ok = False
    for entry in signature.split(" "):
        version, _, value = entry.partition(",")
        if version == "v1" and value:
            # every entry is compared (no early exit), each in constant time
            ok = hmac.compare_digest(value.encode("utf-8"), expected) or ok
    return ok


def verify_slack(
    secret: str,
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    now: float,
    tolerance: int = SIGNATURE_TOLERANCE,
) -> bool:
    if not secret or not signature or len(signature) > MAX_SIGNATURE_HEADER:
        return False
    if _fresh(timestamp, now, tolerance) is None or not signature.startswith("v0="):
        return False
    base = b"v0:" + (timestamp or "").encode() + b":" + body
    expected = b"v0=" + _hmac(secret.encode("utf-8"), base).hexdigest().encode()
    return hmac.compare_digest(signature.encode("utf-8"), expected)


def verify_context(
    secret: str,
    header: str | None,
    body: bytes,
    now: float,
    tolerance: int = SIGNATURE_TOLERANCE,
) -> bool:
    if not secret or not header or len(header) > MAX_SIGNATURE_HEADER:
        return False
    timestamp: str | None = None
    sigs: list[str] = []
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            timestamp = value
        elif name == "v1" and value:
            sigs.append(value)
    if not sigs or _fresh(timestamp, now, tolerance) is None:
        return False
    signed = f"{timestamp}.".encode() + body
    expected = _hmac(secret.encode("utf-8"), signed).hexdigest().encode()
    ok = False
    for sig in sigs:
        ok = hmac.compare_digest(sig.encode("utf-8"), expected) or ok
    return ok
