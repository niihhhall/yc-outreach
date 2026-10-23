"""Live vendor tests: `uv run pytest -m live`. Use a SCRATCH Airtable base, never production."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import BaseModel

from outreach.adapters.llm import Message
from outreach.config import FIREWORKS_BASE_URL, EnvSettings, load_config
from outreach.domain import ModelRole, RecordKind, Stage, SuppressionReason, suppression_for
from outreach.services.airtable import AirtableStore
from outreach.services.factory import build_llm
from outreach.services.openai_compat import OpenAICompatLLM
from outreach.services.yc_oss import YcOssDirectory
from outreach.services.yc_page import YCPageReader
from tests.conftest import REPO_CONFIG, make_company, make_founder

pytestmark = pytest.mark.live
ENV = EnvSettings()


def _need(*names: str) -> None:
    missing = [n for n in names if ENV.value(n) is None]
    if missing:
        pytest.skip(f"missing env: {missing}")


def test_airtable_roundtrip() -> None:
    _need("AIRTABLE_TOKEN", "AIRTABLE_BASE_ID")
    store = AirtableStore(ENV.value("AIRTABLE_TOKEN") or "", ENV.value("AIRTABLE_BASE_ID") or "")
    slug = "live-" + uuid.uuid4().hex[:8]
    c = store.create_company(
        make_company(name="O'Example", yc_url=f"https://www.ycombinator.com/companies/{slug}")
    )
    assert c.id is not None
    assert store.find_company_by_yc_url(c.yc_url) == c  # apostrophe escaping in formulas
    store.mark_stage(RecordKind.COMPANY, c.id, Stage.INTAKE)
    assert store.get_stage(RecordKind.COMPANY, c.id) is Stage.INTAKE
    f = store.create_founder(make_founder(id=None, company_id=c.id, name="O'Example Founder"))
    assert [x.id for x in store.list_founders(c.id)] == [f.id]
    unique = f"live-{uuid.uuid4().hex[:8]}@example.com"
    s = suppression_for(
        f.model_copy(update={"email": unique}), SuppressionReason.MANUAL, datetime.now(UTC)
    )
    store.add_suppression(s)
    assert store.is_suppressed(email=unique, founder_id=None)


def test_yc_oss_has_plyxl(tmp_path: Path) -> None:
    entry = YcOssDirectory(cache_dir=tmp_path).get("plyxl")
    assert entry is not None
    assert entry.website


def test_real_yc_page_still_parses() -> None:
    """Guards against YC changing its page format. Asserts structure only, not names."""
    profile = YCPageReader().read("https://www.ycombinator.com/companies/plyxl")
    assert profile is not None
    assert profile.active_founders
    assert all(f.title and f.title.startswith("Founder") for f in profile.active_founders)
    assert any(f.linkedin_url for f in profile.active_founders)


class Echo(BaseModel):
    ok: bool


@pytest.mark.parametrize("role", list(ModelRole))
def test_llm_json_per_role(role: ModelRole) -> None:
    _need("FIREWORKS_API_KEY")
    cfg = load_config(REPO_CONFIG)
    llm = OpenAICompatLLM(
        base_url=FIREWORKS_BASE_URL,  # direct, even when .env points LLM_BASE_URL at the gateway
        api_key=ENV.value("FIREWORKS_API_KEY"),
        models=cfg.settings.models,
    )
    res = llm.complete_json(role, [{"role": "user", "content": 'Return {"ok": true}.'}], Echo)
    assert res.value.ok is True


def test_llm_fallback_model_works() -> None:
    _need("FIREWORKS_API_KEY")
    cfg = load_config(REPO_CONFIG)
    fallback = cfg.settings.llm.fallback_model
    assert fallback
    models = dict.fromkeys(ModelRole, fallback)
    llm = OpenAICompatLLM(
        base_url=FIREWORKS_BASE_URL, api_key=ENV.value("FIREWORKS_API_KEY"), models=models
    )
    msgs: list[Message] = [{"role": "user", "content": 'Return {"ok": true}.'}]
    assert llm.complete_json(ModelRole.BRAIN_FAST, msgs, Echo).value.ok is True


@pytest.mark.parametrize("role", list(ModelRole))
def test_ai_gateway_json_per_role(role: ModelRole) -> None:
    """Smoke test for the Phase 2 gateway routes. Needs CF_AIG_TOKEN + a /compat LLM_BASE_URL."""
    _need("CF_AIG_TOKEN")
    if not ENV.LLM_BASE_URL.rstrip("/").endswith("/compat"):
        pytest.skip("LLM_BASE_URL is not an AI Gateway /compat URL")
    cfg = load_config(REPO_CONFIG)
    assert cfg.settings.ai_gateway is not None
    # Build exactly like production (custom_cost, timeouts, retries, max_tokens), so this
    # check proves the gateway accepts every header the app sends.
    gateway_cfg = cfg.model_copy(
        update={
            "settings": cfg.settings.model_copy(
                update={
                    "providers": cfg.settings.providers.model_copy(update={"llm": "ai_gateway"})
                }
            )
        }
    )
    llm = build_llm(gateway_cfg, ENV)
    res = llm.complete_json(role, [{"role": "user", "content": 'Return {"ok": true}.'}], Echo)
    assert res.value.ok is True
