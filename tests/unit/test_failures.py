"""Failure alert text (MARKEYE-91): ids, error class, fix line, Temporal link. No founder data."""

from __future__ import annotations

from outreach.domain.failures import FAILURE_KINDS, FIX_HINTS, error_classes, failure_text
from outreach.domain.text import find_dashes

WF = "founder-sequence-recC"
NS = "yc-outreach.ujpgd"


def test_failure_kinds() -> None:
    assert frozenset({"stage_failed", "send_stopped"}) == FAILURE_KINDS


def test_error_classes_in_detail_order_without_duplicates() -> None:
    detail = "draft failed for recF1 (VendorError), recF2 (LLMParseError), recF3 (VendorError)"
    assert error_classes(detail) == ["VendorError", "LLMParseError"]


def test_error_classes_ignore_unknown_words() -> None:
    assert error_classes("research failed: SomethingNew") == []
    assert error_classes("") == []


def test_every_hint_is_one_plain_line() -> None:
    assert "StageFailed" in FIX_HINTS
    assert "AuthError" in FIX_HINTS
    for name, hint in FIX_HINTS.items():
        assert hint, name
        assert "\n" not in hint, name
        assert find_dashes(hint) == [], name


def test_failure_text_has_ids_class_fix_and_link() -> None:
    text = failure_text("stage_failed", "recC", None, "research failed: AuthError", WF, NS)
    lines = text.split("\n")
    assert lines[0] == "[stage_failed] company recC | research failed: AuthError"
    assert lines[1] == "Fix (AuthError): " + FIX_HINTS["AuthError"]
    assert lines[-1] == (
        "Temporal: https://cloud.temporal.io/namespaces/yc-outreach.ujpgd/workflows/"
        "founder-sequence-recC"
    )
    assert "docs/troubleshooting.md" in text


def test_failure_text_with_founder_and_unknown_class() -> None:
    text = failure_text("send_stopped", "recC", "recF", "send failed: Weird", WF, NS)
    assert text.startswith("[send_stopped] company recC | founder recF | send failed: Weird\n")
    assert "Fix (" not in text
    assert "docs/troubleshooting.md" in text


def test_failure_text_without_workflow_has_no_link() -> None:
    text = failure_text("stage_failed", "recC", None, "draft failed: VendorError", None, None)
    assert "Temporal:" not in text


def test_failure_text_has_no_dashes() -> None:
    text = failure_text("stage_failed", "recC", "recF",
                        "a failed: " + " ".join(FIX_HINTS), WF, NS)  # fmt: skip
    assert find_dashes(text) == []


# ---------- factory.build_error_notifier ----------


def _env(**values: str) -> object:
    from outreach.config import EnvSettings

    return EnvSettings(_env_file=None, **values)  # type: ignore[call-arg]


def test_error_notifier_needs_token_and_channel() -> None:
    from outreach.services.factory import build_error_notifier

    assert build_error_notifier(_env()) is None  # type: ignore[arg-type]
    assert build_error_notifier(_env(SLACK_BOT_TOKEN="xoxb-1")) is None  # type: ignore[arg-type]
    assert build_error_notifier(_env(SLACK_ERROR_CHANNEL="C1")) is None  # type: ignore[arg-type]


def test_error_notifier_posts_to_the_error_channel() -> None:
    from outreach.services.factory import build_error_notifier
    from outreach.services.notify import SlackNotifier

    n = build_error_notifier(_env(SLACK_BOT_TOKEN="xoxb-1", SLACK_ERROR_CHANNEL="C9",
                                  SLACK_APPROVAL_CHANNEL="C1"))  # type: ignore[arg-type]  # fmt: skip
    assert isinstance(n, SlackNotifier)
    assert n._channel == "C9"


def test_error_notifier_is_prefixed_in_sandbox() -> None:
    from outreach.sandbox.mailer import SandboxNotifier
    from outreach.services.factory import build_error_notifier

    n = build_error_notifier(_env(SLACK_BOT_TOKEN="xoxb-1", SLACK_ERROR_CHANNEL="C9",
                                  SANDBOX_EMAIL="op@example.com"))  # type: ignore[arg-type]  # fmt: skip
    assert isinstance(n, SandboxNotifier)
