"""Cloudflare AI Gateway mode of the OpenAI-compatible LLM client (T14)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

from outreach.config import (
    FIREWORKS_BASE_URL,
    AppConfig,
    EnvSettings,
    GatewayCost,
    load_config,
)
from outreach.domain import ModelRole
from outreach.errors import AuthError, ConfigError, VendorError
from outreach.log import JsonFormatter, log_context
from outreach.services import factory
from outreach.services.openai_compat import OpenAICompatLLM
from tests.conftest import REPO_CONFIG
from tests.unit.test_airtable import Recorder
from tests.unit.test_llm import MSGS, Founders, completion

GW_URL = "https://gateway.ai.cloudflare.com/v1/acct0000/outreach/compat"
TOKEN = "cfaig-test-token-123"
FW_KEY = "fw-secret-key-xyz"
ROUTES = {r: f"dynamic/{r.value}" for r in ModelRole}
OK = '{"names": ["Ada Example"]}'


def gw(rec: Recorder, **kw: Any) -> OpenAICompatLLM:
    opts: dict[str, Any] = {
        "base_url": GW_URL,
        "api_key": None,
        "gateway_token": TOKEN,
        "models": ROUTES,
        "client": httpx.Client(transport=httpx.MockTransport(rec)),
        "sleep": lambda _s: None,
    }
    opts.update(kw)
    return OpenAICompatLLM(**opts)


def mock_client(rec: Recorder) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(rec))


def gateway_cfg() -> AppConfig:
    cfg = load_config(REPO_CONFIG)
    providers = cfg.settings.providers.model_copy(update={"llm": "ai_gateway"})
    return cfg.model_copy(
        update={"settings": cfg.settings.model_copy(update={"providers": providers})}
    )


def make_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **values: str) -> EnvSettings:
    for name in EnvSettings.model_fields:
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return EnvSettings(_env_file=env_file)  # type: ignore[call-arg]


# ---------- client in gateway mode ----------


def test_gateway_url_and_auth_headers() -> None:
    rec = Recorder(completion(OK))
    gw(rec).complete_json(ModelRole.BRAIN_CHEAP, MSGS, Founders)
    req = rec.requests[0]
    assert str(req.url) == GW_URL + "/chat/completions"
    assert req.headers["cf-aig-authorization"] == f"Bearer {TOKEN}"
    assert "authorization" not in req.headers
    assert req.headers["cf-aig-collect-log-payload"] == "false"
    assert "cf-aig-custom-cost" not in req.headers


@pytest.mark.parametrize("role", list(ModelRole))
def test_gateway_route_per_role(role: ModelRole) -> None:
    rec = Recorder(completion(OK))
    res = gw(rec).complete_json(role, MSGS, Founders)
    body = rec.body(0)
    assert body["model"] == f"dynamic/{role.value}"
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_tokens"] == 4096
    assert res.model == f"dynamic/{role.value}"


def test_gateway_metadata_from_log_context() -> None:
    rec = Recorder(completion(OK))
    with log_context(stage="brief", workflow_id="wf-1", company_id="recC", founder_id="recF"):
        gw(rec).complete_json(ModelRole.BRAIN_WRITER, MSGS, Founders)
    meta = json.loads(rec.requests[0].headers["cf-aig-metadata"])
    assert meta == {"role": "brain-writer", "stage": "brief", "workflow_id": "wf-1"}
    assert len(meta) <= 5
    assert all(isinstance(v, str) for v in meta.values())
    assert not any(k.startswith("cf.") for k in meta)


def test_gateway_metadata_role_only_without_context() -> None:
    rec = Recorder(completion(OK))
    gw(rec).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert json.loads(rec.requests[0].headers["cf-aig-metadata"]) == {"role": "brain-fast"}


def test_gateway_parse_retry_keeps_headers_and_route() -> None:
    rec = Recorder(completion('{"names": "oops"}'), completion(OK))
    with log_context(stage="research"):
        res = gw(rec).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert res.attempts == 2
    first, second = rec.requests
    for name in ("cf-aig-authorization", "cf-aig-metadata", "cf-aig-collect-log-payload"):
        assert first.headers[name] == second.headers[name]
    assert rec.body(0)["model"] == rec.body(1)["model"] == "dynamic/brain-fast"


def test_gateway_retries_429_then_ok() -> None:
    rec = Recorder(httpx.Response(429), httpx.Response(502), completion(OK))
    res = gw(rec).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert res.value.names == ["Ada Example"]
    assert len(rec.requests) == 3


def test_gateway_budget_429_exhausted_is_retryable_vendor_error() -> None:
    rec = Recorder(*[httpx.Response(429) for _ in range(4)])
    with pytest.raises(VendorError) as info:
        gw(rec, max_retries=3).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert info.value.retryable is True
    assert TOKEN not in str(info.value)


def test_gateway_custom_cost_header() -> None:
    cost = {"per_token_in": 1e-07, "per_token_out": 2e-07}
    rec = Recorder(completion(OK))
    gw(rec, custom_cost=cost).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert json.loads(rec.requests[0].headers["cf-aig-custom-cost"]) == cost


def test_gateway_auth_error_hides_token() -> None:
    rec = Recorder(httpx.Response(401))
    with pytest.raises(AuthError) as info:
        gw(rec).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert TOKEN not in str(info.value)
    assert "CF_AIG_TOKEN" in str(info.value)


@pytest.mark.parametrize("token", ["", "   "])
def test_gateway_missing_token(token: str) -> None:
    with pytest.raises(ConfigError, match="CF_AIG_TOKEN"):
        gw(Recorder(), gateway_token=token)


def test_gateway_requires_https() -> None:
    with pytest.raises(ConfigError, match="https"):
        gw(Recorder(), base_url="http://gateway.ai.cloudflare.com/v1/a/g/compat")


@pytest.mark.parametrize(
    "url", [FIREWORKS_BASE_URL, "https://gateway.ai.cloudflare.com/v1/a/g/custom-fireworks/v1"]
)
def test_gateway_requires_compat_url(url: str) -> None:
    with pytest.raises(ConfigError, match="/compat") as info:
        gw(Recorder(), base_url=url)
    assert TOKEN not in str(info.value)


def test_gateway_missing_route_fails_fast() -> None:
    routes = {r: v for r, v in ROUTES.items() if r is not ModelRole.BRAIN_VISION}
    with pytest.raises(ConfigError, match="brain-vision"):
        gw(Recorder(), models=routes)


def test_gateway_logs_have_no_secrets_or_prompts(caplog: pytest.LogCaptureFixture) -> None:
    rec = Recorder(completion('{"names": "oops"}'), completion(OK))
    fmt = JsonFormatter()
    with caplog.at_level(logging.INFO), log_context(stage="draft"):
        gw(rec).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
        lines = [fmt.format(r) for r in caplog.records]
    text = "\n".join(lines)
    for secret in (TOKEN, FW_KEY, "List founders.", "Ada Example"):
        assert secret not in text
    calls = [json.loads(line) for line in lines if json.loads(line)["msg"] == "llm_call"]
    assert calls
    assert calls[0]["role"] == "brain-fast"
    assert calls[0]["stage"] == "draft"


# ---------- factory switch ----------


def test_factory_gateway_never_sends_fireworks_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(
        tmp_path, monkeypatch, FIREWORKS_API_KEY=FW_KEY, CF_AIG_TOKEN=TOKEN, LLM_BASE_URL=GW_URL
    )
    rec = Recorder(completion(OK))
    factory.build_llm(gateway_cfg(), env, client=mock_client(rec)).complete_json(
        ModelRole.BRAIN_WRITER, MSGS, Founders
    )
    req = rec.requests[0]
    assert str(req.url) == GW_URL + "/chat/completions"
    assert "authorization" not in req.headers
    assert all(FW_KEY not in v for v in req.headers.values())
    assert FW_KEY.encode() not in req.content
    assert rec.body(0)["model"] == "dynamic/brain-writer"


def test_factory_gateway_without_fireworks_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(tmp_path, monkeypatch, CF_AIG_TOKEN=TOKEN, LLM_BASE_URL=GW_URL)
    rec = Recorder(completion(OK))
    res = factory.build_llm(gateway_cfg(), env, client=mock_client(rec)).complete_json(
        ModelRole.BRAIN_FAST, MSGS, Founders
    )
    assert res.value.names == ["Ada Example"]


def test_factory_gateway_missing_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path, monkeypatch, FIREWORKS_API_KEY=FW_KEY, LLM_BASE_URL=GW_URL)
    with pytest.raises(ConfigError, match="CF_AIG_TOKEN") as info:
        factory.build_llm(gateway_cfg(), env, client=mock_client(Recorder()))
    assert FW_KEY not in str(info.value)
    env = make_env(tmp_path, monkeypatch, FIREWORKS_API_KEY=FW_KEY, CF_AIG_TOKEN=TOKEN)
    with pytest.raises(ConfigError, match="/compat") as info:
        factory.build_llm(gateway_cfg(), env, client=mock_client(Recorder()))
    assert FW_KEY not in str(info.value)
    assert TOKEN not in str(info.value)


def test_factory_gateway_has_no_client_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = gateway_cfg()
    assert cfg.settings.llm.fallback_model
    env = make_env(tmp_path, monkeypatch, CF_AIG_TOKEN=TOKEN, LLM_BASE_URL=GW_URL)
    rec = Recorder(httpx.Response(404))
    with pytest.raises(VendorError):
        factory.build_llm(cfg, env, client=mock_client(rec)).complete_json(
            ModelRole.BRAIN_FAST, MSGS, Founders
        )
    assert len(rec.requests) == 1


def test_factory_gateway_sends_configured_custom_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = gateway_cfg()
    gw_cfg = cfg.settings.ai_gateway
    assert gw_cfg is not None
    new_gw = gw_cfg.model_copy(
        update={"custom_cost": GatewayCost(per_token_in=1e-07, per_token_out=2e-07)}
    )
    cfg = cfg.model_copy(
        update={"settings": cfg.settings.model_copy(update={"ai_gateway": new_gw})}
    )
    env = make_env(tmp_path, monkeypatch, CF_AIG_TOKEN=TOKEN, LLM_BASE_URL=GW_URL)
    rec = Recorder(completion(OK))
    factory.build_llm(cfg, env, client=mock_client(rec)).complete_json(
        ModelRole.BRAIN_FAST, MSGS, Founders
    )
    assert json.loads(rec.requests[0].headers["cf-aig-custom-cost"]) == {
        "per_token_in": 1e-07,
        "per_token_out": 2e-07,
    }


def test_factory_direct_mode_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config(REPO_CONFIG)
    assert cfg.settings.providers.llm == "fireworks"
    env = make_env(tmp_path, monkeypatch, FIREWORKS_API_KEY=FW_KEY, CF_AIG_TOKEN=TOKEN)
    rec = Recorder(completion(OK))
    with log_context(stage="brief", workflow_id="wf-1"):
        factory.build_llm(cfg, env, client=mock_client(rec)).complete_json(
            ModelRole.BRAIN_FAST, MSGS, Founders
        )
    req = rec.requests[0]
    assert str(req.url) == "https://api.fireworks.ai/inference/v1/chat/completions"
    assert req.headers["Authorization"] == f"Bearer {FW_KEY}"
    assert rec.body(0)["model"] == cfg.settings.models[ModelRole.BRAIN_FAST]
    assert not [h for h in req.headers if h.lower().startswith("cf-aig-")]
    assert all(TOKEN not in v for v in req.headers.values())


def test_factory_direct_mode_still_requires_fireworks_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(tmp_path, monkeypatch, CF_AIG_TOKEN=TOKEN)
    with pytest.raises(ConfigError, match="FIREWORKS_API_KEY"):
        factory.build_llm(load_config(REPO_CONFIG), env)
