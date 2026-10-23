"""workers/preflight.py: the worker fails fast, naming every missing env var (never values)."""

from __future__ import annotations

from pathlib import Path

import pytest

from outreach.config import EnvSettings, load_config
from outreach.errors import ConfigError
from outreach.workers.preflight import check_worker_env, required_worker_env
from tests.conftest import REPO_CONFIG, edit_yaml

TEMPORAL = ("TEMPORAL_ADDRESS", "TEMPORAL_NAMESPACE", "TEMPORAL_API_KEY")
FAKE_KEY = "tmprl-fake-key"


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **values: str) -> EnvSettings:
    for name in EnvSettings.model_fields:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env file
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    return EnvSettings()


def test_pipeline_requires_temporal_and_provider_keys() -> None:
    assert required_worker_env("pipeline", load_config(REPO_CONFIG)) == (
        *TEMPORAL,
        "AIRTABLE_TOKEN",
        "AIRTABLE_BASE_ID",
        "FIREWORKS_API_KEY",
        "REOON_API_KEY",
        "AGENTMAIL_API_KEY",
        "AGENTMAIL_INBOX",
    )


def test_ai_gateway_requires_cf_token_not_fireworks(config_dir: Path) -> None:
    edit_yaml(config_dir / "settings.yaml", **{"providers.llm": "ai_gateway"})
    names = required_worker_env("pipeline", load_config(config_dir))
    assert "CF_AIG_TOKEN" in names
    assert "FIREWORKS_API_KEY" not in names


def test_memory_store_skips_airtable(config_dir: Path) -> None:
    edit_yaml(config_dir / "settings.yaml", **{"providers.store": "memory"})
    names = required_worker_env("pipeline", load_config(config_dir))
    assert not [n for n in names if n.startswith("AIRTABLE_")]


def test_social_queue_requires_only_temporal() -> None:
    assert required_worker_env("social", load_config(REPO_CONFIG)) == TEMPORAL


def test_unknown_queue_raises() -> None:
    with pytest.raises(ValueError, match="unknown queue"):
        required_worker_env("bogus", load_config(REPO_CONFIG))


def test_check_worker_env_names_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _env(monkeypatch, tmp_path, TEMPORAL_API_KEY=FAKE_KEY)
    with pytest.raises(ConfigError) as info:
        check_worker_env("pipeline", load_config(REPO_CONFIG), env)
    msg = str(info.value)
    assert msg.startswith("missing environment variables: TEMPORAL_ADDRESS, TEMPORAL_NAMESPACE, ")
    assert "AGENTMAIL_INBOX" in msg
    assert "TEMPORAL_API_KEY" not in msg
    assert FAKE_KEY not in msg


def test_check_worker_env_passes_when_complete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = load_config(REPO_CONFIG)
    env = _env(monkeypatch, tmp_path, **{n: "x" for n in required_worker_env("pipeline", cfg)})
    check_worker_env("pipeline", cfg, env)
