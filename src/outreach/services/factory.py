"""Build adapter implementations from settings.providers + env."""

from __future__ import annotations

from outreach.adapters.llm import LLM
from outreach.adapters.store import Store
from outreach.config import AppConfig, EnvSettings
from outreach.services.airtable import AirtableStore
from outreach.services.memory_store import InMemoryStore
from outreach.services.openai_compat import OpenAICompatLLM


def build_store(cfg: AppConfig, env: EnvSettings) -> Store:
    if cfg.settings.providers.store == "memory":
        return InMemoryStore()
    env.require("AIRTABLE_TOKEN", "AIRTABLE_BASE_ID")
    return AirtableStore(env.value("AIRTABLE_TOKEN") or "", env.value("AIRTABLE_BASE_ID") or "")


def build_llm(cfg: AppConfig, env: EnvSettings) -> LLM:
    env.require("FIREWORKS_API_KEY")
    llm = cfg.settings.llm
    return OpenAICompatLLM(
        base_url=env.LLM_BASE_URL,
        api_key=env.value("FIREWORKS_API_KEY"),
        models=cfg.settings.models,
        timeout_s=llm.timeout_s,
        max_retries=llm.max_retries,
        default_max_tokens=llm.max_tokens,
        fallback_model=llm.fallback_model,
    )
