"""Live vendor tests: `uv run pytest -m live`. Use a SCRATCH Airtable base, never production."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import BaseModel

from outreach.adapters.llm import Message
from outreach.config import EnvSettings, load_config
from outreach.domain import ModelRole, RecordKind, Stage, SuppressionReason, suppression_for
from outreach.services.airtable import AirtableStore
from outreach.services.openai_compat import OpenAICompatLLM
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


class Echo(BaseModel):
    ok: bool


@pytest.mark.parametrize("role", list(ModelRole))
def test_llm_json_per_role(role: ModelRole) -> None:
    _need("FIREWORKS_API_KEY")
    cfg = load_config(REPO_CONFIG)
    llm = OpenAICompatLLM(
        base_url=ENV.LLM_BASE_URL,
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
        base_url=ENV.LLM_BASE_URL, api_key=ENV.value("FIREWORKS_API_KEY"), models=models
    )
    msgs: list[Message] = [{"role": "user", "content": 'Return {"ok": true}.'}]
    assert llm.complete_json(ModelRole.BRAIN_FAST, msgs, Echo).value.ok is True
