"""scripts/review_to_linear.py: PR lifecycle alerts for the operator's Linear inbox (MARKEYE-93)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from scripts import linear_graphql
from scripts import review_to_linear as rtl

ROOT = Path(__file__).resolve().parents[2]


# GraphQL strings live in one module


def test_graphql_module_holds_all_queries() -> None:
    for name in (
        "LINEAR_URL",
        "Q_ISSUE",
        "Q_COMMENTS",
        "M_COMMENT",
        "Q_LABEL",
        "M_LABEL_CREATE",
        "M_ADD_LABEL",
        "M_REMOVE_LABEL",
    ):
        assert getattr(rtl, name) == getattr(linear_graphql, name), name
    assert "commentCreate" in linear_graphql.M_COMMENT
    assert linear_graphql.LINEAR_URL == "https://api.linear.app/graphql"


def test_script_runs_isolated() -> None:
    # The workflow runs `python -I`, which keeps the script dir off sys.path.
    done = subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts" / "review_to_linear.py"), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
