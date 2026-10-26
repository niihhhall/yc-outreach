"""MARKEYE-85: Attio CRM view. Status rules, the Attio service over MockTransport, the hooks.
Synthetic data only."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from outreach.domain import Channel
from outreach.domain.crm import (
    BOUNCED,
    CONTACTED,
    CrmUpdate,
    bounce_update,
    contacted_update,
    reply_update,
)
from outreach.errors import AuthError, VendorError
from outreach.services.attio import AttioCRM
from outreach.services.http import RateLimiter
from tests.conftest import make_company, make_founder

AT = datetime(2026, 10, 26, 9, 30, tzinfo=UTC)
API = "https://api.attio.com/v2"


# ---------- status rules ----------


def test_contacted_update() -> None:
    u = contacted_update(Channel.EMAIL, AT)
    assert u == CrmUpdate(status=CONTACTED, last_contacted=date(2026, 10, 26), last_channel="email")
    assert contacted_update(Channel.LI_DM, AT).last_channel == "linkedin"
    assert contacted_update(Channel.X_DM, AT).last_channel == "x"


@pytest.mark.parametrize(
    ("cls", "status"),
    [("interested", "Interested"), ("referral", "Referral"), ("not_now", "Not now"),
     ("not_interested", "Not interested"), ("unsubscribe", "Unsubscribed"),
     ("auto_reply", "Replied"), ("human", "Replied"), ("something_new", "Replied")],
)  # fmt: skip
def test_reply_update(cls: str, status: str) -> None:
    u = reply_update(cls, AT)
    assert u.status == status
    assert u.reply_class == (cls if cls != "something_new" else None)  # unknown option omitted
    assert u.next_follow_up == (date(2026, 11, 25) if cls == "not_now" else None)


def test_bounce_update() -> None:
    assert bounce_update() == CrmUpdate(status=BOUNCED)


def test_entry_values_only_carry_set_fields() -> None:
    assert reply_update("not_now", AT).entry_values(sandbox=True) == {
        "status": "Not now", "next_follow_up": "2026-11-25", "reply_class": "not_now",
        "sandbox": True,
    }  # fmt: skip
    assert bounce_update().entry_values(sandbox=False) == {"status": "Bounced"}


# ---------- Attio service ----------


class FakeAttio:
    """A tiny in-memory Attio: companies, people and founder_outreach entries."""

    def __init__(self, *, existing_email: str | None = None) -> None:
        self.companies: dict[str, dict[str, Any]] = {}
        self.people: dict[str, dict[str, Any]] = {}
        self.entries: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        if existing_email:  # a person the operator created by hand
            self.people["pHAND"] = {"email_addresses": [existing_email], "name": "Hand Made"}

    def _id(self, prefix: str, table: dict[str, Any]) -> str:
        return f"{prefix}{len(table) + 1}"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, method = request.url.path.removeprefix("/v2"), request.method
        body = json.loads(request.content) if request.content else {}
        if method == "POST" and path.endswith("/records/query"):
            obj = path.split("/")[2]
            table = self.companies if obj == "companies" else self.people
            ((attr, cond),) = body["filter"].items()
            want = cond["$eq"] if isinstance(cond, dict) else cond
            hits = [rid for rid, v in table.items()
                    if want == v.get(attr) or want in (v.get(attr) or [])]  # fmt: skip
            return httpx.Response(200, json={"data": [{"id": {"record_id": h}} for h in hits[:1]]})
        if method == "POST" and path.startswith("/objects/") and path.endswith("/records"):
            obj = path.split("/")[2]
            table = self.companies if obj == "companies" else self.people
            rid = self._id("c" if obj == "companies" else "p", table)
            table[rid] = dict(body["data"]["values"])
            return httpx.Response(200, json={"data": {"id": {"record_id": rid}}})
        if method == "PATCH" and "/records/" in path:
            obj, rid = path.split("/")[2], path.split("/")[4]
            table = self.companies if obj == "companies" else self.people
            table[rid].update(body["data"]["values"])
            return httpx.Response(200, json={"data": {"id": {"record_id": rid}}})
        if method == "GET" and path.endswith("/entries"):
            pid = path.split("/")[4]
            data = [{"list_api_slug": "founder_outreach", "entry_id": eid}
                    for eid, e in self.entries.items() if e["parent"] == pid]  # fmt: skip
            return httpx.Response(200, json={"data": data})
        if method == "POST" and path == "/lists/founder_outreach/entries":
            eid = self._id("e", self.entries)
            self.entries[eid] = {"parent": body["data"]["parent_record_id"],
                                 **body["data"]["entry_values"]}  # fmt: skip
            return httpx.Response(200, json={"data": {"id": {"entry_id": eid}}})
        if method == "PATCH" and path.startswith("/lists/founder_outreach/entries/"):
            eid = path.rsplit("/", 1)[1]
            self.entries[eid].update(body["data"]["entry_values"])
            return httpx.Response(200, json={"data": {"id": {"entry_id": eid}}})
        return httpx.Response(404, json={})


def crm(fake: Any, *, sandbox: bool = False) -> AttioCRM:
    return AttioCRM("synthetic-token", sandbox=sandbox,
                    client=httpx.Client(transport=httpx.MockTransport(fake)),
                    limiter=RateLimiter(rate=1e9), sleep=lambda _s: None)  # fmt: skip


def company() -> Any:
    return make_company(id="recCOMPANY0000001")


def founder(**kw: Any) -> Any:
    return make_founder(id="recFOUNDER0000001", company_id="recCOMPANY0000001", **kw)


def test_first_contact_creates_company_person_and_entry() -> None:
    fake = FakeAttio()
    crm(fake).record(company(), founder(), contacted_update(Channel.EMAIL, AT))
    (c,) = fake.companies.values()
    assert c["pipeline_company_id"] == "recCOMPANY0000001"
    assert c["name"] == company().name
    (p,) = fake.people.values()
    assert p["pipeline_founder_id"] == "recFOUNDER0000001"
    assert p["company"] == [{"target_object": "companies", "target_record_id": "c1"}]
    (e,) = fake.entries.values()
    assert e == {"parent": "p1", "status": "Contacted", "last_contacted": "2026-10-26",
                 "last_channel": "email"}  # fmt: skip
    assert fake.requests[0].headers["Authorization"] == "Bearer synthetic-token"


def test_a_reply_updates_the_same_rows_without_duplicates() -> None:
    fake = FakeAttio()
    c = crm(fake)
    c.record(company(), founder(), contacted_update(Channel.EMAIL, AT))
    c.record(company(), founder(), reply_update("interested", AT))
    assert (len(fake.companies), len(fake.people), len(fake.entries)) == (1, 1, 1)
    (e,) = fake.entries.values()
    assert (e["status"], e["reply_class"], e["last_channel"]) == ("Interested", "interested",
                                                                  "email")  # fmt: skip


def test_an_existing_hand_made_person_keeps_name_and_company() -> None:
    """Only pipeline-owned fields are written onto a record the operator made."""
    fake = FakeAttio(existing_email="ada@example.com")
    crm(fake).record(company(), founder(email="ada@example.com"), bounce_update())
    assert len(fake.people) == 1
    p = fake.people["pHAND"]
    assert p["name"] == "Hand Made"
    assert "company" not in p
    assert p["pipeline_founder_id"] == "recFOUNDER0000001"


def test_sandbox_marks_the_entry() -> None:
    fake = FakeAttio()
    crm(fake, sandbox=True).record(company(), founder(), bounce_update())
    (e,) = fake.entries.values()
    assert e["sandbox"] is True


def test_errors_map_to_the_error_taxonomy() -> None:
    with pytest.raises(AuthError):
        crm(lambda _r: httpx.Response(401, json={})).record(company(), founder(), bounce_update())
    with pytest.raises(VendorError):
        crm(lambda _r: httpx.Response(400, json={"message": "bad"})).record(
            company(), founder(), bounce_update())  # fmt: skip


def test_a_blank_token_is_a_config_error() -> None:
    from outreach.errors import ConfigError

    with pytest.raises(ConfigError, match="ATTIO_API_KEY"):
        AttioCRM("  ", sandbox=False)
