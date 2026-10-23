"""render.yaml (Render Blueprint, https://render.com/docs/blueprint-spec): one pipeline worker,
secrets only as `sync: false` names, shutdown delay covers the worker's graceful timeout."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from outreach.workers.worker import GRACEFUL_SHUTDOWN

REPO = Path(__file__).resolve().parents[2]
NON_SECRETS = {"OUTREACH_CONFIG_DIR": "config", "SOCIAL_ENABLED": "false", "UV_VERSION": "0.13.4"}


def _service() -> dict[str, Any]:
    blueprint = yaml.safe_load((REPO / "render.yaml").read_text("utf-8"))
    (service,) = blueprint["services"]
    assert isinstance(service, dict)
    return service


def _env_example_names() -> list[str]:
    text = (REPO / ".env.example").read_text("utf-8")
    return re.findall(r"^([A-Z][A-Z0-9_]*)=", text, flags=re.MULTILINE)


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
    secrets = [n for n in _env_example_names() if n not in NON_SECRETS]
    assert len(secrets) > 20
    for name in secrets:
        assert by_key[name]["sync"] is False, name
        assert "value" not in by_key[name], name


def test_only_non_secrets_have_values() -> None:
    entries = _service()["envVars"]
    keys = [e["key"] for e in entries]
    assert len(keys) == len(set(keys))
    assert {e["key"]: e["value"] for e in entries if "value" in e} == NON_SECRETS
    assert set(keys) == set(_env_example_names()) | {"UV_VERSION"}


def test_shutdown_delay_covers_graceful_timeout() -> None:
    delay = _service()["maxShutdownDelaySeconds"]
    assert GRACEFUL_SHUTDOWN.total_seconds() + 30 <= delay <= 300


def test_python_pinned_to_312() -> None:
    assert (REPO / ".python-version").read_text("utf-8").strip() == "3.12"
    assert "PYTHON_VERSION" not in (REPO / "render.yaml").read_text("utf-8")
