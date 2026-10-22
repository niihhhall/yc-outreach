"""Finder APIs (Prospeo, Hunter, GetProspect) over MockTransport + verified-guess step.
Synthetic data only (example.com, "Ada Example")."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from outreach.actions.email_waterfall import EmailWaterfall
from outreach.adapters.email import FinderHit, FinderQuery
from outreach.adapters.research import ExtractResult
from outreach.domain import Company, Confidence, EmailSource, EmailStatus, Founder, Stage
from outreach.errors import AuthError, ConfigError
from outreach.services.budget import DailyBudget
from outreach.services.finders import GetProspectFinder, HunterFinder, ProspeoFinder
from outreach.services.memory_store import InMemoryStore
from outreach.services.verifiers import BudgetedVerifier
from tests.unit.test_airtable import Recorder
from tests.unit.test_email_waterfall import FakeVerifier
from tests.unit.test_research import FakeResearcher

IST = ZoneInfo("Asia/Kolkata")
Q = FinderQuery(
    "Ada Example", "example.com", "Example Co", "https://www.linkedin.com/in/ada-example"
)


def _mk(cls: Any, rec: Recorder, tmp_path: Path, limit: float = 10) -> Any:
    client = httpx.Client(transport=httpx.MockTransport(rec))
    budget = DailyBudget("f", limit, tz=IST, directory=tmp_path)
    return cls("key-1", budget, client=client, sleep=lambda _s: None)


def _budget_used(tmp_path: Path) -> float:
    return DailyBudget("f", 10, tz=IST, directory=tmp_path).used()


# ---------- Prospeo ----------


def test_prospeo_uses_linkedin_url_and_parses(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(200, json={
        "error": False, "free_enrichment": False,
        "person": {"email": {"status": "VERIFIED", "email": "Ada@Example.com"}},
    }))  # fmt: skip
    hit = _mk(ProspeoFinder, rec, tmp_path).find(Q)
    assert hit == FinderHit("ada@example.com", "prospeo")
    assert rec.body()["data"] == {"linkedin_url": "https://www.linkedin.com/in/ada-example"}
    assert rec.requests[0].headers["X-KEY"] == "key-1"
    assert _budget_used(tmp_path) == 1


def test_prospeo_name_fallback_no_match_and_errors(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(400, json={"error": True, "error_code": "NO_MATCH"}))
    no_li = FinderQuery("Ada Example", "example.com")
    assert _mk(ProspeoFinder, rec, tmp_path).find(no_li) is None
    assert rec.body()["data"] == {"full_name": "Ada Example", "company_website": "example.com"}
    assert _budget_used(tmp_path) == 0  # NO_MATCH is free
    bad = Recorder(httpx.Response(400, json={"error": True, "error_code": "INVALID_API_KEY"}))
    with pytest.raises(AuthError):
        _mk(ProspeoFinder, bad, tmp_path).find(Q)
    other = Recorder(httpx.Response(200, json={"error": False, "person": {"email": {
        "email": "ada@gmail.com"}}}))  # fmt: skip
    assert _mk(ProspeoFinder, other, tmp_path).find(Q) is None  # off-domain never used


def test_prospeo_out_of_credits_stops_calling(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(400, json={"error": True, "error_code": "INSUFFICIENT_CREDITS"}))
    p = _mk(ProspeoFinder, rec, tmp_path)
    assert p.find(Q) is None
    assert p.find(Q) is None
    assert len(rec.requests) == 1


def test_budget_zero_never_calls(tmp_path: Path) -> None:
    for cls in (ProspeoFinder, HunterFinder, GetProspectFinder):
        rec = Recorder()
        assert _mk(cls, rec, tmp_path / cls.__name__, limit=0).find(Q) is None
        assert rec.requests == []


def test_missing_key() -> None:
    with pytest.raises(ConfigError, match="HUNTER_API_KEY"):
        HunterFinder("", DailyBudget("f", 1, tz=IST))


# ---------- Hunter ----------


def test_hunter_published_source_on_company_domain(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(200, json={"data": {
        "email": "ada@example.com", "score": 95,
        "sources": [
            {"uri": "https://blog.other.org/x", "still_on_page": True},
            {"uri": "https://www.example.com/team", "still_on_page": True},
        ],
    }}))  # fmt: skip
    hit = _mk(HunterFinder, rec, tmp_path).find(Q)
    assert hit == FinderHit("ada@example.com", "hunter", "https://www.example.com/team")
    params = rec.requests[0].url.params
    assert (params["first_name"], params["last_name"], params["domain"]) == (
        "ada", "example", "example.com",
    )  # fmt: skip
    assert rec.requests[0].headers["X-API-KEY"] == "key-1"


def test_hunter_no_email_free_and_limits(tmp_path: Path) -> None:
    empty = Recorder(httpx.Response(200, json={"data": {"email": None}}))
    assert _mk(HunterFinder, empty, tmp_path).find(Q) is None
    assert _budget_used(tmp_path) == 0
    with pytest.raises(AuthError):
        _mk(HunterFinder, Recorder(httpx.Response(401)), tmp_path).find(Q)
    limited = Recorder(httpx.Response(429))
    h = _mk(HunterFinder, limited, tmp_path)
    assert h.find(Q) is None
    assert h.find(Q) is None
    assert len(limited.requests) == 1


# ---------- GetProspect ----------


def test_getprospect_valid_only(tmp_path: Path) -> None:
    data = {"email": "ada@example.com", "status": "valid", "domain_status": "accept_all"}
    ok = Recorder(httpx.Response(200, json={"success": True, "data": data}))
    assert _mk(GetProspectFinder, ok, tmp_path).find(Q) == FinderHit(
        "ada@example.com", "getprospect"
    )
    assert ok.body() == {"data": {"full_name": "Ada Example", "domain": "example.com"}}
    assert ok.requests[0].headers["x-api-key"] == "key-1"
    nf = Recorder(httpx.Response(200, json={"data": {"email": None, "status": "not_found"}}))
    assert _mk(GetProspectFinder, nf, tmp_path / "b").find(Q) is None
    assert _mk(GetProspectFinder, Recorder(httpx.Response(408)), tmp_path).find(Q) is None
    with pytest.raises(AuthError):
        _mk(GetProspectFinder, Recorder(httpx.Response(401)), tmp_path).find(Q)


# ---------- waterfall: finders + guesses ----------


class FakeFinder:
    def __init__(self, name: str, hit: FinderHit | None) -> None:
        self.name = name
        self.hit = hit
        self.calls = 0

    def find(self, query: FinderQuery) -> FinderHit | None:
        self.calls += 1
        return self.hit


def _setup(finders: list[Any], verifier: FakeVerifier, *, guess: bool = False,
           guess_verifier: Any = None) -> tuple[EmailWaterfall, InMemoryStore, str]:  # fmt: skip
    store = InMemoryStore()
    c = store.create_company(Company(
        name="Example Co", yc_url="https://www.ycombinator.com/companies/example-co",
        website="https://example.com/", stage=Stage.RESEARCH))  # fmt: skip
    assert c.id is not None
    f = store.create_founder(Founder(company_id=c.id, name="Ada Example", stage=Stage.RESEARCH))
    assert f.id is not None
    wf = EmailWaterfall(store, verifier, FakeResearcher(ExtractResult()), finders,
                        guess=guess, guess_verifier=guess_verifier)  # fmt: skip
    return wf, store, f.id


def test_finders_called_lazily_in_order() -> None:
    first = FakeFinder("prospeo", FinderHit("ada.e@example.com", "prospeo"))
    second = FakeFinder("hunter", FinderHit("ada@example.com", "hunter"))
    wf, store, fid = _setup([first, second], FakeVerifier({}))
    wf.process_founder(fid)
    f = store.get_founder(fid)
    assert (f.email, f.email_source, f.confidence) == (
        "ada.e@example.com", EmailSource.FINDER, Confidence.MEDIUM,
    )  # fmt: skip
    assert second.calls == 0  # no credit spent once the first finder's hit verified


def test_invalid_finder_hit_falls_to_next_and_published_source_upgrades() -> None:
    first = FakeFinder("prospeo", FinderHit("old@example.com", "prospeo"))
    second = FakeFinder(
        "hunter", FinderHit("ada@example.com", "hunter", "https://example.com/team")
    )
    v = FakeVerifier({"old@example.com": EmailStatus.INVALID}, EmailStatus.CATCH_ALL)
    wf, store, fid = _setup([first, second], v)
    res = wf.process_founder(fid)
    f = store.get_founder(fid)
    assert (f.email, f.email_source, f.confidence) == (
        "ada@example.com", EmailSource.PUBLISHED, Confidence.CONFIRMED,
    )  # fmt: skip
    assert res.data["tried"] == ["finder:invalid", "published:catch_all"]


def test_guess_on_honest_domain_is_medium() -> None:
    probe_and_guess = FakeVerifier(
        {"ada.example@example.com": EmailStatus.VALID}, EmailStatus.INVALID
    )
    wf, store, fid = _setup([], FakeVerifier({}), guess=True, guess_verifier=probe_and_guess)
    res = wf.process_founder(fid)
    f = store.get_founder(fid)
    assert (f.email, f.email_source, f.confidence) == (
        "ada.example@example.com", EmailSource.GUESS, Confidence.MEDIUM,
    )  # fmt: skip
    assert probe_and_guess.calls[0].startswith("zq7x-")  # catch-all probe first
    assert probe_and_guess.calls[1:] == ["ada@example.com", "ada.example@example.com"]
    assert res.data["tried"] == ["guess:invalid", "guess:valid"]


def test_no_guessing_on_catch_all_domain() -> None:
    catch_all = FakeVerifier({}, EmailStatus.CATCH_ALL)
    wf, store, fid = _setup([], FakeVerifier({}), guess=True, guess_verifier=catch_all)
    res = wf.process_founder(fid)
    assert store.get_founder(fid).email is None
    assert len(catch_all.calls) == 1  # only the probe
    assert "no guessing: domain probe returned catch_all" in res.data["notes"]


def test_guess_unknown_is_not_accepted() -> None:
    v = FakeVerifier({}, EmailStatus.UNKNOWN)
    v.results = {}
    probe = FakeVerifier({"ada@example.com": EmailStatus.UNKNOWN}, EmailStatus.INVALID)
    wf, store, fid = _setup([], v, guess=True, guess_verifier=probe)
    res = wf.process_founder(fid)
    assert store.get_founder(fid).email is None
    assert res.data["result"] == "no usable email (unverifiable)"


def test_budgeted_verifier(tmp_path: Path) -> None:
    inner = FakeVerifier({})
    b = BudgetedVerifier(inner, DailyBudget("g", 1, tz=IST, directory=tmp_path))
    assert b.verify("a@example.com").status is EmailStatus.VALID
    second = b.verify("b@example.com")
    assert second.skipped
    assert inner.calls == ["a@example.com"]


# ---------- colleague pattern ----------


def _with_colleague(colleague_email: str) -> tuple[InMemoryStore, str]:
    store = InMemoryStore()
    c = store.create_company(
        Company(
            name="Example Co",
            yc_url="https://www.ycombinator.com/companies/example-co",
            website="https://example.com/",
            stage=Stage.RESEARCH,
        )
    )
    assert c.id is not None
    store.create_founder(
        Founder(
            company_id=c.id, name="Bo Example", email=colleague_email,
            email_source=EmailSource.FINDER, email_status=EmailStatus.VALID,
            confidence=Confidence.MEDIUM, stage=Stage.VERIFY,
        )
    )  # fmt: skip
    ada = store.create_founder(Founder(company_id=c.id, name="Ada Lovelace", stage=Stage.RESEARCH))
    assert ada.id is not None
    return store, ada.id


def _wf(store: InMemoryStore, guess_verifier: FakeVerifier) -> EmailWaterfall:
    return EmailWaterfall(
        store, FakeVerifier({}), FakeResearcher(ExtractResult()), [],
        guess=False, guess_verifier=guess_verifier,
    )  # fmt: skip


def test_colleague_pattern_valid_is_medium() -> None:
    store, ada = _with_colleague("bo@example.com")  # colleague uses first@
    v = FakeVerifier({"ada@example.com": EmailStatus.VALID}, EmailStatus.INVALID)
    res = _wf(store, v).process_founder(ada)
    f = store.get_founder(ada)
    assert (f.email, f.email_source, f.confidence) == (
        "ada@example.com", EmailSource.GUESS, Confidence.MEDIUM,
    )  # fmt: skip
    assert res.data["tried"] == ["colleague:valid"]


def test_colleague_pattern_on_catch_all_is_low_and_never_sendable() -> None:
    store, ada = _with_colleague("bo.example@example.com")  # first.last@
    v = FakeVerifier({}, EmailStatus.CATCH_ALL)
    res = _wf(store, v).process_founder(ada)
    f = store.get_founder(ada)
    assert (f.email, f.confidence) == ("ada.lovelace@example.com", Confidence.LOW)
    assert "not sent" in res.data["result"]


def test_low_colleagues_are_not_learnt_from() -> None:
    store, ada = _with_colleague("bo@example.com")
    bo = next(
        f for f in store.list_founders(store.get_founder(ada).company_id) if f.name == "Bo Example"
    )
    bo.confidence = Confidence.LOW
    store.update_founder(bo)
    v = FakeVerifier({}, EmailStatus.VALID)
    _wf(store, v).process_founder(ada)
    assert store.get_founder(ada).email is None
    assert v.calls == []
