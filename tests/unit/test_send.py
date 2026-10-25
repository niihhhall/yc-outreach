"""Send stage with fakes: no real email is ever sent. Synthetic data only."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from outreach.actions.send import Sender, check_sending_domain
from outreach.adapters.email import Verification
from outreach.adapters.mailer import SentMessage
from outreach.config import GuardrailsConfig
from outreach.domain import (
    Channel,
    Confidence,
    Draft,
    EmailStatus,
    GateResult,
    ReviewStatus,
    Stage,
    SuppressionReason,
)
from outreach.domain.models import suppression_for
from outreach.errors import AuthError, ConfigError, LockHeldError, VendorError
from outreach.services.agentmail import AgentMailMailer
from outreach.services.lockfile import FileRunLock
from outreach.services.memory_store import InMemoryStore
from outreach.services.notify import GoogleDoh, SlackNotifier
from tests.conftest import SENDER, make_company, make_draft, make_founder
from tests.unit.test_airtable import Recorder

NOW = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)


class FakeMailer:
    def __init__(self, fail: bool = False, on_send: Callable[[], None] | None = None,
                 address: str = SENDER) -> None:  # fmt: skip
        self.sent: list[dict[str, Any]] = []
        self.fail = fail
        self.on_send = on_send  # runs inside send(), before the message counts as sent
        self.address = address

    @property
    def sender_address(self) -> str:
        return self.address

    def send(self, *, to: str, subject: str, text: str, headers: Mapping[str, str],
             labels: list[str], idempotency_key: str | None = None) -> SentMessage:  # fmt: skip
        if self.on_send is not None:
            self.on_send()
        if self.fail:
            raise VendorError("agentmail", 500, "down", retryable=False)
        self.sent.append({"to": to, "subject": subject, "text": text, "headers": dict(headers),
                          "idempotency_key": idempotency_key})  # fmt: skip
        return SentMessage(message_id=f"msg-{len(self.sent)}")


class FakeDns:
    def __init__(self, records: dict[str, list[str]]) -> None:
        self.records = records

    def txt(self, name: str) -> list[str]:
        return self.records.get(name, [])


GOOD_DNS = FakeDns({"send.example.com": ["v=spf1 include:mail.example.net ~all"],
                    "_dmarc.send.example.com": ["v=DMARC1; p=none"]})  # fmt: skip


class FakeVerifier:
    def __init__(self, status: EmailStatus = EmailStatus.VALID, skipped: bool = False) -> None:
        self.status = status
        self.skipped = skipped
        self.calls: list[str] = []

    def verify(self, email: str) -> Verification:
        self.calls.append(email)
        return Verification(self.status, "fake", skipped=self.skipped)


def setup(gcfg: GuardrailsConfig, *, n_founders: int = 1, same_company: bool = True,
          store: InMemoryStore | None = None,
          **draft_kw: Any) -> tuple[InMemoryStore, list[str]]:  # fmt: skip
    store = store if store is not None else InMemoryStore()
    ids = []
    for i in range(n_founders):
        slug = "example-co" if same_company else f"example-co-{i}"
        c = store.find_company_by_yc_url(f"https://www.ycombinator.com/companies/{slug}")
        if c is None:
            c = store.create_company(
                make_company(yc_url=f"https://www.ycombinator.com/companies/{slug}")
            )
        assert c.id is not None
        f = store.create_founder(make_founder(
            id=None, company_id=c.id, name=f"Ada{i} Example", email=f"ada{i}@example.com",
            pitch_rank=i + 1, stage=Stage.GATE))  # fmt: skip
        assert f.id is not None
        kw = {"gate_result": GateResult.PASS, "approved": True, **draft_kw}
        d = store.create_draft(make_draft(id=None, founder_id=f.id, **kw))
        assert d.id is not None
        ids.append(d.id)
    return store, ids


class FakeLock:
    def __init__(self) -> None:
        self.held: list[str] = []

    @contextmanager
    def hold(self, name: str) -> Iterator[None]:
        self.held.append(name)
        yield


def sender(store: InMemoryStore, gcfg: GuardrailsConfig, mailer: Any = None,
           verifier: Any = ..., dns: Any = GOOD_DNS, lock: Any = None,
           now: Callable[[], datetime] = lambda: NOW) -> Sender:  # fmt: skip
    """verifier defaults to a passing FakeVerifier; pass None to test the no-verifier path."""
    return Sender(store, mailer or FakeMailer(), gcfg, sender_name="Sam Sender",
                  verifier=FakeVerifier() if verifier is ... else verifier, dns=dns,
                  lock=lock or FakeLock(), now=now)  # fmt: skip


def with_cap(gcfg: GuardrailsConfig, cap: int) -> GuardrailsConfig:
    email = gcfg.email.model_copy(update={"max_per_domain_per_day": cap})
    return gcfg.model_copy(update={"email": email})


def test_sends_approved_with_footer_header_and_records(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer()
    v = FakeVerifier()
    report = sender(store, gcfg, mailer, v).run()
    assert report.sent == [did]
    msg = mailer.sent[0]
    assert msg["to"] == "ada0@example.com"
    assert "Sam Sender" in msg["text"]
    assert gcfg.compliance.unsubscribe_text in msg["text"]
    assert gcfg.compliance.postal_address in msg["text"]
    assert msg["headers"]["List-Unsubscribe"].startswith("<mailto:")
    assert v.calls == ["ada0@example.com"]  # re-verified right before sending
    d = store.get_draft(did)
    assert (d.message_id, d.sent_from, d.sent_at) == ("msg-1", SENDER, NOW)
    assert store.get_founder(d.founder_id).stage is Stage.SEND
    again = sender(store, gcfg, mailer).run()
    assert again.sent == []  # already sent: never twice
    assert len(mailer.sent) == 1


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"approved": False}, None),  # not in the queue at all
        ({"gate_result": None}, "not_gated"),
        ({"body": "Hi {{proof}} 15 min Thu?"}, "placeholder"),
        ({"body": "Hi Ada \u2014 15 min Thu?"}, "dash"),
    ],
)
def test_blocked_drafts_never_send(
    gcfg: GuardrailsConfig, kw: dict[str, Any], reason: str | None
) -> None:
    store, (did,) = setup(gcfg, **kw)
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer).run()
    assert mailer.sent == []
    if reason:
        assert reason in report.blocked[did]


def test_social_drafts_are_not_emailed(gcfg: GuardrailsConfig) -> None:
    store, _ = setup(gcfg, channel=Channel.LI_DM, subject=None)
    mailer = FakeMailer()
    sender(store, gcfg, mailer).run()
    assert mailer.sent == []


def test_suppressed_and_low_confidence_blocked(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    f = store.get_founder(store.get_draft(did).founder_id)
    store.add_suppression(suppression_for(f, SuppressionReason.UNSUBSCRIBE, NOW))
    report = sender(store, gcfg).run()
    assert "suppressed" in report.blocked[did]
    store2, (did2,) = setup(gcfg)
    f2 = store2.get_founder(store2.get_draft(did2).founder_id)
    f2.confidence = Confidence.LOW
    store2.update_founder(f2)
    assert "confidence_low" in sender(store2, gcfg).run().blocked[did2]


def test_one_founder_per_company_per_day(gcfg: GuardrailsConfig) -> None:
    store, (first, second) = setup(gcfg, n_founders=2)
    report = sender(store, gcfg).run()
    assert report.sent == [first]
    assert "company_already_emailed_today" in report.blocked[second]


def test_reverify_invalid_blocks_and_marks(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer, FakeVerifier(EmailStatus.INVALID)).run()
    assert report.blocked[did] == ["reverify_invalid"]
    assert mailer.sent == []
    assert store.get_founder(store.get_draft(did).founder_id).email_status is EmailStatus.INVALID


def test_real_send_without_verifier_blocks(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer()
    preview = sender(store, gcfg, mailer, verifier=None).run(dry_run=True)
    assert preview.warnings == ["no_verifier: a real send will block"]
    report = sender(store, gcfg, mailer, verifier=None).run()
    assert mailer.sent == []
    assert report.blocked[did] == ["no_verifier"]
    assert store.get_draft(did).send_attempt_at is None


def test_skipped_reverify_blocks(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer()
    v = FakeVerifier(EmailStatus.UNKNOWN, skipped=True)  # e.g. daily verify budget used up
    report = sender(store, gcfg, mailer, v).run()
    assert v.calls == ["ada0@example.com"]
    assert mailer.sent == []
    assert report.blocked[did] == ["reverify_skipped"]


@pytest.mark.parametrize(
    ("dns", "problem"),
    [
        (FakeDns({"_dmarc.send.example.com": ["v=DMARC1; p=none"]}), "no_spf"),
        (FakeDns({"send.example.com": ["v=spf1 ~all"]}), "no_dmarc"),
        (None, "dns_not_checked"),
    ],
)
def test_domain_not_ready_blocks_everything(gcfg: GuardrailsConfig, dns: Any, problem: str) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer, dns=dns).run()
    assert problem in report.domain_problems
    assert report.blocked[did] == ["sending_domain_not_ready"]
    assert mailer.sent == []


def test_dkim_checked_when_selector_set(gcfg: GuardrailsConfig) -> None:
    cfg = gcfg.model_copy(update={"email": gcfg.email.model_copy(update={"dkim_selector": "s1"})})
    assert "no_dkim" in check_sending_domain("send.example.com", cfg, GOOD_DNS)
    ok = FakeDns({**GOOD_DNS.records, "s1._domainkey.send.example.com": ["v=DKIM1; p=MIIB"]})
    assert check_sending_domain("send.example.com", cfg, ok) == []


def test_dry_run_sends_nothing(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer).run(dry_run=True)
    assert report.previewed == [did]
    assert mailer.sent == []
    assert store.get_draft(did).sent_at is None


def test_dry_run_respects_caps_and_domain_readiness(gcfg: GuardrailsConfig) -> None:
    cfg = with_cap(gcfg, 1)
    store, ids = setup(cfg, n_founders=2, same_company=False)
    before = [store.get_draft(i) for i in ids]
    report = sender(store, cfg).run(dry_run=True)
    assert len(report.previewed) == 1
    (capped,) = set(ids) - set(report.previewed)
    assert report.blocked[capped] == ["domain_cap"]  # the preview counts toward the cap
    bad = sender(store, cfg, dns=FakeDns({})).run(dry_run=True)
    assert bad.previewed == []
    assert bad.blocked == {i: ["sending_domain_not_ready"] for i in ids}
    assert [store.get_draft(i) for i in ids] == before  # a dry run writes nothing


def test_bad_sender_address_reported(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer(address="nobody")
    for dry_run in (True, False):
        report = sender(store, gcfg, mailer).run(dry_run=dry_run)
        assert report.domain_problems == ["bad_sender_address"]
        assert report.blocked == {did: ["sending_domain_not_ready"]}
    assert mailer.sent == []


# ---------- founder filter (Phase 2: one founder per activity call) ----------


def test_founder_filter_sends_only_that_founder(gcfg: GuardrailsConfig) -> None:
    store, (d1, d2) = setup(gcfg, n_founders=2, same_company=False)
    f2 = store.get_draft(d2).founder_id
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer).run(founder_ids=[f2])
    assert report.sent == [d2]
    assert d1 not in report.blocked
    assert store.get_draft(d1).sent_at is None
    assert [m["to"] for m in mailer.sent] == ["ada1@example.com"]


def test_founder_filter_still_counts_every_row(gcfg: GuardrailsConfig) -> None:
    store, (d1, d2) = setup(gcfg, n_founders=2)  # same company
    assert sender(store, gcfg).run(founder_ids=[store.get_draft(d1).founder_id]).sent == [d1]
    f2 = store.get_draft(d2).founder_id
    report = sender(store, gcfg).run(founder_ids=[f2])
    assert report.sent == []
    assert "company_already_emailed_today" in report.blocked[d2]


def test_founder_filter_empty_sends_nothing(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer).run(founder_ids=[])
    assert (report.sent, report.blocked, mailer.sent) == ([], {}, [])
    assert store.get_draft(did).sent_at is None


def test_mailer_error_stops_the_run(gcfg: GuardrailsConfig) -> None:
    store, (first, _) = setup(gcfg, n_founders=2, same_company=False)
    report = sender(store, gcfg, FakeMailer(fail=True)).run()
    assert report.sent == []
    assert report.error is not None
    assert store.get_draft(first).sent_at is None


def test_send_attempt_recorded_before_mailer_call(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    seen: list[Any] = []
    mailer = FakeMailer(on_send=lambda: seen.append(store.get_draft(did)))
    report = sender(store, gcfg, mailer).run()
    assert report.sent == [did]
    (claimed,) = seen
    assert claimed.send_attempt_at == NOW
    assert claimed.send_key == f"{did}:send"
    assert claimed.sent_at is None
    assert mailer.sent[0]["idempotency_key"] == f"{did}.send"


class FailSentUpdateStore(InMemoryStore):
    """update_draft fails on the write that records sent_at (mail already accepted)."""

    def update_draft(self, d: Any) -> Any:
        if d.sent_at is not None:
            raise VendorError("airtable", 503, "down", retryable=True)
        return super().update_draft(d)


def test_failed_update_after_send_blocks_resend(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg, store=FailSentUpdateStore())
    mailer = FakeMailer()
    first = sender(store, gcfg, mailer).run()
    assert first.error is not None
    assert len(mailer.sent) == 1
    again = sender(store, gcfg, mailer).run()
    assert len(mailer.sent) == 1  # never sent twice
    # the unresolved claim also counts as today's email to its company
    assert again.blocked[did] == ["send_attempt_unresolved", "company_already_emailed_today"]
    assert again.unresolved == [did]


class FailFirstSentUpdateStore(InMemoryStore):
    """Only the first write that records sent_at fails (that mail was already accepted)."""

    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    def update_draft(self, d: Any) -> Any:
        if d.sent_at is not None and not self.failed:
            self.failed = True
            raise VendorError("airtable", 503, "down", retryable=True)
        return super().update_draft(d)


def test_unresolved_claim_counts_for_company_pacing(gcfg: GuardrailsConfig) -> None:
    store, (first, second) = setup(gcfg, n_founders=2, store=FailFirstSentUpdateStore())
    mailer = FakeMailer()
    assert sender(store, gcfg, mailer).run().error is not None
    assert len(mailer.sent) == 1  # founder 1 was mailed, the record write failed
    again = sender(store, gcfg, mailer).run()
    assert len(mailer.sent) == 1  # founder 2 of the same company is not mailed today
    assert again.blocked[first] == ["send_attempt_unresolved", "company_already_emailed_today"]
    assert again.blocked[second] == ["company_already_emailed_today"]


def test_unresolved_claim_counts_for_domain_cap(gcfg: GuardrailsConfig) -> None:
    cfg = with_cap(gcfg, 1)

    def unclaimed(s: InMemoryStore, ids: list[str]) -> str:
        """The draft the first run did not reach (queue order follows company ids)."""
        (did,) = [i for i in ids if s.get_draft(i).send_attempt_at is None]
        return did

    store, ids = setup(cfg, n_founders=2, same_company=False, store=FailFirstSentUpdateStore())
    mailer = FakeMailer()
    assert sender(store, cfg, mailer).run().error is not None
    again = sender(store, cfg, mailer).run()
    assert len(mailer.sent) == 1
    assert again.blocked[unclaimed(store, ids)] == ["domain_cap"]
    timed_out, ids2 = setup(cfg, n_founders=2, same_company=False)
    assert sender(timed_out, cfg, FakeMailer(fail=True)).run().error is not None
    mailer2 = FakeMailer()
    assert sender(timed_out, cfg, mailer2).run().blocked[unclaimed(timed_out, ids2)] == [
        "domain_cap"
    ]
    assert mailer2.sent == []  # a failed mailer call may still have been delivered


def test_mailer_error_leaves_attempt_and_blocks_resend(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    first = sender(store, gcfg, FakeMailer(fail=True)).run()
    assert first.error is not None
    d = store.get_draft(did)
    assert (d.send_attempt_at, d.sent_at) == (NOW, None)
    mailer = FakeMailer()
    again = sender(store, gcfg, mailer).run()
    assert mailer.sent == []  # the failed request may have reached AgentMail
    assert again.blocked[did] == ["send_attempt_unresolved", "company_already_emailed_today"]
    assert again.unresolved == [did]


def test_counters_recomputed_after_local_midnight(gcfg: GuardrailsConfig) -> None:
    cfg = with_cap(gcfg, 2)
    store, ids = setup(cfg, n_founders=4, same_company=False)
    ticks = iter(datetime(2026, 10, 21, 18, 29, tzinfo=UTC) + timedelta(minutes=2 * i)
                 for i in range(100))  # 23:59 Asia/Kolkata, then 2 minutes per call  # fmt: skip
    report = sender(store, cfg, now=lambda: next(ticks)).run()
    assert len(report.sent) == 3
    days: Counter[Any] = Counter()
    for did in report.sent:
        at = store.get_draft(did).sent_at
        assert at is not None
        days[at.astimezone(cfg.tz).date()] += 1
    assert len(days) == 2  # one send at 23:59, then the new day's cap
    assert max(days.values()) <= 2
    (capped,) = set(ids) - set(report.sent)
    assert report.blocked[capped] == ["domain_cap"]


def test_orphaned_sent_draft_does_not_abort(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    store.create_draft(make_draft(id=None, founder_id="recGONE0000000001", sent_at=NOW,
                                  sent_from=SENDER, message_id="m0"))  # fmt: skip
    orphan = store.create_draft(make_draft(id=None, founder_id="recGONE0000000002"))
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer).run()
    assert report.sent == [did]
    assert len(mailer.sent) == 1
    assert report.blocked[orphan.id or ""] == ["founder_not_found"]


def test_send_refuses_when_run_lock_held(gcfg: GuardrailsConfig, tmp_path: Path) -> None:
    store, (did,) = setup(gcfg)
    mailer = FakeMailer()
    lock_dir = tmp_path / "locks"
    lock = FileRunLock(lock_dir)
    with lock.hold("send"):
        assert "pid=" in (lock_dir / "send.lock").read_text(encoding="utf-8")
        with pytest.raises(LockHeldError, match=r"send\.lock"):
            sender(store, gcfg, mailer, lock=lock).run()
        with pytest.raises(LockHeldError):
            lock.hold("send").__enter__()
        assert sender(store, gcfg, mailer, lock=lock).run(dry_run=True).previewed == [did]
    assert mailer.sent == []
    assert store.get_draft(did).send_attempt_at is None  # nothing claimed under a held lock
    assert sender(store, gcfg, mailer, lock=lock).run().sent == [did]  # released afterwards
    assert list(lock_dir.iterdir()) == []


def test_real_send_holds_the_lock(gcfg: GuardrailsConfig) -> None:
    store, _ = setup(gcfg)
    lock = FakeLock()
    sender(store, gcfg, lock=lock).run(dry_run=True)
    assert lock.held == []  # dry runs do not lock
    sender(store, gcfg, lock=lock).run()
    assert lock.held == ["send"]


class ClaimedElsewhereStore(InMemoryStore):
    """get_draft sees a claim made by another run after this run built its queue."""

    def get_draft(self, id: str) -> Any:
        d = super().get_draft(id)
        if d.sent_at is None:
            d.send_attempt_at = NOW
        return d


def test_draft_claimed_by_other_run_is_skipped(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg, store=ClaimedElsewhereStore())
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer).run()
    assert mailer.sent == []
    assert report.blocked[did] == ["send_attempt_unresolved"]


class OptOutDuringVerify(FakeVerifier):
    """sync-replies records an opt-out while the (slow) verifier call is in flight."""

    def __init__(self, store: InMemoryStore, founder_id: str) -> None:
        super().__init__()
        self.store = store
        self.founder_id = founder_id

    def verify(self, email: str) -> Verification:
        f = self.store.get_founder(self.founder_id)
        self.store.add_suppression(suppression_for(f, SuppressionReason.UNSUBSCRIBE, NOW))
        return super().verify(email)


def test_opt_out_during_reverify_blocks_send(gcfg: GuardrailsConfig) -> None:
    store, (did,) = setup(gcfg)
    fid = store.get_draft(did).founder_id
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer, OptOutDuringVerify(store, fid)).run()
    assert mailer.sent == []
    assert report.sent == []
    assert "suppressed" in report.blocked[did]
    assert store.get_draft(did).send_attempt_at is None  # never claimed


class CountingStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.calls: Counter[str] = Counter()

    def list_drafts(self, **kw: Any) -> Any:
        self.calls["list_drafts"] += 1
        return super().list_drafts(**kw)

    def get_founder(self, id: str) -> Any:
        self.calls["get_founder"] += 1
        return super().get_founder(id)


def test_counters_built_once_per_local_day(gcfg: GuardrailsConfig) -> None:
    cfg = with_cap(gcfg, 2)
    store, ids = setup(cfg, n_founders=6, same_company=False, store=CountingStore())
    assert isinstance(store, CountingStore)
    store.calls.clear()
    ticks = iter(datetime(2026, 10, 21, 18, 29, tzinfo=UTC) + timedelta(minutes=2 * i)
                 for i in range(100))  # 23:59 Asia/Kolkata, then 2 minutes per call  # fmt: skip
    report = sender(store, cfg, now=lambda: next(ticks)).run()
    assert len(report.sent) == 3
    days: Counter[Any] = Counter()
    for did in report.sent:
        at = store.get_draft(did).sent_at
        assert at is not None
        days[at.astimezone(cfg.tz).date()] += 1
    assert sorted(days.values()) == [1, 2]  # caps hold across local midnight
    for did in set(ids) - set(report.sent):
        assert report.blocked[did] == ["domain_cap"]
    assert store.calls["list_drafts"] <= 5  # 1 queue + 2 reads per day build x 2 days
    assert store.calls["get_founder"] <= 12


def test_dry_run_carries_only_current_day_previews(
    gcfg: GuardrailsConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    import outreach.actions.send as send_mod

    cfg = with_cap(gcfg, 2)
    store, ids = setup(cfg, n_founders=6, same_company=False)
    seen: list[tuple[Any, list[Any]]] = []
    real = send_mod.build_email_counters

    def spy(rows: Any, founders: Any, now: datetime, c: GuardrailsConfig) -> Any:
        rows = list(rows)
        seen.append((now.astimezone(c.tz).date(), rows))
        return real(rows, founders, now, c)

    monkeypatch.setattr(send_mod, "build_email_counters", spy)
    ticks = iter(datetime(2026, 10, 21, 18, 25, tzinfo=UTC) + timedelta(minutes=2 * i)
                 for i in range(100))  # 23:55 Asia/Kolkata, then 2 minutes per call  # fmt: skip
    report = sender(store, cfg, now=lambda: next(ticks)).run(dry_run=True)
    assert len(report.previewed) == 4  # 2 on each local day: caps hold across midnight
    days = {day for day, _ in seen}
    assert len(days) == 2
    for day, rows in seen:  # only previews of the decision's own local day are carried
        assert all(r.sent_at.astimezone(cfg.tz).date() == day for r in rows), day
    assert all(store.get_draft(i).sent_at is None for i in ids)  # a dry run writes nothing


# ---------- AgentMail + DNS clients ----------


def test_agentmail_request(tmp_path: Any) -> None:
    rec = Recorder(httpx.Response(200, json={"message_id": "m1", "thread_id": "t1"}))
    m = AgentMailMailer("am-key", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    out = m.send(to="bo@example.com", subject="Hi", text="Body", headers={"X": "1"}, labels=["a"])
    assert out.message_id == "m1"
    req = rec.requests[0]
    assert str(req.url) == "https://api.agentmail.to/v0/inboxes/ada@send.example.com/messages/send"
    assert req.headers["Authorization"] == "Bearer am-key"
    assert rec.body() == {"to": ["bo@example.com"], "subject": "Hi", "text": "Body",
                          "headers": {"X": "1"}, "labels": ["a"]}  # fmt: skip


def test_agentmail_sends_idempotency_key_header() -> None:
    rec = Recorder(httpx.Response(200, json={"message_id": "m1"}), httpx.Response(200, json={}))
    m = AgentMailMailer("k", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    m.send(to="b@example.com", subject="s", text="t", headers={}, labels=[],
           idempotency_key="recX.send")  # fmt: skip
    assert rec.requests[0].headers["Idempotency-Key"] == "recX.send"
    assert "idempotency_key" not in rec.body(0)  # a header, never a body field
    for bad in ("recX:send", "", "x" * 257):
        with pytest.raises(ConfigError, match="Idempotency-Key"):
            m.send(to="b@example.com", subject="s", text="t", headers={}, labels=[],
                   idempotency_key=bad)  # fmt: skip
    assert len(rec.requests) == 1  # invalid keys never reach the API


@pytest.mark.parametrize(
    "resp",
    [
        httpx.Response(200, text="ok"),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"message_id": ""}),
        httpx.Response(200, json=["m1"]),
    ],
)
def test_agentmail_bad_success_body_raises_vendor_error(resp: httpx.Response) -> None:
    client = httpx.Client(transport=httpx.MockTransport(Recorder(resp)))
    m = AgentMailMailer("k", "ada@send.example.com", client=client)
    with pytest.raises(VendorError, match="bad send response") as err:
        m.send(to="b@example.com", subject="s", text="t", headers={}, labels=[])
    assert err.value.retryable is False


def test_agentmail_non_dict_error_body() -> None:
    rec = Recorder(httpx.Response(500, json=["oops"]), httpx.Response(200, json=["oops"]))
    m = AgentMailMailer("k", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    with pytest.raises(VendorError, match="send failed"):
        m.send(to="b@example.com", subject="s", text="t", headers={}, labels=[])
    with pytest.raises(VendorError, match="bad list response"):
        m.list_messages(after=None)


def test_agentmail_never_retries_server_errors_and_rejects_agentmail_inbox() -> None:
    rec = Recorder(httpx.Response(500))
    m = AgentMailMailer("k", "ada@send.example.com",
                        client=httpx.Client(transport=httpx.MockTransport(rec)))  # fmt: skip
    with pytest.raises(VendorError):
        m.send(to="b@example.com", subject="s", text="t", headers={}, labels=[])
    assert len(rec.requests) == 1  # a POST that may have arrived is never re-sent
    with pytest.raises(ConfigError, match=r"agentmail\.to"):
        AgentMailMailer("k", "me@agentmail.to")


@pytest.mark.parametrize(
    ("client_kind", "resp"),
    [
        ("doh", httpx.Response(200, text="<html>")),
        ("doh", httpx.Response(200, json=[1])),
        ("slack", httpx.Response(200, text="<html>")),
        ("slack", httpx.Response(200, json=["ok"])),
    ],
)
def test_notify_non_json_bodies_raise_vendor_error(client_kind: str, resp: httpx.Response) -> None:
    client = httpx.Client(transport=httpx.MockTransport(Recorder(resp)))
    call: Callable[[], object] = (
        (lambda: GoogleDoh(client=client).txt("example.com"))
        if client_kind == "doh"
        else (lambda: SlackNotifier("xoxb-test", "C123", client=client).post("hi"))
    )
    with pytest.raises(VendorError):
        call()


def test_google_doh_txt() -> None:
    rec = Recorder(httpx.Response(200, json={"Status": 0, "Answer": [
        {"type": 16, "data": '"v=spf1 " "include:x.example ~all"'},
        {"type": 5, "data": "alias.example."},
    ]}))  # fmt: skip
    out = GoogleDoh(client=httpx.Client(transport=httpx.MockTransport(rec))).txt("example.com")
    assert out == ["v=spf1 include:x.example ~all"]
    assert rec.requests[0].url.params["type"] == "TXT"


def test_slack_post_approval_has_button() -> None:
    rec = Recorder(httpx.Response(200, json={"ok": True}))
    client = httpx.Client(transport=httpx.MockTransport(rec))
    SlackNotifier("xoxb-test", "C123", client=client).post_approval("[approval_needed] x", "recC1")
    body = rec.body()
    assert body["channel"] == "C123"
    assert body["text"] == "[approval_needed] x"
    section, actions = body["blocks"]
    assert section["type"] == "section"
    (button,) = actions["elements"]
    assert (button["action_id"], button["value"], button["style"]) == (
        "approve_sequence", "recC1", "primary")  # fmt: skip
    assert {"title", "text", "confirm", "deny"} <= button["confirm"].keys()


def test_slack_post_approval_maps_errors() -> None:
    rec = Recorder(httpx.Response(200, json={"ok": False, "error": "invalid_auth"}))
    client = httpx.Client(transport=httpx.MockTransport(rec))
    with pytest.raises(AuthError):
        SlackNotifier("xoxb-test", "C123", client=client).post_approval("t", "recC1")


@pytest.mark.parametrize("status", [ReviewStatus.REJECTED, ReviewStatus.CHANGES_REQUESTED])
def test_sender_refuses_a_turned_down_draft_even_if_approved_is_ticked(
    gcfg: GuardrailsConfig, status: ReviewStatus
) -> None:
    store, (did,) = setup(gcfg)
    base = store.get_draft(did)
    # approved=True with a turned-down status cannot be built through validation: it is what a
    # hand tick in Airtable would look like, so bypass validation to model it.
    forced = Draft.model_construct(**{**base.model_dump(), "review_status": status,
                                      "review_note": "no", "reviewed_by": "U1AAA",
                                      "reviewed_at": NOW, "approved": True})  # fmt: skip
    store._drafts[did] = forced  # type: ignore[attr-defined]
    mailer = FakeMailer()
    report = sender(store, gcfg, mailer).run()
    assert report.sent == []
    assert "review_not_cleared" in report.blocked[did]
    assert mailer.sent == []
