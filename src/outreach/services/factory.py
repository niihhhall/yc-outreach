"""Build adapter implementations from settings.providers + env."""

from __future__ import annotations

import logging
import threading

import httpx

from outreach.adapters.crm import CRM
from outreach.adapters.email import EmailFinder, Verifier
from outreach.adapters.judge import Judge, ReplyClassifier
from outreach.adapters.llm import LLM
from outreach.adapters.lock import RunLock
from outreach.adapters.mailer import DnsResolver, InboxReader, Mailer, Notifier
from outreach.adapters.research import Researcher, WebSearch
from outreach.adapters.state import StateStore
from outreach.adapters.store import Store
from outreach.adapters.yc import CompanyDirectory, CompanyPageReader
from outreach.config import AppConfig, EnvSettings
from outreach.errors import ConfigError
from outreach.sandbox.ledger import SandboxLedger, file_mutex
from outreach.sandbox.mailer import SandboxMailer, SandboxNotifier
from outreach.sandbox.policy import sandbox_ledger_on, sandbox_target
from outreach.sandbox.recording import RecordingStore
from outreach.services.agentmail import AgentMailMailer
from outreach.services.airtable import AirtableStore
from outreach.services.attio import AttioCRM
from outreach.services.brightdata import BrightDataSerp, BrightDataUnlocker
from outreach.services.budget import DailyBudget
from outreach.services.exa import ExaSearch
from outreach.services.finders import GetProspectFinder, HunterFinder, ProspeoFinder
from outreach.services.getprospect import GetProspectCsv
from outreach.services.jev import JevClient, JevGate, JevReplyClassifier, UnavailableJudge
from outreach.services.lockfile import FileRunLock
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore
from outreach.services.notify import GoogleDoh, SlackNotifier, StdoutNotifier
from outreach.services.openai_compat import OpenAICompatLLM
from outreach.services.statefile import FileStateStore
from outreach.services.tavily import TavilyResearcher, TavilySearch
from outreach.services.verifiers import (
    BudgetedVerifier,
    ChainVerifier,
    MillionVerifierWebhook,
    ReoonVerifier,
)
from outreach.services.yc_oss import YcOssDirectory
from outreach.services.yc_page import YCPageReader

log = logging.getLogger(__name__)
_CRM_CACHE: dict[tuple[str, bool], AttioCRM] = {}
_CRM_LOCK = threading.Lock()


def build_raw_store(cfg: AppConfig, env: EnvSettings) -> Store:
    """The store without the sandbox recorder. Only build_store and `outreach sandbox
    cleanup` call it (a test enforces that)."""
    if cfg.settings.providers.store == "memory":
        return InMemoryStore()
    env.require("AIRTABLE_TOKEN", "AIRTABLE_BASE_ID")
    return AirtableStore(env.value("AIRTABLE_TOKEN") or "", env.value("AIRTABLE_BASE_ID") or "")


def build_ledger(state: StateStore | None = None) -> SandboxLedger:
    """The sandbox ledger in `.state/sandbox-ledger.json`, guarded by a lock file shared by
    the CLI, the worker and the web service. An injected `state` (tests) needs no lock file."""
    if state is None:
        return SandboxLedger(build_state_store(), locker=file_mutex())
    return SandboxLedger(state)


def build_store(cfg: AppConfig, env: EnvSettings, *, state: StateStore | None = None) -> Store:
    """Sandbox ON: every write goes through RecordingStore (no way to get the raw store
    here). A memory store keeps its ledger in memory too: nothing persists to clean up."""
    target = sandbox_target(env)
    raw = build_raw_store(cfg, env)
    if target is None:
        return raw
    if not sandbox_ledger_on(env):
        # One-environment demo mode (SANDBOX_LEDGER=false): only the mail side is sandboxed.
        # Nothing is recorded for undo, data stays, pasted rows are read.
        return raw
    if state is None and cfg.settings.providers.store == "memory":
        state = InMemoryStateStore()
    return RecordingStore(raw, build_ledger(state))


def build_llm(cfg: AppConfig, env: EnvSettings, *, client: httpx.Client | None = None) -> LLM:
    """P1: Fireworks direct. P2 (`providers.llm: ai_gateway`): Cloudflare AI Gateway routes."""
    llm = cfg.settings.llm
    if cfg.settings.providers.llm == "ai_gateway":
        env.require("CF_AIG_TOKEN")
        gw = cfg.settings.ai_gateway
        if gw is None:
            raise ConfigError("ai_gateway section is required when providers.llm is ai_gateway")
        return OpenAICompatLLM(
            base_url=env.LLM_BASE_URL,
            api_key=None,  # the gateway uses the Fireworks key stored with BYOK
            gateway_token=env.value("CF_AIG_TOKEN"),
            models=gw.routes,
            custom_cost=gw.custom_cost.model_dump() if gw.custom_cost else None,
            timeout_s=llm.timeout_s,
            max_retries=llm.max_retries,
            default_max_tokens=llm.max_tokens,
            fallback_model=None,  # each route owns its fallback (dashboard)
            client=client,
        )
    env.require("FIREWORKS_API_KEY")
    return OpenAICompatLLM(
        base_url=env.LLM_BASE_URL,
        api_key=env.value("FIREWORKS_API_KEY"),
        models=cfg.settings.models,
        timeout_s=llm.timeout_s,
        max_retries=llm.max_retries,
        default_max_tokens=llm.max_tokens,
        fallback_model=llm.fallback_model,
        client=client,
    )


def build_directory(cfg: AppConfig) -> CompanyDirectory:
    yc = cfg.settings.yc_oss
    return YcOssDirectory(cache_dir=yc.cache_dir, max_age_hours=yc.max_age_hours)


def build_page_reader(cfg: AppConfig) -> CompanyPageReader:
    return YCPageReader()


def build_verifier(cfg: AppConfig, env: EnvSettings) -> tuple[Verifier, list[str]]:
    """Reoon (required) + MillionVerifier webhook fallback (optional)."""
    env.require("REOON_API_KEY")
    budget = DailyBudget("reoon_checks", cfg.settings.limits.reoon_checks, tz=cfg.guardrails.tz)
    reoon = ReoonVerifier(env.value("REOON_API_KEY"), budget)
    warnings: list[str] = []
    fallback: Verifier | None = None
    if env.value("MV_WEBHOOK_URL"):
        fallback = MillionVerifierWebhook(env.value("MV_WEBHOOK_URL"))
    else:
        warnings.append("MV_WEBHOOK_URL not set: Reoon 'unknown' results stay unknown")
    return ChainVerifier(reoon, fallback), warnings


def build_finders(cfg: AppConfig, env: EnvSettings) -> tuple[list[EmailFinder], list[str]]:
    """Finder APIs in waterfall order (Prospeo -> Hunter -> GetProspect -> CSV)."""
    tz, limits = cfg.guardrails.tz, cfg.settings.limits
    finders: list[EmailFinder] = []
    warnings: list[str] = []
    specs: list[tuple[str, type[ProspeoFinder | HunterFinder | GetProspectFinder], str, int]] = [
        ("PROSPEO_API_KEY", ProspeoFinder, "prospeo_credits", limits.prospeo_credits),
        ("HUNTER_API_KEY", HunterFinder, "hunter_credits", limits.hunter_credits),
        ("GETPROSPECT_API_KEY", GetProspectFinder, "getprospect_credits",
         limits.getprospect_credits),
    ]  # fmt: skip
    for env_name, cls, budget_name, limit in specs:
        if env.value(env_name):
            finders.append(cls(env.value(env_name), DailyBudget(budget_name, limit, tz=tz)))
        else:
            warnings.append(f"{env_name} not set: {cls.vendor} finder off")
    finders.append(GetProspectCsv())
    return finders, warnings


def build_guess_verifier(cfg: AppConfig, env: EnvSettings) -> Verifier | None:
    """MillionVerifier for probes + guesses (keeps Reoon's 20/day for real candidates)."""
    if not env.value("MV_WEBHOOK_URL"):
        return None
    return BudgetedVerifier(
        MillionVerifierWebhook(env.value("MV_WEBHOOK_URL")),
        DailyBudget("guess_checks", cfg.settings.limits.guess_checks, tz=cfg.guardrails.tz),
    )


def build_email_sources(
    cfg: AppConfig, env: EnvSettings
) -> tuple[list[Researcher], list[WebSearch], list[str]]:
    """Fallback page fetchers + web searchers for the email waterfall. Missing keys only warn."""
    tz, limits = cfg.guardrails.tz, cfg.settings.limits
    fetchers: list[Researcher] = []
    searchers: list[WebSearch] = []
    warnings: list[str] = []
    bd_budget = DailyBudget("brightdata_requests", limits.brightdata_requests, tz=tz)
    bd_key = env.value("BRIGHTDATA_API_KEY")
    if env.value("TAVILY_API_KEY"):
        tavily_budget = DailyBudget("tavily_credits", limits.tavily_credits, tz=tz)
        searchers.append(TavilySearch(env.value("TAVILY_API_KEY"), tavily_budget))
    if env.value("EXA_API_KEY"):
        searchers.append(
            ExaSearch(env.value("EXA_API_KEY"), DailyBudget("exa_usd", limits.exa_usd, tz=tz))
        )
    else:
        warnings.append("EXA_API_KEY not set: Exa search off")
    if bd_key and env.value("BRIGHTDATA_UNLOCKER_ZONE"):
        fetchers.append(
            BrightDataUnlocker(bd_key, env.value("BRIGHTDATA_UNLOCKER_ZONE"), bd_budget)
        )
    else:
        warnings.append("Bright Data Web Unlocker off (BRIGHTDATA_API_KEY / _UNLOCKER_ZONE)")
    if bd_key and env.value("BRIGHTDATA_SERP_ZONE"):
        searchers.append(BrightDataSerp(bd_key, env.value("BRIGHTDATA_SERP_ZONE"), bd_budget))
    else:
        warnings.append("Bright Data SERP off (BRIGHTDATA_SERP_ZONE)")
    return fetchers, searchers, warnings


def _agentmail(env: EnvSettings, *, sandbox: str | None) -> AgentMailMailer:
    """The only place an AgentMail client is built. In sandbox it accepts an agentmail.to
    inbox and refuses any recipient but the sandbox address."""
    env.require("AGENTMAIL_API_KEY", "AGENTMAIL_INBOX")
    if sandbox is None:
        return AgentMailMailer(env.value("AGENTMAIL_API_KEY"), env.value("AGENTMAIL_INBOX"))
    return AgentMailMailer(env.value("AGENTMAIL_API_KEY"), env.value("AGENTMAIL_INBOX"),
                           allow_agentmail_domain=True, only_recipient=sandbox)  # fmt: skip


def build_mailer(env: EnvSettings, *, state: StateStore | None = None) -> Mailer:
    """Sandbox ON: always a SandboxMailer (every email to SANDBOX_EMAIL). OFF with a sandbox
    ledger that is not clean: refuse, so a draft approved during the sandbox is never sent
    to the real founder before `outreach sandbox cleanup`."""
    target = sandbox_target(env)
    if target is not None:
        return SandboxMailer(_agentmail(env, sandbox=target), target)
    if not build_ledger(state).is_empty():
        raise ConfigError("sandbox ledger not clean: run `outreach sandbox cleanup` first")
    return _agentmail(env, sandbox=None)


def build_inbox(env: EnvSettings) -> InboxReader:
    return _agentmail(env, sandbox=sandbox_target(env))


def build_dns() -> DnsResolver:
    return GoogleDoh()


def build_run_lock() -> RunLock:
    """Phase 1: a lock file in `.locks/` (git-ignored) of the working directory."""
    return FileRunLock()


def build_state_store() -> StateStore:
    """Phase 1: small JSON files in `.state/` (git-ignored) of the working directory."""
    return FileStateStore()


def build_notifier(env: EnvSettings) -> Notifier:
    """Slack when configured, else stdout. Sandbox: every post starts with `[SANDBOX] `."""
    notifier: Notifier
    if env.value("SLACK_BOT_TOKEN") and env.value("SLACK_APPROVAL_CHANNEL"):
        notifier = SlackNotifier(env.value("SLACK_BOT_TOKEN"), env.value("SLACK_APPROVAL_CHANNEL"))
    else:
        notifier = StdoutNotifier()
    return _sandboxed(env, notifier)


def build_crm(cfg: AppConfig, env: EnvSettings) -> CRM | None:
    """providers.crm: attio -> the Attio view (ATTIO_API_KEY), else None. In sandbox mode every
    entry is marked `sandbox`. With the local undo ledger on, the CRM is off: its writes could
    not be undone by `outreach sandbox cleanup`."""
    if cfg.settings.providers.crm != "attio":
        return None
    sandbox = sandbox_target(env) is not None
    if sandbox and sandbox_ledger_on(env):  # off: the key is not needed
        log.warning("crm_off_sandbox_ledger")
        return None
    env.require("ATTIO_API_KEY")
    key = (env.value("ATTIO_API_KEY") or "", sandbox)
    with _CRM_LOCK:  # one client (one connection pool) per process, reused by every run
        if key not in _CRM_CACHE:
            _CRM_CACHE[key] = AttioCRM(key[0], sandbox=sandbox)
        return _CRM_CACHE[key]


def build_error_notifier(env: EnvSettings) -> Notifier | None:
    """Slack failure alerts channel (SLACK_ERROR_CHANNEL), or None when it is not set."""
    token, channel = env.value("SLACK_BOT_TOKEN"), env.value("SLACK_ERROR_CHANNEL")
    if not (token and channel):
        return None
    return _sandboxed(env, SlackNotifier(token, channel))


def _sandboxed(env: EnvSettings, notifier: Notifier) -> Notifier:
    """One rule for every notifier: in sandbox mode each post starts with `[SANDBOX] `."""
    return SandboxNotifier(notifier) if sandbox_target(env) is not None else notifier


def _jev_client(cfg: AppConfig, env: EnvSettings, client: httpx.Client | None) -> JevClient:
    jev = cfg.settings.jev
    return JevClient(env.value("TYPESAFE_API_KEY"), model=jev.model, timeout_s=jev.timeout_s,
                     client=client)  # fmt: skip


def build_judge(
    cfg: AppConfig, env: EnvSettings, *, client: httpx.Client | None = None
) -> Judge | None:
    """None for `providers.gate: rules` (default). `jev` without TYPESAFE_API_KEY degrades
    to UnavailableJudge: every rules pass becomes `unchecked`, never `pass`, never a crash."""
    if cfg.settings.providers.gate != "jev":
        return None
    if env.value("TYPESAFE_API_KEY") is None:
        log.warning("jev_key_missing", extra={"stage": "gate"})
        return UnavailableJudge()
    return JevGate(_jev_client(cfg, env, client))


def build_reply_classifier(
    cfg: AppConfig, env: EnvSettings, *, client: httpx.Client | None = None
) -> ReplyClassifier | None:
    """None for `providers.replies: rules` (default), and for `jev` without the key
    (replies keep the keyword rules result)."""
    if cfg.settings.providers.replies != "jev":
        return None
    if env.value("TYPESAFE_API_KEY") is None:
        log.warning("jev_key_missing", extra={"stage": "triage"})
        return None
    return JevReplyClassifier(_jev_client(cfg, env, client))


def jev_warnings(cfg: AppConfig, env: EnvSettings) -> list[str]:
    """check-config: Jev selected without TYPESAFE_API_KEY (names only, never values)."""
    if env.value("TYPESAFE_API_KEY") is not None:
        return []
    providers = cfg.settings.providers
    out = []
    if providers.gate == "jev":
        out.append("providers.gate is jev but TYPESAFE_API_KEY is not set: drafts that pass "
                   "the rules will be unchecked (human queue)")  # fmt: skip
    if providers.replies == "jev":
        out.append("providers.replies is jev but TYPESAFE_API_KEY is not set: replies use "
                   "the keyword rules only")  # fmt: skip
    return out


def build_researcher(cfg: AppConfig, env: EnvSettings) -> Researcher:
    env.require("TAVILY_API_KEY")
    budget = DailyBudget("tavily_credits", cfg.settings.limits.tavily_credits, tz=cfg.guardrails.tz)
    return TavilyResearcher(env.value("TAVILY_API_KEY"), budget)
