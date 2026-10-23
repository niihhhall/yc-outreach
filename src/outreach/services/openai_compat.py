"""OpenAI-compatible chat client.

P1: Fireworks direct (`Authorization: Bearer FIREWORKS_API_KEY`).
P2 (gateway mode, `gateway_token` set): Cloudflare AI Gateway `/compat` endpoint with
`cf-aig-authorization`, no provider key (the gateway uses the Fireworks key stored with BYOK),
payload logging off per request, and `cf-aig-metadata` with role, stage, workflow_id.
See docs/ai-gateway.md.

Prompts and completions are never logged; only role, model, tokens, latency, attempts.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from outreach.adapters.llm import LLMResult, Message, Usage
from outreach.domain.enums import ModelRole
from outreach.errors import AuthError, ConfigError, LLMParseError, VendorError
from outreach.log import current_context
from outreach.services.http import RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)
VENDOR: Final = "llm"
_THINK = re.compile(r"^\s*<think>.*?</think>", re.DOTALL)
_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)
_GW_SHAPE: Final = "https://gateway.ai.cloudflare.com/v1/<account_id>/<gateway_id>/compat"


def _compact(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), separators=(",", ":"))


class _ParseFailureError(Exception):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def extract_json(text: str) -> str:
    """Strip a leading <think> block, then ``` fences, then fall back to the outer {...}."""
    out = _THINK.sub("", text, count=1).strip()
    fenced = _FENCE.match(out)
    if fenced:
        out = fenced.group(1).strip()
    if not (out.startswith("{") and out.endswith("}")):
        start, end = out.find("{"), out.rfind("}")
        if start == -1 or end <= start:
            raise _ParseFailureError(["no JSON object in output"])
        out = out[start : end + 1]
    return out


def _parse[M: BaseModel](text: str, schema: type[M]) -> M:
    try:
        return schema.model_validate_json(extract_json(text))
    except ValidationError as exc:
        errs = [
            f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()
        ]
        raise _ParseFailureError(errs[:20]) from exc


class OpenAICompatLLM:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None,
        models: Mapping[ModelRole, str],
        timeout_s: float = 60.0,
        max_retries: int = 3,
        default_max_tokens: int = 4096,
        fallback_model: str | None = None,
        gateway_token: str | None = None,
        custom_cost: Mapping[str, float] | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """`gateway_token` set = AI Gateway mode: `api_key` is ignored and never sent."""
        self._gateway = gateway_token is not None
        if self._gateway:
            if not gateway_token or not gateway_token.strip():
                raise ConfigError("CF_AIG_TOKEN is missing")
        elif not api_key or not api_key.strip():
            raise ConfigError("FIREWORKS_API_KEY is missing")
        if not base_url.startswith("https://"):
            raise ConfigError("LLM_BASE_URL must be an https URL")
        if self._gateway and not base_url.rstrip("/").endswith("/compat"):
            raise ConfigError(
                f"LLM_BASE_URL must be the AI Gateway OpenAI-compatible URL ({_GW_SHAPE})"
            )
        missing = [r.value for r in ModelRole if not models.get(r)]
        if missing:
            raise ConfigError(f"models missing roles: {missing}")
        self._url = base_url.rstrip("/") + "/chat/completions"
        if gateway_token is not None:
            # No provider Authorization header: the gateway then uses the BYOK stored key.
            self._headers = {
                "cf-aig-authorization": f"Bearer {gateway_token.strip()}",
                "cf-aig-collect-log-payload": "false",  # prompts hold founder data
            }
            if custom_cost is not None:
                self._headers["cf-aig-custom-cost"] = _compact(dict(custom_cost))
        else:
            self._headers = {"Authorization": f"Bearer {(api_key or '').strip()}"}
        self._models = dict(models)
        self._client = client or httpx.Client(timeout=httpx.Timeout(timeout_s, connect=10.0))
        self._policy = RetryPolicy(max_retries=max_retries)
        self._max_tokens = default_max_tokens
        self._fallback = (
            fallback_model.strip() if fallback_model and fallback_model.strip() else None
        )
        self._sleep = sleep

    def _metadata(self, role: ModelRole) -> dict[str, str] | None:
        """Gateway log metadata: role, stage, workflow_id only (no record ids, no personal data)."""
        if not self._gateway:
            return None
        ctx = current_context()
        meta = {"role": role.value}
        for key in ("stage", "workflow_id"):
            value = ctx.get(key)
            if value:
                meta[key] = value
        return meta

    def _call(
        self, payload: dict[str, Any], metadata: Mapping[str, str] | None = None
    ) -> dict[str, Any]:
        headers = dict(self._headers)
        if metadata:
            headers["cf-aig-metadata"] = _compact(dict(metadata))
        request = self._client.build_request("POST", self._url, json=payload, headers=headers)
        # POST is safe to retry here: the only side effect is cost.
        resp = send_with_retry(
            self._client,
            request,
            vendor=VENDOR,
            policy=self._policy,
            idempotent=True,
            sleep=self._sleep,
        )
        if resp.status_code in (401, 403):
            if self._gateway:
                raise AuthError(
                    f"AI Gateway rejected the request ({resp.status_code}): "
                    "check CF_AIG_TOKEN and the stored Fireworks key"
                )
            raise AuthError(f"LLM provider rejected the API key ({resp.status_code})")
        if resp.status_code >= 400:
            raise VendorError(VENDOR, resp.status_code, "request rejected", retryable=False)
        body: dict[str, Any] = resp.json()
        return body

    def _call_with_fallback(
        self, payload: dict[str, Any], metadata: Mapping[str, str] | None = None
    ) -> tuple[dict[str, Any], str]:
        """Call the role's model; on outage (retries exhausted) or 404 model, try the fallback once.

        Auth errors and parse failures never switch models.
        """
        primary = str(payload["model"])
        fallback = self._fallback
        try:
            return self._call(payload, metadata), primary
        except VendorError as exc:
            if fallback is None or fallback == primary or not (exc.retryable or exc.status == 404):
                raise
            log.warning(
                "llm_fallback",
                extra={"primary": primary, "fallback": fallback, "status": exc.status},
            )
        return self._call({**payload, "model": fallback}, metadata), fallback

    def complete_json(
        self,
        role: ModelRole,
        messages: Sequence[Message],
        schema: type[T],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResult[T]:
        model = self._models[role]
        system: Message = {
            "role": "system",
            "content": "Reply with one JSON object only, matching this JSON Schema: "
            + json.dumps(schema.model_json_schema()),
        }
        convo: list[Message] = [system, *messages]
        prompt_tokens = completion_tokens = 0
        errors: list[str] = []
        raw = ""
        metadata = self._metadata(role)
        started = time.monotonic()
        for attempt in (1, 2):
            body, model = self._call_with_fallback(
                {
                    "model": model,
                    "messages": convo,
                    "temperature": temperature,
                    "max_tokens": max_tokens or self._max_tokens,
                    "response_format": {"type": "json_object"},
                },
                metadata,
            )
            usage = body.get("usage") or {}
            prompt_tokens += int(usage.get("prompt_tokens", 0))
            completion_tokens += int(usage.get("completion_tokens", 0))
            try:
                choice = body["choices"][0]
                raw = choice["message"].get("content") or ""
            except (KeyError, IndexError, TypeError):
                raise VendorError(VENDOR, None, "malformed response", retryable=True) from None
            try:
                if choice.get("finish_reason") == "length":
                    raise _ParseFailureError(["truncated (finish_reason=length)"])
                value = _parse(raw, schema)
            except _ParseFailureError as exc:
                errors = exc.errors
                log.warning(
                    "llm_parse_failed",
                    extra={"role": role.value, "model": model, "attempt": attempt},
                )
                convo = [
                    *convo,
                    {"role": "assistant", "content": raw},
                    {
                        "role": "user",
                        "content": "That output was invalid:\n"
                        + "\n".join(errors)
                        + "\nReply again with only the corrected JSON object.",
                    },
                ]
                continue
            log.info(
                "llm_call",
                extra={
                    "role": role.value,
                    "model": model,
                    "attempts": attempt,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                },
            )
            return LLMResult(
                value=value,
                model=model,
                usage=Usage(prompt_tokens, completion_tokens),
                attempts=attempt,
            )
        raise LLMParseError(role.value, model, errors, raw)

    def close(self) -> None:
        self._client.close()
