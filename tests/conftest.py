"""Shared fixtures. Synthetic data only: example.com domains, "Ada Example" names."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from outreach.config import AppConfig, GuardrailsConfig, load_config
from outreach.domain import (
    Channel,
    Company,
    Confidence,
    Draft,
    EmailSource,
    EmailStatus,
    Founder,
    GateResult,
)

REPO = Path(__file__).resolve().parents[1]
REPO_CONFIG = REPO / "config"
SENDER = "ada@send.example.com"
POSTAL = "1 Example Street, Example City 000000"


@pytest.fixture(autouse=True)
def _no_real_sentry(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test ever starts the real Sentry client (a local .env may hold a real DSN)."""
    import sentry_sdk

    monkeypatch.setattr(sentry_sdk, "init", lambda **_kw: None)


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    """Copy of the repo config the test may edit."""
    dst = tmp_path / "config"
    shutil.copytree(REPO_CONFIG, dst)
    return dst


def edit_yaml(path: Path, **changes: Any) -> None:
    """Set dotted keys, e.g. edit_yaml(p, **{"email.max_per_domain_per_day": 21})."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for dotted, value in changes.items():
        node = data
        *parents, leaf = dotted.split(".")
        for p in parents:
            node = node[p]
        if value is ...:
            del node[leaf]
        else:
            node[leaf] = value
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.fixture
def sendable_config(config_dir: Path) -> AppConfig:
    edit_yaml(
        config_dir / "guardrails.yaml",
        **{"email.warmed_domains": ["send.example.com"], "compliance.postal_address": POSTAL},
    )
    return load_config(config_dir)


@pytest.fixture
def gcfg(sendable_config: AppConfig) -> GuardrailsConfig:
    return sendable_config.guardrails


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 10, 21, 8, 0, tzinfo=UTC)  # 13:30 IST


def make_company(**kw: Any) -> Company:
    data: dict[str, Any] = {
        "name": "Example Co",
        "yc_url": "https://www.ycombinator.com/companies/example-co",
    }
    data.update(kw)
    return Company(**data)


def make_founder(**kw: Any) -> Founder:
    data: dict[str, Any] = {
        "id": "recFOUNDER0000001",
        "company_id": "recCOMPANY0000001",
        "name": "Ada Example",
        "title": "Founder & CEO",
        "email": "ada@example.com",
        "email_source": EmailSource.PUBLISHED,
        "email_status": EmailStatus.VALID,
        "confidence": Confidence.CONFIRMED,
        "linkedin_url": "https://www.linkedin.com/in/ada-example/",
        "x_handle": "@ada_example",
    }
    data.update(kw)
    return Founder(**data)


def make_draft(**kw: Any) -> Draft:
    data: dict[str, Any] = {
        "id": "recDRAFT000000001",
        "founder_id": "recFOUNDER0000001",
        "channel": Channel.EMAIL,
        "subject": "Quick test for Example Co",
        "body": "Hi Ada, saw Example Co ships weekly. 15 min Thu or Fri?",
        "gate_result": GateResult.PASS,
        "approved": True,
    }
    data.update(kw)
    return Draft(**data)
