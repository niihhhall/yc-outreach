"""services/factory.py in sandbox: every mailer, inbox, store and notifier is wrapped."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from outreach.config import load_config
from outreach.errors import ConfigError, GuardrailError
from outreach.sandbox.ledger import SandboxLedger
from outreach.sandbox.mailer import SandboxMailer, SandboxNotifier
from outreach.sandbox.recording import RecordingStore
from outreach.services import factory
from outreach.services.agentmail import AgentMailMailer
from outreach.services.memory_store import InMemoryStateStore, InMemoryStore
from outreach.services.notify import StdoutNotifier
from outreach.workers.activities import PipelineActivities
from tests.conftest import REPO_CONFIG, SENDER, edit_yaml
from tests.unit.sandbox_helpers import AM_INBOX, AM_KEY, TARGET, clean_env, sandbox_env

SRC = Path(__file__).resolve().parents[2] / "src" / "outreach"
FOUNDER = "ada@example.com"


def _sources() -> dict[str, str]:
    return {p.relative_to(SRC).as_posix(): p.read_text("utf-8") for p in SRC.rglob("*.py")}


def test_build_mailer_wraps_when_sandbox_email_set(monkeypatch: pytest.MonkeyPatch) -> None:
    m = factory.build_mailer(sandbox_env(monkeypatch), state=InMemoryStateStore())
    assert isinstance(m, SandboxMailer)
    assert m.sandbox_email == TARGET
    assert m.sender_address == AM_INBOX
    inner = m._SandboxMailer__inner  # type: ignore[attr-defined]
    assert isinstance(inner, AgentMailMailer)
    with pytest.raises(GuardrailError):  # the inner client is locked to the target too
        inner.send(to=FOUNDER, subject="s", text="t", headers={}, labels=[])


def test_build_mailer_is_raw_when_off(monkeypatch: pytest.MonkeyPatch) -> None:
    env = clean_env(monkeypatch, AGENTMAIL_API_KEY=AM_KEY, AGENTMAIL_INBOX=SENDER)
    m = factory.build_mailer(env, state=InMemoryStateStore())
    assert type(m) is AgentMailMailer
    off = clean_env(monkeypatch, AGENTMAIL_API_KEY=AM_KEY, AGENTMAIL_INBOX=AM_INBOX)
    with pytest.raises(ConfigError, match=r"not agentmail\.to"):  # OFF: agentmail.to refused
        factory.build_mailer(off, state=InMemoryStateStore())


def test_agentmailmailer_constructed_only_in_factory() -> None:
    hits = [name for name, text in _sources().items() if re.search(r"AgentMailMailer\(", text)]
    assert sorted(hits) == ["services/factory.py"]
    factory_text = _sources()["services/factory.py"]
    assert factory_text.count("AgentMailMailer(") == 2  # both inside _agentmail
    assert "def _agentmail" in factory_text


def test_build_raw_store_called_only_by_factory_and_cleanup_cli() -> None:
    callers = sorted(name for name, text in _sources().items() if "build_raw_store(" in text)
    assert callers == ["cli.py", "services/factory.py"]
    cli_text = _sources()["cli.py"]
    assert cli_text.count("build_raw_store(") == 1
    assert "def get_cleanup_store" in cli_text


def test_only_policy_reads_sandbox_email() -> None:
    pattern = re.compile(r'value\(\s*"SANDBOX_EMAIL"|\.SANDBOX_EMAIL\b|environ.*SANDBOX_EMAIL')
    readers = sorted(n for n, t in _sources().items() if pattern.search(t))
    assert readers == ["sandbox/policy.py"]


def test_build_store_returns_recording_store_in_sandbox(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    edit_yaml(config_dir / "settings.yaml", **{"providers.store": "memory"})
    cfg = load_config(config_dir)
    store = factory.build_store(cfg, sandbox_env(monkeypatch))
    assert isinstance(store, RecordingStore)
    assert type(factory.build_store(cfg, clean_env(monkeypatch))) is InMemoryStore


def test_build_store_airtable_in_sandbox_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    env = sandbox_env(monkeypatch, AIRTABLE_TOKEN="patSYNTHETIC",
                      AIRTABLE_BASE_ID="appBASE0000000001")  # fmt: skip
    store = factory.build_store(load_config(REPO_CONFIG), env, state=InMemoryStateStore())
    assert isinstance(store, RecordingStore)


def test_build_inbox_locked_to_target_in_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    inbox = factory.build_inbox(sandbox_env(monkeypatch))
    assert isinstance(inbox, AgentMailMailer)
    with pytest.raises(GuardrailError, match="sandbox_recipient_blocked"):
        inbox.send(to=FOUNDER, subject="s", text="t", headers={}, labels=[])


def test_build_notifier_prefixes_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    n = factory.build_notifier(sandbox_env(monkeypatch))
    assert isinstance(n, SandboxNotifier)
    slack = factory.build_notifier(sandbox_env(monkeypatch, SLACK_BOT_TOKEN="xoxb-synthetic",
                                               SLACK_APPROVAL_CHANNEL="C0123"))  # fmt: skip
    assert isinstance(slack, SandboxNotifier)
    assert isinstance(factory.build_notifier(clean_env(monkeypatch)), StdoutNotifier)


def test_sandbox_email_blank_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    env = clean_env(monkeypatch, SANDBOX_EMAIL="   ", AGENTMAIL_API_KEY=AM_KEY,
                    AGENTMAIL_INBOX=SENDER)  # fmt: skip
    assert type(factory.build_mailer(env, state=InMemoryStateStore())) is AgentMailMailer


def test_off_with_ledger_residue_build_mailer_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    state = InMemoryStateStore()
    SandboxLedger(state).append(op="create", table="events", id="recEVENT000000001")
    env = clean_env(monkeypatch, AGENTMAIL_API_KEY=AM_KEY, AGENTMAIL_INBOX=SENDER)
    with pytest.raises(ConfigError, match="sandbox ledger not clean"):
        factory.build_mailer(env, state=state)


def test_off_with_empty_ledger_build_mailer_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    state = InMemoryStateStore()
    ledger = SandboxLedger(state)
    entry = ledger.append(op="create", table="events", id="recEVENT000000001")
    ledger.remove({entry.seq})
    env = clean_env(monkeypatch, AGENTMAIL_API_KEY=AM_KEY, AGENTMAIL_INBOX=SENDER)
    assert type(factory.build_mailer(env, state=state)) is AgentMailMailer


def test_off_reads_the_file_ledger_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = clean_env(monkeypatch, AGENTMAIL_API_KEY=AM_KEY, AGENTMAIL_INBOX=SENDER)
    monkeypatch.chdir(tmp_path)
    assert type(factory.build_mailer(env)) is AgentMailMailer
    factory.build_ledger().append(op="create", table="events", id="recEVENT000000001")
    assert (tmp_path / ".state" / "sandbox-ledger.json").is_file()
    with pytest.raises(ConfigError, match="sandbox ledger not clean"):
        factory.build_mailer(env)


def test_sandbox_forces_social_off(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config(REPO_CONFIG)
    on = PipelineActivities(cfg, sandbox_env(monkeypatch, SOCIAL_ENABLED="true"),
                            store=InMemoryStore())  # fmt: skip
    assert on.load_sequence_settings().social_enabled is False
    off = PipelineActivities(cfg, clean_env(monkeypatch, SOCIAL_ENABLED="true"),
                             store=InMemoryStore())  # fmt: skip
    assert off.load_sequence_settings().social_enabled is True


def test_ledger_switch_off_keeps_the_data_and_the_pasted_rows(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    """MARKEYE-89: SANDBOX_LEDGER=false is the one-environment demo mode. Only the mail side is
    sandboxed (SandboxMailer, notifier prefix, social off); the store is the real one, so
    nothing is recorded for cleanup and rows pasted in Airtable are picked up."""
    edit_yaml(config_dir / "settings.yaml", **{"providers.store": "memory"})
    cfg = load_config(config_dir)
    default = factory.build_store(cfg, sandbox_env(monkeypatch))
    assert isinstance(default, RecordingStore)  # unchanged default: the ledger is on
    store = factory.build_store(cfg, sandbox_env(monkeypatch, SANDBOX_LEDGER="false"))
    assert type(store) is InMemoryStore
    url = "https://www.ycombinator.com/companies/example-co"
    assert isinstance(store, InMemoryStore)
    rid = store.paste_company(url)
    assert store.list_pasted_companies() == [(rid, url)]  # a pasted row is seen
    # the recorded default ignores pasted rows (they would be unledgered writes)
    assert default.list_pasted_companies() == []


def test_ledger_switch_off_does_not_unsandbox_the_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    env = sandbox_env(monkeypatch, SANDBOX_LEDGER="false")
    m = factory.build_mailer(env, state=InMemoryStateStore())
    assert isinstance(m, SandboxMailer)
    assert isinstance(factory.build_notifier(env), SandboxNotifier)
    inbox = factory.build_inbox(env)
    with pytest.raises(GuardrailError, match="sandbox_recipient_blocked"):
        inbox.send(to=FOUNDER, subject="s", text="t", headers={}, labels=[])


@pytest.mark.parametrize("value", ["false", "0", "off"])
def test_ledger_switch_off_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from outreach.sandbox.policy import sandbox_ledger_on

    assert sandbox_ledger_on(sandbox_env(monkeypatch, SANDBOX_LEDGER=value)) is False
    assert sandbox_ledger_on(sandbox_env(monkeypatch)) is True  # unset: on, as before
