"""Workflow files for review-to-linear and ci: trusted checkout, minimal permissions."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
DEFAULT_BRANCH_REF = "${{ github.event.repository.default_branch }}"
SHA_PIN = re.compile(r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")


def load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return data


def triggers(wf: dict[str, Any]) -> dict[str, Any]:
    # YAML 1.1 reads the bare `on:` key as True.
    on: dict[str, Any] = wf.get("on", wf.get(True))
    return on


def steps(wf: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for job in wf["jobs"].values() for s in job.get("steps", [])]


def test_workflow_checks_out_default_branch_only() -> None:
    wf = load("review-to-linear.yml")
    all_steps = steps(wf)
    for s in all_steps:
        if "uses" in s:
            assert SHA_PIN.match(s["uses"]), s["uses"]
    checkout = [s for s in all_steps if s.get("uses", "").startswith("actions/checkout@")]
    assert len(checkout) == 1
    assert checkout[0]["with"]["ref"] == DEFAULT_BRANCH_REF
    assert checkout[0]["with"]["persist-credentials"] is False
    run = next(s["run"] for s in all_steps if "review_to_linear.py" in s.get("run", ""))
    assert "--no-project" in run
    assert "--no-config" in run
    assert "python -I" in run


def test_workflow_has_no_check_run_trigger() -> None:
    wf = load("review-to-linear.yml")
    assert set(triggers(wf)) == {"issue_comment", "pull_request_review", "workflow_dispatch"}
    assert "check_run" not in wf["jobs"]["sync"]["if"]
    assert "check_run" not in wf["concurrency"]["group"]


def test_workflow_permissions_are_minimal() -> None:
    wf = load("review-to-linear.yml")
    assert wf["permissions"] == {"contents": "read", "pull-requests": "read", "issues": "read"}


def test_ci_runs_mypy_from_config() -> None:
    runs = [s.get("run", "") for s in steps(load("ci.yml"))]
    assert "uv run mypy" in runs
    assert [r for r in runs if "mypy" in r] == ["uv run mypy"]
