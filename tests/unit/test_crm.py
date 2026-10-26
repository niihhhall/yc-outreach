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


# ---------- hooks: send, reply and bounce reach the CRM (best-effort) ----------


class FakeCRM:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, str, CrmUpdate]] = []
        self.fail = fail

    def record(self, company: Any, founder: Any, update: CrmUpdate) -> None:
        if self.fail:
            raise VendorError("attio", 503, "down", retryable=True)
        self.calls.append((company.id, founder.id, update))


def test_a_send_records_contacted(gcfg: Any) -> None:
    from outreach.actions.send import Sender
    from tests.unit.test_send import GOOD_DNS, NOW, FakeLock, FakeMailer, FakeVerifier, setup

    store, (did,) = setup(gcfg)
    crm_ = FakeCRM()
    s = Sender(store, FakeMailer(), gcfg, sender_name="Sam", verifier=FakeVerifier(),
               dns=GOOD_DNS, lock=FakeLock(), now=lambda: NOW, crm=crm_)  # fmt: skip
    assert s.run().sent == [did]
    ((cid, fid, update),) = crm_.calls
    assert fid == store.get_draft(did).founder_id
    assert cid == store.get_founder(fid).company_id
    assert update == contacted_update(Channel.EMAIL, NOW)
    s.run(dry_run=True)
    assert len(crm_.calls) == 1  # a dry run never writes


def test_a_crm_failure_never_stops_a_send(gcfg: Any, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from outreach.actions.send import Sender
    from tests.unit.test_send import GOOD_DNS, NOW, FakeLock, FakeMailer, FakeVerifier, setup

    store, (did,) = setup(gcfg)
    s = Sender(store, FakeMailer(), gcfg, sender_name="Sam", verifier=FakeVerifier(),
               dns=GOOD_DNS, lock=FakeLock(), now=lambda: NOW, crm=FakeCRM(fail=True))  # fmt: skip
    with caplog.at_level(logging.WARNING):
        report = s.run()
    assert report.sent == [did]
    assert report.error is None
    assert any(r.getMessage() == "crm_write_failed" for r in caplog.records)


def test_a_reply_and_a_bounce_reach_the_crm(gcfg: Any) -> None:
    from outreach.actions.track import Tracker
    from tests.unit.test_track import SENT_AT, FakeInbox, msg, setup

    store, (ceo, cto) = setup()
    crm_ = FakeCRM()
    inbox = FakeInbox([
        msg("in-1", "ada0@example.com", "Sounds great, let's talk", in_reply_to="sent-0"),
        msg("in-9", "Mail Delivery Subsystem <mailer-daemon@example.net>",
            "Address not found", subject="Delivery Status Notification", in_reply_to="sent-1"),
    ])  # fmt: skip
    from datetime import timedelta

    Tracker(store, inbox, gcfg, sender_address="ada@send.example.com",
            now=lambda: SENT_AT + timedelta(days=3), crm=crm_).sync()  # fmt: skip
    by_founder = {fid: u for _, fid, u in crm_.calls}
    assert by_founder[ceo].status == "Interested"
    assert by_founder[cto].status == "Bounced"


def test_no_crm_without_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from outreach.config import load_config
    from outreach.services.factory import build_crm
    from tests.conftest import REPO_CONFIG
    from tests.unit.test_temporal_contract import env_with

    cfg = load_config(REPO_CONFIG)
    assert cfg.settings.providers.crm == "none"
    assert build_crm(cfg, env_with(monkeypatch, ATTIO_API_KEY="k")) is None


def test_attio_provider_needs_the_key_and_is_off_with_the_sandbox_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from outreach.config import load_config
    from outreach.errors import ConfigError
    from outreach.services.factory import build_crm
    from tests.conftest import REPO_CONFIG
    from tests.unit.test_temporal_contract import env_with

    base = load_config(REPO_CONFIG)
    providers = base.settings.providers.model_copy(update={"crm": "attio"})
    cfg = base.model_copy(update={"settings": base.settings.model_copy(
        update={"providers": providers})})  # fmt: skip
    with pytest.raises(ConfigError, match="ATTIO_API_KEY"):
        build_crm(cfg, env_with(monkeypatch))
    assert isinstance(build_crm(cfg, env_with(monkeypatch, ATTIO_API_KEY="k")), AttioCRM)
    demo = env_with(monkeypatch, ATTIO_API_KEY="k", SANDBOX_EMAIL="op@example.com",
                    SANDBOX_LEDGER="false")  # fmt: skip
    built = build_crm(cfg, demo)
    assert isinstance(built, AttioCRM)
    assert built._sandbox is True
    ledgered = env_with(monkeypatch, ATTIO_API_KEY="k", SANDBOX_EMAIL="op@example.com")
    assert build_crm(cfg, ledgered) is None  # writes the undo ledger could not undo


# ---------- review round 1 (PR 31) ----------


def test_build_crm_reuses_one_client_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alex P1: one AttioCRM (one connection pool) per process, closable."""
    from outreach.config import load_config
    from outreach.services import factory
    from tests.conftest import REPO_CONFIG
    from tests.unit.test_temporal_contract import env_with

    base = load_config(REPO_CONFIG)
    providers = base.settings.providers.model_copy(update={"crm": "attio"})
    cfg = base.model_copy(update={"settings": base.settings.model_copy(
        update={"providers": providers})})  # fmt: skip
    monkeypatch.setattr(factory, "_CRM_CACHE", {})
    env = env_with(monkeypatch, ATTIO_API_KEY="k")
    first, second = factory.build_crm(cfg, env), factory.build_crm(cfg, env)
    assert first is second
    assert isinstance(first, AttioCRM)
    first.close()


def test_a_disabled_crm_does_not_need_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alex P2: sandbox + undo ledger turns the CRM off before the key is required."""
    from outreach.config import load_config
    from outreach.services.factory import build_crm
    from tests.conftest import REPO_CONFIG
    from tests.unit.test_temporal_contract import env_with

    base = load_config(REPO_CONFIG)
    providers = base.settings.providers.model_copy(update={"crm": "attio"})
    cfg = base.model_copy(update={"settings": base.settings.model_copy(
        update={"providers": providers})})  # fmt: skip
    assert build_crm(cfg, env_with(monkeypatch, SANDBOX_EMAIL="op@example.com")) is None


def test_an_existing_entry_past_the_first_page_is_updated() -> None:
    """Macroscope Medium: the person's entries are read page by page before a create."""
    fake = FakeAttio()
    c = crm(fake)
    c.record(company(), founder(), contacted_update(Channel.EMAIL, AT))
    real = fake.__call__
    seen_offsets: list[str | None] = []

    def paged(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/entries"):
            offset = request.url.params.get("offset")
            seen_offsets.append(offset)
            if offset in (None, "0"):  # a full first page of other lists' entries
                other = [{"list_api_slug": "other", "entry_id": f"x{i}"} for i in range(500)]
                return httpx.Response(200, json={"data": other})
        return real(request)

    c2 = crm(paged)
    c2.record(company(), founder(), reply_update("interested", AT))
    assert len(fake.entries) == 1
    (e,) = fake.entries.values()
    assert e["status"] == "Interested"
    assert seen_offsets == ["0", "500"]


def test_create_app_takes_an_injected_crm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alex P2: the webhook CRM has an injection seam like every other dependency."""
    from outreach.config import load_config
    from tests.conftest import REPO_CONFIG
    from tests.unit.web_helpers import Web, web_env

    fake = FakeCRM()
    web = Web(load_config(REPO_CONFIG), web_env(monkeypatch), crm=fake)
    assert web.app.state.deps.tracker._crm is fake


def test_concurrent_records_create_one_company_and_person() -> None:
    """Macroscope High on PR 31: find-then-create is serialized inside the process."""
    import threading
    import time as _time

    fake = FakeAttio()

    def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/records/query"):
            _time.sleep(0.02)  # widen the find/create window
        return fake(request)

    c = crm(slow)
    start = threading.Barrier(4)

    def go() -> None:
        start.wait()
        c.record(company(), founder(), contacted_update(Channel.EMAIL, AT))

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert (len(fake.companies), len(fake.people), len(fake.entries)) == (1, 1, 1)


def test_worker_preflight_needs_the_attio_key_only_when_the_crm_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CodeRabbit on PR 31: a missing key stops the worker at start, not at the first send."""
    from outreach.config import load_config
    from outreach.workers.preflight import required_worker_env
    from outreach.workflows.contract import PIPELINE_QUEUE
    from tests.conftest import REPO_CONFIG
    from tests.unit.test_temporal_contract import env_with

    base = load_config(REPO_CONFIG)
    assert "ATTIO_API_KEY" not in required_worker_env(PIPELINE_QUEUE, base, env_with(monkeypatch))
    providers = base.settings.providers.model_copy(update={"crm": "attio"})
    cfg = base.model_copy(update={"settings": base.settings.model_copy(
        update={"providers": providers})})  # fmt: skip
    assert "ATTIO_API_KEY" in required_worker_env(PIPELINE_QUEUE, cfg, env_with(monkeypatch))
    ledgered = env_with(monkeypatch, SANDBOX_EMAIL="op@example.com")
    assert "ATTIO_API_KEY" not in required_worker_env(PIPELINE_QUEUE, cfg, ledgered)


def test_a_dry_run_sender_never_needs_the_attio_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alex P1 on PR 31: `outreach send --dry-run` builds no CRM."""
    from outreach import cli
    from outreach.config import load_config
    from tests.conftest import REPO_CONFIG
    from tests.unit.test_temporal_contract import env_with

    base = load_config(REPO_CONFIG)
    providers = base.settings.providers.model_copy(update={"crm": "attio", "store": "memory"})
    cfg = base.model_copy(update={"settings": base.settings.model_copy(
        update={"providers": providers})})  # fmt: skip
    env = env_with(monkeypatch, AGENTMAIL_API_KEY="k", AGENTMAIL_INBOX="ada@send.example.com")
    sender = cli.get_sender(cfg, env, dry_run=True)
    assert sender._crm is None


def test_a_send_recorded_late_still_reaches_the_crm(gcfg: Any) -> None:
    """Alex P2 on PR 31: the mail went out but the draft write failed: the view still gets it."""
    from outreach.actions.send import Sender
    from outreach.errors import VendorError as VE
    from tests.unit.test_send import GOOD_DNS, NOW, FakeLock, FakeMailer, FakeVerifier, setup

    store, (did,) = setup(gcfg)
    real = store.update_draft
    calls = {"n": 0}

    def flaky(d: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:  # 1: the claim, 2: recording sent_at
            raise VE("airtable", 503, "down", retryable=True)
        return real(d)

    store.update_draft = flaky  # type: ignore[method-assign]
    crm_ = FakeCRM()
    s = Sender(store, FakeMailer(), gcfg, sender_name="Sam", verifier=FakeVerifier(),
               dns=GOOD_DNS, lock=FakeLock(), now=lambda: NOW, crm=crm_)  # fmt: skip
    report = s.run()
    assert report.sent == [did]
    assert report.error
    assert len(crm_.calls) == 1
