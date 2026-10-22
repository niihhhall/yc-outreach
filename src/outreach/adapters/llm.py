"""LLM Protocol. `role` is a ModelRole; the service maps it to a model via settings."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, NotRequired, Protocol, TypedDict, TypeVar

from pydantic import BaseModel

from outreach.domain.enums import ModelRole

T = TypeVar("T", bound=BaseModel)


class ImageURL(TypedDict):
    url: str  # data: URL or https URL


class TextPart(TypedDict):
    type: Literal["text"]
    text: str


class ImagePart(TypedDict):
    type: Literal["image_url"]
    image_url: ImageURL


ContentPart = TextPart | ImagePart


class Message(TypedDict):
    role: Literal["system", "user", "assistant"]
    content: str | list[ContentPart]
    name: NotRequired[str]


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass(frozen=True)
class LLMResult[V: BaseModel]:
    value: V
    model: str
    usage: Usage
    attempts: int


class LLM(Protocol):
    def complete_json(
        self,
        role: ModelRole,
        messages: Sequence[Message],
        schema: type[T],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResult[T]: ...
