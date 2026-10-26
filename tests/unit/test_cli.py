from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from outreach import cli
from outreach.config import AppConfig, EnvSettings
from outreach.domain import SuppressionReason
from outreach.services.memory_store import InMemoryStore
from tests.conftest import REPO_CONFIG, edit_yaml, make_company, make_founder

runner = CliRunner()
CFG = ["--config-dir", str(REPO_CONFIG)]
NOW = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)


def test_help_needs_no_config() -> None:
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("run", "status", "send", "suppress", "check-config"):
        assert cmd in result.output


def test_check_config_prints_warnings() -> None:
    result = runner.invoke(cli.app, ["check-config", *CFG])
    assert result.exit_code == 0
    assert "config ok" in result.output
    assert "warning: guardrails.email.warmed_domains is empty" in result.output


def test_run_command_uses_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    from outreach.actions.intake import Intake
    from outreach.actions.pipeline import Pipeline
    from outreach.actions.research import Research
    from tests.unit.test_intake import EXAMPLE, PLYXL, FakeDirectory, FakePages

    store = InMemoryStore()
    store.paste_company("ycombinator.com/companies/example-co")

    def fake(_cfg: AppConfig, _env: EnvSettings) -> tuple[Pipeline, list[str]]:
        intake = Intake(store, FakeDirectory(PLYXL), FakePages(EXAMPLE))
        research = Research(store, FakeDirectory(), FakePages(EXAMPLE), None, None)
        return Pipeline(store, intake, research, None, None), ["emails stage off: test"]

    monkeypatch.setattr(cli, "get_pipeline", fake)
    result = runner.invoke(cli.app, ["run", *CFG])
    assert result.exit_code == 0, result.output
    assert "intake:   1 new" in result.output
    assert "research: 1 done" in result.output
    assert "skipped:  emails (no verifier key)" in result.output
    assert "next: `outreach run --draft`" in result.output
    missing = runner.invoke(cli.app, ["run", "--input", "nope.txt", *CFG])
    assert missing.exit_code == 2


def test_run_summary_counts_and_lists_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    from outreach.actions.intake import IntakeReport
    from outreach.actions.pipeline import RunReport

    class FakePipeline:
        def run(self, _lines: list[str], *, pasted: bool, draft: bool) -> RunReport:
            return RunReport(intake=IntakeReport(invalid=["bad-line"], unresolved=["Acme Co"]))

    monkeypatch.setattr(cli, "get_pipeline", lambda _c, _e: (FakePipeline(), []))
    result = runner.invoke(cli.app, ["run", *CFG])
    assert result.exit_code == 0, result.output
    assert "0 new, 0 duplicate, 2 skipped, 0 errors" in result.output
    assert "          Acme Co" in result.output


def test_memory_store_pipeline_shares_one_store(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    # G5: with providers.store = memory every stage must see what intake created.
    from outreach.config import load_config
    from outreach.errors import ConfigError
    from outreach.services import factory
    from tests.unit.test_email_waterfall import FakeVerifier
    from tests.unit.test_intake import EXAMPLE, FakeDirectory, FakePages

    def off(*_a: Any, **_kw: Any) -> Any:
        raise ConfigError("off in this test")

    edit_yaml(config_dir / "settings.yaml", **{"providers.store": "memory"})
    monkeypatch.setattr(factory, "build_directory", lambda _cfg: FakeDirectory())
    monkeypatch.setattr(factory, "build_page_reader", lambda _cfg: FakePages(EXAMPLE))
    monkeypatch.setattr(factory, "build_llm", off)
    monkeypatch.setattr(factory, "build_researcher", off)
    monkeypatch.setattr(factory, "build_verifier", lambda _c, _e: (FakeVerifier({}), []))
    monkeypatch.setattr(factory, "build_email_sources", lambda _c, _e: ([], [], []))
    monkeypatch.setattr(factory, "build_finders", lambda _c, _e: ([], []))
    monkeypatch.setattr(factory, "build_guess_verifier", lambda _c, _e: None)
    cfg = load_config(config_dir)
    assert cfg.settings.providers.store == "memory"
    pipeline, _warnings = cli.get_pipeline(cfg, EnvSettings())
    result = pipeline.run(["https://www.ycombinator.com/companies/example-co"])
    assert len(result.intake.created) == 1
    assert result.stages["research"] == {"ok": 1, "skipped": 0, "failed": 0}
    assert result.stages["emails"] == {"ok": 4, "skipped": 0, "failed": 0}


def test_send_requires_approved_flag() -> None:
    result = runner.invoke(cli.app, ["send", *CFG])
    assert result.exit_code == 2
    assert "refusing to send" in result.output


def test_bad_config_exits_2(config_dir: Path) -> None:
    edit_yaml(config_dir / "guardrails.yaml", **{"x.max_dms_per_day": 50})
    result = runner.invoke(cli.app, ["status", "--config-dir", str(config_dir)])
    assert result.exit_code == 2
    assert "guardrails.yaml" in result.output


@pytest.fixture
def mem_store(monkeypatch: pytest.MonkeyPatch) -> InMemoryStore:
    store = InMemoryStore()

    def fake(_cfg: AppConfig, _env: EnvSettings) -> InMemoryStore:
        return store

    monkeypatch.setattr(cli, "get_store", fake)
    return store


def test_sync_replies_exits_nonzero_when_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    from outreach.actions.track import SyncReport

    class FakeTracker:
        def __init__(self, report: SyncReport) -> None:
            self.result = report

        def sync(self, *, full_rescan: bool = False) -> SyncReport:
            return self.result

    reports = [SyncReport(bounces=1, incomplete=True), SyncReport()]

    def fake(_cfg: AppConfig, _env: EnvSettings, *, with_inbox: bool) -> FakeTracker:
        return FakeTracker(reports.pop(0))

    monkeypatch.setattr(cli, "get_tracker", fake)
    result = runner.invoke(cli.app, ["sync-replies", *CFG])
    assert result.exit_code == 1, result.output
    assert "bounces: 1" in result.stdout  # counts still printed first
    assert "inbox scan incomplete: re-run sync-replies" in result.stderr
    ok = runner.invoke(cli.app, ["sync-replies", *CFG])
    assert ok.exit_code == 0, ok.output
    assert "incomplete" not in ok.output


def test_suppress_by_email(mem_store: InMemoryStore) -> None:
    result = runner.invoke(
        cli.app, ["suppress", "--email", "Ada@Example.com", "--reason", "unsubscribe", *CFG]
    )
    assert result.exit_code == 0, result.output
    assert "suppressed: rec" in result.output
    assert "ada@example.com" not in result.output.lower()
    assert mem_store.is_suppressed(email="ada@example.com", founder_id=None)


def test_suppress_by_founder_records_all_identities(mem_store: InMemoryStore) -> None:
    f = mem_store.create_founder(make_founder(id=None))
    assert f.id is not None
    result = runner.invoke(
        cli.app, ["suppress", "--founder-id", f.id, "--reason", "not_interested", *CFG]
    )
    assert result.exit_code == 0, result.output
    assert mem_store.is_suppressed(email=None, founder_id=None, x_handle="ada_example")
    assert mem_store.is_suppressed(
        email=None, founder_id=None, linkedin_url="linkedin.com/in/ada-example"
    )


def test_intake_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from outreach.actions.intake import Intake
    from tests.unit.test_intake import EXAMPLE, PLYXL, FakeDirectory, FakePages

    store = InMemoryStore()

    def fake(_cfg: AppConfig, _env: EnvSettings, *, with_llm: bool) -> Intake:
        return Intake(store, FakeDirectory(PLYXL), FakePages(EXAMPLE))

    monkeypatch.setattr(cli, "get_intake", fake)
    urls = tmp_path / "urls.txt"
    urls.write_text(
        "https://www.ycombinator.com/companies/plyxl\nhttps://example.com\n", encoding="utf-8"
    )
    result = runner.invoke(cli.app, ["intake", "--input", str(urls), *CFG])
    assert result.exit_code == 0, result.output
    assert "created    rec" in result.output
    assert "invalid    https://example.com" in result.output
    assert "intake: 1 created, 0 duplicate, 1 skipped, 0 errors" in result.output
    again = runner.invoke(cli.app, ["intake", "--input", str(urls), *CFG])
    assert "0 created, 1 duplicate" in again.output
    assert runner.invoke(cli.app, ["intake", *CFG]).exit_code == 2
    missing = runner.invoke(cli.app, ["intake", "--input", str(tmp_path / "nope.txt"), *CFG])
    assert missing.exit_code == 2


def test_research_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from outreach.actions.research import Research
    from outreach.domain import Company, Stage
    from tests.unit.test_intake import EXAMPLE, FakeDirectory, FakePages

    store = InMemoryStore()
    c = store.create_company(Company(name="Example Co", yc_url=EXAMPLE.yc_url, stage=Stage.INTAKE))

    def fake(_cfg: AppConfig, _env: EnvSettings) -> tuple[Research, list[str]]:
        r = Research(store, FakeDirectory(), FakePages(EXAMPLE), None, None)
        return r, ["website facts disabled: TAVILY_API_KEY missing"]

    monkeypatch.setattr(cli, "get_research", fake)
    result = runner.invoke(cli.app, ["research", *CFG])
    assert result.exit_code == 0, result.output
    assert f"done       {c.id}  founders +4" in result.output
    assert "warning: website facts disabled" in result.output
    again = runner.invoke(cli.app, ["research", "--company-id", str(c.id), *CFG])
    assert "already researched" in again.output
    empty = runner.invoke(cli.app, ["research", *CFG])
    assert "nothing to do" in empty.output


def test_suppress_validation(mem_store: InMemoryStore) -> None:
    assert runner.invoke(cli.app, ["suppress", "--reason", "manual", *CFG]).exit_code == 2
    bad = runner.invoke(
        cli.app, ["suppress", "--linkedin", "https://example.com/x", "--reason", "manual", *CFG]
    )
    assert bad.exit_code == 2
    assert (
        runner.invoke(
            cli.app, ["suppress", "--email", "a@example.com", "--reason", "nope", *CFG]
        ).exit_code
        == 2
    )
    assert SuppressionReason.MANUAL.value == "manual"


def test_get_sender_requires_verifier_for_real_send(
    mem_store: InMemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.actions.send import Sender
    from outreach.config import load_config
    from outreach.errors import ConfigError
    from outreach.services import factory
    from tests.unit.test_send import GOOD_DNS, FakeLock, FakeMailer

    def no_verifier(*_: object) -> None:
        raise ConfigError("REOON_API_KEY missing")

    monkeypatch.setattr(factory, "build_verifier", no_verifier)
    monkeypatch.setattr(factory, "build_mailer", lambda *_: FakeMailer())
    monkeypatch.setattr(factory, "build_dns", lambda: GOOD_DNS)
    monkeypatch.setattr(factory, "build_run_lock", FakeLock)
    cfg, env = load_config(REPO_CONFIG), EnvSettings()
    with pytest.raises(ConfigError, match="REOON"):
        cli.get_sender(cfg, env, dry_run=False)
    assert isinstance(cli.get_sender(cfg, env, dry_run=True), Sender)


def test_send_prints_verifier_warnings(
    mem_store: InMemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.services import factory
    from tests.unit.test_send import GOOD_DNS, FakeLock, FakeMailer, FakeVerifier

    warn = "MV_WEBHOOK_URL not set: Reoon 'unknown' results stay unknown"
    monkeypatch.setattr(factory, "build_verifier", lambda *_: (FakeVerifier(), [warn]))
    monkeypatch.setattr(factory, "build_mailer", lambda *_: FakeMailer())
    monkeypatch.setattr(factory, "build_dns", lambda: GOOD_DNS)
    monkeypatch.setattr(factory, "build_run_lock", FakeLock)
    for args in (["--dry-run"], []):
        result = runner.invoke(cli.app, ["send", "--approved", *args, *CFG])
        assert result.exit_code == 0, result.output
        assert f"warning: {warn}" in result.output


def test_status_excludes_invalid_and_suppressed(mem_store: InMemoryStore) -> None:
    from outreach.domain import EmailStatus, suppression_for

    c = mem_store.create_company(make_company())
    assert c.id is not None
    mem_store.create_founder(make_founder(id=None, company_id=c.id, email="ada@example.com",
                                          linkedin_url=None, x_handle=None))  # fmt: skip
    mem_store.create_founder(make_founder(id=None, company_id=c.id, email="bo@example.com",
                                          email_status=EmailStatus.INVALID,
                                          linkedin_url=None, x_handle=None))  # fmt: skip
    cy = mem_store.create_founder(make_founder(id=None, company_id=c.id, email="cy@example.com",
                                               linkedin_url=None, x_handle=None))  # fmt: skip
    mem_store.add_suppression(suppression_for(cy, SuppressionReason.UNSUBSCRIBE, NOW))
    (row,) = cli.company_status(mem_store)
    assert (row["founders"], row["emails"]) == (3, 1)


class CountingStore(InMemoryStore):
    """Counts every store call, so status / notify stay bounded (no per-founder reads)."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: Counter[str] = Counter()

    def __getattribute__(self, name: str) -> Any:
        attr = super().__getattribute__(name)
        if callable(attr) and not name.startswith("_") and name != "calls":
            super().__getattribute__("calls")[name] += 1
        return attr


def test_status_store_calls_are_bounded() -> None:
    from outreach.domain import GateResult, suppression_for
    from tests.conftest import make_draft

    store = CountingStore()
    for i in range(3):
        url = f"https://www.ycombinator.com/companies/c{i}"
        c = store.create_company(make_company(name=f"Co {i}", yc_url=url))
        assert c.id is not None
        for j in range(3):
            f = store.create_founder(make_founder(id=None, company_id=c.id,
                                                  email=f"f{i}{j}@example.com",
                                                  linkedin_url=None, x_handle=None))  # fmt: skip
            assert f.id is not None
            store.create_draft(make_draft(id=None, founder_id=f.id, gate_result=GateResult.PASS,
                                          approved=False))  # fmt: skip
            if (i, j) == (0, 0):
                store.add_suppression(suppression_for(f, SuppressionReason.UNSUBSCRIBE, NOW))
    store.calls.clear()
    rows = cli.company_status(store)
    assert [r["emails"] for r in rows] == [2, 3, 3]  # the suppressed founder is not sendable
    assert [r["waiting_pass"] for r in rows] == [3, 3, 3]
    assert store.calls["is_suppressed"] == 0  # one batch read, checked in memory
    assert store.calls["list_suppressions"] == 1
    assert store.calls["list_drafts"] == 1
    assert store.calls["list_founders"] <= 3  # one per company, never one per founder
    assert sum(store.calls.values()) <= 6


def test_notify_counts_only_waiting_drafts(
    mem_store: InMemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.domain import GateResult
    from outreach.services import factory
    from tests.conftest import SENDER, make_draft

    posts: list[str] = []

    class Recording:
        def post(self, text: str) -> None:
            posts.append(text)

    monkeypatch.setattr(factory, "build_notifier", lambda _env: Recording())
    waiting = mem_store.create_company(make_company(name="Waiting Co"))
    done = mem_store.create_company(
        make_company(name="Done Co", yc_url="https://www.ycombinator.com/companies/done-co")
    )
    assert waiting.id is not None
    assert done.id is not None
    fw = mem_store.create_founder(make_founder(id=None, company_id=waiting.id))
    fd = mem_store.create_founder(make_founder(id=None, company_id=done.id))
    assert fw.id is not None
    assert fd.id is not None
    pass_ = GateResult.PASS
    mem_store.create_draft(make_draft(id=None, founder_id=fw.id, gate_result=pass_, approved=False))
    mem_store.create_draft(make_draft(id=None, founder_id=fw.id, gate_result=pass_, approved=True))
    mem_store.create_draft(make_draft(id=None, founder_id=fd.id, gate_result=GateResult.HUMAN,
                                      approved=True, sent_at=NOW, sent_from=SENDER,
                                      message_id="m1"))  # fmt: skip
    result = runner.invoke(cli.app, ["notify", *CFG])
    assert result.exit_code == 0, result.output
    (text,) = posts
    assert "- Waiting Co: 1 pass, 0 need review" in text
    assert "Done Co" not in text


def test_write_review_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    store = InMemoryStore()
    c = store.create_company(make_company(summary=None))
    assert c.id is not None
    store.create_founder(make_founder(id=None, company_id=c.id, pitch_rank=None, title=None))
    text = cli.write_review(store, c.id).read_text(encoding="utf-8")
    assert "Summary: (none)" in text
    assert "## -. Ada Example (founder)" in text
    assert "None" not in text


# ---------- Phase 2: worker + schedule ----------


def _no_temporal_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in EnvSettings.model_fields:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env file


def test_help_lists_temporal_commands() -> None:
    result = runner.invoke(cli.app, ["--help"])
    assert "worker" in result.output
    assert "schedule" in result.output


def test_worker_rejects_unknown_queue() -> None:
    result = runner.invoke(cli.app, ["worker", "--queue", "bogus", *CFG])
    assert result.exit_code == 2
    assert "unknown queue" in result.output


@pytest.mark.parametrize("cmd", [["worker", "--queue", "pipeline"], ["schedule", "apply"]])
def test_temporal_commands_need_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cmd: list[str]
) -> None:
    _no_temporal_env(monkeypatch, tmp_path)
    result = runner.invoke(cli.app, [*cmd, *CFG])
    assert result.exit_code == 2
    assert ("missing environment variables: TEMPORAL_ADDRESS, TEMPORAL_NAMESPACE, "
            "TEMPORAL_API_KEY") in result.output  # fmt: skip


FAKE_KEY = "tmprl-fake-key"
PROVIDER_ENV = ("AIRTABLE_TOKEN", "AIRTABLE_BASE_ID", "FIREWORKS_API_KEY", "REOON_API_KEY",
                "AGENTMAIL_API_KEY", "AGENTMAIL_INBOX")  # fmt: skip


def _temporal_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _no_temporal_env(monkeypatch, tmp_path)
    for k, v in {"TEMPORAL_ADDRESS": "ns.acct.tmprl.cloud:7233", "TEMPORAL_NAMESPACE": "ns.acct",
                 "TEMPORAL_API_KEY": FAKE_KEY}.items():  # fmt: skip
        monkeypatch.setenv(k, v)


def _worker_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _temporal_env(monkeypatch, tmp_path)
    for name in PROVIDER_ENV:
        monkeypatch.setenv(name, f"fake-{name.lower()}")


class _FakeClient:
    namespace = "ns.acct"


def test_schedule_apply_prints_result(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _temporal_env(monkeypatch, tmp_path)

    async def fake_client(_env: EnvSettings) -> object:
        return object()

    async def fake_apply(_client: object, _cfg: AppConfig) -> str:
        return "created"

    from outreach.workers import schedule

    monkeypatch.setattr(cli, "get_temporal_client", fake_client)
    monkeypatch.setattr(schedule, "apply_schedule", fake_apply)
    result = runner.invoke(cli.app, ["schedule", "apply", *CFG])
    assert result.exit_code == 0, result.output
    assert "schedule daily-batch created: 19:00 Asia/Kolkata" in result.output
    assert "tmprl-fake-key" not in result.output


def _schedule_apply_with(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    client_exc: BaseException | None = None,
    apply_exc: BaseException | None = None,
) -> Any:
    _temporal_env(monkeypatch, tmp_path)

    async def fake_client(_env: EnvSettings) -> object:
        if client_exc is not None:
            raise client_exc
        return object()

    async def fake_apply(_client: object, _cfg: AppConfig) -> str:
        if apply_exc is not None:
            raise apply_exc
        return "created"

    from outreach.workers import schedule

    monkeypatch.setattr(cli, "get_temporal_client", fake_client)
    monkeypatch.setattr(schedule, "apply_schedule", fake_apply)
    return runner.invoke(cli.app, ["schedule", "apply", *CFG])


def test_schedule_apply_rpc_error_prints_type_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Greptile P2 (PR #9): only Temporal client errors are caught, type name only."""
    from temporalio.service import RPCError, RPCStatusCode

    exc = RPCError(f"denied {FAKE_KEY}", RPCStatusCode.PERMISSION_DENIED, b"")
    result = _schedule_apply_with(monkeypatch, tmp_path, apply_exc=exc)
    assert result.exit_code == 1
    assert "schedule apply failed: RPCError" in result.output
    assert FAKE_KEY not in result.output


def test_schedule_apply_connect_error_prints_type_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from outreach.workers.client import TemporalConnectError

    exc = TemporalConnectError("cannot connect to ns.acct.tmprl.cloud:7233")
    result = _schedule_apply_with(monkeypatch, tmp_path, client_exc=exc)
    assert result.exit_code == 1
    assert "schedule apply failed: TemporalConnectError" in result.output


def test_schedule_apply_programming_error_propagates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _schedule_apply_with(monkeypatch, tmp_path, apply_exc=TypeError("bug"))
    assert isinstance(result.exception, TypeError)
    assert "schedule apply failed" not in result.output


def _fake_temporal_client(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException | None = None
) -> None:
    async def fake_client(_env: EnvSettings) -> object:
        if exc is not None:
            raise exc
        return _FakeClient()

    monkeypatch.setattr(cli, "get_temporal_client", fake_client)


def _fake_run_worker(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException | None = None
) -> list[str]:
    import logging

    from outreach.workers import worker

    calls: list[str] = []

    async def fake_run(_client: object, queue: str, _cfg: AppConfig, _env: EnvSettings) -> None:
        calls.append(queue)
        if exc is not None:
            raise exc
        logging.getLogger("outreach.workers.worker").info(
            "worker_started", extra={"queue": queue, "api_key": FAKE_KEY}
        )

    monkeypatch.setattr(worker, "run_worker", fake_run)
    return calls


def test_worker_fails_fast_on_missing_provider_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _temporal_env(monkeypatch, tmp_path)

    async def never(_env: EnvSettings) -> object:
        raise AssertionError("must not connect before the env check")

    monkeypatch.setattr(cli, "get_temporal_client", never)
    result = runner.invoke(cli.app, ["worker", "--queue", "pipeline", *CFG])
    assert result.exit_code == 2, result.output
    assert "missing environment variables: " + ", ".join(PROVIDER_ENV) in result.output
    assert "TEMPORAL_ADDRESS" not in result.output
    assert FAKE_KEY not in result.output


def test_worker_logs_json_to_stdout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import json

    _worker_env(monkeypatch, tmp_path)
    _fake_temporal_client(monkeypatch)
    calls = _fake_run_worker(monkeypatch)
    result = runner.invoke(cli.app, ["worker", "--queue", "pipeline", *CFG])
    assert result.exit_code == 0, result.output
    assert calls == ["pipeline"]
    lines = [json.loads(x) for x in result.stdout.splitlines() if x.startswith("{")]
    (line,) = [x for x in lines if x["msg"] == "worker_started"]
    assert line["logger"] == "outreach.workers.worker"
    assert line["api_key"] == "[redacted]"
    assert FAKE_KEY not in result.output


def test_worker_connect_error_exit_1_type_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from outreach.workers.client import TemporalConnectError

    _worker_env(monkeypatch, tmp_path)
    _fake_temporal_client(monkeypatch, TemporalConnectError("cannot connect to x:7233"))
    calls = _fake_run_worker(monkeypatch)
    result = runner.invoke(cli.app, ["worker", "--queue", "pipeline", *CFG])
    assert result.exit_code == 1
    assert "worker failed: TemporalConnectError" in result.output
    assert calls == []


def test_worker_programming_error_propagates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _worker_env(monkeypatch, tmp_path)
    _fake_temporal_client(monkeypatch)
    _fake_run_worker(monkeypatch, TypeError("bug"))
    result = runner.invoke(cli.app, ["worker", "--queue", "pipeline", *CFG])
    assert isinstance(result.exception, TypeError)
    assert "worker failed" not in result.output


def test_worker_check_ok(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _worker_env(monkeypatch, tmp_path)
    _fake_temporal_client(monkeypatch)
    calls = _fake_run_worker(monkeypatch)
    result = runner.invoke(cli.app, ["worker", "--queue", "pipeline", "--check", *CFG])
    assert result.exit_code == 0, result.output
    assert "worker check ok: queue=pipeline namespace=ns.acct" in result.output
    assert calls == []
    assert FAKE_KEY not in result.output


def test_worker_check_interrupted_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _worker_env(monkeypatch, tmp_path)
    _fake_temporal_client(monkeypatch, KeyboardInterrupt())
    result = runner.invoke(cli.app, ["worker", "--queue", "pipeline", "--check", *CFG])
    assert result.exit_code == 1, result.output
    assert "worker check interrupted" in result.output
    assert "worker check ok" not in result.output
    assert "worker stopped" not in result.output


def test_worker_interrupted_before_start_exits_0(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _worker_env(monkeypatch, tmp_path)
    _fake_temporal_client(monkeypatch, KeyboardInterrupt())
    result = runner.invoke(cli.app, ["worker", "--queue", "pipeline", *CFG])
    assert result.exit_code == 0, result.output
    assert "worker stopped" in result.output


def test_worker_help_lists_check_exit_codes() -> None:
    result = runner.invoke(cli.app, ["worker", "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert "exit 0/1/2" in result.output


def test_worker_check_connect_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from outreach.workers.client import TemporalConnectError

    _worker_env(monkeypatch, tmp_path)
    _fake_temporal_client(monkeypatch, TemporalConnectError("cannot connect to x:7233"))
    result = runner.invoke(cli.app, ["worker", "--queue", "pipeline", "--check", *CFG])
    assert result.exit_code == 1
    assert "worker check failed: TemporalConnectError" in result.output


# ---------- Phase 2: web ----------


def test_web_needs_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _no_temporal_env(monkeypatch, tmp_path)
    called: list[Any] = []
    monkeypatch.setattr(cli, "run_web_server", lambda *a: called.append(a))
    result = runner.invoke(cli.app, ["web", *CFG])
    assert result.exit_code == 2
    assert "config error: missing environment variables: AGENTMAIL_WEBHOOK_SECRET" in result.output
    assert "DASHBOARD_PASSWORD" in result.output
    assert called == []


def _web_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tests.unit.web_helpers import WEB_VALUES

    _no_temporal_env(monkeypatch, tmp_path)
    for k, v in {**WEB_VALUES, "AIRTABLE_TOKEN": "patSYNTHETIC",
                 "AIRTABLE_BASE_ID": "appBASE0000000001"}.items():  # fmt: skip
        monkeypatch.setenv(k, v)


@pytest.mark.parametrize(
    ("args", "port_env", "port"),
    [([], None, 10000), ([], "8123", 8123), (["--port", "9000"], "8123", 9000)],
)
def test_web_runs_uvicorn_on_render_port(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    args: list[str],
    port_env: str | None,
    port: int,
) -> None:
    _web_env(monkeypatch, tmp_path)
    if port_env is not None:
        monkeypatch.setenv("PORT", port_env)
    else:
        monkeypatch.delenv("PORT", raising=False)
    called: list[tuple[Any, str, int]] = []
    monkeypatch.setattr(cli, "run_web_server", lambda app, host, p: called.append((app, host, p)))
    result = runner.invoke(cli.app, ["web", *args, *CFG])
    assert result.exit_code == 0, result.output
    ((app, host, got),) = called
    assert (host, got) == ("0.0.0.0", port)  # noqa: S104 (Render routes to 0.0.0.0:$PORT)
    assert app.state.deps.settings.inbox == "ada@send.example.com"


def test_failures_groups_by_stage_and_class(mem_store: InMemoryStore) -> None:
    from datetime import UTC, datetime, timedelta

    from outreach.domain.enums import RunStatus
    from outreach.domain.models import RunRecord

    now = datetime.now(UTC)

    def add(stage: str, status: RunStatus, cls: str | None, company: str, ago: timedelta) -> None:
        mem_store.add_run(RunRecord(run_key=f"{company}:{stage}:{ago}", stage=stage,
                                    company_id=company, status=status, error_class=cls,
                                    reason="llm 503" if cls else None, at=now - ago))  # fmt: skip

    add("draft", RunStatus.FAILED, "VendorError", "recC1", timedelta(hours=1))
    add("draft", RunStatus.FAILED, "VendorError", "recC2", timedelta(hours=2))
    add("research", RunStatus.FAILED, "AuthError", "recC1", timedelta(hours=3))
    add("draft", RunStatus.OK, None, "recC3", timedelta(hours=1))
    add("brief", RunStatus.FAILED, "LLMParseError", "recC4", timedelta(days=3))  # too old
    result = runner.invoke(cli.app, ["failures", "--since", "1d", *CFG])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "3 failed stage runs in the last 1d" in out
    assert "draft" in out
    assert "VendorError" in out
    assert "recC1, recC2" in out
    assert "Fix: a vendor call failed after retries" in out
    assert "AuthError" in out
    assert "LLMParseError" not in out
    assert "docs/troubleshooting.md" in out


def test_failures_none(mem_store: InMemoryStore) -> None:
    result = runner.invoke(cli.app, ["failures", *CFG])
    assert result.exit_code == 0, result.output
    assert "no failed stage runs in the last 1d" in result.output


def test_failures_bad_since(mem_store: InMemoryStore) -> None:
    result = runner.invoke(cli.app, ["failures", "--since", "soon", *CFG])
    assert result.exit_code == 2
    assert "since" in result.output


def _record_sentry(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from outreach.services import sentry

    services: list[str] = []
    monkeypatch.setattr(sentry, "init_sentry", lambda env, service: services.append(service))
    return services


def test_web_starts_sentry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _web_env(monkeypatch, tmp_path)
    services = _record_sentry(monkeypatch)
    monkeypatch.setattr(cli, "run_web_server", lambda *a: None)
    result = runner.invoke(cli.app, ["web", *CFG])
    assert result.exit_code == 0, result.output
    assert services == ["web"]


def test_web_starts_sentry_before_the_app_is_built(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Alex P2 on PR 28: a crash while building the app must reach Sentry."""
    import outreach.web

    _web_env(monkeypatch, tmp_path)
    services = _record_sentry(monkeypatch)
    seen: list[list[str]] = []

    def boom(*_a: Any, **_kw: Any) -> Any:
        seen.append(list(services))
        raise RuntimeError("startup crash")

    monkeypatch.setattr(outreach.web, "create_app", boom)
    result = runner.invoke(cli.app, ["web", *CFG])
    assert isinstance(result.exception, RuntimeError)
    assert seen == [["web"]]


def test_worker_starts_sentry_but_check_does_not(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _worker_env(monkeypatch, tmp_path)
    _fake_temporal_client(monkeypatch)
    _fake_run_worker(monkeypatch)
    services = _record_sentry(monkeypatch)
    assert runner.invoke(cli.app, ["worker", "--queue", "pipeline", "--check", *CFG]).exit_code == 0
    assert services == []
    result = runner.invoke(cli.app, ["worker", "--queue", "pipeline", *CFG])
    assert result.exit_code == 0, result.output
    assert services == ["worker"]


def test_status_and_notify_count_unchecked_drafts(
    mem_store: InMemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.domain import GateResult
    from outreach.services import factory
    from tests.conftest import make_draft

    posts: list[str] = []

    class Recording:
        def post(self, text: str) -> None:
            posts.append(text)

    monkeypatch.setattr(factory, "build_notifier", lambda _env: Recording())
    c = mem_store.create_company(make_company(name="Unchecked Co"))
    assert c.id is not None
    f = mem_store.create_founder(make_founder(id=None, company_id=c.id))
    assert f.id is not None
    unchecked = GateResult.UNCHECKED
    mem_store.create_draft(make_draft(id=None, founder_id=f.id, gate_result=unchecked,
                                      approved=False))  # fmt: skip
    (row,) = cli.company_status(mem_store)
    assert (row["unchecked"], row["waiting_unchecked"]) == (1, 1)
    result = runner.invoke(cli.app, ["notify", *CFG])
    assert result.exit_code == 0, result.output
    (text,) = posts
    assert "- Unchecked Co: 0 pass, 1 need review" in text


def test_status_prints_the_unchecked_column(
    mem_store: InMemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outreach.domain import GateResult
    from tests.conftest import make_draft

    c = mem_store.create_company(make_company(name="Unchecked Co"))
    assert c.id is not None
    f = mem_store.create_founder(make_founder(id=None, company_id=c.id))
    assert f.id is not None
    unchecked = GateResult.UNCHECKED
    mem_store.create_draft(make_draft(id=None, founder_id=f.id, gate_result=unchecked,
                                      approved=False))  # fmt: skip
    monkeypatch.setattr(cli, "get_store", lambda _cfg, _env: mem_store)
    result = runner.invoke(cli.app, ["status", *CFG])
    assert result.exit_code == 0, result.output
    lines = [ln for ln in result.output.splitlines() if not ln.startswith("{")]
    header, row = lines[:2]
    assert header.split()[-5:] == ["pass", "human", "unchecked", "approved", "sent"]
    assert row.split()[-6:] == ["1", "0", "0", "1", "0", "0"]
