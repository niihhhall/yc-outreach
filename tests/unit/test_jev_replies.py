"""Jev reply triage (P2): merge safety rules, tracker, sync-replies and the webhook."""

from __future__ import annotations

import json
import logging
import shutil
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from outreach import cli
from outreach.actions.track import Tracker
from outreach.adapters.judge import JudgeUnavailableError, ReplyVerdict
from outreach.config import AppConfig, EnvSettings, GuardrailsConfig, load_config
from outreach.domain import EventType, SuppressionReason
from outreach.domain.replies import merge_reply_class, return_date
from outreach.services.jev import REPLY_QUESTION, JevReplyClassifier
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore
from outreach.web import create_app
from tests.conftest import REPO_CONFIG, edit_yaml
from tests.unit.test_jev import FakeJev, jev_client
from tests.unit.test_track import SENT_AT, FakeInbox, msg, setup
from tests.unit.test_web_agentmail import post, received
from tests.unit.web_helpers import NOW, FakeSignaler, web_env
from tests.unit.web_helpers import FakeInbox as WebInbox

SECRET_TEXT = "my private phone is 555 0100"


class FakeClassifier:
    def __init__(self, cls: str = "interested", confidence: float = 0.99,
                 error: Exception | None = None) -> None:  # fmt: skip
        self.cls, self.confidence, self.error = cls, confidence, error
        self.calls: list[str] = []

    def classify(self, text: str) -> ReplyVerdict:
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return ReplyVerdict(self.cls, self.confidence)


class FakeNotifier:
    def __init__(self, fail: bool = False) -> None:
        self.posts: list[str] = []
        self.fail = fail

    def post(self, text: str) -> None:
        if self.fail:
            raise RuntimeError("slack down")
        self.posts.append(text)


def jtracker(store: InMemoryStore, gcfg: GuardrailsConfig, inbox: FakeInbox, clf: Any,
             notifier: Any = None, alert: tuple[str, ...] = ()) -> Tracker:  # fmt: skip
    return Tracker(store, inbox, gcfg, sender_address="ada@send.example.com",
                   now=lambda: SENT_AT + timedelta(days=3), classifier=clf,
                   notifier=notifier, alert_classes=alert)  # fmt: skip


def one(text: str) -> FakeInbox:
    return FakeInbox([msg("in-1", "Ada0 <ada0@example.com>", text, in_reply_to="sent-0",
                          timestamp="2026-10-22T08:00:00Z")])  # fmt: skip


# ---------- pure merge ----------


@pytest.mark.parametrize(
    ("rules", "jev", "conf", "out"),
    [
        ("unsubscribe", "interested", 0.99, "unsubscribe"),
        ("not_interested", "interested", 0.99, "not_interested"),
        ("interested", None, None, "interested"),
        ("human", None, None, "human"),
        ("interested", "not_now", 0.59, "human"),
        ("interested", "not_now", 0.6, "not_now"),
        ("human", "not_now", 0.9, "not_now"),
        ("interested", "unsubscribe", 0.99, "human"),
        ("human", "not_interested", 0.99, "human"),
        ("interested", "made_up", 0.99, "interested"),
        ("interested", "not_now", float("nan"), "human"),
    ],
)
def test_merge_reply_class(rules: str, jev: str | None, conf: float | None, out: str) -> None:
    assert merge_reply_class(rules, jev, conf, 0.6) == out


def test_return_date() -> None:
    today = date(2026, 10, 22)
    assert return_date("Out of office until 2026-11-02.", today) == date(2026, 11, 2)
    assert return_date("Back on November 2nd", today) == date(2026, 11, 2)
    assert return_date("back Jan 5", today) == date(2027, 1, 5)
    assert return_date("I will decide 3 things", today) is None
    assert return_date("back soon", today) is None
    assert return_date("back 2026-02-30", today) is None


# ---------- tracker ----------


@pytest.mark.parametrize("text", ["Please unsubscribe me", "Thanks but not interested"])
def test_opt_out_from_rules_is_never_downgraded(gcfg: GuardrailsConfig, text: str) -> None:
    store, (ceo, _) = setup()
    clf = FakeClassifier("interested", 0.99)
    jtracker(store, gcfg, one(text), clf).sync()
    ev = store.list_events(ceo)
    cls = "unsubscribe" if "unsubscribe" in text else "not_interested"
    assert [e.reply_class for e in ev] == [cls]
    assert clf.calls == []  # Jev is not even asked
    assert {s.reason for s in store.list_suppressions()} == {
        SuppressionReason.UNSUBSCRIBE if cls == "unsubscribe" else SuppressionReason.NOT_INTERESTED
    }


@pytest.mark.parametrize(("conf", "cls"), [(0.59, "human"), (0.6, "not_now")])
def test_low_confidence_gives_human(gcfg: GuardrailsConfig, conf: float, cls: str) -> None:
    store, (ceo, _) = setup()
    jtracker(store, gcfg, one("Who is this?"), FakeClassifier("not_now", conf)).sync()
    assert store.list_events(ceo)[0].reply_class == cls


@pytest.mark.parametrize(("text", "cls"), [("Sounds good, Thursday?", "interested"),
                                           ("Who is this?", "human")])  # fmt: skip
@pytest.mark.parametrize("error", [JudgeUnavailableError("x"), RuntimeError("boom")])
def test_jev_failure_keeps_rules_result(gcfg: GuardrailsConfig, text: str, cls: str,
                                        error: Exception) -> None:  # fmt: skip
    store, (ceo, _) = setup()
    jtracker(store, gcfg, one(text), FakeClassifier(error=error)).sync()
    assert store.list_events(ceo)[0].reply_class == cls
    assert store.list_suppressions() == []


def test_jev_http_failure_keeps_rules_result(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    clf = JevReplyClassifier(jev_client(FakeJev(503)))
    jtracker(store, gcfg, one("Sounds good, Thursday?"), clf).sync()
    assert store.list_events(ceo)[0].reply_class == "interested"


def test_jev_resolves_rules_human_when_confident(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    jtracker(store, gcfg, one("Who is this?"), FakeClassifier("not_now", 0.9)).sync()
    assert store.list_events(ceo)[0].reply_class == "not_now"


def test_jev_never_turns_a_rules_class_into_an_opt_out_by_itself(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    report = jtracker(store, gcfg, one("Sounds good, Thursday?"),
                      FakeClassifier("unsubscribe", 0.99)).sync()  # fmt: skip
    assert store.list_events(ceo)[0].reply_class == "human"  # the operator decides
    assert store.list_suppressions() == []
    assert report.suppressed == 0


def test_real_client_sends_one_choice_question(gcfg: GuardrailsConfig) -> None:
    fake = FakeJev({"answers": {REPLY_QUESTION: {"type": "choice", "choice": "referral",
                                                 "confidence": 0.9}}})  # fmt: skip
    store, (ceo, _) = setup()
    jtracker(store, gcfg, one("Who is this?"), JevReplyClassifier(jev_client(fake))).sync()
    assert store.list_events(ceo)[0].reply_class == "referral"
    body = fake.bodies()[0]
    assert list(body["questions"]) == [REPLY_QUESTION]
    q = body["questions"][REPLY_QUESTION]
    assert q["type"] == "choice"
    assert set(q["criteria"]) == {"interested", "not_now", "referral", "not_interested",
                                  "unsubscribe", "auto_reply"}  # fmt: skip
    assert "Who is this?" in body["state"]["reply"]
    assert "Who is this?" not in json.dumps(body["questions"])


def test_unknown_jev_class_keeps_rules_result(gcfg: GuardrailsConfig) -> None:
    fake = FakeJev({"answers": {REPLY_QUESTION: {"type": "choice", "choice": "spam",
                                                 "confidence": 0.9}}})  # fmt: skip
    store, (ceo, _) = setup()
    jtracker(store, gcfg, one("Who is this?"), JevReplyClassifier(jev_client(fake))).sync()
    assert store.list_events(ceo)[0].reply_class == "human"


def test_auto_reply_with_return_date_records_retry_and_sends_no_signal(
    gcfg: GuardrailsConfig,
) -> None:
    store, (ceo, _) = setup()
    t = jtracker(store, gcfg, one("x"), FakeClassifier("auto_reply", 0.95))
    m = msg("in-9", "Ada0 <ada0@example.com>", "I am out of the office until November 2nd",
            in_reply_to="sent-0", timestamp="2026-10-22T08:00:00Z")  # fmt: skip
    triage = t.ingest(m, FakeInbox([m]).get_message)
    assert (triage.reply_class, triage.retry_on) == ("auto_reply", date(2026, 11, 2))
    assert store.list_events(ceo)[0].reply_class == "auto_reply"


def test_slack_alert_for_interested_referral_human_on_sync(gcfg: GuardrailsConfig) -> None:
    for cls, alerted in (("interested", True), ("referral", True), ("human", True),
                         ("not_now", False)):  # fmt: skip
        store, (ceo, _) = setup()
        note = FakeNotifier()
        conf = 0.3 if cls == "human" else 0.9  # human via low confidence
        jtracker(store, gcfg, one(f"Who is this? {SECRET_TEXT}"),
                 FakeClassifier("referral" if cls == "human" else cls, conf), note,
                 cli.SYNC_ALERT_CLASSES).sync()  # fmt: skip
        assert bool(note.posts) is alerted, cls
        for p in note.posts:
            assert f"class {cls}" in p
            assert store.get_founder(ceo).company_id in p
            assert SECRET_TEXT not in p
            assert "Who is this" not in p


def test_notifier_failure_never_breaks_tracking(gcfg: GuardrailsConfig) -> None:
    store, (ceo, _) = setup()
    jtracker(store, gcfg, one("Sounds good, Thursday?"), None, FakeNotifier(fail=True),
             ("interested",)).sync()  # fmt: skip
    assert store.list_events(ceo)[0].reply_class == "interested"


def test_sync_replies_uses_the_classifier(monkeypatch: pytest.MonkeyPatch,
                                          gcfg: GuardrailsConfig) -> None:  # fmt: skip
    store, (ceo, _) = setup()
    clf = FakeClassifier("not_now", 0.9)

    def fake_tracker(cfg: AppConfig, env: EnvSettings, *, with_inbox: bool) -> Tracker:
        return jtracker(store, gcfg, one("Who is this?"), clf)

    monkeypatch.setattr(cli, "get_tracker", fake_tracker)
    result = CliRunner().invoke(cli.app, ["sync-replies", "--config-dir", str(REPO_CONFIG)])
    assert result.exit_code == 0, result.output
    assert "not_now 1" in result.output
    assert clf.calls
    assert store.list_events(ceo)[0].reply_class == "not_now"


def test_get_tracker_wires_classifier_and_alerts(monkeypatch: pytest.MonkeyPatch,
                                                 tmp_path: Path) -> None:  # fmt: skip
    cfg_dir = tmp_path / "config"
    shutil.copytree(REPO_CONFIG, cfg_dir)
    changes = {"providers.replies": "jev", "providers.store": "memory"}
    edit_yaml(cfg_dir / "settings.yaml", **changes)
    cfg = load_config(cfg_dir)
    env = web_env(monkeypatch, TYPESAFE_API_KEY="dummy")
    t = cli.get_tracker(cfg, env, with_inbox=True)
    assert isinstance(t._classifier, JevReplyClassifier)
    assert t._alert_classes == frozenset({"interested", "referral", "human"})


def test_reply_text_is_not_logged_or_stored(gcfg: GuardrailsConfig,
                                            caplog: pytest.LogCaptureFixture) -> None:  # fmt: skip
    caplog.set_level(logging.DEBUG)
    store, (ceo, cto) = setup()
    clf = FakeClassifier("not_now", 0.9)
    jtracker(store, gcfg, one(f"Who is this? {SECRET_TEXT}"), clf, FakeNotifier(),
             ("not_now",)).sync()  # fmt: skip
    assert any(SECRET_TEXT in c for c in clf.calls)  # in memory, for the check only
    logged = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    assert SECRET_TEXT not in logged
    for fid in (ceo, cto):
        for e in store.list_events(fid):
            assert SECRET_TEXT not in e.model_dump_json()


# ---------- webhook ----------


def webhook(
    monkeypatch: pytest.MonkeyPatch, clf: Any
) -> tuple[TestClient, FakeSignaler, FakeNotifier, InMemoryStore]:
    store, _ = setup()
    signaler, note = FakeSignaler(), FakeNotifier()
    app = create_app(load_config(REPO_CONFIG), web_env(monkeypatch), store=store,
                     signaler=signaler, inbox=WebInbox(), state=InMemoryStateStore(),
                     now=lambda: NOW, classifier=clf, notifier=note)  # fmt: skip
    return TestClient(app, raise_server_exceptions=False), signaler, note, store


class _W:
    def __init__(self, client: TestClient) -> None:
        self.client = client


def test_webhook_uses_the_classifier(monkeypatch: pytest.MonkeyPatch) -> None:
    client, signaler, note, _ = webhook(monkeypatch, FakeClassifier("not_now", 0.9))
    resp = post(_W(client), received(text="Who is this?"))  # type: ignore[arg-type]
    assert resp.status_code == 200
    assert [c[2] for c in signaler.calls] == ["not_now"]
    assert note.posts == []  # webhook alerts `human` only (the sequence alerts the others)


def test_webhook_jev_failure_signals_rules_class(monkeypatch: pytest.MonkeyPatch) -> None:
    client, signaler, note, _ = webhook(monkeypatch, FakeClassifier(error=RuntimeError("x")))
    assert post(_W(client), received()).status_code == 200  # type: ignore[arg-type]
    assert [c[2] for c in signaler.calls] == ["interested"]
    assert note.posts == []


def test_webhook_alerts_human_and_never_downgrades_opt_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, signaler, note, store = webhook(monkeypatch, FakeClassifier("interested", 0.3))
    assert post(_W(client), received(text="Who is this?")).status_code == 200  # type: ignore[arg-type]
    assert [c[2] for c in signaler.calls] == ["human"]
    assert len(note.posts) == 1
    assert "class human" in note.posts[0]
    clf = FakeClassifier("interested", 0.99)
    client, signaler, _, store = webhook(monkeypatch, clf)
    body = received(event_id="ev-2", text="please unsubscribe")
    assert post(_W(client), body).status_code == 200  # type: ignore[arg-type]
    assert [c[2] for c in signaler.calls] == ["unsubscribe"]
    assert clf.calls == []
    assert {s.reason for s in store.list_suppressions()} == {SuppressionReason.UNSUBSCRIBE}
    assert EventType.REPLY in {e.type for c in store.list_companies()
                               for f in store.list_founders(c.id or "")
                               for e in store.list_events(f.id or "")}  # fmt: skip


def test_webhook_default_config_has_no_classifier(monkeypatch: pytest.MonkeyPatch) -> None:
    store, _ = setup()
    app = create_app(load_config(REPO_CONFIG), web_env(monkeypatch), store=store,
                     signaler=FakeSignaler(), inbox=WebInbox(), state=InMemoryStateStore(),
                     now=lambda: NOW)  # fmt: skip
    assert app.state.deps.tracker._classifier is None


def test_return_date_uses_the_latest_date_and_leap_day() -> None:
    today = date(2026, 6, 1)
    text = "Out of office from 2026-10-22 until 2026-11-02"
    assert return_date(text, today) == date(2026, 11, 2)
    assert return_date("away from Oct 22 until Nov 2", today) == date(2026, 11, 2)
    assert return_date("back Feb 29", today) == date(2028, 2, 29)


def test_malformed_reply_verdict_keeps_rules_class(gcfg: GuardrailsConfig) -> None:
    class Bad:
        def classify(self, text: str) -> Any:
            return type("Bad", (), {})()  # no reply_class / confidence

    store, (ceo, _) = setup()
    jtracker(store, gcfg, one("Sounds good, Thursday?"), Bad()).sync()
    assert store.list_events(ceo)[0].reply_class == "interested"


def test_return_date_uses_an_explicit_year() -> None:
    today = date(2026, 10, 23)
    assert return_date("back Dec 25, 2027", today) == date(2027, 12, 25)
    assert return_date("back December 25th 2027", today) == date(2027, 12, 25)
    assert return_date("back Dec 25", today) == date(2026, 12, 25)


def test_return_date_ignores_a_past_dated_departure() -> None:
    """MARKEYE-83: a date already passed ("away since 2026-09-01", "left Sep 1, 2026") is a
    departure date, never a return date, whether ISO or with an explicit year."""
    today = date(2026, 10, 23)
    assert return_date("Away since 2026-09-01.", today) is None
    assert return_date("left Sep 1, 2026", today) is None
    assert return_date("away since 2026-09-01, back 2026-11-02", today) == date(2026, 11, 2)
    assert return_date("back today, 2026-10-23", today) == date(2026, 10, 23)


def test_return_date_ignores_a_recent_past_year_less_departure() -> None:
    today = date(2026, 10, 23)
    assert return_date("away from Oct 22", today) is None
    assert return_date("away from Oct 22 until Oct 30", today) == date(2026, 10, 30)
    assert return_date("out Oct 20, back Nov 2", today) == date(2026, 11, 2)
    assert return_date("back Jan 5", today) == date(2027, 1, 5)  # far past: next year
