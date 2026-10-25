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


def job_if() -> str:
    cond: str = load("review-to-linear.yml")["jobs"]["sync"]["if"]
    return cond


def test_workflow_triggers() -> None:
    on = triggers(load("review-to-linear.yml"))
    assert set(on) == {
        "issue_comment",
        "pull_request_review",
        "pull_request",
        "check_run",
        "workflow_dispatch",
    }
    assert on["pull_request"]["types"] == ["opened", "reopened", "ready_for_review", "closed"]
    assert on["check_run"]["types"] == ["completed"]
    assert on["issue_comment"]["types"] == ["created", "edited"]
    assert on["pull_request_review"]["types"] == ["submitted"]
    assert "pull_request_target" not in on


def test_check_run_gated_on_macroscope_app() -> None:
    cond = job_if()
    assert "github.event.check_run.app.slug == 'macroscopeapp'" in cond
    assert "Alex review" not in cond  # a check-run name can be spoofed, an app slug cannot


def test_closed_requires_merged() -> None:
    assert "github.event.pull_request.merged" in job_if()


def test_fork_guard() -> None:
    cond = job_if()
    assert cond.count("github.event.pull_request.head.repo.full_name == github.repository") == 2
    assert "github.event.check_run.pull_requests[0]" in cond
    # explicit same-repo guard on the check_run branch too, not only GitHub's listing rule
    assert (
        "github.event.check_run.pull_requests[0].head.repo.id == github.event.repository.id" in cond
    )
    # an empty pull_requests list still runs (the script finds the PR by head_sha and skips
    # forks itself), so a Macroscope verdict is never dropped silently
    assert "!github.event.check_run.pull_requests[0]" in cond


def test_comment_trigger_logins() -> None:
    cond = job_if()
    for login in ("alexreview-ai[bot]", "greptile-apps[bot]", "macroscopeapp[bot]"):
        assert login in cond


def test_loop_marker_comment_needs_trusted_author() -> None:
    cond = job_if()
    assert "<!-- review-loop:" in cond
    assert "github.event.comment.author_association" in cond
    assert '["OWNER","MEMBER","COLLABORATOR"]' in cond


def test_workflow_permissions_are_minimal() -> None:
    wf = load("review-to-linear.yml")
    assert wf["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
        "issues": "read",
        "checks": "read",
    }
    assert "permissions" not in wf["jobs"]["sync"]


def test_workflow_env_reads_bot_secrets_and_vars() -> None:
    wf = load("review-to-linear.yml")
    step = next(s for s in steps(wf) if "review_to_linear.py" in s.get("run", ""))
    assert step["env"] == {
        "GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
        "LINEAR_API_KEY": "${{ secrets.LINEAR_API_KEY }}",
        "LINEAR_BOT_TOKEN": "${{ secrets.LINEAR_BOT_TOKEN }}",
        "LINEAR_BOT_CLIENT_ID": "${{ secrets.LINEAR_BOT_CLIENT_ID }}",
        "LINEAR_BOT_CLIENT_SECRET": "${{ secrets.LINEAR_BOT_CLIENT_SECRET }}",
        # secrets, not vars: vars are stored unencrypted and not masked in logs
        "LINEAR_ALERT_USER_ID": "${{ secrets.LINEAR_ALERT_USER_ID }}",
        "LINEAR_ALERT_USER_EMAIL": "${{ secrets.LINEAR_ALERT_USER_EMAIL }}",
        "PR_NUMBER": "${{ inputs.pr_number }}",
    }


def test_concurrency_group_covers_check_run() -> None:
    group = load("review-to-linear.yml")["concurrency"]["group"]
    assert "github.event.check_run.pull_requests[0].number" in group
    assert "github.event.check_run.head_sha" in group
    assert "github.event.pull_request.number" in group


def test_ci_runs_mypy_from_config() -> None:
    runs = [s.get("run", "") for s in steps(load("ci.yml"))]
    assert "uv run mypy" in runs
    assert [r for r in runs if "mypy" in r] == ["uv run mypy"]
