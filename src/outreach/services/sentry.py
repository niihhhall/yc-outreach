"""Sentry error tracker (MARKEYE-91, https://docs.sentry.io/platforms/python/).

Off unless SENTRY_DSN is set. It catches crashes the pipeline does not handle (worker and web
processes); handled stage failures already reach Slack as failure alerts. Founder data never
leaves: no default PII, no local variables, no breadcrumbs, no request bodies, log records are
not sent, and `scrub_event` keeps only the request method and path and masks any email
address left in a message, an exception value or a source line.
"""

from __future__ import annotations

import os
import re
from typing import Any, Final, cast
from urllib.parse import urlsplit, urlunsplit

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.types import Event, Hint

from outreach.config import EnvSettings
from outreach.sandbox.policy import sandbox_target

EMAIL_MASK: Final = "[email]"
_EMAIL = re.compile(r"[\w.+%-]+@[\w-]+(?:\.[\w-]+)*")  # dotless domains too
_DROP: Final = ("user", "extra", "breadcrumbs")
_FRAME_TEXT: Final = ("context_line", "pre_context", "post_context")


def _mask(value: Any) -> Any:
    if isinstance(value, str):
        return _EMAIL.sub(EMAIL_MASK, value)
    if isinstance(value, list):
        return [_mask(v) for v in value]
    return value


def _path_only(url: Any) -> Any:
    if not isinstance(url, str):
        return url
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host  # no user:password@
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def scrub_event(raw: Event, _hint: Hint) -> Event | None:
    """before_send: drop anything that could carry founder data or secrets."""
    _scrub(cast("dict[str, Any]", raw))
    return raw


def _scrub(event: dict[str, Any]) -> None:
    for key in _DROP:
        event.pop(key, None)
    request = event.get("request")
    if isinstance(request, dict):
        event["request"] = {k: v for k, v in (("method", request.get("method")),
                                              ("url", _path_only(request.get("url"))))
                            if v is not None}  # fmt: skip
    if "message" in event:
        event["message"] = _mask(event["message"])
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        logentry.pop("params", None)
        for key in ("message", "formatted"):
            if key in logentry:
                logentry[key] = _mask(logentry[key])
    values = (event.get("exception") or {}).get("values") or []
    for exc in values if isinstance(values, list) else []:
        if not isinstance(exc, dict):
            continue
        exc["value"] = _mask(exc.get("value"))
        frames = (exc.get("stacktrace") or {}).get("frames") or []
        for frame in frames if isinstance(frames, list) else []:
            if isinstance(frame, dict):
                frame.pop("vars", None)
                for key in _FRAME_TEXT:
                    if key in frame:
                        frame[key] = _mask(frame[key])


def init_sentry(env: EnvSettings, service: str) -> bool:
    """Start Sentry for `service` (worker or web). Returns False when SENTRY_DSN is unset."""
    dsn = env.value("SENTRY_DSN")
    if dsn is None:
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment="demo" if sandbox_target(env) is not None else "production",
        release=os.environ.get("RENDER_GIT_COMMIT") or None,
        server_name=f"outreach-{service}",
        send_default_pii=False,
        include_local_variables=False,
        max_breadcrumbs=0,
        max_request_body_size="never",
        traces_sample_rate=0.0,
        # Log records are never sent: our logs are JSON on stdout (Render keeps them).
        integrations=[LoggingIntegration(level=None, event_level=None)],
        before_send=scrub_event,
    )
    return True
