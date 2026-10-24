"""CLI in sandbox: banner, `outreach sandbox status|cleanup`, and the startup log flags."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from outreach import cli
from outreach.config import AppConfig, EnvSettings, load_config
from outreach.domain import RecordKind, Stage
from outreach.sandbox.ledger import SandboxLedger
from outreach.services import factory
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore
from tests.conftest import REPO_CONFIG, edit_yaml, make_company, make_founder
from tests.unit.sandbox_helpers import TARGET, recording

runner = CliRunner()
CFG = ["--config-dir", str(REPO_CONFIG)]


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **values: str) -> None:
    for name in EnvSettings.model_fields:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env file, a private .state/
    for k, v in values.items():
        monkeypatch.setenv(k, v)


def test_banner_on_stderr_when_sandbox_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path, SANDBOX_EMAIL=TARGET)
    result = runner.invoke(cli.app, ["check-config", *CFG])
    assert result.exit_code == 0, result.output
    assert f"SANDBOX MODE: every email goes to {TARGET}" in result.stderr
    assert "SANDBOX MODE" not in result.stdout


def test_no_banner_when_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path)
    result = runner.invoke(cli.app, ["check-config", *CFG])
    assert result.exit_code == 0
    assert "SANDBOX" not in result.output


@pytest.mark.parametrize("bad", ["Name <a@b.co>", "a@b.co,c@d.co", "a@b"])
def test_invalid_sandbox_email_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: str
) -> None:
    _env(monkeypatch, tmp_path, SANDBOX_EMAIL=bad)
    result = runner.invoke(cli.app, ["sandbox", "status", *CFG])
    assert result.exit_code == 2
    assert "config error" in result.output


def test_sandbox_email_equal_to_inbox_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, tmp_path, SANDBOX_EMAIL=TARGET, AGENTMAIL_INBOX=TARGET)
    result = runner.invoke(cli.app, ["status", *CFG])
    assert result.exit_code == 2
    assert "must not be the sending inbox" in result.output


def test_sandbox_status_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path, SANDBOX_EMAIL=TARGET)
    factory.build_ledger().append(op="create", table="companies", id="recCOMPANY0000001")
    factory.build_ledger().append(op="update", table="founders", id="recFOUNDER0000001",
                                  before={"stage": "gate"}, after={"stage": "send"})  # fmt: skip
    result = runner.invoke(cli.app, ["sandbox", "status", *CFG])
    assert result.exit_code == 0, result.output
    assert "sandbox: ON" in result.stdout
    assert f"target inbox: {TARGET}" in result.stdout
    assert "ledger: 2 entries" in result.stdout
    assert "  companies: 1 created, 0 updated" in result.stdout
    assert "  founders: 0 created, 1 updated" in result.stdout
    assert "warning" not in result.stdout


def test_sandbox_status_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path)
    result = runner.invoke(cli.app, ["sandbox", "status", *CFG])
    assert result.exit_code == 0
    assert "sandbox: OFF" in result.stdout
    assert "target inbox: -" in result.stdout
    assert "ledger: 0 entries" in result.stdout


def test_sandbox_status_off_with_residue(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path)
    factory.build_ledger().append(op="create", table="events", id="recEVENT000000001")
    result = runner.invoke(cli.app, ["sandbox", "status", *CFG])
    assert "warning: ledger not clean, run `outreach sandbox cleanup`" in result.stdout


def _cleanup_fakes(monkeypatch: pytest.MonkeyPatch) -> tuple[InMemoryStore, SandboxLedger, str]:
    store, raw, ledger, _ = recording()
    c = raw.create_company(make_company())
    f = raw.create_founder(make_founder(id=None, company_id=c.id, stage=Stage.GATE))
    assert f.id
    store.mark_stage(RecordKind.FOUNDER, f.id, Stage.SEND)
    store.create_company(make_company(yc_url="https://www.ycombinator.com/companies/sbx"))
    monkeypatch.setattr(cli, "get_cleanup_store", lambda _c, _e: raw)
    monkeypatch.setattr(cli, "get_ledger", lambda: ledger)
    return raw, ledger, f.id


def test_sandbox_cleanup_prints_actions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path)
    raw, ledger, fid = _cleanup_fakes(monkeypatch)
    result = runner.invoke(cli.app, ["sandbox", "cleanup", *CFG])
    assert result.exit_code == 0, result.output
    assert "delete   companies rec" in result.stdout
    assert f"restore  founders {fid} stage: send -> gate" in result.stdout
    assert f"founder {fid} still suppressed: no" in result.stdout
    assert "cleanup: delete 1, restore 1, 0 gone, 0 skipped, 0 conflicts, 0 errors" in (
        result.stdout)  # fmt: skip
    assert raw.get_founder(fid).stage is Stage.GATE
    assert ledger.is_empty()


def test_sandbox_cleanup_dry_run_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(monkeypatch, tmp_path)
    raw, ledger, fid = _cleanup_fakes(monkeypatch)
    result = runner.invoke(cli.app, ["sandbox", "cleanup", "--dry-run", *CFG])
    assert result.exit_code == 0, result.output
    assert "dry run: would delete 1, restore 1" in result.stdout
    assert raw.get_founder(fid).stage is Stage.SEND
    assert len(ledger.entries()) == 2


def test_sandbox_cleanup_memory_store_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_dir: Path
) -> None:
    _env(monkeypatch, tmp_path)
    edit_yaml(config_dir / "settings.yaml", **{"providers.store": "memory"})
    result = runner.invoke(cli.app, ["sandbox", "cleanup", "--config-dir", str(config_dir)])
    assert result.exit_code == 2
    assert "nothing persists" in result.output


def test_sandbox_cleanup_exit_1_on_conflict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, tmp_path)
    raw, _, fid = _cleanup_fakes(monkeypatch)
    f = raw.get_founder(fid)
    raw.update_founder(f.model_copy(update={"stage": Stage.DRAFT}))  # changed by hand
    result = runner.invoke(cli.app, ["sandbox", "cleanup", *CFG])
    assert result.exit_code == 1
    assert f"conflict founders {fid} changed since the sandbox: stage" in result.stdout


def test_off_cli_send_unchanged_no_banner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tests.unit.test_send import GOOD_DNS, FakeLock, FakeMailer, FakeVerifier

    _env(monkeypatch, tmp_path)
    store = InMemoryStore()
    monkeypatch.setattr(cli, "get_store", lambda _c, _e: store)
    monkeypatch.setattr(factory, "build_verifier", lambda *_: (FakeVerifier(), []))
    monkeypatch.setattr(factory, "build_mailer", lambda *_: FakeMailer())
    monkeypatch.setattr(factory, "build_dns", lambda: GOOD_DNS)
    monkeypatch.setattr(factory, "build_run_lock", FakeLock)
    result = runner.invoke(cli.app, ["send", "--approved", "--dry-run", *CFG])
    assert result.exit_code == 0, result.output
    assert "SANDBOX" not in result.output
    assert "sandbox" not in result.output


def test_sandbox_cli_send_goes_to_target_with_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sendable_config: AppConfig
) -> None:
    from tests.unit.sandbox_helpers import AM_INBOX, AM_KEY, InnerMailer, sandbox_mailer
    from tests.unit.test_send import FakeLock, FakeVerifier, setup

    _env(monkeypatch, tmp_path, SANDBOX_EMAIL=TARGET, AGENTMAIL_API_KEY=AM_KEY,
         AGENTMAIL_INBOX=AM_INBOX)  # fmt: skip
    raw = InMemoryStore()
    _, (did,) = setup(sendable_config.guardrails, store=raw)
    store, _, ledger, _ = recording(raw)
    mailer, inner = sandbox_mailer(InnerMailer())
    monkeypatch.setattr(cli, "get_store", lambda _c, _e: store)
    monkeypatch.setattr(factory, "build_verifier", lambda *_: (FakeVerifier(), []))
    monkeypatch.setattr(factory, "build_mailer", lambda *_: mailer)
    monkeypatch.setattr(factory, "build_run_lock", FakeLock)
    result = runner.invoke(cli.app, ["send", "--approved", *CFG])
    assert result.exit_code == 0, result.output
    assert "SANDBOX MODE" in result.stderr
    assert "warning: sandbox: every message goes to the sandbox inbox" in result.stdout
    assert f"sent       {did}" in result.stdout
    assert [m["to"] for m in inner.sent] == [TARGET]
    assert not ledger.is_empty()


def test_worker_started_log_has_sandbox_flag(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from outreach.workers import worker as worker_mod
    from tests.unit.sandbox_helpers import clean_env, sandbox_env

    class Client:
        namespace = "default"

    async def no_serve(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(worker_mod, "build_worker", lambda *a, **k: object())
    monkeypatch.setattr(worker_mod, "serve", no_serve)
    cfg = load_config(REPO_CONFIG)
    for env, flag in ((sandbox_env(monkeypatch), True), (clean_env(monkeypatch), False)):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            asyncio.run(worker_mod.run_worker(Client(), "pipeline", cfg, env))  # type: ignore[arg-type]
        (rec,) = [r for r in caplog.records if r.getMessage() == "worker_started"]
        assert rec.sandbox is flag  # type: ignore[attr-defined]
        assert TARGET not in str(rec.__dict__)


def test_web_started_log_has_sandbox_flag(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from outreach.web import create_app
    from tests.unit.sandbox_helpers import clean_env
    from tests.unit.web_helpers import WEB_VALUES, FakeInbox, FakeSignaler

    values = {**WEB_VALUES, "SANDBOX_EMAIL": TARGET, "TEMPORAL_ADDRESS": "localhost:7233"}
    for env_values, flag in ((values, True), (WEB_VALUES, False)):
        env = clean_env(monkeypatch, **env_values)
        caplog.clear()
        with caplog.at_level(logging.INFO):
            create_app(load_config(REPO_CONFIG), env, store=InMemoryStore(),
                       signaler=FakeSignaler(), inbox=FakeInbox(), state=InMemoryStateStore(),
                       notifier=None)  # fmt: skip
        (rec,) = [r for r in caplog.records if r.getMessage() == "web_started"]
        assert rec.sandbox is flag  # type: ignore[attr-defined]


def test_sandbox_status_shows_pending_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, tmp_path, SANDBOX_EMAIL=TARGET)
    match = {"founder_id": None, "reason": "bounce", "at": "x"}
    factory.build_ledger().append(op="pending_create", table="suppressions", after=match)
    result = runner.invoke(cli.app, ["sandbox", "status", *CFG])
    assert result.exit_code == 0, result.output
    assert "  suppressions: 0 created, 0 updated, 1 unfinished" in result.stdout


def test_sandbox_cleanup_unfinished_create_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _env(monkeypatch, tmp_path)
    raw = InMemoryStore()
    ledger = SandboxLedger(InMemoryStateStore())
    ledger.append(op="pending_create", table="companies")
    monkeypatch.setattr(cli, "get_cleanup_store", lambda _c, _e: raw)
    monkeypatch.setattr(cli, "get_ledger", lambda: ledger)
    result = runner.invoke(cli.app, ["sandbox", "cleanup", *CFG])
    assert result.exit_code == 1
    assert "error    companies - unresolved create in companies since" in result.stdout


def test_sandbox_cleanup_warns_still_approved_drafts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from outreach.sandbox.cleanup import CleanupReport

    _env(monkeypatch, tmp_path)
    report = CleanupReport(dry_run=False, still_approved=["recDRAFT000000001"])
    monkeypatch.setattr(cli, "get_cleanup_store", lambda _c, _e: InMemoryStore())
    monkeypatch.setattr(cli, "get_ledger", lambda: SandboxLedger(InMemoryStateStore()))
    monkeypatch.setattr(cli, "run_cleanup", lambda *_a, **_k: report)
    result = runner.invoke(cli.app, ["sandbox", "cleanup", *CFG])
    assert result.exit_code == 0, result.output
    assert ("warning: draft recDRAFT000000001 is still approved, untick it in Airtable "
            "before sandbox is turned off") in result.stdout  # fmt: skip
