from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from outreach.adapters.llm import Message
from outreach.domain import ModelRole
from outreach.errors import AuthError, ConfigError, LLMParseError, VendorError
from outreach.services.openai_compat import OpenAICompatLLM, extract_json
from tests.unit.test_airtable import Recorder

MODELS = {r: f"accounts/fireworks/models/{r.value}" for r in ModelRole}
MSGS: list[Message] = [{"role": "user", "content": "List founders."}]


class Founders(BaseModel):
    names: list[str]


def completion(content: str, finish: str = "stop") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [
                {"message": {"role": "assistant", "content": content}, "finish_reason": finish}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )


def llm(rec: Recorder, **kw: Any) -> OpenAICompatLLM:
    return OpenAICompatLLM(
        base_url="https://api.example.com/v1/",
        api_key="fw-test",
        models=MODELS,
        client=httpx.Client(transport=httpx.MockTransport(rec)),
        sleep=lambda _s: None,
        **kw,
    )


def test_request_shape_and_result() -> None:
    rec = Recorder(completion('{"names": ["Ada Example"]}'))
    res = llm(rec).complete_json(ModelRole.BRAIN_CHEAP, MSGS, Founders)
    assert res.value.names == ["Ada Example"]
    assert res.attempts == 1
    assert res.usage.prompt_tokens == 10
    req = rec.requests[0]
    assert str(req.url) == "https://api.example.com/v1/chat/completions"
    assert req.headers["Authorization"] == "Bearer fw-test"
    body = rec.body(0)
    assert body["model"] == "accounts/fireworks/models/brain-cheap"
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_tokens"] == 4096
    assert body["messages"][0]["role"] == "system"
    assert "JSON Schema" in body["messages"][0]["content"]
    assert body["messages"][1] == MSGS[0]


@pytest.mark.parametrize(
    "text",
    [
        '{"names": ["A"]}',
        '<think>reasoning {not json}</think>\n```json\n{"names": ["A"]}\n```',
        'Sure! Here you go: {"names": ["A"]} Hope that helps.',
    ],
)
def test_extract_json(text: str) -> None:
    assert json.loads(extract_json(text)) == {"names": ["A"]}


def test_invalid_then_valid_is_two_calls() -> None:
    rec = Recorder(completion('{"names": "oops"}'), completion('{"names": ["A"]}'))
    res = llm(rec).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert res.attempts == 2
    assert res.usage.completion_tokens == 10
    retry_msgs = rec.body(1)["messages"]
    assert retry_msgs[-2] == {"role": "assistant", "content": '{"names": "oops"}'}
    assert "names" in retry_msgs[-1]["content"]


def test_invalid_twice_raises_parse_error() -> None:
    rec = Recorder(completion("no json here"), completion('{"wrong": 1}'))
    with pytest.raises(LLMParseError) as info:
        llm(rec).complete_json(ModelRole.BRAIN_WRITER, MSGS, Founders)
    assert len(rec.requests) == 2
    assert info.value.retryable is False
    assert info.value.role == "brain-writer"


def test_truncated_output_counts_as_parse_failure() -> None:
    rec = Recorder(completion('{"names": ["A"', "length"), completion('{"names": ["A"]}'))
    res = llm(rec).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert res.attempts == 2
    assert "truncated" in rec.body(1)["messages"][-1]["content"]


def test_429_retried_then_ok() -> None:
    rec = Recorder(httpx.Response(429), httpx.Response(502), completion('{"names": []}'))
    assert llm(rec).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders).value.names == []
    assert len(rec.requests) == 3


def test_errors() -> None:
    with pytest.raises(AuthError):
        llm(Recorder(httpx.Response(401))).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    with pytest.raises(VendorError) as info:
        llm(Recorder(httpx.Response(400))).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert info.value.retryable is False
    exhausted = Recorder(*[httpx.Response(500) for _ in range(4)])
    with pytest.raises(VendorError) as info:
        llm(exhausted).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert info.value.retryable is True


FALLBACK = "accounts/fireworks/models/fallback"


def test_fallback_on_outage() -> None:
    rec = Recorder(*[httpx.Response(503) for _ in range(4)], completion('{"names": ["A"]}'))
    res = llm(rec, fallback_model=FALLBACK).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert res.model == FALLBACK
    assert rec.body(-1)["model"] == FALLBACK
    assert len(rec.requests) == 5


def test_fallback_on_model_not_found() -> None:
    rec = Recorder(httpx.Response(404), completion('{"names": []}'))
    res = llm(rec, fallback_model=FALLBACK).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert res.model == FALLBACK


@pytest.mark.parametrize("status", [400, 401])
def test_no_fallback_on_bad_request_or_auth(status: int) -> None:
    rec = Recorder(httpx.Response(status))
    with pytest.raises((VendorError, AuthError)):
        llm(rec, fallback_model=FALLBACK).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert len(rec.requests) == 1


def test_parse_retry_stays_on_primary() -> None:
    rec = Recorder(completion("nope"), completion('{"names": []}'))
    res = llm(rec, fallback_model=FALLBACK).complete_json(ModelRole.BRAIN_FAST, MSGS, Founders)
    assert res.model == MODELS[ModelRole.BRAIN_FAST]
    assert {rec.body(i)["model"] for i in range(2)} == {MODELS[ModelRole.BRAIN_FAST]}


@pytest.mark.parametrize("key", [None, "", "   "])
def test_missing_key(key: str | None) -> None:
    with pytest.raises(ConfigError, match="FIREWORKS_API_KEY"):
        OpenAICompatLLM(base_url="https://api.example.com/v1", api_key=key, models=MODELS)


def test_missing_role() -> None:
    partial = {ModelRole.BRAIN_FAST: "m"}
    with pytest.raises(ConfigError, match="roles"):
        OpenAICompatLLM(base_url="https://api.example.com/v1", api_key="k", models=partial)
