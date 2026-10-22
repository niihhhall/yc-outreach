"""Researcher Protocol: fetch public web pages as text (P1: Tavily extract)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class PageText:
    url: str
    title: str | None
    text: str


@dataclass(frozen=True)
class ExtractResult:
    pages: tuple[PageText, ...] = ()
    failed: tuple[str, ...] = ()  # URLs that could not be fetched (404, blocked, ...)
    credits: float = 0.0
    skipped_budget: bool = False  # daily credit budget exhausted; nothing fetched
    notes: tuple[str, ...] = field(default=())


class Researcher(Protocol):
    def extract(self, urls: list[str]) -> ExtractResult: ...


@dataclass(frozen=True)
class SearchResult:
    hits: tuple[PageText, ...] = ()  # url of the page + its text/snippet
    skipped: bool = False  # budget used up or vendor out of credits
    note: str | None = None


class WebSearch(Protocol):
    """Public web search (Tavily search, Exa, Bright Data SERP)."""

    name: str

    def search(self, query: str) -> SearchResult: ...
