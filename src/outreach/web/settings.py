"""Web service settings, read once at startup. Missing or malformed secrets fail fast with a
ConfigError naming the variables (never their values). No defaults for any credential."""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from typing import Final

from pydantic import SecretStr

from outreach.config import EnvSettings
from outreach.errors import ConfigError
from outreach.workers.client import TEMPORAL_ENV, required_temporal_env

WEB_SECRETS: Final = (
    "AGENTMAIL_WEBHOOK_SECRET", "SLACK_SIGNING_SECRET", "SLACK_APPROVER_IDS", "WEBHOOK_SECRET",
    "DASHBOARD_USER", "DASHBOARD_PASSWORD", "AGENTMAIL_API_KEY", "AGENTMAIL_INBOX",
)  # fmt: skip
WEB_ENV: Final = (*WEB_SECRETS, *TEMPORAL_ENV)  # a local Temporal address needs fewer
# Request body limits in bytes (AgentMail payloads carry the HTML of a mail).
BODY_LIMITS: Final = {"agentmail": 262_144, "slack": 65_536, "contextdev": 65_536}
SIGNATURE_TOLERANCE: Final = 300  # seconds, both directions (Svix, Slack and Context.dev)
SIGNAL_TIMEOUT: Final = 5.0  # seconds for one Temporal signal (AgentMail retries on 5xx)
SLACK_SIGNAL_TIMEOUT: Final = 2.5  # Slack wants an answer within 3 s
MIN_SECRET_LEN: Final = 16
SVIX_PREFIX: Final = "whsec_"
_SLACK_USER = re.compile(r"^[UW][A-Z0-9]{2,}$")


def decode_svix_secret(secret: str) -> bytes:
    """`whsec_<base64>` -> HMAC key bytes. ValueError when malformed."""
    if not secret.startswith(SVIX_PREFIX):
        raise ValueError("not a whsec_ secret")
    try:
        key = base64.b64decode(secret[len(SVIX_PREFIX) :], validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("whsec_ secret is not base64") from None
    if not key:
        raise ValueError("empty whsec_ secret")
    return key


@dataclass(frozen=True, repr=False)
class WebSettings:
    agentmail_key: SecretStr  # base64 of the decoded Svix key (kept as text for SecretStr)
    slack_secret: SecretStr
    contextdev_secret: SecretStr
    approver_ids: frozenset[str]
    dashboard_user: SecretStr
    dashboard_password: SecretStr
    inbox: str  # AGENTMAIL_INBOX, lowercase
    slack_bot_token: SecretStr | None = None  # optional: the Reject form needs it

    @property
    def agentmail_key_bytes(self) -> bytes:
        return base64.b64decode(self.agentmail_key.get_secret_value())

    def __repr__(self) -> str:
        return f"WebSettings(inbox={self.inbox!r}, approvers={len(self.approver_ids)})"

    __str__ = __repr__

    @classmethod
    def from_env(cls, env: EnvSettings) -> WebSettings:
        env.require(*WEB_SECRETS, *required_temporal_env(env))
        bad: list[str] = []
        raw_svix = env.value("AGENTMAIL_WEBHOOK_SECRET") or ""
        try:
            key = decode_svix_secret(raw_svix.strip())
        except ValueError:
            bad.append("AGENTMAIL_WEBHOOK_SECRET (must be whsec_ followed by base64)")
            key = b""
        for name in ("SLACK_SIGNING_SECRET", "WEBHOOK_SECRET", "DASHBOARD_PASSWORD"):
            if len((env.value(name) or "").strip()) < MIN_SECRET_LEN:
                bad.append(f"{name} (at least {MIN_SECRET_LEN} characters)")
        ids = frozenset(i.strip() for i in (env.value("SLACK_APPROVER_IDS") or "").split(",")
                        if i.strip())  # fmt: skip
        if not ids or not all(_SLACK_USER.match(i) for i in ids):
            bad.append("SLACK_APPROVER_IDS (comma list of Slack member ids, U... or W...)")
        inbox = (env.value("AGENTMAIL_INBOX") or "").strip().lower()
        if "@" not in inbox:
            bad.append("AGENTMAIL_INBOX (the inbox address)")
        if bad:
            raise ConfigError("invalid environment variables: " + "; ".join(bad))
        return cls(
            agentmail_key=SecretStr(base64.b64encode(key).decode("ascii")),
            slack_secret=SecretStr((env.value("SLACK_SIGNING_SECRET") or "").strip()),
            contextdev_secret=SecretStr((env.value("WEBHOOK_SECRET") or "").strip()),
            approver_ids=ids,
            dashboard_user=SecretStr(env.value("DASHBOARD_USER") or ""),
            dashboard_password=SecretStr(env.value("DASHBOARD_PASSWORD") or ""),
            inbox=inbox,
            slack_bot_token=SecretStr(token) if (token := env.value("SLACK_BOT_TOKEN")) else None,
        )
