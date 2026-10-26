"""GET /dashboard: Basic auth, masked emails, escaped output, today's drafts only."""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

import pytest

from outreach.config import load_config
from outreach.domain import Channel, GateResult
from outreach.services.memory_store import InMemoryStore
from outreach.web import auth
from tests.conftest import REPO_CONFIG, SENDER, make_company, make_draft, make_founder
from tests.unit.web_helpers import DASH_PASSWORD, DASH_USER, NOW, Web, basic, web_env

XSS = "<script>alert(1)</script>\"'"
BODY = "Hi Ada, the secret draft body text."


def seeded() -> InMemoryStore:
    store = InMemoryStore()
    c = store.create_company(make_company(name="Evil " + XSS))
    assert c.id is not None
    f = store.create_founder(make_founder(id=None, company_id=c.id, email="ada@example.com"))
    assert f.id is not None
    store.create_draft(make_draft(id=None, founder_id=f.id, subject="Hello " + XSS, body=BODY,
                                  gate_result=GateResult.HUMAN, approved=False,
                                  gate_notes="word_count, " + XSS))  # fmt: skip
    store.create_draft(make_draft(id=None, founder_id=f.id, channel=Channel.LI_NOTE,
                                  subject=None, body="note", sent_at=NOW - timedelta(hours=1),
                                  sent_from=SENDER))  # fmt: skip
    yesterday = make_draft(id=None, founder_id=f.id, channel=Channel.X_DM, subject=None,
                           body="yesterday", sent_at=NOW - timedelta(days=1), sent_from=SENDER,
                           gate_notes="sent-yesterday-marker")  # fmt: skip
    store.create_draft(yesterday)
    store.create_draft(make_draft(id=None, founder_id="recORPHAN00000001", body="orphan"))
    return store


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Web:
    return Web(load_config(REPO_CONFIG), web_env(monkeypatch), store=seeded())


@pytest.mark.parametrize(
    "authorization",
    [None, basic(DASH_USER, "wrong-password-0000000"), basic("someone", DASH_PASSWORD),
     "Basic !!!notbase64", "Basic " + "b3BlcmF0b3I=", f"Bearer {DASH_PASSWORD}", "Basic "],
    ids=["none", "wrong-password", "wrong-user", "bad-base64", "no-colon", "bearer", "empty"],
)  # fmt: skip
def test_unauthorized_is_401(web: Web, authorization: str | None) -> None:
    headers = {"Authorization": authorization} if authorization else {}
    resp = web.client.get("/dashboard", headers=headers)
    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"].startswith("Basic ")
    assert "Example" not in resp.text


def test_authorized_page_masks_and_escapes(web: Web) -> None:
    resp = web.client.get("/dashboard", headers={"Authorization": basic(DASH_USER, DASH_PASSWORD)})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    page = resp.text
    assert "ada@example.com" not in page
    assert "a***@example.com" in page
    assert "<script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;&quot;&#x27;" in page
    assert BODY not in page
    assert "li_note" in page  # sent today
    assert "sent-yesterday-marker" not in page  # sent yesterday
    assert "orphan" not in page
    h = resp.headers
    assert h["Content-Security-Policy"] == "default-src 'none'; style-src 'unsafe-inline'"
    assert (h["X-Content-Type-Options"], h["X-Frame-Options"], h["Cache-Control"]) == (
        "nosniff", "DENY", "no-store")  # fmt: skip


def test_addresses_in_free_text_are_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryStore()
    f = store.create_founder(make_founder(id=None))
    assert f.id is not None
    store.create_draft(make_draft(id=None, founder_id=f.id, approved=False,
                                  gate_notes="ask bob.smith@example.org"))  # fmt: skip
    web = Web(load_config(REPO_CONFIG), web_env(monkeypatch), store=store)
    auth_header = {"Authorization": basic(DASH_USER, DASH_PASSWORD)}
    page = web.client.get("/dashboard", headers=auth_header).text
    assert "bob.smith@example.org" not in page
    assert "b***@example.org" in page


def test_compare_digest_is_used(web: Web, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    real = secrets.compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append(1)
        return real(a, b)

    monkeypatch.setattr(auth.secrets, "compare_digest", spy)
    web.client.get("/dashboard", headers={"Authorization": basic("x", "y")})
    assert len(calls) == 2  # user and password, both always compared


def test_collect_rows_is_bounded_and_reads_only_shown_companies() -> None:
    """MARKEYE-82 item 2: no full-table reads; drafts capped at MAX_ROWS by the store."""
    from zoneinfo import ZoneInfo

    from outreach.web import dashboard

    store = seeded()
    calls: dict[str, list[Any]] = {"limits": [], "companies": [], "list_companies": []}
    real_list, real_get = store.list_drafts, store.get_company

    def list_drafts(**kw: Any) -> Any:
        calls["limits"].append(kw.get("limit"))
        return real_list(**kw)

    def get_company(cid: str) -> Any:
        calls["companies"].append(cid)
        return real_get(cid)

    store.list_drafts = list_drafts  # type: ignore[method-assign]
    store.get_company = get_company  # type: ignore[method-assign]
    store.list_companies = lambda *a, **k: calls["list_companies"].append(1)  # type: ignore[method-assign, assignment, func-returns-value]
    rows = dashboard.collect_rows(store, ZoneInfo("Asia/Kolkata"), NOW)
    assert rows
    assert calls["list_companies"] == []
    assert calls["limits"]
    assert all(n is not None and n <= dashboard.MAX_ROWS for n in calls["limits"])
    assert len(calls["companies"]) == len(set(calls["companies"]))  # one read per company


def test_memory_store_list_drafts_honours_limit() -> None:
    store = InMemoryStore()
    f = store.create_founder(make_founder(id=None))
    for ch in (Channel.EMAIL, Channel.LI_NOTE, Channel.LI_DM):
        subject = "Hello" if ch is Channel.EMAIL else None
        store.create_draft(make_draft(id=None, founder_id=f.id, channel=ch, subject=subject))
    assert len(store.list_drafts(limit=2)) == 2
    assert len(store.list_drafts()) == 3


@pytest.mark.parametrize("error", [ValueError("bad id"), "validation"])
def test_a_broken_company_row_never_fails_the_dashboard(error: Any) -> None:
    """Alex P1 / CodeRabbit on PR 30: a blank or malformed company falls back to its id."""
    from zoneinfo import ZoneInfo

    from pydantic import ValidationError

    from outreach.domain import Company
    from outreach.web import dashboard

    store = seeded()

    def broken(_cid: str) -> Any:
        if error == "validation":
            try:
                Company.model_validate({"name": ""})
            except ValidationError as exc:
                raise exc from None
        raise error

    store.get_company = broken  # type: ignore[method-assign]
    rows = dashboard.collect_rows(store, ZoneInfo("Asia/Kolkata"), NOW)
    assert rows
    assert all(r.company.startswith("rec") for r in rows)


def test_memory_store_limit_zero_is_empty() -> None:
    store = InMemoryStore()
    f = store.create_founder(make_founder(id=None))
    store.create_draft(make_draft(id=None, founder_id=f.id))
    assert store.list_drafts(limit=0) == []
