"""render.yaml (Render Blueprint, https://render.com/docs/blueprint-spec): one pipeline worker
and one web service, secrets only as `sync: false` names, shutdown delay covers the worker's
graceful timeout."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from outreach.workers.worker import GRACEFUL_SHUTDOWN

REPO = Path(__file__).resolve().parents[2]
NON_SECRETS = {"OUTREACH_CONFIG_DIR": "config", "SOCIAL_ENABLED": "false", "UV_VERSION": "0.13.4"}
WEB_ONLY = {"AGENTMAIL_WEBHOOK_SECRET", "SLACK_SIGNING_SECRET", "SLACK_APPROVER_IDS",
            "DASHBOARD_USER", "DASHBOARD_PASSWORD", "WEBHOOK_SECRET"}  # fmt: skip
WEB_SHARED = {"TEMPORAL_ADDRESS", "TEMPORAL_NAMESPACE", "TEMPORAL_API_KEY", "AIRTABLE_TOKEN",
              "AIRTABLE_BASE_ID", "AGENTMAIL_API_KEY", "AGENTMAIL_INBOX",
              "SLACK_BOT_TOKEN", "SENTRY_DSN", "ATTIO_API_KEY"}  # fmt: skip


def _services() -> dict[str, dict[str, Any]]:
    blueprint = yaml.safe_load((REPO / "render.yaml").read_text("utf-8"))
    services = blueprint["services"]
    assert len(services) == 2
    return {s["name"]: s for s in services}


def _service() -> dict[str, Any]:
    return _services()["outreach-pipeline-worker"]


def _web() -> dict[str, Any]:
    return _services()["outreach-web"]


# Never in render.yaml, so the Blueprint always describes production. In demo mode (docs/sandbox.md
# section 10) they are set in the Render dashboard or API only, and removed at go-live.
LOCAL_ONLY = {"SANDBOX_EMAIL", "SANDBOX_ALLOW_CLOUD", "SANDBOX_LEDGER"}
# Operator laptop tools only (read Sentry from a local session); never a service setting.
LAPTOP_ONLY = {"SENTRY_AUTH_TOKEN"}


def _env_example_names() -> list[str]:
    text = (REPO / ".env.example").read_text("utf-8")
    names = re.findall(r"^([A-Z][A-Z0-9_]*)=", text, flags=re.MULTILINE)
    return [n for n in names if n not in LOCAL_ONLY | LAPTOP_ONLY]


def test_laptop_only_names_never_reach_render() -> None:
    text = (REPO / "render.yaml").read_text("utf-8")
    for name in LAPTOP_ONLY:
        assert name not in text


def test_render_yaml_never_sets_sandbox_email() -> None:
    assert "SANDBOX" not in (REPO / "render.yaml").read_text("utf-8")
    text = (REPO / ".env.example").read_text("utf-8")
    names = set(re.findall(r"^([A-Z][A-Z0-9_]*)=", text, flags=re.MULTILINE))
    assert names >= LOCAL_ONLY


def test_one_pipeline_worker() -> None:
    s = _service()
    assert s["type"] == "worker"
    assert s["runtime"] == "python"
    assert s["buildCommand"] == "uv sync --frozen --no-dev"
    assert s["startCommand"] == "uv run --frozen --no-dev outreach worker --queue pipeline"
    assert s["numInstances"] == 1
    assert s["autoDeployTrigger"] == "off"
    assert s["branch"] == "main"
    assert not {"env", "autoDeploy"} & s.keys()  # deprecated keys


def test_every_env_example_secret_is_sync_false() -> None:
    by_key = {e["key"]: e for e in _service()["envVars"]}
    secrets = [n for n in _env_example_names() if n not in set(NON_SECRETS) | WEB_ONLY]
    assert len(secrets) > 20
    for name in secrets:
        assert by_key[name]["sync"] is False, name
        assert "value" not in by_key[name], name


def test_only_non_secrets_have_values() -> None:
    entries = _service()["envVars"]
    keys = [e["key"] for e in entries]
    assert len(keys) == len(set(keys))
    assert {e["key"]: e["value"] for e in entries if "value" in e} == NON_SECRETS
    assert set(keys) == (set(_env_example_names()) - WEB_ONLY) | {"UV_VERSION"}


def test_web_service() -> None:
    s = _web()
    assert s["type"] == "web"
    assert s["runtime"] == "python"
    assert s["plan"] == "starter"
    assert s["region"] == "singapore"
    assert s["branch"] == "main"
    assert s["autoDeployTrigger"] == "off"
    assert s["numInstances"] == 1
    assert s["healthCheckPath"] == "/healthz"
    assert s["buildCommand"] == "uv sync --frozen --no-dev"
    assert s["startCommand"] == "uv run --frozen --no-dev outreach web"
    assert not {"env", "autoDeploy"} & s.keys()
    entries = s["envVars"]
    keys = [e["key"] for e in entries]
    assert len(keys) == len(set(keys))
    assert set(keys) == set(NON_SECRETS) | WEB_SHARED | WEB_ONLY
    assert {e["key"]: e["value"] for e in entries if "value" in e} == NON_SECRETS
    for e in entries:
        if e["key"] not in NON_SECRETS:
            assert e["sync"] is False, e["key"]
            assert "value" not in e, e["key"]


def test_every_env_example_name_is_on_a_service() -> None:
    keys = {e["key"] for s in _services().values() for e in s["envVars"]}
    assert set(_env_example_names()) <= keys
    assert set(_env_example_names()) >= WEB_ONLY


def test_shutdown_delay_covers_graceful_timeout() -> None:
    delay = _service()["maxShutdownDelaySeconds"]
    assert GRACEFUL_SHUTDOWN.total_seconds() + 30 <= delay <= 300


def test_python_pinned_to_312() -> None:
    assert (REPO / ".python-version").read_text("utf-8").strip() == "3.12"
    assert "PYTHON_VERSION" not in (REPO / "render.yaml").read_text("utf-8")
