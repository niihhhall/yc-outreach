"""Config loading: settings.yaml + guardrails.yaml validated at startup; env via pydantic-settings.

Guardrail bounds equal the steering limits: YAML may tighten them, never loosen them.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Annotated, Final, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from outreach.domain.enums import ModelRole
from outreach.domain.gate import JEV_THRESHOLDS
from outreach.domain.sandbox import DEFAULT_SANDBOX_POSTAL, parse_sandbox_email
from outreach.errors import ConfigError

log = logging.getLogger(__name__)

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_GATEWAY_MODEL = re.compile(r"^(dynamic/[A-Za-z0-9][A-Za-z0-9_-]*|custom-[a-z0-9][a-z0-9-]*/\S+)$")
FIREWORKS_BASE_URL: Final = "https://api.fireworks.ai/inference/v1"
CHECKPOINT_TRIGGERS = frozenset({"captcha", "login_prompt", "unusual_activity"})
STOP_REPLY_CLASSES = frozenset({"not_interested", "unsubscribe"})


def _hhmm(value: str) -> str:
    if not _HHMM.match(value):
        raise ValueError(f"time must be HH:MM, got {value!r}")
    return value


HHMM = Annotated[str, AfterValidator(_hhmm)]
NonEmpty = Annotated[str, Field(min_length=1)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, frozen=True)


# ---------- settings.yaml ----------


class ProvidersConfig(_Strict):
    llm: Literal["fireworks", "ai_gateway"]
    researcher: list[NonEmpty] = Field(min_length=1)
    email_finder: list[NonEmpty] = Field(min_length=1)
    verifier: list[NonEmpty] = Field(min_length=1)
    mailer: NonEmpty
    store: Literal["airtable", "memory"]
    notifier: NonEmpty
    gate: Literal["rules", "jev"]
    replies: Literal["rules", "jev"] = "rules"  # reply triage: keyword rules, or rules + Jev
    crm: Literal["none", "attio"] = "none"  # MARKEYE-85: write-only CRM view, off by default
    company_directory: Literal["yc_oss"] = "yc_oss"


class YcOssConfig(_Strict):
    cache_dir: Path = Path("data/yc-oss")
    max_age_hours: float = Field(default=24.0, gt=0, le=24 * 7)


class LimitsConfig(_Strict):
    tavily_credits: int = Field(ge=0)
    reoon_checks: int = Field(ge=0)
    exa_usd: float = Field(ge=0.0)
    brightdata_requests: int = Field(default=20, ge=0)
    prospeo_credits: int = Field(default=10, ge=0)  # free plan: 100/month
    hunter_credits: int = Field(default=5, ge=0)  # free plan: 50/month
    getprospect_credits: int = Field(default=10, ge=0)
    guess_checks: int = Field(default=30, ge=0)  # verifier calls spent on pattern guesses


class CopyConfig(_Strict):
    sender_name: str
    offer: str
    gift_url: str
    proof: str


class LLMConfig(_Strict):
    timeout_s: float = Field(default=60.0, gt=0, le=600)
    max_retries: int = Field(default=3, ge=0, le=10)
    max_tokens: int = Field(default=4096, ge=1)
    fallback_model: str | None = None  # used when a role's model is down or not found


class GatewayCost(_Strict):
    """USD per token, sent as the cf-aig-custom-cost header so gateway spend limits count."""

    per_token_in: float = Field(ge=0)
    per_token_out: float = Field(ge=0)


class AIGatewayConfig(_Strict):
    """Cloudflare AI Gateway (providers.llm = ai_gateway). Routes are made in the dashboard."""

    routes: dict[ModelRole, NonEmpty]  # role -> `dynamic/<route>` or `custom-<slug>/<model>`
    custom_cost: GatewayCost | None = None

    @field_validator("routes")
    @classmethod
    def _routes(cls, value: dict[ModelRole, str]) -> dict[ModelRole, str]:
        missing = [r.value for r in ModelRole if r not in value]
        if missing:
            raise ValueError(f"ai_gateway.routes missing roles: {missing}")
        bad = [r.value for r, v in value.items() if not _GATEWAY_MODEL.match(v)]
        if bad:
            raise ValueError(
                f"ai_gateway.routes for {bad} must be dynamic/<route> or custom-<slug>/<model>"
            )
        return value


class SequenceConfig(_Strict):
    """Phase 2 Temporal sequence (daily_batch + founder_sequence). Ramp in T21."""

    companies_per_day: int = Field(default=5, ge=1, le=20)
    founder_gap_days: int = Field(default=1, ge=1, le=7)
    not_now_pause_days: int = Field(default=30, ge=1, le=365)
    schedule_time: HHMM = "19:00"  # daily_batch start, in guardrails.timezone


class JevConfig(_Strict):
    """Jev (TypeSafe) gate + reply triage (P2, docs/jev.md). `gate_threshold` is a switch
    with two settings, 0.6 or 0.8 (domain.gate.JEV_THRESHOLDS, MARKEYE-88). The reply bound
    is a safety floor: YAML may tighten it, never loosen it."""

    gate_threshold: float = 0.6
    reply_min_confidence: float = Field(default=0.6, ge=0.6, le=1.0)  # below -> `human`
    timeout_s: float = Field(default=10.0, gt=0, le=60)
    model: NonEmpty = "jev-latest"

    @field_validator("gate_threshold")
    @classmethod
    def _switch(cls, value: float) -> float:
        if value not in JEV_THRESHOLDS:
            raise ValueError(f"must be one of {', '.join(map(str, JEV_THRESHOLDS))}")
        return value


class SettingsConfig(_Strict):
    providers: ProvidersConfig
    models: dict[ModelRole, NonEmpty]
    models_unverified: list[ModelRole] = Field(default_factory=list)
    limits: LimitsConfig
    copy_: CopyConfig = Field(alias="copy")
    llm: LLMConfig = Field(default_factory=LLMConfig)
    yc_oss: YcOssConfig = Field(default_factory=YcOssConfig)
    ai_gateway: AIGatewayConfig | None = None
    sequence: SequenceConfig = Field(default_factory=SequenceConfig)
    jev: JevConfig = Field(default_factory=JevConfig)

    @field_validator("models")
    @classmethod
    def _all_roles(cls, value: dict[ModelRole, str]) -> dict[ModelRole, str]:
        missing = [r.value for r in ModelRole if r not in value]
        if missing:
            raise ValueError(f"models missing roles: {missing}")
        return value

    @model_validator(mode="after")
    def _gateway_section(self) -> Self:
        if self.providers.llm == "ai_gateway" and self.ai_gateway is None:
            raise ValueError("ai_gateway section is required when providers.llm is ai_gateway")
        return self


# ---------- guardrails.yaml ----------


def _is_agentmail(domain: str) -> bool:
    return domain == "agentmail.to" or domain.endswith(".agentmail.to")


class EmailGuardrails(_Strict):
    max_per_domain_per_day: int = Field(ge=1, le=20)
    send_time: HHMM
    one_founder_per_company_per_day: bool
    warmed_domains: list[str] = Field(default_factory=list)
    dkim_selector: str | None = None  # e.g. from your mail provider's DNS setup page

    @field_validator("warmed_domains")
    @classmethod
    def _domains(cls, value: list[str]) -> list[str]:
        out = [d.strip().lower() for d in value]
        bad = [d for d in out if not d or _is_agentmail(d) or "@" in d]
        if bad:
            raise ValueError(f"warmed_domains not allowed: {bad} (never agentmail.to)")
        return out


class LinkedInGuardrails(_Strict):
    max_invites_per_day: int = Field(ge=0, le=15)
    dm_only_after_accept: Literal[True]


class XGuardrails(_Strict):
    max_dms_per_day: int = Field(ge=0, le=10)


class SocialGuardrails(_Strict):
    enabled_env: NonEmpty
    gap_minutes: tuple[int, int]
    active_hours: tuple[HHMM, HHMM]
    stop_on: list[str]

    @model_validator(mode="after")
    def _rules(self) -> Self:
        a, b = self.gap_minutes
        if not 3 <= a <= b <= 10:
            raise ValueError("gap_minutes must satisfy 3 <= a <= b <= 10")
        if not self.active_hours[0] < self.active_hours[1]:
            raise ValueError("active_hours start must be before end")
        missing = CHECKPOINT_TRIGGERS - set(self.stop_on)
        if missing:
            raise ValueError(f"stop_on must include {sorted(missing)}")
        return self


class ComplianceConfig(_Strict):
    unsubscribe_text: NonEmpty
    postal_address: NonEmpty
    list_unsubscribe: bool = True
    # footer line used instead of postal_address in sandbox mode only (SANDBOX_EMAIL set)
    sandbox_postal_address: NonEmpty = DEFAULT_SANDBOX_POSTAL

    @field_validator("sandbox_postal_address")
    @classmethod
    def _sandbox_postal(cls, value: str) -> str:
        text = value.strip()
        if not text or "{{" in text:
            raise ValueError("sandbox_postal_address must be plain text, no {{placeholders}}")
        if "\u2014" in text or "\u2013" in text:
            raise ValueError("no em dash or en dash")
        return text


class DataConfig(_Strict):
    retention_days: int = Field(default=90, ge=1, le=365)


class GuardrailsConfig(_Strict):
    timezone: str
    email: EmailGuardrails
    linkedin: LinkedInGuardrails
    x: XGuardrails
    social: SocialGuardrails
    stop_contact_on_reply: list[str]
    pause_on_reply: list[str] = Field(default_factory=list)
    compliance: ComplianceConfig
    data: DataConfig = Field(default_factory=DataConfig)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @field_validator("stop_contact_on_reply")
    @classmethod
    def _stop(cls, value: list[str]) -> list[str]:
        missing = STOP_REPLY_CLASSES - set(value)
        if missing:
            raise ValueError(f"stop_contact_on_reply must include {sorted(missing)}")
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


# ---------- env ----------


class EnvSettings(BaseSettings):
    """Every name in .env.example. Secrets are SecretStr; values are never logged."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True
    )

    LLM_BASE_URL: str = FIREWORKS_BASE_URL  # P2: the AI Gateway /compat URL
    FIREWORKS_API_KEY: SecretStr | None = None
    CF_AIG_TOKEN: SecretStr | None = None
    TAVILY_API_KEY: SecretStr | None = None
    EXA_API_KEY: SecretStr | None = None
    CONTEXT_DEV_API_KEY: SecretStr | None = None
    BRIGHTDATA_API_KEY: SecretStr | None = None
    BRIGHTDATA_UNLOCKER_ZONE: str | None = None
    BRIGHTDATA_SERP_ZONE: str | None = None
    REOON_API_KEY: SecretStr | None = None
    MV_WEBHOOK_URL: SecretStr | None = None
    PROSPEO_API_KEY: SecretStr | None = None
    HUNTER_API_KEY: SecretStr | None = None
    GETPROSPECT_API_KEY: SecretStr | None = None
    AGENTMAIL_API_KEY: SecretStr | None = None
    AGENTMAIL_INBOX: str | None = None
    AIRTABLE_TOKEN: SecretStr | None = None
    AIRTABLE_BASE_ID: str | None = None
    ATTIO_API_KEY: SecretStr | None = None
    SLACK_BOT_TOKEN: SecretStr | None = None
    SLACK_APPROVAL_CHANNEL: str | None = None
    SLACK_ERROR_CHANNEL: str | None = None
    SENTRY_DSN: SecretStr | None = None  # Sentry error tracker (services/sentry.py)
    SENTRY_AUTH_TOKEN: SecretStr | None = None  # laptop only: read Sentry issues, never on Render
    TYPESAFE_API_KEY: SecretStr | None = None
    TEMPORAL_ADDRESS: str | None = None
    TEMPORAL_NAMESPACE: str | None = None
    TEMPORAL_API_KEY: SecretStr | None = None
    WEBHOOK_SECRET: SecretStr | None = None  # Context.dev monitor webhook secret
    AGENTMAIL_WEBHOOK_SECRET: SecretStr | None = None
    SLACK_SIGNING_SECRET: SecretStr | None = None
    SLACK_APPROVER_IDS: str | None = None
    DASHBOARD_USER: SecretStr | None = None
    DASHBOARD_PASSWORD: SecretStr | None = None
    SOCIAL_ENABLED: bool = False
    SANDBOX_EMAIL: str | None = None  # set = sandbox mode (docs/sandbox.md)
    # Sandbox on the one deployed system (Render + Temporal Cloud), docs/sandbox.md section 10:
    SANDBOX_ALLOW_CLOUD: bool = False  # true: sandbox may use a remote Temporal address
    SANDBOX_LEDGER: bool = True  # false: no undo ledger, data stays, pasted rows are read
    OUTREACH_CONFIG_DIR: Path = Path("config")

    @field_validator("SANDBOX_EMAIL")
    @classmethod
    def _sandbox_email(cls, value: str | None) -> str | None:
        return parse_sandbox_email(value)  # ValueError: refuse to start

    def value(self, name: str) -> str | None:
        """Plain value of a field, or None when unset or blank."""
        raw = getattr(self, name)
        if raw is None:
            return None
        text = raw.get_secret_value() if isinstance(raw, SecretStr) else str(raw)
        return text if text.strip() else None

    def require(self, *names: str) -> None:
        """ConfigError naming every missing/blank variable (names only, never values)."""
        missing = [n for n in names if self.value(n) is None]
        if missing:
            raise ConfigError(
                "missing environment variables: " + ", ".join(missing) + " (see .env.example)"
            )


# ---------- loader ----------


class RoleCopy(_Strict):
    offer: str = ""
    proof: str = ""

    @field_validator("offer", "proof")
    @classmethod
    def _plain(cls, value: str) -> str:
        text = (value or "").strip()
        if "{{" in text:
            raise ValueError("no {{placeholders}}: leave it empty instead")
        if "\u2014" in text or "\u2013" in text:
            raise ValueError("no em dash or en dash")
        return text


class PlaybookConfig(_Strict):
    """Default offer + proof per role group (see outreach.domain.pitch.ROLE_GROUPS)."""

    gtm: RoleCopy = Field(default_factory=RoleCopy)
    ceo: RoleCopy = Field(default_factory=RoleCopy)
    president_coo: RoleCopy = Field(default_factory=RoleCopy)
    cto: RoleCopy = Field(default_factory=RoleCopy)
    other: RoleCopy = Field(default_factory=RoleCopy)

    def for_role(self, role: str) -> RoleCopy:
        value = getattr(self, role, None)
        return value if isinstance(value, RoleCopy) else self.other


class AppConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    settings: SettingsConfig
    guardrails: GuardrailsConfig
    playbook: PlaybookConfig = Field(default_factory=PlaybookConfig)
    warnings: list[str] = Field(default_factory=list)


def _read_yaml(path: Path) -> object:
    if not path.is_file():
        raise ConfigError(f"{path}: file not found")
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc


def _format_errors(path: Path, exc: ValidationError) -> str:
    lines = [f"{path}: invalid config"]
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        lines.append(f"  {loc}: {err['msg']}")
    return "\n".join(lines)


def _collect_warnings(settings: SettingsConfig, guardrails: GuardrailsConfig) -> list[str]:
    warnings: list[str] = []
    for role in settings.models_unverified:
        msg = f"model for role {role.value} is unverified ({settings.models[role]})"
        if role is ModelRole.BRAIN_VISION:
            msg += "; must be vision-capable"
        warnings.append(msg + "; verify in the Fireworks catalog")
    for field, val in settings.copy_.model_dump().items():
        if "{{" in str(val):
            warnings.append(f"settings.copy.{field} is still a placeholder")
    if "{{" in guardrails.compliance.postal_address:
        warnings.append(
            "guardrails.compliance.postal_address is a placeholder; no email can be sent"
        )
    if not guardrails.email.warmed_domains:
        warnings.append("guardrails.email.warmed_domains is empty; no email can be sent")
    return warnings


def load_config(config_dir: Path | str = Path("config")) -> AppConfig:
    base = Path(config_dir)
    settings_path = base / "settings.yaml"
    guardrails_path = base / "guardrails.yaml"
    try:
        settings = SettingsConfig.model_validate(_read_yaml(settings_path))
    except ValidationError as exc:
        raise ConfigError(_format_errors(settings_path, exc)) from None
    try:
        guardrails = GuardrailsConfig.model_validate(_read_yaml(guardrails_path))
    except ValidationError as exc:
        raise ConfigError(_format_errors(guardrails_path, exc)) from None
    playbook_path = base / "playbook.yaml"
    playbook = PlaybookConfig()
    if playbook_path.is_file():
        try:
            playbook = PlaybookConfig.model_validate(_read_yaml(playbook_path) or {})
        except ValidationError as exc:
            raise ConfigError(_format_errors(playbook_path, exc)) from None
    warnings = _collect_warnings(settings, guardrails)
    empty = [r for r in ("gtm", "ceo", "president_coo", "cto", "other")
             if not playbook.for_role(r).offer]  # fmt: skip
    if empty:
        warnings.append(
            f"playbook.yaml: no offer for {', '.join(empty)}; those founders are not drafted "
            "unless founders.offer is set in Airtable"
        )
    for w in warnings:
        log.warning("config_warning", extra={"warning": w})
    return AppConfig(settings=settings, guardrails=guardrails, playbook=playbook,
                     warnings=warnings)  # fmt: skip
