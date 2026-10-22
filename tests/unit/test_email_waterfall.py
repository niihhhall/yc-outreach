"""Email waterfall: pure rules, verifiers (MockTransport), GetProspect CSV, the action."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from outreach.actions.email_waterfall import EmailWaterfall
from outreach.adapters.email import FinderHit, FinderQuery, Verification
from outreach.adapters.research import ExtractResult, PageText
from outreach.domain import (
    Company,
    Confidence,
    EmailSource,
    EmailStatus,
    Founder,
    RecordKind,
    Stage,
    SuppressionReason,
)
from outreach.domain.email import (
    apply_pattern,
    confidence_for,
    domain_of,
    find_emails,
    match_published,
    name_parts,
    pattern_of,
)
from outreach.domain.models import Suppression, identity_hashes
from outreach.errors import AuthError, ConfigError, VendorError
from outreach.services.budget import DailyBudget
from outreach.services.getprospect import GetProspectCsv
from outreach.services.memory_store import InMemoryStore
from outreach.services.verifiers import (
    ChainVerifier,
    MillionVerifierWebhook,
    ReoonVerifier,
    mv_status,
    reoon_status,
)
from tests.unit.test_airtable import Recorder
from tests.unit.test_research import FakeResearcher

IST = ZoneInfo("Asia/Kolkata")
AT = datetime(2026, 10, 22, tzinfo=UTC)

# ---------- pure rules ----------


def test_name_parts_and_patterns() -> None:
    assert name_parts("Ada  Lovelace-Example") == ("ada", "lovelaceexample")
    assert name_parts("José Ñandú") == ("jose", "nandu")
    assert name_parts("Ada") is None
    assert pattern_of("ada", "Ada Example") == "first"
    assert pattern_of("ada.example", "Ada Example") == "first.last"
    assert pattern_of("aexample", "Ada Example") == "flast"
    assert pattern_of("hello", "Ada Example") is None
    assert apply_pattern("f.last", "Bo Example", "example.com") == "b.example@example.com"


def test_domain_of() -> None:
    assert domain_of("https://www.Example.com/about") == "example.com"
    assert domain_of("example.com:8080") == "example.com"
    assert domain_of(None) is None
    assert domain_of("localhost") is None


def test_find_emails_on_domain_only() -> None:
    text = (
        "Write to ada@example.com or hello@example.com. Bo: bo [at] example [dot] com. "
        "Press: press@mail.example.com. Other: x@gmail.com, y@example.org"
    )
    assert find_emails(text, "example.com") == {
        "ada@example.com", "hello@example.com", "bo@example.com", "press@mail.example.com",
    }  # fmt: skip


def test_match_published_skips_generic() -> None:
    emails = {"hello@example.com", "founders@example.com", "ada@example.com"}
    assert match_published(emails, "Ada Example") == "ada@example.com"
    assert match_published({"hello@example.com"}, "Ada Example") is None


@pytest.mark.parametrize(
    ("source", "status", "expected"),
    [
        (EmailSource.PUBLISHED, EmailStatus.VALID, Confidence.CONFIRMED),
        (EmailSource.PUBLISHED, EmailStatus.CATCH_ALL, Confidence.CONFIRMED),
        (EmailSource.PUBLISHED, EmailStatus.UNKNOWN, Confidence.CONFIRMED),
        (EmailSource.PATTERN, EmailStatus.VALID, Confidence.HIGH),
        (EmailSource.PATTERN, EmailStatus.CATCH_ALL, Confidence.HIGH),
        (EmailSource.FINDER, EmailStatus.VALID, Confidence.MEDIUM),
        (EmailSource.FINDER, EmailStatus.CATCH_ALL, Confidence.MEDIUM),
        (EmailSource.PATTERN, EmailStatus.UNKNOWN, Confidence.LOW),
        (EmailSource.FINDER, EmailStatus.UNKNOWN, Confidence.LOW),
        (EmailSource.GUESS, EmailStatus.VALID, Confidence.MEDIUM),
        (EmailSource.PUBLISHED, EmailStatus.INVALID, None),
        (EmailSource.PATTERN, EmailStatus.INVALID, None),
    ],
)
def test_confidence_table(
    source: EmailSource, status: EmailStatus, expected: Confidence | None
) -> None:
    assert confidence_for(source, status) is expected


def test_catch_all_never_confirmed_unless_published() -> None:
    for source in (EmailSource.PATTERN, EmailSource.FINDER, EmailSource.GUESS):
        assert confidence_for(source, EmailStatus.CATCH_ALL) is not Confidence.CONFIRMED


# ---------- verifiers ----------


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"status": "safe"}, EmailStatus.VALID),
        ({"status": "catch_all"}, EmailStatus.CATCH_ALL),
        ({"status": "unknown", "is_catch_all": True}, EmailStatus.CATCH_ALL),
        ({"status": "invalid"}, EmailStatus.INVALID),
        ({"status": "disposable"}, EmailStatus.INVALID),
        ({"status": "disabled"}, EmailStatus.INVALID),
        ({"status": "role_account", "is_safe_to_send": True}, EmailStatus.VALID),
        ({"status": "inbox_full"}, EmailStatus.UNKNOWN),
        ({"status": "something_new"}, EmailStatus.UNKNOWN),
    ],
)
def test_reoon_mapping(body: dict[str, Any], status: EmailStatus) -> None:
    assert reoon_status(body) is status


@pytest.mark.parametrize(
    ("result", "status"),
    [("ok", EmailStatus.VALID), ("catch_all", EmailStatus.CATCH_ALL),
     ("invalid", EmailStatus.INVALID), ("disposable", EmailStatus.INVALID),
     ("unknown", EmailStatus.UNKNOWN), ("", EmailStatus.UNKNOWN)],
)  # fmt: skip
def test_mv_mapping(result: str, status: EmailStatus) -> None:
    assert mv_status({"result": result}) is status


def _reoon(rec: Recorder, tmp_path: Path, limit: float = 20) -> ReoonVerifier:
    return ReoonVerifier(
        "reoon-test", DailyBudget("reoon", limit, tz=IST, directory=tmp_path),
        client=httpx.Client(transport=httpx.MockTransport(rec)), sleep=lambda _s: None,
    )  # fmt: skip


def test_reoon_request_budget_and_errors(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(200, json={"status": "safe"}))
    v = _reoon(rec, tmp_path)
    assert v.verify("ada@example.com").status is EmailStatus.VALID
    params = rec.requests[0].url.params
    assert params["mode"] == "power"
    assert params["email"] == "ada@example.com"
    assert DailyBudget("reoon", 20, tz=IST, directory=tmp_path).used() == 1
    empty = Recorder()
    skipped = _reoon(empty, tmp_path / "b", limit=0).verify("ada@example.com")
    assert skipped.skipped
    assert skipped.status is EmailStatus.UNKNOWN
    assert empty.requests == []
    with pytest.raises(AuthError):
        _reoon(Recorder(httpx.Response(401)), tmp_path).verify("a@example.com")
    with pytest.raises(VendorError):
        _reoon(Recorder(httpx.Response(200, json={"status": "error"})), tmp_path).verify(
            "a@example.com"
        )
    with pytest.raises(ConfigError):
        ReoonVerifier("", DailyBudget("r", 1, tz=IST, directory=tmp_path))


def test_mv_webhook(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(200, json={"email": "x", "result": "catch_all"}))
    mv = MillionVerifierWebhook(
        "https://cloud.activepieces.com/api/v1/webhooks/abc/sync",
        client=httpx.Client(transport=httpx.MockTransport(rec)), sleep=lambda _s: None,
    )  # fmt: skip
    assert mv.verify("ada@example.com").status is EmailStatus.CATCH_ALL
    assert rec.body() == {"email": "ada@example.com"}
    plain = Recorder(httpx.Response(200, text="ok"))
    not_json = MillionVerifierWebhook(
        "https://x.example.com/sync", client=httpx.Client(transport=httpx.MockTransport(plain))
    )
    with pytest.raises(VendorError, match="/sync"):
        not_json.verify("a@example.com")
    with pytest.raises(ConfigError):
        MillionVerifierWebhook("http://insecure.example.com")
    for payload, msg in (
        ({}, "Return Response"),
        ({"result": "error", "error": "No email specified"}, "No email specified"),
    ):
        rec2 = Recorder(httpx.Response(200, json=payload))
        mv2 = MillionVerifierWebhook(
            "https://x.example.com/sync", client=httpx.Client(transport=httpx.MockTransport(rec2))
        )
        with pytest.raises(VendorError, match=msg):
            mv2.verify("a@example.com")


class FakeVerifier:
    def __init__(self, results: dict[str, EmailStatus], default: EmailStatus = EmailStatus.VALID):
        self.results = results
        self.default = default
        self.calls: list[str] = []

    def verify(self, email: str) -> Verification:
        self.calls.append(email)
        return Verification(self.results.get(email, self.default), "fake")


def test_chain_verifier() -> None:
    unknown = FakeVerifier({}, EmailStatus.UNKNOWN)
    valid = FakeVerifier({})
    assert ChainVerifier(unknown, valid).verify("a@x.com").status is EmailStatus.VALID
    assert ChainVerifier(unknown).verify("a@x.com").status is EmailStatus.UNKNOWN
    invalid = FakeVerifier({}, EmailStatus.INVALID)
    fallback = FakeVerifier({})
    assert ChainVerifier(invalid, fallback).verify("a@x.com").status is EmailStatus.INVALID
    assert fallback.calls == []  # only asked on unknown

    class Broken:
        def verify(self, email: str) -> Verification:
            raise VendorError("mv", 500, "x", retryable=True)

    assert ChainVerifier(unknown, Broken()).verify("a@x.com").status is EmailStatus.UNKNOWN


def test_getprospect_csv(tmp_path: Path) -> None:
    p = tmp_path / "gp.csv"
    p.write_text(
        "\ufeffFirst Name,Last Name,Email,Company Domain\n"
        "Ada,Example,ada.e@example.com,example.com\n"
        "Bo,Example,bo@gmail.com,example.com\n",
        encoding="utf-8",
    )
    gp = GetProspectCsv(p)
    hit = gp.find(FinderQuery("Ada Example", "example.com"))
    assert hit is not None
    assert hit.email == "ada.e@example.com"
    # personal domain never used
    assert gp.find(FinderQuery("Bo Example", "example.com")) is None
    missing = GetProspectCsv(tmp_path / "missing.csv")
    assert missing.find(FinderQuery("Ada Example", "example.com")) is None


# ---------- action ----------

SITE = "https://example.com/"


def setup(
    page_text: str = "",
    *,
    verifier: FakeVerifier | None = None,
    finder: Any = None,
    names: tuple[str, ...] = ("Ada Example", "Bo Example"),
    website: str | None = SITE,
) -> tuple[EmailWaterfall, InMemoryStore, list[str], FakeVerifier, FakeResearcher]:
    store = InMemoryStore()
    c = store.create_company(
        Company(name="Example Co", yc_url="https://www.ycombinator.com/companies/example-co",
                website=website, stage=Stage.RESEARCH)
    )  # fmt: skip
    assert c.id is not None
    ids = []
    for n in names:
        f = store.create_founder(Founder(company_id=c.id, name=n, stage=Stage.RESEARCH))
        assert f.id is not None
        ids.append(f.id)
    researcher = FakeResearcher(ExtractResult(pages=(PageText(SITE, "Ex", page_text),)))
    v = verifier or FakeVerifier({})
    wf = EmailWaterfall(store, v, researcher, [finder] if finder else [])
    return wf, store, ids, v, researcher


def test_published_then_pattern() -> None:
    wf, store, (ada, bo), _v, researcher = setup("Contact Ada: ada@example.com · hello@example.com")
    results = wf.run()
    a, b = store.get_founder(ada), store.get_founder(bo)
    assert (a.email, a.email_source, a.confidence) == (
        "ada@example.com", EmailSource.PUBLISHED, Confidence.CONFIRMED,
    )  # fmt: skip
    assert (b.email, b.email_source, b.confidence) == (
        "bo@example.com", EmailSource.PATTERN, Confidence.HIGH,
    )  # fmt: skip
    assert a.stage is Stage.VERIFY
    assert results[bo].ok
    assert len(researcher.calls) == 1  # company pages fetched once for both founders
    assert researcher.calls[0] == [
        "https://example.com/", "https://example.com/about",
        "https://example.com/contact", "https://example.com/team",
    ]  # fmt: skip


def test_no_evidence_no_guess() -> None:
    wf, store, (ada, _), v, _ = setup("Email us: hello@example.com")
    res = wf.process_founder(ada)
    assert res.data["result"] == "no email found"
    f = store.get_founder(ada)
    assert f.email is None
    assert f.confidence is None
    assert f.stage is Stage.VERIFY  # done: operator sees it and goes LinkedIn first
    assert v.calls == []  # no verifier credits wasted on guesses


def test_invalid_falls_through_to_finder() -> None:
    class Finder:
        name = "fake"

        def find(self, query: FinderQuery) -> FinderHit | None:
            if query.full_name == "Bo Example":
                return FinderHit("bo.example@example.com", "fake")
            return None

    v = FakeVerifier({"bo@example.com": EmailStatus.INVALID})
    wf, store, (_, bo), _, _ = setup("ada@example.com", verifier=v, finder=Finder())
    res = wf.process_founder(bo)
    f = store.get_founder(bo)
    assert f.email == "bo.example@example.com"
    assert f.email_source is EmailSource.FINDER
    assert f.confidence is Confidence.MEDIUM
    assert res.data["tried"] == ["pattern:invalid", "finder:valid"]


def test_all_invalid_records_status() -> None:
    v = FakeVerifier({}, EmailStatus.INVALID)
    wf, store, (ada, _), _, _ = setup("ada@example.com", verifier=v)
    assert wf.process_founder(ada).data["result"] == "all candidates invalid"
    f = store.get_founder(ada)
    assert f.email is None
    assert f.email_status is EmailStatus.INVALID


def test_pattern_unknown_is_low() -> None:
    v = FakeVerifier({"bo@example.com": EmailStatus.UNKNOWN})
    wf, store, (_, bo), _, _ = setup("ada@example.com", verifier=v)
    wf.process_founder(bo)
    assert store.get_founder(bo).confidence is Confidence.LOW  # never sent to


def test_tied_patterns_give_no_pattern() -> None:
    wf, store, (_, _, cy), _v, _ = setup(
        "ada@example.com bo.example@example.com",
        names=("Ada Example", "Bo Example", "Cy Example"),
    )
    wf.process_founder(cy)
    assert store.get_founder(cy).email is None


def test_suppressed_email_never_stored() -> None:
    wf, store, (ada, _), v, _ = setup("ada@example.com")
    store.add_suppression(
        Suppression(reason=SuppressionReason.UNSUBSCRIBE, at=AT,
                    **identity_hashes(email="ada@example.com"))
    )  # fmt: skip
    res = wf.process_founder(ada)
    assert store.get_founder(ada).email is None
    assert res.data["tried"] == ["published:suppressed"]
    assert v.calls == []


def test_operator_email_is_verified_not_replaced() -> None:
    wf, store, (ada, _), v, _ = setup("ada.example@example.com")
    f = store.get_founder(ada)
    f.email = "ada.x@example.com"
    store.update_founder(f)
    wf.process_founder(ada)
    f = store.get_founder(ada)
    assert f.email == "ada.x@example.com"
    assert f.email_source is EmailSource.FINDER
    assert v.calls[0] == "ada.x@example.com"


def test_rerun_skips_and_no_website() -> None:
    wf, _store, (ada, _), v, _ = setup("ada@example.com")
    wf.process_founder(ada)
    assert wf.process_founder(ada).data == {"skipped": True}
    assert v.calls == ["ada@example.com"]
    wf2, store2, (ada2, _), _, _ = setup(website=None)
    res = wf2.process_founder(ada2)
    assert "no company website" in res.data["notes"][0]
    assert store2.get_stage(RecordKind.FOUNDER, ada2) is Stage.VERIFY


def test_vendor_error_leaves_stage_and_batch_continues() -> None:
    class Down:
        def verify(self, email: str) -> Verification:
            raise AuthError("reoon rejected the API key (401)")

    wf, store, (ada, bo), _, _ = setup("ada@example.com bo@example.com")
    wf._verifier = Down()
    results = wf.run()
    assert not results[ada].ok
    assert not results[bo].ok
    assert store.get_stage(RecordKind.FOUNDER, ada) is Stage.RESEARCH
