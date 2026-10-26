"""Sentry (MARKEYE-91): off without a DSN; on, it never ships founder data or request detail."""

from __future__ import annotations

from typing import Any

import pytest

from outreach.config import EnvSettings
from outreach.services import sentry as sentry_mod
from outreach.services.sentry import EMAIL_MASK, init_sentry, scrub_event
from tests.unit.test_temporal_contract import env_with

DSN = "https://key@o1.ingest.us.sentry.io/2"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(sentry_mod.sentry_sdk, "init", lambda **kw: seen.append(kw))
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    return seen


def test_off_without_dsn(monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]) -> None:
    assert init_sentry(env_with(monkeypatch), "worker") is False
    assert calls == []


def test_on_with_safe_options(monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]) -> None:
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abc123")
    env: EnvSettings = env_with(monkeypatch, SENTRY_DSN=DSN)
    assert init_sentry(env, "web") is True
    [kw] = calls
    assert kw["dsn"] == DSN
    assert kw["send_default_pii"] is False
    assert kw["include_local_variables"] is False
    assert kw["max_breadcrumbs"] == 0
    assert kw["max_request_body_size"] == "never"
    assert kw["traces_sample_rate"] == 0.0
    assert kw["environment"] == "production"
    assert kw["release"] == "abc123"
    assert kw["server_name"] == "outreach-web"
    assert kw["before_send"] is scrub_event
    log_integration = [i for i in kw["integrations"] if type(i).__name__ == "LoggingIntegration"]
    assert len(log_integration) == 1


def test_demo_mode_is_its_own_environment(
    monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]
) -> None:
    env = env_with(monkeypatch, SENTRY_DSN=DSN, SANDBOX_EMAIL="op@example.com")
    init_sentry(env, "worker")
    assert calls[0]["environment"] == "demo"


def test_scrub_keeps_only_safe_parts() -> None:
    event: dict[str, Any] = {
        "message": "failed for ada@example.com",
        "user": {"email": "ada@example.com"},
        "extra": {"body": "Hi Ada"},
        "breadcrumbs": {"values": [{"message": "x"}]},
        "request": {
            "method": "POST",
            "url": "https://h/webhooks/slack?token=1",
            "headers": {"Authorization": "x"},
            "data": "payload=1",
            "cookies": "c",
            "query_string": "token=1",
        },
        "exception": {
            "values": [
                {
                    "type": "VendorError",
                    "value": "agentmail error (status=400): bad to ada@example.com",
                    "stacktrace": {
                        "frames": [
                            {
                                "function": "f",
                                "vars": {"body": "Hi Ada"},
                                "context_line": "x = 'ada@example.com'",
                            }
                        ]
                    },
                }
            ]
        },
    }
    out = scrub_event(event, {})  # type: ignore[arg-type]
    assert out is not None
    assert "user" not in out
    assert "extra" not in out
    assert "breadcrumbs" not in out
    assert out["request"] == {"method": "POST", "url": "https://h/webhooks/slack"}
    exc = out["exception"]["values"][0]
    assert exc["type"] == "VendorError"
    assert exc["value"] == f"agentmail error (status=400): bad to {EMAIL_MASK}"
    frame = exc["stacktrace"]["frames"][0]
    assert "vars" not in frame
    assert EMAIL_MASK in frame["context_line"]
    assert out["message"] == f"failed for {EMAIL_MASK}"
    assert "ada@example.com" not in repr(out)
    assert "Hi Ada" not in repr(out)


def test_scrub_drops_credentials_in_the_request_url() -> None:
    """Alex P2 on PR 28: user:password@ in a URL never reaches Sentry."""
    event = {
        "request": {"method": "GET", "url": "https://user:secret@h.example:8443/dashboard?x=1"}
    }
    out = scrub_event(event, {})  # type: ignore[arg-type]
    assert out == {"request": {"method": "GET", "url": "https://h.example:8443/dashboard"}}


def test_scrub_leaves_a_logentry_without_message_alone() -> None:
    """Alex P2 on PR 28: never write message=None into a logentry that had none."""
    out = scrub_event({"logentry": {"formatted": "x", "params": ["ada@example.com"]}}, {})  # type: ignore[arg-type]
    assert out == {"logentry": {"formatted": "x"}}


def test_scrub_masks_formatted_logentry() -> None:
    out = scrub_event({"logentry": {"message": "to %s", "formatted": "to ada@example.com"}}, {})  # type: ignore[arg-type]
    assert out == {"logentry": {"message": "to %s", "formatted": f"to {EMAIL_MASK}"}}


def test_scrub_masks_dotless_emails() -> None:
    """Same gap Alex found in runs.py on PR 29: user@localhost is masked too."""
    out = scrub_event({"message": "to root@localhost"}, {})  # type: ignore[arg-type]
    assert out == {"message": f"to {EMAIL_MASK}"}


def test_scrub_survives_odd_shapes() -> None:
    assert scrub_event({}, {}) == {}
    assert scrub_event({"exception": {"values": None}, "request": None}, {}) is not None
