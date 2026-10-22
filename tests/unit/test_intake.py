"""Stage intake with fakes: InMemoryStore, fake directory, fake page reader, fake LLM."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from outreach.actions.intake import Intake, ScreenshotCompanies, parse_url_lines
from outreach.adapters.llm import LLMResult, Message, Usage
from outreach.domain import ModelRole, Stage
from outreach.domain.yc import YCDirectoryEntry, YCProfile
from outreach.errors import VendorError
from outreach.services.memory_store import InMemoryStore
from outreach.services.yc_page import parse_yc_page
from tests.unit.test_yc_sources import PAGE

YC = "https://www.ycombinator.com/companies/"


def entry(slug: str, name: str, **kw: Any) -> YCDirectoryEntry:
    return YCDirectoryEntry(slug=slug, name=name, yc_url=YC + slug, **kw)


class FakeDirectory:
    def __init__(self, *entries: YCDirectoryEntry, fail: bool = False) -> None:
        self.entries = {e.slug: e for e in entries}
        self.fail = fail
        self.calls = 0

    def get(self, slug: str) -> YCDirectoryEntry | None:
        self.calls += 1
        if self.fail:
            raise VendorError("yc_oss", 503, "down", retryable=True)
        return self.entries.get(slug)

    def find_by_name(self, name: str) -> list[YCDirectoryEntry]:
        return [e for e in self.entries.values() if e.name.casefold() == name.strip().casefold()]


class FakePages:
    def __init__(self, *profiles: YCProfile) -> None:
        self.profiles = {p.yc_url: p for p in profiles}
        self.reads: list[str] = []

    def read(self, yc_url: str) -> YCProfile | None:
        self.reads.append(yc_url)
        return self.profiles.get(yc_url)


class FakeLLM:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls: list[tuple[ModelRole, Sequence[Message]]] = []

    def complete_json[T: BaseModel](
        self,
        role: ModelRole,
        messages: Sequence[Message],
        schema: type[T],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResult[T]:
        self.calls.append((role, messages))
        return LLMResult(schema.model_validate(self.payload), "fake", Usage(), 1)


PLYXL = entry("plyxl", "Plyxl", website="https://plyxl.com/", batch="Winter 2027")
EXAMPLE = parse_yc_page(PAGE)  # Example Co: only on the YC page, not in the directory


def make(**kw: Any) -> tuple[Intake, InMemoryStore, FakeDirectory, FakePages]:
    store = InMemoryStore()
    directory = kw.pop("directory", FakeDirectory(PLYXL))
    pages = FakePages(EXAMPLE)
    return Intake(store, directory, pages, kw.pop("llm", None)), store, directory, pages


def test_parse_url_lines() -> None:
    urls, invalid = parse_url_lines(
        [
            "# my list",
            "",
            "https://www.ycombinator.com/companies/plyxl",
            "  ycombinator.com/companies/Example-Co/?utm=x  ",
            "see https://www.ycombinator.com/companies/a, https://www.ycombinator.com/companies/b",
            "https://example.com/not-yc",
            "plyxl",
        ]
    )
    assert urls == [YC + "plyxl", YC + "example-co", YC + "a", YC + "b"]
    assert invalid == ["https://example.com/not-yc", "plyxl"]


def test_creates_from_directory_and_page_fallback() -> None:
    intake, store, _, pages = make()
    report = intake.run([YC + "plyxl", YC + "example-co"])
    assert report.ok
    assert [c.name for c in report.created] == ["Plyxl", "Example Co"]
    plyxl, example = report.created
    assert plyxl.website == "https://plyxl.com/"
    assert plyxl.batch == "Winter 2027"
    assert plyxl.stage is Stage.INTAKE
    assert example.website == "https://example.com/"
    assert pages.reads == [YC + "example-co"]  # Plyxl never hit the page
    assert len(store.list_companies(Stage.INTAKE)) == 2


def test_rerun_is_idempotent_and_input_dupes_skipped() -> None:
    intake, store, _, _ = make()
    first = intake.run([YC + "plyxl", "https://ycombinator.com/companies/PLYXL/"])
    assert len(first.created) == 1
    assert first.duplicates == [YC + "plyxl"]
    second = intake.run([YC + "plyxl"])
    assert second.created == []
    assert second.duplicates == [YC + "plyxl"]
    assert len(store.list_companies()) == 1


def test_not_found_and_invalid_never_invented() -> None:
    intake, store, _, _ = make()
    report = intake.run([YC + "ghost-co", "https://example.com"])
    assert report.created == []
    assert report.not_found == [YC + "ghost-co"]
    assert report.invalid == ["https://example.com"]
    assert store.list_companies() == []


def test_directory_outage_falls_back_to_page_once() -> None:
    directory = FakeDirectory(PLYXL, fail=True)
    intake, _, _, pages = make(directory=directory)
    report = intake.run([YC + "example-co", YC + "plyxl"])
    assert [c.name for c in report.created] == ["Example Co"]
    assert report.not_found == [YC + "plyxl"]  # fake pages don't know Plyxl
    assert directory.calls == 1  # not retried per company
    assert len(pages.reads) == 2


def test_page_error_reported_not_raised() -> None:
    class BrokenPages(FakePages):
        def read(self, yc_url: str) -> YCProfile | None:
            raise VendorError("yc_page", 200, "page format changed", retryable=False)

    intake = Intake(InMemoryStore(), FakeDirectory(PLYXL), BrokenPages())
    report = intake.run([YC + "example-co", YC + "plyxl"])
    assert [c.name for c in report.created] == ["Plyxl"]
    assert not report.ok
    assert "example-co" in report.errors[0]


def test_screenshot_resolves_links_and_names(tmp_path: Path) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG fake")
    llm = FakeLLM(
        {
            "companies": [
                {"name": "Plyxl", "yc_url": None},  # resolved by name via directory
                {"name": "Example Co", "yc_url": "ycombinator.com/companies/example-co"},
                {"name": "Unknown Startup", "yc_url": None},  # never invented
            ]
        }
    )
    intake, _, _, _ = make(llm=llm)
    report = intake.run([], image=img)
    assert sorted(c.name for c in report.created) == ["Example Co", "Plyxl"]
    assert report.unresolved == ["Unknown Startup"]
    role, msgs = llm.calls[0]
    assert role is ModelRole.BRAIN_VISION
    content = msgs[0]["content"]
    assert isinstance(content, list)
    assert content[1]["type"] == "image_url"


def test_screenshot_ambiguous_name_unresolved(tmp_path: Path) -> None:
    img = tmp_path / "shot.jpg"
    img.write_bytes(b"fake")
    directory = FakeDirectory(entry("twin-a", "Twin"), entry("twin-b", "Twin"))
    intake, _, _, _ = make(directory=directory, llm=FakeLLM({"companies": [{"name": "Twin"}]}))
    report = intake.run([], image=img)
    assert report.created == []
    assert report.unresolved == ["Twin"]


def test_screenshot_validation(tmp_path: Path) -> None:
    intake, _, _, _ = make()
    gif = tmp_path / "a.gif"
    gif.write_bytes(b"x")
    with pytest.raises(ValueError, match="needs an LLM"):
        intake.run([], image=gif)
    intake2, _, _, _ = make(llm=FakeLLM({"companies": []}))
    with pytest.raises(ValueError, match="unsupported image"):
        intake2.run([], image=gif)


def test_schema_caps_list() -> None:
    assert ScreenshotCompanies.model_json_schema()["properties"]["companies"]["maxItems"] == 200
