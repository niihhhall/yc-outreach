"""Store deletes (sandbox cleanup only): InMemoryStore and AirtableStore."""

from __future__ import annotations

import httpx
import pytest

from outreach.domain import EventType, SuppressionReason
from outreach.domain.models import Event, Suppression
from outreach.errors import NotFoundError
from outreach.services.memory_store import InMemoryStore
from tests.conftest import make_company, make_draft, make_founder
from tests.unit.test_airtable import Recorder, ok, store_with
from tests.unit.test_send import NOW

TABLES = ["companies", "founders", "drafts", "events", "suppressions"]
METHOD = {"companies": "delete_company", "founders": "delete_founder", "drafts": "delete_draft",
          "events": "delete_event", "suppressions": "delete_suppression"}  # fmt: skip
RID = "recABCDEFGHIJKLMN"


def test_inmemory_delete_each_table() -> None:
    s = InMemoryStore()
    c = s.create_company(make_company())
    f = s.create_founder(make_founder(id=None, company_id=c.id))
    d = s.create_draft(make_draft(id=None, founder_id=f.id))
    e = s.add_event(Event(founder_id=f.id, type=EventType.REPLY, at=NOW))
    sup = s.add_suppression(Suppression(founder_id=f.id, reason=SuppressionReason.MANUAL, at=NOW))
    keep = s.add_suppression(Suppression(founder_id="recOTHER00000001",
                                         reason=SuppressionReason.MANUAL, at=NOW))  # fmt: skip
    for method, rid in (("delete_suppression", sup.id), ("delete_event", e.id),
                        ("delete_draft", d.id), ("delete_founder", f.id),
                        ("delete_company", c.id)):  # fmt: skip
        assert rid is not None
        getattr(s, method)(rid)
    assert s.list_events(f.id or "") == []
    assert [x.id for x in s.list_suppressions()] == [keep.id]
    assert s.list_drafts() == []
    assert s.list_companies() == []
    with pytest.raises(NotFoundError):
        s.get_founder(f.id or "")


@pytest.mark.parametrize("table", TABLES)
def test_inmemory_delete_missing_raises_notfound(table: str) -> None:
    with pytest.raises(NotFoundError):
        getattr(InMemoryStore(), METHOD[table])(RID)


@pytest.mark.parametrize("table", TABLES)
def test_airtable_delete_each_table_uses_delete_method(table: str) -> None:
    rec = Recorder(ok({"deleted": True, "id": RID}))
    getattr(store_with(rec), METHOD[table])(RID)
    (req,) = rec.requests
    assert req.method == "DELETE"
    assert req.url.path.endswith(f"/{table}/{RID}")


@pytest.mark.parametrize("table", TABLES)
def test_airtable_delete_404_is_notfound(table: str) -> None:
    rec = Recorder(httpx.Response(404, json={"error": "NOT_FOUND"}))
    with pytest.raises(NotFoundError):
        getattr(store_with(rec), METHOD[table])(RID)


@pytest.mark.parametrize("bad", ["", "rec123", "appABCDEFGHIJKLMN", "recABCDEFGHIJKLM/", "x"])
def test_airtable_delete_rejects_bad_record_id(bad: str) -> None:
    rec = Recorder()
    with pytest.raises(ValueError, match="invalid Airtable record id"):
        store_with(rec).delete_founder(bad)
    assert rec.requests == []
