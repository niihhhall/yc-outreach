from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from outreach.config import EnvSettings, load_config
from outreach.domain import ModelRole
from outreach.errors import ConfigError
from tests.conftest import REPO_CONFIG, edit_yaml


def test_repo_config_loads_with_warnings() -> None:
    cfg = load_config(REPO_CONFIG)
    assert set(cfg.settings.models) == set(ModelRole)
    assert cfg.settings.copy_.sender_name  # YAML key `copy` -> copy_
    assert cfg.guardrails.data.retention_days == 90
    text = "\n".join(cfg.warnings)
    assert "unverified" not in text
    assert cfg.settings.llm.fallback_model == "accounts/fireworks/models/glm-5p3-flash"
    assert "warmed_domains is empty" in text
    assert "postal_address is a placeholder" in text


def test_unverified_models_warn(config_dir: Path) -> None:
    edit_yaml(config_dir / "settings.yaml", models_unverified=["brain-vision"])
    text = "\n".join(load_config(config_dir).warnings)
    assert "brain-vision is unverified" in text
    assert "vision-capable" in text


GUARDRAIL_CASES: list[tuple[str, Any]] = [
    ("timezone", "Mars/Olympus"),
    ("email.max_per_domain_per_day", 21),
    ("email.send_time", "7:30pm"),
    ("email.warmed_domains", ["agentmail.to"]),
    ("email.warmed_domains", ["mail.agentmail.to"]),
    ("linkedin.max_invites_per_day", 16),
    ("linkedin.dm_only_after_accept", False),
    ("x.max_dms_per_day", 11),
    ("social.gap_minutes", [2, 10]),
    ("social.gap_minutes", [3, 11]),
    ("social.gap_minutes", [8, 5]),
    ("social.active_hours", ["20:00", "10:00"]),
    ("social.stop_on", ["captcha", "login_prompt"]),
    ("stop_contact_on_reply", ["not_interested"]),
    ("data.retention_days", 0),
    ("surprise_key", True),
]


@pytest.mark.parametrize(("key", "value"), GUARDRAIL_CASES)
def test_guardrails_fail_fast(config_dir: Path, key: str, value: Any) -> None:
    edit_yaml(config_dir / "guardrails.yaml", **{key: value})
    with pytest.raises(ConfigError, match=r"guardrails\.yaml"):
        load_config(config_dir)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("models.brain-vision", ...),
        ("models.brain-fast", ""),
        ("providers.store", "postgres"),
        ("limits.reoon_checks", -1),
        ("unknown", 1),
    ],
)
def test_settings_fail_fast(config_dir: Path, key: str, value: Any) -> None:
    edit_yaml(config_dir / "settings.yaml", **{key: value})
    with pytest.raises(ConfigError, match=r"settings\.yaml"):
        load_config(config_dir)


def test_repo_settings_have_gateway_routes() -> None:
    settings = load_config(REPO_CONFIG).settings
    assert settings.providers.llm == "fireworks"  # Phase 1 default unchanged
    assert settings.ai_gateway is not None
    assert settings.ai_gateway.routes == {r: f"dynamic/{r.value}" for r in ModelRole}
    assert settings.ai_gateway.custom_cost is None


def test_sequence_defaults_when_section_absent(config_dir: Path) -> None:
    edit_yaml(config_dir / "settings.yaml", sequence=...)
    seq = load_config(config_dir).settings.sequence
    assert (seq.companies_per_day, seq.founder_gap_days) == (5, 1)
    assert (seq.not_now_pause_days, seq.schedule_time) == (30, "19:00")
    assert load_config(REPO_CONFIG).settings.sequence.schedule_time == "19:00"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("sequence.companies_per_day", 21),
        ("sequence.companies_per_day", 0),
        ("sequence.founder_gap_days", 0),
        ("sequence.not_now_pause_days", 0),
        ("sequence.schedule_time", "7pm"),
    ],
)
def test_sequence_fails_fast(config_dir: Path, key: str, value: Any) -> None:
    edit_yaml(config_dir / "settings.yaml", **{key: value})
    with pytest.raises(ConfigError, match=r"settings\.yaml"):
        load_config(config_dir)


def test_gateway_section_required(config_dir: Path) -> None:
    edit_yaml(config_dir / "settings.yaml", **{"providers.llm": "ai_gateway", "ai_gateway": ...})
    with pytest.raises(ConfigError, match="ai_gateway"):
        load_config(config_dir)


def test_gateway_selected_loads(config_dir: Path) -> None:
    edit_yaml(config_dir / "settings.yaml", **{"providers.llm": "ai_gateway"})
    assert load_config(config_dir).settings.providers.llm == "ai_gateway"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ai_gateway.routes.brain-vision", ...),
        ("ai_gateway.routes.brain-fast", ""),
        ("ai_gateway.routes.brain-fast", "accounts/fireworks/models/x"),
        ("ai_gateway.routes.brain-fast", "dynamic/"),
        ("ai_gateway.custom_cost", {"per_token_in": -1.0, "per_token_out": 1e-07}),
        ("ai_gateway.custom_cost", {"per_token_in": 1e-07}),
        ("ai_gateway.unknown", 1),
    ],
)
def test_gateway_config_fails_fast(config_dir: Path, key: str, value: Any) -> None:
    edit_yaml(config_dir / "settings.yaml", **{key: value})
    with pytest.raises(ConfigError, match=r"settings\.yaml"):
        load_config(config_dir)


def test_gateway_route_formats_accepted(config_dir: Path) -> None:
    edit_yaml(
        config_dir / "settings.yaml",
        **{
            "ai_gateway.routes.brain-fast": "custom-fireworks/accounts/fireworks/models/x",
            "ai_gateway.custom_cost": {"per_token_in": 1e-07, "per_token_out": 2e-07},
        },
    )
    gw = load_config(config_dir).settings.ai_gateway
    assert gw is not None
    assert gw.routes[ModelRole.BRAIN_FAST] == "custom-fireworks/accounts/fireworks/models/x"
    assert gw.custom_cost is not None
    assert gw.custom_cost.per_token_out == 2e-07


def test_missing_file_and_bad_yaml(tmp_path: Path, config_dir: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope")
    (config_dir / "settings.yaml").write_text("providers: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(config_dir)


def test_tightening_is_allowed(config_dir: Path) -> None:
    edit_yaml(config_dir / "guardrails.yaml", **{"email.max_per_domain_per_day": 5})
    assert load_config(config_dir).guardrails.email.max_per_domain_per_day == 5


def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> EnvSettings:
    for name in EnvSettings.model_fields:
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(text, encoding="utf-8")
    return EnvSettings(_env_file=env_file)  # type: ignore[call-arg]


def test_env_empty_and_blank_values_are_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path, monkeypatch, "FIREWORKS_API_KEY=\nAIRTABLE_TOKEN=   \n")
    with pytest.raises(ConfigError) as info:
        env.require("FIREWORKS_API_KEY", "AIRTABLE_TOKEN")
    assert "FIREWORKS_API_KEY" in str(info.value)
    assert "AIRTABLE_TOKEN" in str(info.value)


def test_env_require_never_prints_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path, monkeypatch, "FIREWORKS_API_KEY=sk-test-value\n")
    env.require("FIREWORKS_API_KEY")
    assert "sk-test-value" not in repr(env)
    with pytest.raises(ConfigError) as info:
        env.require("FIREWORKS_API_KEY", "TAVILY_API_KEY")
    assert "sk-test-value" not in str(info.value)
    assert env.SOCIAL_ENABLED is False
    assert env.LLM_BASE_URL == "https://api.fireworks.ai/inference/v1"


def test_env_example_lists_every_setting() -> None:
    names = {
        line.split("=", 1)[0].strip()
        for line in (REPO_CONFIG.parent / ".env.example").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert names == set(EnvSettings.model_fields)
