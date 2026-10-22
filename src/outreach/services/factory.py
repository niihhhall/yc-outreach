"""Build adapter implementations from settings.providers + env."""

from __future__ import annotations

from outreach.adapters.llm import LLM
from outreach.adapters.research import Researcher
from outreach.adapters.store import Store
from outreach.adapters.yc import CompanyDirectory, CompanyPageReader
from outreach.config import AppConfig, EnvSettings
from outreach.services.airtable import AirtableStore
from outreach.services.budget import DailyBudget
from outreach.services.memory_store import InMemoryStore
from outreach.services.openai_compat import OpenAICompatLLM
from outreach.services.tavily import TavilyResearcher
from outreach.services.yc_oss import YcOssDirectory
from outreach.services.yc_page import YCPageReader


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


def build_directory(cfg: AppConfig) -> CompanyDirectory:
    yc = cfg.settings.yc_oss
    return YcOssDirectory(cache_dir=yc.cache_dir, max_age_hours=yc.max_age_hours)


def build_page_reader(cfg: AppConfig) -> CompanyPageReader:
    return YCPageReader()


def build_researcher(cfg: AppConfig, env: EnvSettings) -> Researcher:
    env.require("TAVILY_API_KEY")
    budget = DailyBudget("tavily_credits", cfg.settings.limits.tavily_credits, tz=cfg.guardrails.tz)
    return TavilyResearcher(env.value("TAVILY_API_KEY"), budget)
