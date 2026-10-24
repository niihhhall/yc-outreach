"""Local Temporal dev server (no key, no TLS) and the sandbox local-only rule."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import SecretStr

from outreach.config import load_config
from outreach.errors import ConfigError
from outreach.web.settings import WebSettings
from outreach.workers import client as client_mod
from outreach.workers.client import (
    TEMPORAL_ENV,
    TemporalSettings,
    connect,
    required_temporal_env,
)
from outreach.workers.preflight import required_worker_env
from tests.conftest import REPO_CONFIG
from tests.unit.sandbox_helpers import clean_env, sandbox_env
from tests.unit.web_helpers import WEB_VALUES

KEY = "tmprl-synthetic-key"
CLOUD = {"TEMPORAL_ADDRESS": "ns.acct.tmprl.cloud:7233", "TEMPORAL_NAMESPACE": "ns.acct",
         "TEMPORAL_API_KEY": KEY}  # fmt: skip


def test_local_address_needs_no_api_key_and_no_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    s = TemporalSettings.from_env(clean_env(monkeypatch, TEMPORAL_ADDRESS="localhost:7233"))
    assert (s.address, s.namespace, s.api_key, s.tls) == ("localhost:7233", "default", None, False)


def test_local_address_ignores_api_key_in_env(monkeypatch: pytest.MonkeyPatch) -> None:
    env = clean_env(monkeypatch, TEMPORAL_ADDRESS="127.0.0.1:7233", TEMPORAL_API_KEY=KEY,
                    TEMPORAL_NAMESPACE="dev")  # fmt: skip
    s = TemporalSettings.from_env(env)
    assert s.api_key is None
    assert s.namespace == "dev"


def test_remote_address_still_requires_key_and_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    no_key = {k: v for k, v in CLOUD.items() if k != "TEMPORAL_API_KEY"}
    with pytest.raises(ConfigError, match="TEMPORAL_API_KEY"):
        TemporalSettings.from_env(clean_env(monkeypatch, **no_key))
    s = TemporalSettings.from_env(clean_env(monkeypatch, **CLOUD))
    assert s.tls is True
    assert s.api_key is not None
    assert s.api_key.get_secret_value() == KEY
    fake = {**CLOUD, "TEMPORAL_ADDRESS": "localhost.example.com:7233"}
    assert TemporalSettings.from_env(clean_env(monkeypatch, **fake)).tls is True


@pytest.mark.parametrize("address", ["ns.acct.tmprl.cloud:7233", "localhost.example.com:7233",
                                     "127.0.0.1.evil.com:7233"])  # fmt: skip
def test_sandbox_requires_local_address(monkeypatch: pytest.MonkeyPatch, address: str) -> None:
    env = sandbox_env(monkeypatch, **{**CLOUD, "TEMPORAL_ADDRESS": address})
    with pytest.raises(ConfigError, match="sandbox mode requires a local Temporal address"):
        TemporalSettings.from_env(env)
    with pytest.raises(ConfigError, match="sandbox mode requires a local Temporal address"):
        TemporalSettings.from_env(sandbox_env(monkeypatch))  # no address at all


def test_sandbox_with_local_address_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    s = TemporalSettings.from_env(sandbox_env(monkeypatch, TEMPORAL_ADDRESS="localhost:7233"))
    assert s.tls is False


def test_required_temporal_env_local_vs_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    local = clean_env(monkeypatch, TEMPORAL_ADDRESS="localhost:7233")
    assert required_temporal_env(local) == ("TEMPORAL_ADDRESS",)
    assert required_temporal_env(clean_env(monkeypatch, **CLOUD)) == TEMPORAL_ENV
    assert required_temporal_env(None) == TEMPORAL_ENV


def test_preflight_local_skips_key(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config(REPO_CONFIG)
    names = required_worker_env(
        "pipeline", cfg, clean_env(monkeypatch, TEMPORAL_ADDRESS="localhost:7233")
    )
    assert "TEMPORAL_API_KEY" not in names
    assert "TEMPORAL_NAMESPACE" not in names
    assert names[0] == "TEMPORAL_ADDRESS"
    assert required_worker_env("pipeline", cfg)[:3] == TEMPORAL_ENV


def test_web_settings_local_temporal_skips_key(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {k: v for k, v in WEB_VALUES.items()
              if k not in ("TEMPORAL_NAMESPACE", "TEMPORAL_API_KEY")}  # fmt: skip
    values["TEMPORAL_ADDRESS"] = "localhost:7233"
    WebSettings.from_env(clean_env(monkeypatch, **values))
    values["TEMPORAL_ADDRESS"] = "ns.acct.tmprl.cloud:7233"
    with pytest.raises(ConfigError, match="TEMPORAL_API_KEY"):
        WebSettings.from_env(clean_env(monkeypatch, **values))


def test_connect_passes_no_api_key_no_tls_for_local(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def fake_connect(*args: Any, **kwargs: Any) -> str:
        seen.append((args, kwargs))
        return "client"

    monkeypatch.setattr(client_mod.Client, "connect", fake_connect)
    assert asyncio.run(connect(TemporalSettings("localhost:7233", "default"))) == "client"
    assert seen == [(("localhost:7233",), {"namespace": "default"})]
    with pytest.raises(ConfigError):  # remote without a key never connects
        asyncio.run(connect(TemporalSettings("ns.acct.tmprl.cloud:7233", "ns.acct")))
    assert len(seen) == 1


def test_repr_never_shows_key() -> None:
    s = TemporalSettings("ns.acct.tmprl.cloud:7233", "ns.acct", SecretStr(KEY))
    assert KEY not in repr(s)
    assert KEY not in str(s)


# ---- MARKEYE-89: one deployed system with the sandbox switch on (Render + Temporal Cloud) ----


def test_sandbox_may_use_cloud_only_with_the_explicit_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal stays the default. SANDBOX_ALLOW_CLOUD=true is the operator's statement that
    every worker and web process of this namespace has SANDBOX_EMAIL set."""
    env = sandbox_env(monkeypatch, **CLOUD, SANDBOX_ALLOW_CLOUD="true")
    s = TemporalSettings.from_env(env)
    assert s.tls is True
    assert s.address == CLOUD["TEMPORAL_ADDRESS"]
    assert s.api_key is not None
    assert s.api_key.get_secret_value() == KEY
    with pytest.raises(ConfigError, match="sandbox mode requires a local Temporal address"):
        TemporalSettings.from_env(sandbox_env(monkeypatch, **CLOUD))  # switch off: refused


@pytest.mark.parametrize("value", ["false", "0", ""])
def test_the_cloud_switch_off_values_keep_the_refusal(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    env = sandbox_env(monkeypatch, **CLOUD, SANDBOX_ALLOW_CLOUD=value)
    with pytest.raises(ConfigError, match="sandbox mode requires a local Temporal address"):
        TemporalSettings.from_env(env)


def test_the_cloud_switch_still_needs_every_cloud_name(monkeypatch: pytest.MonkeyPatch) -> None:
    no_key = {k: v for k, v in CLOUD.items() if k != "TEMPORAL_API_KEY"}
    env = sandbox_env(monkeypatch, **no_key, SANDBOX_ALLOW_CLOUD="true")
    with pytest.raises(ConfigError, match="TEMPORAL_API_KEY"):
        TemporalSettings.from_env(env)


def test_the_cloud_switch_does_nothing_without_the_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = clean_env(monkeypatch, **CLOUD, SANDBOX_ALLOW_CLOUD="true")
    assert TemporalSettings.from_env(env).tls is True  # plain production behaviour


def test_sandbox_on_cloud_preflight_and_web_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    env = sandbox_env(monkeypatch, **WEB_VALUES, SANDBOX_ALLOW_CLOUD="true")
    assert required_temporal_env(env) == TEMPORAL_ENV  # a remote address needs all three
    WebSettings.from_env(env)  # the web service starts with the switch on Cloud
