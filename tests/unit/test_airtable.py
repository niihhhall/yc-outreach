"""AirtableStore request/response tests over httpx.MockTransport (no formula evaluation)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from outreach.domain import (
    Channel,
    Event,
    EventType,
    RecordKind,
    ReviewStatus,
    Stage,
    SuppressionReason,
    suppression_for,
)
from outreach.domain.stages import identity_sha256
from outreach.errors import AuthError, ConfigError, NotFoundError, VendorError
from outreach.services.airtable import AirtableStore, from_record, q, to_fields
from outreach.services.http import RateLimiter
from tests.conftest import make_company, make_draft, make_founder

BASE = "appBASE0000000001"
ROOT = f"https://api.airtable.com/v0/{BASE}"
AT = datetime(2026, 10, 21, 8, tzinfo=UTC)
Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, *responses: httpx.Response | Handler) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        nxt = self.responses.pop(0)
        return nxt(request) if callable(nxt) else nxt

    def body(self, i: int = -1) -> Any:
        return json.loads(self.requests[i].content)

    def param(self, name: str, i: int = -1) -> str | None:
        return self.requests[i].url.params.get(name)


def ok(payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=payload)


def store_with(rec: Recorder, sleeps: list[float] | None = None) -> AirtableStore:
    log = sleeps if sleeps is not None else []
    return AirtableStore(
        "patTEST",
        BASE,
        client=httpx.Client(transport=httpx.MockTransport(rec)),
        limiter=RateLimiter(rate=1e9),
        sleep=log.append,
    )


def founder_rec(**fields: Any) -> dict[str, Any]:
    return {"id": "recFOUNDER0000001", "createdTime": "2026-10-21T00:00:00.000Z", "fields": fields}


def test_config_errors() -> None:
    with pytest.raises(ConfigError, match="AIRTABLE_TOKEN"):
        AirtableStore("", BASE)
    with pytest.raises(ConfigError, match="AIRTABLE_BASE_ID"):
        AirtableStore("pat", "not-a-base")


def test_formula_quoting() -> None:
    assert q("O'Example") == "'O\\'Example'"
    assert q("a\\b") == "'a\\\\b'"


def test_auth_header_and_url() -> None:
    rec = Recorder(ok(founder_rec(name="Ada Example", company_id="recCOMPANY0000001")))
    store_with(rec).get_founder("recFOUNDER0000001")
    req = rec.requests[0]
    assert req.method == "GET"
    assert str(req.url) == f"{ROOT}/founders/recFOUNDER0000001"
    assert req.headers["Authorization"] == "Bearer patTEST"


def test_minimal_record_parses_with_defaults() -> None:
    f = from_record(
        type(make_founder()), founder_rec(name="Ada Example", company_id="recCOMPANY0000001")
    )
    assert f.title is None
    assert f.email is None
    assert f.stage is None
    d = from_record(
        type(make_draft()),
        {
            "id": "recDRAFT000000001",
            "fields": {"founder_id": "recF", "channel": "email", "body": "x"},
        },
    )
    assert d.approved is False  # unchecked checkbox is omitted by Airtable


def test_unknown_and_link_fields_dropped() -> None:
    f = from_record(
        type(make_founder()),
        founder_rec(
            name="Ada Example",
            company_id="recCOMPANY0000001",
            company=["recCOMPANY0000001"],
            operator_notes="added in the UI",
        ),
    )
    assert f.company_id == "recCOMPANY0000001"


def test_create_writes_link_text_id_and_key_never_typecast() -> None:
    rec = Recorder(
        lambda r: ok(
            {"records": [{"id": "recDRAFT000000001", **json.loads(r.content)["records"][0]}]}
        )
    )
    d = store_with(rec).create_draft(make_draft(id=None))
    body = rec.body()
    assert "typecast" not in body
    fields = body["records"][0]["fields"]
    assert fields["founder"] == ["recFOUNDER0000001"]
    assert fields["founder_id"] == "recFOUNDER0000001"
    assert fields["key"] == "recFOUNDER0000001:email"
    assert fields["approved"] is True
    assert "sent_at" not in fields  # create omits None
    assert d.id == "recDRAFT000000001"
    assert rec.requests[0].method == "POST"
    assert str(rec.requests[0].url) == f"{ROOT}/drafts"


def test_update_sends_null_to_clear() -> None:
    f = make_founder(title=None)
    fields = to_fields(f, for_update=True)
    assert fields["title"] is None
    assert fields["company"] == ["recCOMPANY0000001"]


def _reviewed_draft() -> Any:
    return make_draft(
        approved=False,
        review_status=ReviewStatus.CHANGES_REQUESTED,
        review_note="shorter, drop the second paragraph",
        reviewed_by="U0123ABCD",
        reviewed_at=AT,
        review_round=2,
    )


def test_review_fields_round_trip_through_airtable() -> None:
    d = _reviewed_draft()
    fields = to_fields(d, for_update=False)
    assert fields["review_status"] == "changes_requested"
    assert fields["review_note"] == "shorter, drop the second paragraph"
    assert fields["reviewed_by"] == "U0123ABCD"
    assert fields["reviewed_at"] == "2026-10-21T08:00:00.000Z"
    assert fields["review_round"] == 2
    back = from_record(type(d), {"id": "recDRAFT000000001", "fields": fields})
    assert back.review_status is ReviewStatus.CHANGES_REQUESTED
    assert back.review_note == d.review_note
    assert back.reviewed_by == "U0123ABCD"
    assert back.reviewed_at == AT
    assert back.review_round == 2


def test_create_sends_only_non_null_review_fields() -> None:
    fields = to_fields(make_draft(), for_update=False)
    assert fields["review_round"] == 0  # 0 is not None, so it is sent
    for name in ("review_status", "review_note", "reviewed_by", "reviewed_at"):
        assert name not in fields


def test_update_clears_review_fields_with_null() -> None:
    fields = to_fields(make_draft(), for_update=True)
    for name in ("review_status", "review_note", "reviewed_by", "reviewed_at"):
        assert fields[name] is None
    assert fields["review_round"] == 0


def test_record_without_review_fields_gets_defaults() -> None:
    d = from_record(
        type(make_draft()),
        {
            "id": "recDRAFT000000001",
            "fields": {"founder_id": "recF", "channel": "email", "body": "x"},
        },
    )
    assert d.review_status is None
    assert d.review_round == 0


def test_event_class_rename_and_datetime_format() -> None:
    e = Event(
        founder_id="recFOUNDER0000001", type=EventType.REPLY, reply_class="unsubscribe", at=AT
    )
    fields = to_fields(e, for_update=False)
    assert fields["class"] == "unsubscribe"
    assert "reply_class" not in fields
    assert fields["at"] == "2026-10-21T08:00:00.000Z"
    assert fields["key"] == "recFOUNDER0000001:reply:2026-10-21T08:00:00.000Z"
    back = from_record(Event, {"id": "recEVENT000000001", "fields": fields})
    assert back.reply_class == "unsubscribe"
    assert back.at == AT
    orphan = to_fields(Event(type=EventType.ERROR, at=AT), for_update=False)
    assert orphan["key"].startswith("-:error:")


def test_find_company_formula_and_paging() -> None:
    page1 = ok(
        {
            "records": [
                {
                    "id": "recCOMPANY0000001",
                    "fields": {"name": "A", "yc_url": "https://www.ycombinator.com/companies/a"},
                }
            ],
            "offset": "itrNEXT",
        }
    )
    page2 = ok(
        {
            "records": [
                {
                    "id": "recCOMPANY0000002",
                    "fields": {"name": "B", "yc_url": "https://www.ycombinator.com/companies/b"},
                }
            ]
        }
    )
    rec = Recorder(page1, page2)
    companies = store_with(rec).list_companies(Stage.INTAKE)
    assert [c.name for c in companies] == ["A", "B"]
    assert rec.param("filterByFormula", 0) == "{stage}='intake'"
    assert rec.param("pageSize", 0) == "100"
    assert rec.param("offset", 0) is None
    assert rec.param("offset", 1) == "itrNEXT"

    rec2 = Recorder(ok({"records": []}))
    assert (
        store_with(rec2).find_company_by_yc_url("https://www.ycombinator.com/companies/a") is None
    )
    assert rec2.param("filterByFormula") == "{yc_url}='https://www.ycombinator.com/companies/a'"


def test_find_company_excludes_id_and_skips_partial_rows() -> None:
    url = "https://www.ycombinator.com/companies/a"
    rec = Recorder(
        ok(
            {
                "records": [
                    {"id": "recPARTIAL0000001", "fields": {"yc_url": url}},  # no name yet
                    {"id": "recCOMPANY0000001", "fields": {"name": "A", "yc_url": url}},
                ]
            }
        )
    )
    found = store_with(rec).find_company_by_yc_url(url, exclude_id="recPASTED00000001")
    assert found is not None
    assert found.id == "recCOMPANY0000001"
    formula = rec.param("filterByFormula")
    assert formula is not None
    assert "RECORD_ID()!='recPASTED00000001'" in formula
    assert formula.startswith("AND(")
    with pytest.raises(ValueError, match="canonical"):
        store_with(Recorder()).find_company_by_yc_url("https://www.ycombinator.com/companies/a/")


def test_drafts_formula() -> None:
    f = AirtableStore.drafts_formula
    assert f() is None
    assert f(approved=True) == "{approved}=TRUE()"
    assert f(approved=False, sent=False) == "AND(NOT({approved}), {sent_at}='')"
    assert f(founder_id="recFOUNDER0000001", sent=True, sent_since=AT) == (
        "AND({founder_id}='recFOUNDER0000001', {sent_at}!='', "
        "IS_AFTER({sent_at}, DATETIME_PARSE('2026-10-21T08:00:00.000Z')))"
    )


def test_suppression_query() -> None:
    rec = Recorder(ok({"records": [{"id": "recSUPP0000000001", "fields": {}}]}))
    hit = store_with(rec).is_suppressed(
        email="Ada@Example.com", founder_id="recFOUNDER0000001", x_handle="@ada_example"
    )
    assert hit is True
    e, x = identity_sha256("ada@example.com"), identity_sha256("ada_example")
    assert rec.param("filterByFormula") == (
        f"OR({{email_sha256}}='{e}', {{x_sha256}}='{x}', {{founder_id}}='recFOUNDER0000001')"
    )
    assert rec.param("maxRecords") == "1"
    # nothing usable -> no request, not suppressed
    assert store_with(Recorder()).is_suppressed(email="bad", founder_id="nope") is False


def test_list_suppressions_reads_every_page() -> None:
    at = "2026-10-21T08:00:00.000Z"
    e = identity_sha256("ada@example.com")
    first = {"email_sha256": e, "reason": "unsubscribe", "at": at}
    second = {"founder_id": "recFOUNDER0000001", "reason": "manual", "at": at}
    page1 = ok({"records": [{"id": "recSUPP0000000001", "fields": first}], "offset": "itrNEXT"})
    page2 = ok({"records": [{"id": "recSUPP0000000002", "fields": second}]})
    rec = Recorder(page1, page2)
    out = store_with(rec).list_suppressions()
    assert [s.id for s in out] == ["recSUPP0000000001", "recSUPP0000000002"]
    assert rec.param("filterByFormula", 0) is None
    assert rec.param("offset", 1) == "itrNEXT"
    assert str(rec.requests[0].url).startswith(f"{ROOT}/suppressions")


def test_add_suppression_key() -> None:
    s = suppression_for(make_founder(), SuppressionReason.UNSUBSCRIBE, AT)
    fields = to_fields(s, for_update=False)
    assert fields["key"] == s.email_sha256
    assert "email" not in fields  # only hashes are stored


def test_invalid_record_id_rejected_before_request() -> None:
    rec = Recorder()
    with pytest.raises(ValueError, match="record id"):
        store_with(rec).get_founder("x' OR 1")
    with pytest.raises(ValueError, match="record id"):
        store_with(rec).list_founders("bad")
    assert rec.requests == []


@pytest.mark.parametrize(
    ("status", "exc"),
    [(401, AuthError), (403, AuthError), (404, NotFoundError), (422, VendorError)],
)
def test_error_mapping(status: int, exc: type[Exception]) -> None:
    rec = Recorder(
        httpx.Response(
            status, json={"error": {"type": "INVALID_VALUE", "message": "ada@example.com"}}
        )
    )
    with pytest.raises(exc) as info:
        store_with(rec).get_founder("recFOUNDER0000001")
    assert "ada@example.com" not in str(info.value)  # bodies never echoed
    if isinstance(info.value, VendorError):
        assert info.value.retryable is False
        assert "INVALID_VALUE" in str(info.value)


def test_429_waits_30s_then_succeeds() -> None:
    sleeps: list[float] = []
    rec = Recorder(httpx.Response(429), ok(founder_rec(name="A", company_id="recC")))
    store_with(rec, sleeps).get_founder("recFOUNDER0000001")
    assert sleeps == [30.0]


def test_post_not_retried_on_5xx() -> None:
    rec = Recorder(httpx.Response(503))
    with pytest.raises(VendorError) as info:
        store_with(rec).create_company(make_company())
    assert len(rec.requests) == 1
    assert info.value.retryable is False


def test_batch_create_chunks_of_ten() -> None:
    def echo(r: httpx.Request) -> httpx.Response:
        recs = json.loads(r.content)["records"]
        return ok({"records": [{"id": f"recCOMPANY{i:07d}", **x} for i, x in enumerate(recs)]})

    rec = Recorder(echo, echo, echo)
    companies = [
        make_company(yc_url=f"https://www.ycombinator.com/companies/c{i}") for i in range(23)
    ]
    out = store_with(rec).create_companies(companies)
    assert len(out) == 23
    assert [len(rec.body(i)["records"]) for i in range(3)] == [10, 10, 3]


class FakeAirtable:
    """Tiny stateful fake keyed by record id (no formula evaluation)."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def __call__(self, r: httpx.Request) -> httpx.Response:
        rid = r.url.path.rsplit("/", 1)[-1]
        if r.method == "POST":
            out = []
            for i, x in enumerate(json.loads(r.content)["records"]):
                new_id = f"recFAKE{len(self.rows) + i:010d}"
                self.rows[new_id] = dict(x["fields"])
                out.append({"id": new_id, "fields": self.rows[new_id]})
            return ok({"records": out})
        if r.method == "PATCH":
            row = self.rows[rid]
            for k, v in json.loads(r.content)["fields"].items():
                if v is None:
                    row.pop(k, None)
                else:
                    row[k] = v
            return ok({"id": rid, "fields": row})
        if rid not in self.rows:
            return httpx.Response(404, json={"error": "NOT_FOUND"})
        return ok({"id": rid, "fields": self.rows[rid]})


def test_stateful_create_get_patch_and_mark_stage() -> None:
    fake = FakeAirtable()
    store = AirtableStore(
        "patTEST", BASE, client=httpx.Client(transport=httpx.MockTransport(fake)),
        limiter=RateLimiter(rate=1e9), sleep=lambda _s: None,
    )  # fmt: skip
    c = store.create_company(make_company())
    assert c.id is not None
    c.summary = "Example Co does X."
    store.update_company(c)
    assert store.get_company(c.id).summary == "Example Co does X."
    store.mark_stage(RecordKind.COMPANY, c.id, Stage.RESEARCH)
    store.mark_stage(RecordKind.COMPANY, c.id, Stage.INTAKE)  # GET, no PATCH (no regression)
    assert store.get_stage(RecordKind.COMPANY, c.id) is Stage.RESEARCH
    d = store.create_draft(make_draft(id=None, channel=Channel.LI_DM, subject=None))
    assert d.id is not None
    d.approved = False
    store.update_draft(d)
    assert store.get_draft(d.id).approved is False
    with pytest.raises(NotFoundError):
        store.get_company("recMISSING0000000")


def test_blank_ui_rows_are_skipped_not_fatal() -> None:
    rows = {"records": [
        {"id": "recBLANK000000001", "fields": {}},
        {"id": "recCOMPANY0000001", "fields": {"name": "A", "yc_url": "https://www.ycombinator.com/companies/a"}},
    ]}  # fmt: skip
    companies = store_with(Recorder(ok(rows))).list_companies()
    assert [c.name for c in companies] == ["A"]


def test_find_draft_by_message_id_formula() -> None:
    draft = {"id": "recDRAFT000000001", "fields": {"founder_id": "recFOUNDER0000001",
                                                   "channel": "email", "body": "Hi"}}  # fmt: skip
    rec = Recorder(ok({"records": [draft]}), ok({"records": []}))
    store = store_with(rec)
    hit = store.find_draft_by_message_id("<a'b\\c@x>")
    assert hit is not None
    assert hit.id == "recDRAFT000000001"
    assert rec.param("filterByFormula", 0) == "{message_id}='<a\\'b\\\\c@x>'"
    assert store.find_draft_by_message_id("<none@x>") is None
    # MARKEYE-82 item 3: an id that cannot be ours is None in every store, never an error,
    # and costs no request.
    assert store.find_draft_by_message_id("") is None
    assert store.find_draft_by_message_id("x" * 999) is None
    assert len(rec.requests) == 2


def test_find_founders_by_email_formula() -> None:
    row = founder_rec(name="Ada Example", company_id="recCOMPANY0000001", email="ada@example.com")
    rec = Recorder(ok({"records": [row]}))
    found = store_with(rec).find_founders_by_email(" Ada@Example.com ")
    assert [f.id for f in found] == ["recFOUNDER0000001"]
    assert rec.param("filterByFormula") == "LOWER(TRIM({email}))='ada@example.com'"


# ---- MARKEYE-86: Airtable answers 403, not 404, for a record that was deleted ----

GONE = {"error": {"type": "INVALID_PERMISSIONS_OR_MODEL_NOT_FOUND", "message": "x"}}


def test_deleted_record_403_is_not_found_when_the_token_still_works() -> None:
    """A deleted record id answers HTTP 403 INVALID_PERMISSIONS_OR_MODEL_NOT_FOUND. One cheap
    read of the table tells that apart from a token that really lost access."""
    rec = Recorder(httpx.Response(403, json=GONE), ok({"records": []}))
    with pytest.raises(NotFoundError):
        store_with(rec).get_founder("recFOUNDER0000001")
    assert [r.method for r in rec.requests] == ["GET", "GET"]
    assert rec.requests[0].url.path.endswith("/recFOUNDER0000001")
    assert rec.requests[1].url.path.endswith("/founders")
    assert rec.param("maxRecords") == "1"


def test_403_on_a_dead_token_stays_an_auth_error() -> None:
    rec = Recorder(httpx.Response(403, json=GONE), httpx.Response(403, json=GONE))
    with pytest.raises(AuthError):
        store_with(rec).get_founder("recFOUNDER0000001")


def test_403_on_a_table_level_request_is_never_probed() -> None:
    rec = Recorder(httpx.Response(403, json=GONE))
    with pytest.raises(AuthError):
        store_with(rec).list_founders("recCOMPANY0000001")
    assert len(rec.requests) == 1


def test_other_403_types_are_not_probed() -> None:
    rec = Recorder(httpx.Response(403, json={"error": {"type": "NOT_AUTHORIZED"}}))
    with pytest.raises(AuthError):
        store_with(rec).get_founder("recFOUNDER0000001")
    assert len(rec.requests) == 1


def test_delete_of_a_deleted_record_is_not_found() -> None:
    """The sandbox cleanup relies on this: an already deleted row is 'gone', not an error.
    A write is followed by a read of that exact record, then a read of the table."""
    rec = Recorder(
        httpx.Response(403, json=GONE),  # DELETE
        httpx.Response(403, json=GONE),  # GET the record: also gone
        ok({"records": []}),  # GET the table: the token works
    )
    with pytest.raises(NotFoundError):
        store_with(rec).delete_founder("recFOUNDER0000001")
    assert [r.method for r in rec.requests] == ["DELETE", "GET", "GET"]
    assert rec.requests[1].url.path.endswith("/recFOUNDER0000001")
    assert rec.requests[2].url.path.endswith("/founders")


def test_delete_denied_on_an_existing_record_is_an_auth_error() -> None:
    """A token that can read but not delete gets the same 403 on DELETE. The record is still
    there, so cleanup must not call it gone and drop its ledger entry."""
    rec = Recorder(
        httpx.Response(403, json=GONE),  # DELETE denied
        ok(founder_rec(name="Ada Example", company_id="recCOMPANY0000001")),  # the record exists
    )
    with pytest.raises(AuthError):
        store_with(rec).delete_founder("recFOUNDER0000001")
    assert [r.method for r in rec.requests] == ["DELETE", "GET"]  # no table read needed


def test_update_denied_on_an_existing_record_is_an_auth_error() -> None:
    rec = Recorder(
        httpx.Response(403, json=GONE),  # PATCH denied
        ok(founder_rec(name="Ada Example", company_id="recCOMPANY0000001")),
    )
    founder = make_founder(id="recFOUNDER0000001", company_id="recCOMPANY0000001")
    with pytest.raises(AuthError):
        store_with(rec).update_founder(founder)
    assert rec.requests[0].method == "PATCH"


def test_a_failing_probe_falls_back_to_the_original_403() -> None:
    """The disambiguation read is only a tie-breaker. If it fails (429/5xx, retries used up),
    the caller still gets the AuthError the 403 means on its own, never a retryable
    VendorError that hides it."""
    rec = Recorder(
        httpx.Response(403, json=GONE),  # the original request
        *[httpx.Response(503) for _ in range(10)],  # the probe: down for every retry
    )
    with pytest.raises(AuthError):
        store_with(rec).get_founder("recFOUNDER0000001")


def test_a_failing_record_probe_on_a_write_falls_back_too() -> None:
    rec = Recorder(
        httpx.Response(403, json=GONE),  # DELETE
        *[httpx.Response(503) for _ in range(10)],  # the record read is down
    )
    with pytest.raises(AuthError):
        store_with(rec).delete_founder("recFOUNDER0000001")


def test_an_inconclusive_record_read_never_means_gone() -> None:
    """DELETE is denied with the 403, the read of that exact record fails (503, retries used
    up) and the table read works. The record may well exist, so it must stay an AuthError:
    calling it gone would drop its ledger entry and leave the row behind."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "DELETE":
            return httpx.Response(403, json=GONE)
        if path.endswith("/recFOUNDER0000001"):
            return httpx.Response(503)  # the record read is down
        return ok({"records": []})  # the table read works

    store = AirtableStore(
        "patTEST", BASE, client=httpx.Client(transport=httpx.MockTransport(handler)),
        limiter=RateLimiter(rate=1e9), sleep=lambda _s: None,
    )  # fmt: skip
    with pytest.raises(AuthError):
        store.delete_founder("recFOUNDER0000001")


# ---------- runs (MARKEYE-91 PR 2) ----------


def _run(**kw: Any) -> Any:
    from outreach.domain.enums import RunStatus
    from outreach.domain.models import RunRecord

    base: dict[str, Any] = {
        "run_key": "recFOUNDER0000001:draft:2026-10-21T08:00:00.000Z",
        "stage": "draft",
        "company_id": "recCOMPANY0000001",
        "founder_id": "recFOUNDER0000001",
        "status": RunStatus.FAILED,
        "error_class": "VendorError",
        "reason": "llm 503",
        "attempts": 2,
        "duration_ms": 1234,
        "workflow_id": "founder-sequence-x",
        "at": AT,
    }
    return RunRecord(**{**base, **kw})


def test_add_run_writes_the_runs_table_with_plain_fields() -> None:
    def echo(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)["records"][0]["fields"]
        return ok({"records": [{"id": "recRUN00000000001", "fields": sent}]})

    rec = Recorder(echo)
    out = store_with(rec).add_run(_run())
    assert out.id == "recRUN00000000001"
    req = rec.requests[0]
    assert req.method == "POST"
    assert str(req.url) == f"{ROOT}/runs"
    fields = rec.body()["records"][0]["fields"]
    assert fields == {"run_key": "recFOUNDER0000001:draft:2026-10-21T08:00:00.000Z",
                      "stage": "draft", "company_id": "recCOMPANY0000001",
                      "founder_id": "recFOUNDER0000001", "status": "failed",
                      "error_class": "VendorError", "reason": "llm 503", "attempts": 2,
                      "duration_ms": 1234, "workflow_id": "founder-sequence-x",
                      "at": "2026-10-21T08:00:00.000Z"}  # fmt: skip


def test_list_runs_since_filters_on_at() -> None:
    row = {"id": "recRUN00000000001", "fields": {
        "run_key": "k", "stage": "draft", "status": "failed", "attempts": 1,
        "duration_ms": 5, "at": "2026-10-21T08:00:00.000Z"}}  # fmt: skip
    rec = Recorder(ok({"records": [row, {"id": "recRUN00000000002", "fields": {}}]}))
    runs = store_with(rec).list_runs(AT)
    assert [r.id for r in runs] == ["recRUN00000000001"]  # the blank row is skipped
    assert rec.param("filterByFormula") == (
        "IS_AFTER({at}, DATETIME_PARSE('2026-10-21T08:00:00.000Z'))"
    )
    assert str(rec.requests[0].url).startswith(f"{ROOT}/runs?")


def test_list_runs_needs_an_aware_time() -> None:
    with pytest.raises(ValueError, match="timezone"):
        store_with(Recorder()).list_runs(datetime(2026, 10, 21))  # noqa: DTZ001


def test_delete_run() -> None:
    rec = Recorder(ok({"id": "recRUN00000000001", "deleted": True}))
    store_with(rec).delete_run("recRUN00000000001")
    assert rec.requests[0].method == "DELETE"
    assert str(rec.requests[0].url) == f"{ROOT}/runs/recRUN00000000001"


# ---------- events are unique by payload_ref (MARKEYE-82 item 1) ----------


def test_add_event_with_payload_ref_upserts_on_it() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)["records"][0]["fields"]
        return ok({"records": [{"id": "recEVENT000000001", "fields": sent}],
                   "createdRecords": ["recEVENT000000001"], "updatedRecords": []})  # fmt: skip

    rec = Recorder(ok({"records": []}), answer)  # lookup finds nothing, then the upsert
    e = Event(founder_id="recFOUNDER0000001", type=EventType.REPLY, reply_class="interested",
              payload_ref="<m1@example.com>", at=AT)  # fmt: skip
    out = store_with(rec).add_event(e)
    assert out.id == "recEVENT000000001"
    req = rec.requests[1]
    assert req.method == "PATCH"
    assert str(req.url) == f"{ROOT}/events"
    body = rec.body()
    assert body["performUpsert"] == {"fieldsToMergeOn": ["payload_ref"]}
    assert body["records"][0]["fields"]["payload_ref"] == "<m1@example.com>"


def test_add_event_twice_keeps_one_row() -> None:
    rows: dict[str, dict[str, Any]] = {}

    def upsert(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)["records"][0]["fields"]
        key = sent["payload_ref"]
        created = key not in rows
        rows.setdefault(key, {"id": f"recEVENT00000000{len(rows) + 1}", "fields": sent})
        rid = rows[key]["id"]
        return ok({"records": [{"id": rid, "fields": sent}],
                   "createdRecords": [rid] if created else [], "updatedRecords": [] if created else [rid]})  # fmt: skip # noqa: E501

    def lookup(_request: httpx.Request) -> httpx.Response:
        return ok({"records": list(rows.values())})

    rec = Recorder(lookup, upsert, lookup)  # second add finds the row and writes nothing
    store = store_with(rec)
    e = Event(founder_id="recFOUNDER0000001", type=EventType.REPLY, reply_class="interested",
              payload_ref="<m1@example.com>", at=AT)  # fmt: skip
    first, second = store.add_event(e), store.add_event(e)
    assert first.id == second.id
    assert len(rows) == 1


def test_add_event_without_payload_ref_still_creates() -> None:
    def echo(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)["records"][0]["fields"]
        return ok({"records": [{"id": "recEVENT000000001", "fields": sent}]})

    rec = Recorder(echo)
    e = Event(founder_id="recFOUNDER0000001", type=EventType.ERROR, at=AT)
    store_with(rec).add_event(e)
    assert rec.requests[0].method == "POST"
    assert "performUpsert" not in rec.body()


def test_list_drafts_limit_sends_max_records() -> None:
    rec = Recorder(ok({"records": []}))
    store_with(rec).list_drafts(sent=False, limit=300)
    assert rec.param("maxRecords") == "300"


def test_add_event_finds_an_existing_payload_ref_and_writes_nothing() -> None:
    """PR 30 review: look up first; only a missing row is upserted."""
    row = {"id": "recEVENT000000009", "fields": {
        "founder_id": "recFOUNDER0000001", "type": "reply", "class": "interested",
        "payload_ref": "<m1@example.com>", "at": "2026-10-21T08:00:00.000Z"}}  # fmt: skip
    rec = Recorder(ok({"records": [row]}))
    e = Event(founder_id="recFOUNDER0000001", type=EventType.REPLY, reply_class="not_now",
              payload_ref="<m1@example.com>", at=AT)  # fmt: skip
    out = store_with(rec).add_event(e)
    assert out.id == "recEVENT000000009"
    assert out.reply_class == "interested"
    assert [r.method for r in rec.requests] == ["GET"]
    assert rec.param("filterByFormula") == "{payload_ref}='<m1@example.com>'"


def test_list_drafts_limit_zero_reads_nothing() -> None:
    rec = Recorder()
    assert store_with(rec).list_drafts(limit=0) == []
    assert rec.requests == []


def test_insert_event_reads_created_from_the_upsert_answer() -> None:
    """PR 30 round 2: the upsert says whether this call created the row."""

    def lost(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)["records"][0]["fields"]
        return ok({"records": [{"id": "recEVENT000000001", "fields": sent}],
                   "createdRecords": [], "updatedRecords": ["recEVENT000000001"]})  # fmt: skip

    e = Event(founder_id="recFOUNDER0000001", type=EventType.REPLY, reply_class="interested",
              payload_ref="<m1@example.com>", at=AT)  # fmt: skip
    _, created = store_with(Recorder(lost)).insert_event(e)
    assert created is False
