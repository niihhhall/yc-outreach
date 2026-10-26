"""Worker preflight: fail fast at start (one ConfigError, names only) instead of failing on
the first activity. Optional keys (Tavily, Exa, finders, Slack) are not listed: the actions
degrade without them and the notifier falls back to stdout."""

from __future__ import annotations

from outreach.config import AppConfig, EnvSettings
from outreach.sandbox.policy import sandbox_ledger_on, sandbox_target
from outreach.workers.client import required_temporal_env
from outreach.workflows.contract import PIPELINE_QUEUE, SOCIAL_QUEUE


def required_worker_env(
    queue: str, cfg: AppConfig, env: EnvSettings | None = None
) -> tuple[str, ...]:
    """Env names the worker on `queue` needs, derived from `providers` (same as the factory).
    A local Temporal dev server address needs no namespace or API key."""
    temporal = required_temporal_env(env)
    if queue == SOCIAL_QUEUE:
        return temporal
    if queue != PIPELINE_QUEUE:
        raise ValueError(f"unknown queue {queue!r}: use one of {PIPELINE_QUEUE}, {SOCIAL_QUEUE}")
    providers = cfg.settings.providers
    names = list(temporal)
    if providers.store == "airtable":
        names += ["AIRTABLE_TOKEN", "AIRTABLE_BASE_ID"]
    names.append("CF_AIG_TOKEN" if providers.llm == "ai_gateway" else "FIREWORKS_API_KEY")
    names.append("REOON_API_KEY")  # factory.build_verifier: email_find and send need it
    names += ["AGENTMAIL_API_KEY", "AGENTMAIL_INBOX"]  # factory.build_mailer / build_inbox
    # factory.build_crm: on unless the local sandbox ledger turns it off
    crm_off_by_ledger = (
        env is not None and sandbox_target(env) is not None and sandbox_ledger_on(env)
    )
    if providers.crm == "attio" and not crm_off_by_ledger:
        names.append("ATTIO_API_KEY")
    return tuple(names)


def check_worker_env(queue: str, cfg: AppConfig, env: EnvSettings) -> None:
    """ConfigError naming every missing variable, TEMPORAL_* first (never values)."""
    env.require(*required_worker_env(queue, cfg, env))
