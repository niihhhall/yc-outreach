"""CI workflow shape (review findings on PR #9)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

CI = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"


def _steps() -> list[dict[str, Any]]:
    ci = yaml.safe_load(CI.read_text("utf-8"))
    steps: list[dict[str, Any]] = ci["jobs"]["test"]["steps"]
    return steps


def _uses(prefix: str) -> list[dict[str, Any]]:
    return [s for s in _steps() if str(s.get("uses", "")).startswith(prefix)]


def test_cache_save_step_is_non_fatal() -> None:
    """Greptile P2: a key reserve race or a transient cache error must not fail the job."""
    (save,) = _uses("actions/cache/save@")
    assert save["continue-on-error"] is True
    assert "steps.temporal-tests.outcome == 'success'" in save["if"]
    assert save["with"]["path"] == "~/.cache/temporal-test-server"
    (restore,) = _uses("actions/cache/restore@")
    assert "continue-on-error" not in restore
    assert restore["with"]["key"] == save["with"]["key"]
    (tests,) = [s for s in _steps() if s.get("id") == "temporal-tests"]
    assert tests["env"] == {"TEMPORAL_TESTS_REQUIRED": "1"}
    assert "continue-on-error" not in tests
