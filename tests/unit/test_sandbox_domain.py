"""domain/sandbox.py and sandbox/policy.py: the address, markers and the on/off switch."""

from __future__ import annotations

import pytest

from outreach.domain.sandbox import (
    SANDBOX_PREFIX,
    intent_line,
    parse_sandbox_email,
    prefixed_subject,
)
from outreach.domain.text import find_dashes
from outreach.errors import ConfigError
from outreach.sandbox.policy import banner, is_local_address, sandbox_target
from tests.unit.sandbox_helpers import AM_INBOX, TARGET, clean_env, sandbox_env


@pytest.mark.parametrize("raw", [None, "", "   ", "\t"])
def test_unset_or_blank_is_off(raw: str | None) -> None:
    assert parse_sandbox_email(raw) is None


def test_plain_address_is_normalized() -> None:
    assert parse_sandbox_email("  Founder@Sandbox.Example.com ") == TARGET


@pytest.mark.parametrize(
    "raw",
    ["a@b", "Name <a@b.co>", "a@b.co,c@d.co", "a@b.co;c@d.co", "a b@c.co", "@b.co", "a@@b.co",
     "a@.b.co", "a@b.co\nb@c.co", "a\x00@b.co", "x" * 250 + "@b.co", '"a"@b.co'],
)  # fmt: skip
def test_anything_but_one_plain_address_refused(raw: str) -> None:
    with pytest.raises(ValueError, match="one plain email address") as info:
        parse_sandbox_email(raw)
    assert raw.strip() not in str(info.value)


def test_subject_prefixed_once() -> None:
    once = prefixed_subject("Quick test for Example Co")
    assert once == SANDBOX_PREFIX + "Quick test for Example Co"
    assert prefixed_subject(once) == once


def test_intent_line_names_record_and_name_never_an_email() -> None:
    line = intent_line("recFOUNDER0000001", "Ada  Example")
    assert line.startswith("SANDBOX: intended for founder record recFOUNDER0000001 (Ada Example)")
    assert "@" not in line
    assert "@" not in intent_line("recFOUNDER0000001", "ada@example.com")


def test_intent_line_has_no_dash_even_for_dashed_name() -> None:
    line = intent_line("recFOUNDER0000001", "Ada \u2014 Example\u2013Smith")
    assert find_dashes(line) == []


def test_intent_line_when_intent_missing() -> None:
    assert intent_line(None, None).startswith("SANDBOX: intended recipient not given")


def test_sandbox_target_on_off(monkeypatch: pytest.MonkeyPatch) -> None:
    assert sandbox_target(sandbox_env(monkeypatch)) == TARGET
    assert sandbox_target(clean_env(monkeypatch)) is None
    assert TARGET in banner(TARGET)
    assert "SANDBOX MODE" in banner(TARGET)


def test_envsettings_rejects_invalid_sandbox_email(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="one plain email address"):
        clean_env(monkeypatch, SANDBOX_EMAIL="Name <a@b.co>")


def test_sandbox_email_equal_to_agentmail_inbox_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    env = sandbox_env(monkeypatch, SANDBOX_EMAIL=AM_INBOX)
    with pytest.raises(ConfigError, match="must not be the sending inbox"):
        sandbox_target(env)


@pytest.mark.parametrize(
    ("address", "local"),
    [("localhost:7233", True), ("127.0.0.1:7233", True), ("[::1]:7233", True),
     ("LOCALHOST:7233", True), ("localhost", True),
     ("localhost.example.com:7233", False), ("127.0.0.1.evil.com:7233", False),
     ("evil-localhost:7233", False), ("ns.acct.tmprl.cloud:7233", False), ("", False),
     ("[::1:7233", False)],
)  # fmt: skip
def test_is_local_address_exact_host_only(address: str, local: bool) -> None:
    assert is_local_address(address) is local


def test_banner_tells_the_truth_about_the_ledger() -> None:
    """With the ledger on, records are undoable; with SANDBOX_LEDGER=false (demo mode) they stay."""
    on = banner(TARGET)
    assert "records are ledgered" in on
    assert "outreach sandbox cleanup" in on
    off = banner(TARGET, ledger=False)
    assert TARGET in off
    assert "SANDBOX MODE" in off
    assert "records are ledgered" not in off
    assert "cleanup" not in off
    assert "data is kept" in off
