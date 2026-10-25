"""Post PR lifecycle alerts (and bot review results) onto the linked Linear issues.

Stdlib only. Run by `.github/workflows/review-to-linear.yml`, or by hand:

    GITHUB_TOKEN=... uv run --no-project --no-config python -I scripts/review_to_linear.py \\
        --pr 6 --dry-run

Every run re-reads the PR, its comments and its head check runs, and posts each alert
that is not on the issue yet: PR opened / reopened / ready for review (from that
event), each Alex or Greptile review, each Macroscope verdict, each review-loop round,
and PR merged. The last line of every comment is a key (`review-to-linear: ...`) that
makes re-runs a no-op. The `review-low` label is added when a review scores 3/5 or
lower or has a P1, and removed once both bots are clean and no other open same-repo
PR naming the issue is still low.

Identity (so the alert reaches the operator's Linear inbox): the comment is written by
the Markeye Bot OAuth app, from LINEAR_BOT_TOKEN, else a fresh client credentials token
from LINEAR_BOT_CLIENT_ID + LINEAR_BOT_CLIENT_SECRET. Without either it falls back to
LINEAR_API_KEY (the operator's key; posts, but Linear does not notify you of your own
comment) and logs `bot_token_missing`. Every alert starts with the profile URL of the
user in LINEAR_ALERT_USER_ID (or LINEAR_ALERT_USER_EMAIL), which Linear renders as a
mention. Tokens, the user id and the email are never printed.

Review-loop marker: the review loop posts one PR comment per round holding

    <!-- review-loop: {"pr": 24, "round": 2, "max": 4, "fixed": 2, "answered": 1,
                       "state": "running", "head": "<40-hex sha>"} -->

on one line (it may sit inside a longer comment). Fields: "pr" equals the PR number;
"round" is an int >= 1; "max" an int >= "round"; "fixed" and "answered" ints >= 0;
"state" is "running" (a round ended, more may follow), "clean" (the loop stopped with
the PR clean) or "paused" (the loop stopped and needs the operator); "head" is the
full lowercase commit sha the round ended on. Only comments whose author_association
is OWNER, MEMBER or COLLABORATOR count; invalid markers are skipped (log
`loop_marker_invalid`). Alerts: `Review loop round 2 of 4 on PR #24: fixed 2,
answered 1`, `Review loop clean after 3 rounds`, `Review loop paused after 4 rounds,
needs you`.
"""

from __future__ import annotations

import argparse
import base64
import html
import importlib.util
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, Protocol


def _load_graphql() -> ModuleType:
    """Load scripts/linear_graphql.py by path (`python -I` keeps this dir off sys.path)."""
    path = Path(__file__).with_name("linear_graphql.py")
    spec = importlib.util.spec_from_file_location("linear_graphql", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_GQL = _load_graphql()
LINEAR_URL: str = _GQL.LINEAR_URL
LINEAR_TOKEN_URL: str = _GQL.LINEAR_TOKEN_URL
BOT_SCOPE: str = _GQL.BOT_SCOPE
Q_ISSUE: str = _GQL.Q_ISSUE
Q_COMMENTS: str = _GQL.Q_COMMENTS
M_COMMENT: str = _GQL.M_COMMENT
Q_LABEL: str = _GQL.Q_LABEL
M_LABEL_CREATE: str = _GQL.M_LABEL_CREATE
M_ADD_LABEL: str = _GQL.M_ADD_LABEL
M_REMOVE_LABEL: str = _GQL.M_REMOVE_LABEL
Q_USER_BY_ID: str = _GQL.Q_USER_BY_ID
Q_USER_BY_EMAIL: str = _GQL.Q_USER_BY_EMAIL

GREPTILE = "greptile-apps[bot]"
ALEX = "alexreview-ai[bot]"
BOTS = {GREPTILE: "greptile", ALEX: "alex"}
DISPLAY = {"greptile": "Greptile", "alex": "Alex"}
MARKERS = {"greptile": "<!-- greptile_summary -->", "alex": "<!-- alex-summary -->"}
MACROSCOPE = "macroscopeapp[bot]"
MACROSCOPE_APP = "macroscopeapp"  # check-run app slug (cannot be spoofed, unlike a name)
MACROSCOPE_APPROVABILITY = "Macroscope - Approvability Check"
MACROSCOPE_CORRECTNESS = "Macroscope - Correctness Check"
MACROSCOPE_META = "<!-- macroscope-meta:"
# Logins whose PR comments start a sync (Macroscope's verdict comment has no review score).
COMMENT_BOTS = {*BOTS, MACROSCOPE}
LABEL_NAME = "review-low"
LABEL_COLOR = "#EB5757"
GITHUB_API = "https://api.github.com"
DEFAULT_REPO = "niihhhall/yc-outreach"
TIMEOUT = 20.0

Opener = Callable[..., Any]
LabelAction = Literal["add", "remove", "keep"]

# Characters the repo never emits (style rule), mapped to plain ASCII.
_DASHES = {0x2014: "-", 0x2013: "-", 0x00B7: ","}


def no_dashes(text: str) -> str:
    """Replace em dash, en dash and middle dot with plain ASCII."""
    return text.translate(_DASHES)


def log(msg: str) -> None:
    print(f"review-to-linear: {msg}", flush=True)


# Parsing


@dataclass(frozen=True)
class Review:
    bot: str  # "greptile" | "alex"
    score: int
    p1_titles: tuple[str, ...]
    p2_count: int
    commit: str | None
    reviews_n: int | None
    comment_id: int
    comment_url: str

    @property
    def p1(self) -> int:
        return len(self.p1_titles)


_COMMIT = re.compile(r"/commit/([0-9a-f]{40})")
_REVIEWS_N = re.compile(r"Reviews \((\d+)\)")
_G_SCORE = re.compile(r"<!--\s*greptile_confidence_score:(\d+)\s*-->")
_G_SCORE_TEXT = re.compile(r"Confidence Score:\s*(\d+)\s*/\s*5")
_G_FINDING = re.compile(r'^\s*\d+\.\s+<img alt="(P[12])"[^\n]*?\*\*(.+?)\*\*(?=\s|$)', re.MULTILINE)
_A_SCORE = re.compile(r"^##\s*Alex review\b[^\n]*?Confidence\s+(\d+)\s*/\s*5", re.MULTILINE)
_A_FINDING = re.compile(
    r"^\s*\d+\.\s+[^*\n]*\*\*(P[12])\*\*[^*\n]*\*\*(.+?)\*\*(?=\s|$)", re.MULTILINE
)
_A_META = re.compile(r"<!--\s*alex-meta:\s*(\{.*?\})\s*-->")


def _clean_title(raw: str) -> str:
    unescaped = re.sub(r"\\(.)", r"\1", raw)  # markdown escapes like opt\-out
    return " ".join(html.unescape(unescaped).split())


def _findings(pattern: re.Pattern[str], body: str) -> tuple[tuple[str, ...], int]:
    p1: list[str] = []
    p2 = 0
    for m in pattern.finditer(body):
        if m.group(1) == "P1":
            p1.append(_clean_title(m.group(2)))
        else:
            p2 += 1
    return tuple(p1), p2


def _last_commit(body: str) -> str | None:
    found = _COMMIT.findall(body)
    return found[-1] if found else None


def _int(m: re.Match[str] | None) -> int | None:
    return int(m.group(1)) if m else None


def parse_greptile(body: str, comment_id: int, url: str) -> Review | None:
    score = _int(_G_SCORE.search(body))
    if score is None:
        score = _int(_G_SCORE_TEXT.search(body))
    if score is None:
        return None
    p1, p2 = _findings(_G_FINDING, body)
    return Review(
        bot="greptile",
        score=score,
        p1_titles=p1,
        p2_count=p2,
        commit=_last_commit(body),
        reviews_n=_int(_REVIEWS_N.search(body)),
        comment_id=comment_id,
        comment_url=url,
    )


def parse_alex(body: str, comment_id: int, url: str) -> Review | None:
    score = _int(_A_SCORE.search(body))
    if score is None:
        return None
    p1, p2 = _findings(_A_FINDING, body)
    commit: str | None = None
    reviews_n: int | None = None
    meta = _A_META.search(body)
    if meta:
        try:
            data = json.loads(meta.group(1))
        except ValueError:
            data = {}
        if isinstance(data, dict):
            head = data.get("head")
            if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head):
                commit = head
            if isinstance(data.get("reviews"), int):
                reviews_n = data["reviews"]
    return Review(
        bot="alex",
        score=score,
        p1_titles=p1,
        p2_count=p2,
        commit=commit or _last_commit(body),
        reviews_n=reviews_n if reviews_n is not None else _int(_REVIEWS_N.search(body)),
        comment_id=comment_id,
        comment_url=url,
    )


PARSERS: dict[str, Callable[[str, int, str], Review | None]] = {
    "greptile": parse_greptile,
    "alex": parse_alex,
}


def latest_reviews(comments: Iterable[dict[str, Any]]) -> dict[str, Review | None]:
    """Latest summary comment per bot, parsed (None if absent or not scored yet)."""
    latest: dict[str, dict[str, Any]] = {}
    for c in comments:
        bot = BOTS.get((c.get("user") or {}).get("login", ""))
        body = c.get("body") or ""
        if bot and MARKERS[bot] in body:
            latest[bot] = c
    out: dict[str, Review | None] = {}
    for bot in ("greptile", "alex"):
        hit = latest.get(bot)
        out[bot] = (
            PARSERS[bot](hit.get("body") or "", int(hit["id"]), hit.get("html_url") or "")
            if hit
            else None
        )
    return out


# Linear issue IDs and PR resolution

_ISSUE_ID = re.compile(r"\bMARKEYE-(\d+)\b", re.IGNORECASE)
_LINK_WORD = re.compile(r"\b(?:fixes|refs|closes|part of)\b", re.IGNORECASE)


def extract_issue_ids(branch: str | None, title: str | None, body: str | None) -> list[str]:
    """MARKEYE IDs from branch and title, plus body lines with Fixes/Refs/Closes/Part of."""
    sources = [branch or "", title or ""]
    sources += [ln for ln in (body or "").splitlines() if _LINK_WORD.search(ln)]
    ids: list[str] = []
    for text in sources:
        for m in _ISSUE_ID.finditer(text):
            ident = f"MARKEYE-{int(m.group(1))}"
            if ident not in ids:
                ids.append(ident)
    return ids


def _login(obj: Any) -> str:
    if isinstance(obj, dict):
        user = obj.get("user")
        if isinstance(user, dict):
            return str(user.get("login") or "")
    return ""


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


LOOP_MARKER = "<!-- review-loop:"
LOOP_AUTHORS = ("OWNER", "MEMBER", "COLLABORATOR")
LOOP_STATES = ("running", "clean", "paused")
_LOOP = re.compile(r"<!--\s*review-loop:\s*(\{.*?\})\s*-->", re.DOTALL)


def _is_loop_comment(comment: Any) -> bool:
    if not isinstance(comment, dict):
        return False
    return comment.get("author_association") in LOOP_AUTHORS and LOOP_MARKER in str(
        comment.get("body") or ""
    )


def resolve_pr_number(event: str, payload: dict[str, Any], pr_input: str | None) -> int | None:
    """Which PR this event is about, or None when the event is not ours to handle."""
    if event == "issue_comment":
        issue = payload.get("issue") or {}
        comment = payload.get("comment") or {}
        if not issue.get("pull_request"):
            return None
        if _login(comment) in COMMENT_BOTS or _is_loop_comment(comment):
            return _to_int(issue.get("number"))
        return None
    if event == "check_run":
        run = payload.get("check_run") or {}
        prs = run.get("pull_requests") or []
        if (
            payload.get("action") == "completed"
            and (run.get("app") or {}).get("slug") == MACROSCOPE_APP
            and run.get("name") in (MACROSCOPE_APPROVABILITY, MACROSCOPE_CORRECTNESS)
            and prs
            and isinstance(prs[0], dict)
        ):
            return _to_int(prs[0].get("number"))
        return None
    if event == "pull_request_review":
        if _login(payload.get("review")) in BOTS:
            return _to_int((payload.get("pull_request") or {}).get("number"))
        return None
    if event == "pull_request":
        pr = payload.get("pull_request") or {}
        action = payload.get("action")
        if action in LIFECYCLE or (action == "closed" and pr.get("merged") is True):
            return _to_int(pr.get("number"))
        return None
    if event == "workflow_dispatch":
        return _to_int(pr_input or (payload.get("inputs") or {}).get("pr_number"))
    return None


def check_run_head_sha(event: str, payload: dict[str, Any]) -> str | None:
    """The commit of a completed Macroscope check run whose pull_requests list is empty
    (GitHub fills it when the run is created, so it can be missing), else None."""
    if event != "check_run" or payload.get("action") != "completed":
        return None
    run = payload.get("check_run") or {}
    if (run.get("app") or {}).get("slug") != MACROSCOPE_APP:
        return None
    if run.get("name") not in (MACROSCOPE_APPROVABILITY, MACROSCOPE_CORRECTNESS):
        return None
    if run.get("pull_requests"):
        return None  # resolve_pr_number already used it
    return _sha(run.get("head_sha"))


def pr_for_commit(pulls: Iterable[dict[str, Any]], sha: str, repo: str) -> int | None:
    """The open same-repo PR whose head is `sha`, or None (a fork PR never matches)."""
    for p in pulls:
        head = p.get("head") or {}
        if (
            p.get("state") == "open"
            and head.get("sha") == sha
            and (head.get("repo") or {}).get("full_name") == repo
        ):
            return _to_int(p.get("number"))
    return None


# Posted text and label rule


def sync_key(review: Review, pr: int) -> str:
    ref = review.commit or f"c{review.comment_id}"
    return f"review-to-linear: {review.bot} pr-{pr} {ref} r{review.reviews_n or 0}"


@dataclass(frozen=True)
class Alert:
    """One Linear comment: headline, detail lines, and the key line that makes it idempotent."""

    key: str  # full last line, "review-to-linear: ..."
    headline: str
    lines: tuple[str, ...]
    kind: str  # short log label (no names, no text from the PR)


def render_alert(alert: Alert, mention: str = "") -> str:
    """`<mention> <headline>`, the detail lines, then the key line; dashes made ASCII."""
    first = f"{mention} {alert.headline}" if mention else alert.headline
    return no_dashes("\n".join([first, "", *alert.lines, "", alert.key]))


def is_posted(key: str, bodies: Iterable[str]) -> bool:
    """True when some comment has the key as a whole line (r1 never matches r10)."""
    return any(key == line.strip() for body in bodies for line in body.splitlines())


def _commit_url(repo: str, sha: str) -> str:
    return f"https://github.com/{repo}/commit/{sha}"


def review_alert(review: Review, pr: int, pr_title: str, pr_url: str, repo: str) -> Alert:
    at = f" ({review.commit[:7]})" if review.commit else ""
    headline = (
        f"{DISPLAY[review.bot]} on PR #{pr}{at}: {review.score}/5, "
        f"P1 {review.p1}, P2 {review.p2_count}"
    )
    lines: list[str] = []
    if review.p1_titles:
        lines.append("P1 findings:")
        lines += [f"- {t}" for t in review.p1_titles]
    else:
        lines.append("No P1 findings.")
    lines += ["", f"PR: {pr_url} ({pr_title})"]
    if review.commit:
        lines.append(f"Reviewed commit: {review.commit[:7]} ({_commit_url(repo, review.commit)})")
    lines.append(f"Summary comment: {review.comment_url}")
    kind = f"{review.bot} review ({review.score}/5, {review.p1} P1, {review.p2_count} P2)"
    return Alert(sync_key(review, pr), headline, tuple(lines), kind)


def build_body(
    review: Review, pr: int, pr_title: str, pr_url: str, repo: str, mention: str = ""
) -> str:
    return render_alert(review_alert(review, pr, pr_title, pr_url, repo), mention)


# pull_request action -> (key word, headline verb). Merged comes from the PR itself.
LIFECYCLE = {
    "opened": ("opened", "opened"),
    "reopened": ("reopened", "reopened"),
    "ready_for_review": ("ready", "ready for review"),
}
TITLE_MAX = 120
_SHA40 = re.compile(r"[0-9a-f]{40}")


def short_title(title: str) -> str:
    """One line, ASCII dashes, at most TITLE_MAX characters."""
    return " ".join(no_dashes(title).split())[:TITLE_MAX]


def _sha(value: Any) -> str | None:
    return value if isinstance(value, str) and _SHA40.fullmatch(value) else None


_ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _occurrence(value: Any) -> str | None:
    """A GitHub event timestamp as a compact token (20261025T100000Z), or None."""
    if isinstance(value, str) and _ISO_TIME.fullmatch(value):
        return value.replace("-", "").replace(":", "")
    return None


def lifecycle_alert(
    event: str, payload: dict[str, Any], pr: dict[str, Any], pr_number: int, ident: str
) -> Alert | None:
    """PR opened / reopened / ready for review, only from that event on this PR."""
    if event != "pull_request" or payload.get("action") not in LIFECYCLE:
        return None
    if _to_int((payload.get("pull_request") or {}).get("number")) != pr_number:
        return None
    action = str(payload["action"])
    word, verb = LIFECYCLE[action]
    # The key names this event occurrence, from the event itself, never the live PR: a re-run
    # of an old event after a new push finds its earlier alert, and a second reopen on the
    # same head (a new occurrence, new updated_at) gets its own alert.
    event_pr = payload.get("pull_request") or {}
    head = _sha((event_pr.get("head") or {}).get("sha")) or "nohead"
    when = _occurrence(event_pr.get("updated_at")) if action != "opened" else None
    url = str(pr.get("html_url") or "")
    title = short_title(str(pr.get("title") or ""))
    return Alert(
        f"review-to-linear: pr-{pr_number} {word} {head}{f' {when}' if when else ''} r1",
        f"PR #{pr_number} {verb} for {ident}: {title}",
        (f"PR: {url}",),
        f"PR {word}",
    )


def merged_alert(pr: dict[str, Any], pr_number: int, repo: str) -> Alert | None:
    """PR merged, from the PR as the API returns it (so any later run can recover it)."""
    sha = _sha(pr.get("merge_commit_sha"))
    if pr.get("merged") is not True or sha is None:
        return None
    url = str(pr.get("html_url") or "")
    return Alert(
        f"review-to-linear: pr-{pr_number} merged {sha} r1",
        f"PR #{pr_number} merged as {sha[:7]}",
        (f"PR: {url}", f"Merge commit: {_commit_url(repo, sha)}"),
        "PR merged",
    )


@dataclass(frozen=True)
class MacroscopeResult:
    sha: str
    verdict: str  # "Approved" | "Needs human approval"
    correctness: str  # "pass" | "skipped" | "fail"
    runs: int  # completed Approvability runs on this sha (a re-review gives a new alert)


# Correctness check-run conclusion -> alert word; any other conclusion is a fail.
_CORRECTNESS = {"success": "pass", "skipped": "skipped"}


def _latest_run(runs: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    named = [r for r in runs if r.get("name") == name]
    return max(named, key=lambda r: _to_int(r.get("id")) or 0) if named else None


def parse_macroscope_checks(
    check_runs: Iterable[dict[str, Any]], head_sha: str
) -> MacroscopeResult | None:
    """Macroscope's verdict on head_sha, once both of its latest check runs are completed.

    Only runs from the `macroscopeapp` app on that exact sha count. Approvability
    `success` means Approved; anything else needs a human. Correctness `success` is a pass,
    `skipped` (a push with no new code to review) is reported as skipped, anything else fails.
    """
    ours = [
        r
        for r in check_runs
        if (r.get("app") or {}).get("slug") == MACROSCOPE_APP and r.get("head_sha") == head_sha
    ]
    appr = _latest_run(ours, MACROSCOPE_APPROVABILITY)
    corr = _latest_run(ours, MACROSCOPE_CORRECTNESS)
    if appr is None or corr is None:
        return None
    if appr.get("status") != "completed" or corr.get("status") != "completed":
        return None
    done = sum(
        1
        for r in ours
        if r.get("name") == MACROSCOPE_APPROVABILITY and r.get("status") == "completed"
    )
    return MacroscopeResult(
        sha=head_sha,
        verdict="Approved" if appr.get("conclusion") == "success" else "Needs human approval",
        correctness=_CORRECTNESS.get(str(corr.get("conclusion")), "fail"),
        runs=done,
    )


_NEEDS_BECAUSE = re.compile(r"needs human approval because:", re.IGNORECASE)
_BLOCKING = re.compile(r"^\s*-\s*(\d+)\s+blocking\b", re.MULTILINE)


def macroscope_blocking(comments: Iterable[dict[str, Any]]) -> int:
    """Blocking issue count from Macroscope's (edited in place) approvability comment."""
    verdicts = [
        c
        for c in comments
        if _login(c) == MACROSCOPE
        and MACROSCOPE_META in (c.get("body") or "")
        and "approvability" in (c.get("body") or "")
    ]
    if not verdicts:
        return 0
    latest = max(
        verdicts,
        key=lambda c: (
            str(c.get("updated_at") or c.get("created_at") or ""),
            _to_int(c.get("id")) or 0,
        ),
    )
    body = str(latest.get("body") or "")
    because = _NEEDS_BECAUSE.search(body)
    if not because:
        return 0
    found = _BLOCKING.search(body, because.end())
    return int(found.group(1)) if found else 0


@dataclass(frozen=True)
class LoopMarker:
    pr: int
    round: int
    max: int
    fixed: int
    answered: int
    state: str  # "running" | "clean" | "paused"
    head: str


def _count(value: Any, minimum: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return value


def _loop_marker(raw: str, pr_number: int) -> LoopMarker | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("pr") != pr_number:
        return None
    rnd = _count(data.get("round"), 1)
    fixed = _count(data.get("fixed"), 0)
    answered = _count(data.get("answered"), 0)
    head = _sha(data.get("head"))
    state = data.get("state")
    if rnd is None or fixed is None or answered is None or head is None:
        return None
    top = _count(data.get("max"), rnd)
    if top is None or state not in LOOP_STATES:
        return None
    return LoopMarker(pr_number, rnd, top, fixed, answered, str(state), head)


def parse_loop_markers(comments: Iterable[dict[str, Any]], pr_number: int) -> list[LoopMarker]:
    """Every valid review-loop marker on the PR, oldest first (see the module docstring)."""
    out: list[LoopMarker] = []
    for c in comments:
        if not _is_loop_comment(c):
            continue
        for m in _LOOP.finditer(str(c.get("body") or "")):
            marker = _loop_marker(m.group(1), pr_number)
            if marker is None:
                log(f"loop_marker_invalid: comment {_to_int(c.get('id'))} skipped")
                continue
            out.append(marker)
    return out


def _rounds(n: int) -> str:
    return f"{n} round" if n == 1 else f"{n} rounds"


def loop_alert(marker: LoopMarker, pr_url: str) -> Alert:
    pr = marker.pr
    if marker.state == "running":
        headline = (
            f"Review loop round {marker.round} of {marker.max} on PR #{pr}: "
            f"fixed {marker.fixed}, answered {marker.answered}"
        )
    elif marker.state == "clean":
        headline = f"Review loop clean after {_rounds(marker.round)}"
    else:
        headline = f"Review loop paused after {_rounds(marker.round)}, needs you"
    return Alert(
        f"review-to-linear: pr-{pr} loop-{marker.state} {marker.head} r{marker.round}",
        headline,
        (f"PR: {pr_url}", f"Head: {marker.head[:7]}"),
        f"review loop {marker.state} round {marker.round}",
    )


def macroscope_alert(
    result: MacroscopeResult, blocking: int, pr_number: int, pr_url: str, repo: str
) -> Alert:
    sha7 = result.sha[:7]
    return Alert(
        f"review-to-linear: pr-{pr_number} macroscope {result.sha} r{result.runs}",
        f"Macroscope on PR #{pr_number} ({sha7}): {result.verdict}, "
        f"Correctness {result.correctness}, {blocking} blocking",
        (f"PR: {pr_url}", f"Reviewed commit: {sha7} ({_commit_url(repo, result.sha)})"),
        f"macroscope ({result.verdict}, correctness {result.correctness})",
    )


def _is_low(r: Review) -> bool:
    return r.score <= 3 or r.p1 > 0


def label_action(latest: dict[str, Review | None]) -> LabelAction:
    present = [r for r in latest.values() if r is not None]
    if any(_is_low(r) for r in present):
        return "add"
    if len(present) == len(BOTS):
        return "remove"
    return "keep"


# Clients


class LinearError(Exception):
    pass


class GitHubError(Exception):
    pass


@dataclass(frozen=True)
class LinearIssue:
    id: str
    identifier: str
    labels: dict[str, str]  # name -> label id
    comment_bodies: tuple[str, ...]


def _error_messages(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    errors = payload.get("errors") or []
    return [str(e.get("message", "")) for e in errors if isinstance(e, dict)]


def redact(msg: str, secrets: Iterable[str]) -> str:
    """Replace every non-empty secret value in msg with <hidden> (longest first)."""
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        msg = msg.replace(secret, "<hidden>")
    return msg


def auth_header(token: str) -> str:
    """Authorization value for a bot token: personal keys raw, OAuth tokens as Bearer.

    Linear: personal API keys (prefix `lin_api_`) go as `Authorization: <key>`, OAuth
    access tokens as `Authorization: Bearer <token>`. A pasted `Bearer ` is not doubled.
    """
    raw = token.strip()
    if raw[:7].lower() == "bearer ":
        raw = raw[7:].strip()
    return raw if raw.startswith("lin_api_") else f"Bearer {raw}"


@dataclass(frozen=True, repr=False)
class LinearAuth:
    token: str
    bearer: bool  # True: header from auth_header(); False: the operator key, raw
    mode: Literal["bot", "operator"]

    def __repr__(self) -> str:
        return f"LinearAuth({self.mode}, <token hidden>)"


BOT_TOKEN_ENV = "LINEAR_BOT_TOKEN"  # noqa: S105 (an env var name, not a secret)
BOT_CLIENT_ENV = ("LINEAR_BOT_CLIENT_ID", "LINEAR_BOT_CLIENT_SECRET")
SECRET_ENV = ("LINEAR_API_KEY", BOT_TOKEN_ENV, *BOT_CLIENT_ENV, "GITHUB_TOKEN")
MISSING_LINEAR = (
    "LINEAR_API_KEY is not set (and no LINEAR_BOT_TOKEN or LINEAR_BOT_CLIENT_ID/SECRET)"
)


def _has_client_credentials(env: Mapping[str, str]) -> bool:
    return all(env.get(name, "").strip() for name in BOT_CLIENT_ENV)


def has_linear_credentials(env: Mapping[str, str]) -> bool:
    return bool(
        env.get(BOT_TOKEN_ENV, "").strip()
        or _has_client_credentials(env)
        or env.get("LINEAR_API_KEY", "")
    )


def exchange_client_credentials(client_id: str, secret: str, opener: Opener) -> str:
    """A fresh app (actor=app) access token by the OAuth client credentials grant."""
    basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    form = urllib.parse.urlencode({"grant_type": "client_credentials", "scope": BOT_SCOPE})
    req = urllib.request.Request(  # noqa: S310 (always the https Linear token URL)
        LINEAR_TOKEN_URL,
        data=form.encode(),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {basic}",
            "User-Agent": "review-to-linear",
        },
        method="POST",
    )
    try:
        with opener(req, timeout=TIMEOUT) as resp:
            payload = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise LinearError(f"token exchange failed (HTTP {e.code})") from None
    except urllib.error.URLError:
        raise LinearError("token exchange failed (network error)") from None
    except ValueError:
        raise LinearError("token exchange failed (response was not JSON)") from None
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise LinearError("token exchange failed (no access token)")
    return token.strip()


def select_linear_auth(env: Mapping[str, str], opener: Opener) -> LinearAuth | None:
    """Markeye Bot first (LINEAR_BOT_TOKEN, else client credentials), else the operator key.

    The operator key still posts, but Linear sends no inbox alert for your own comment,
    so that fallback logs `bot_token_missing` (once, here).
    """
    bot = env.get(BOT_TOKEN_ENV, "").strip()
    if bot:
        return LinearAuth(bot, bearer=True, mode="bot")
    if _has_client_credentials(env):
        client_id, secret = (env[name].strip() for name in BOT_CLIENT_ENV)
        token = exchange_client_credentials(client_id, secret, opener)
        return LinearAuth(token, bearer=True, mode="bot")
    key = env.get("LINEAR_API_KEY", "")
    if key:
        log("bot_token_missing: posting with LINEAR_API_KEY, alerts will not notify")
        return LinearAuth(key, bearer=False, mode="operator")
    return None


class LinearClient:
    def __init__(
        self, api_key: str, opener: Opener = urllib.request.urlopen, bearer: bool = False
    ) -> None:
        self._key = api_key
        self._header = auth_header(api_key) if bearer else api_key
        self._open = opener

    def __repr__(self) -> str:
        return "LinearClient(<key hidden>)"

    def _fail(self, msg: str) -> LinearError:
        bare = self._header.removeprefix("Bearer ")
        return LinearError(redact(msg, (self._key, self._header, bare)))

    def _call(self, query: str, variables: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        req = urllib.request.Request(  # noqa: S310 (always the https Linear API URL)
            LINEAR_URL,
            data=json.dumps({"query": query, "variables": variables}).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": self._header,
                "User-Agent": "review-to-linear",
            },
            method="POST",
        )
        try:
            with self._open(req, timeout=TIMEOUT) as resp:
                payload = json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            try:
                messages = _error_messages(json.loads(e.read().decode() or "{}"))
            except (ValueError, OSError):
                messages = []
            detail = f": {'; '.join(messages)}" if messages else ""
            raise self._fail(f"HTTP {e.code}{detail}") from None
        except urllib.error.URLError as e:
            raise self._fail(f"network error: {e.reason}") from None
        except ValueError:
            raise self._fail("response was not JSON") from None
        data = payload.get("data") if isinstance(payload, dict) else None
        return (data if isinstance(data, dict) else {}), _error_messages(payload)

    def _mutate(self, query: str, variables: dict[str, Any], field: str) -> dict[str, Any]:
        data, errors = self._call(query, variables)
        result = data.get(field)
        if errors or not isinstance(result, dict) or not result.get("success"):
            raise self._fail(f"{field} failed: {'; '.join(errors) or 'success false'}")
        return result

    def get_issue(self, identifier: str) -> LinearIssue | None:
        data, errors = self._call(Q_ISSUE, {"id": identifier, "label": LABEL_NAME})
        node = data.get("issue")
        if node is None:
            if errors and all("not found" in e.lower() for e in errors):
                return None
            raise self._fail(f"issue {identifier}: {'; '.join(errors) or 'no data'}")
        if errors:
            raise self._fail(f"issue {identifier}: {'; '.join(errors)}")
        labels = {n["name"]: n["id"] for n in (node.get("labels") or {}).get("nodes", [])}
        conn = node.get("comments") or {}
        bodies = [n.get("body") or "" for n in conn.get("nodes", [])]
        seen: set[str] = set()
        while True:
            info = conn.get("pageInfo") or {}
            cursor = info.get("endCursor")
            if not info.get("hasNextPage") or not isinstance(cursor, str) or not cursor:
                break
            if cursor in seen:  # a repeated cursor would loop forever
                break
            seen.add(cursor)
            page, errors = self._call(Q_COMMENTS, {"id": identifier, "after": cursor})
            if errors:
                raise self._fail(f"issue {identifier} comments: {'; '.join(errors)}")
            conn = (page.get("issue") or {}).get("comments") or {}
            bodies += [n.get("body") or "" for n in conn.get("nodes", [])]
        return LinearIssue(str(node["id"]), str(node["identifier"]), labels, tuple(bodies))

    def create_comment(self, issue_id: str, body: str) -> None:
        self._mutate(M_COMMENT, {"issueId": issue_id, "body": body}, "commentCreate")

    def find_or_create_label(self) -> str:
        data, errors = self._call(Q_LABEL, {"name": LABEL_NAME})
        if errors:
            raise self._fail(f"label lookup: {'; '.join(errors)}")
        # Only workspace labels (no team): a team label cannot go on another team's issue.
        nodes = [
            n
            for n in (data.get("issueLabels") or {}).get("nodes", [])
            if n.get("name") == LABEL_NAME and n.get("team") is None
        ]
        if nodes:
            return str(nodes[0]["id"])
        created = self._mutate(
            M_LABEL_CREATE, {"name": LABEL_NAME, "color": LABEL_COLOR}, "issueLabelCreate"
        )
        label_id = (created.get("issueLabel") or {}).get("id")
        if not isinstance(label_id, str) or not label_id:
            raise self._fail("issueLabelCreate returned no label id")
        return label_id

    def add_label(self, issue_id: str, label_id: str) -> None:
        self._mutate(M_ADD_LABEL, {"id": issue_id, "labelId": label_id}, "issueAddLabel")

    def remove_label(self, issue_id: str, label_id: str) -> None:
        self._mutate(M_REMOVE_LABEL, {"id": issue_id, "labelId": label_id}, "issueRemoveLabel")

    def find_user_url(self, user_id: str | None = None, email: str | None = None) -> str | None:
        """Profile URL of a user by id (preferred) or email; None when not found."""
        if user_id:
            data, errors = self._call(Q_USER_BY_ID, {"id": user_id})
            node = data.get("user")
        elif email:
            data, errors = self._call(Q_USER_BY_EMAIL, {"email": email})
            nodes = (data.get("users") or {}).get("nodes") or []
            node = nodes[0] if nodes else None
        else:
            return None
        if errors and node is None and not all("not found" in e.lower() for e in errors):
            raise self._fail("user lookup failed")
        url = node.get("url") if isinstance(node, dict) else None
        return url if isinstance(url, str) and url.startswith(LINEAR_PROFILE_PREFIX) else None


LINEAR_PROFILE_PREFIX = "https://linear.app/"


def resolve_mention(linear: LinearLike, env: Mapping[str, str]) -> str:
    """The operator's profile URL (renders as an @mention), or "" (alert posts unmentioned).

    LINEAR_ALERT_USER_ID is preferred, LINEAR_ALERT_USER_EMAIL is the fallback. The id
    and email are never logged.
    """
    user_id = env.get("LINEAR_ALERT_USER_ID", "").strip()
    email = env.get("LINEAR_ALERT_USER_EMAIL", "").strip()
    if not user_id and not email:
        log("alert_user_missing: set LINEAR_ALERT_USER_ID; posting without a mention")
        return ""
    try:
        url = linear.find_user_url(user_id=user_id or None, email=None if user_id else email)
    except LinearError:
        url = None
    if not url:
        log("alert_user_lookup_failed: posting without a mention")
        return ""
    return url


class GitHubClient:
    def __init__(self, token: str, repo: str, opener: Opener = urllib.request.urlopen) -> None:
        self._token = token
        self.repo = repo
        self._open = opener

    def __repr__(self) -> str:
        return f"GitHubClient({self.repo}, <token hidden>)"

    def _get(self, path: str) -> Any:
        req = urllib.request.Request(  # noqa: S310 (always the https GitHub API base)
            f"{GITHUB_API}{path}",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "review-to-linear",
            },
        )
        try:
            with self._open(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode() or "null")
        except urllib.error.HTTPError as e:
            raise GitHubError(f"HTTP {e.code} for {path}") from None
        except urllib.error.URLError as e:
            raise GitHubError(f"network error for {path}: {e.reason}") from None
        except ValueError:
            raise GitHubError(f"non-JSON response for {path}") from None

    def get_pr(self, number: int) -> dict[str, Any]:
        pr = self._get(f"/repos/{self.repo}/pulls/{number}")
        if not isinstance(pr, dict):
            raise GitHubError(f"unexpected PR payload for #{number}")
        return pr

    def _get_all(self, path: str, what: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self._get(f"{path}per_page=100&page={page}")
            if not isinstance(batch, list):
                raise GitHubError(f"unexpected {what} payload")
            out += batch
            if len(batch) < 100:
                return out
            page += 1

    def list_issue_comments(self, number: int) -> list[dict[str, Any]]:
        return self._get_all(f"/repos/{self.repo}/issues/{number}/comments?", f"comments #{number}")

    def list_open_pulls(self) -> list[dict[str, Any]]:
        return self._get_all(f"/repos/{self.repo}/pulls?state=open&", "pulls")

    def list_pulls_for_commit(self, sha: str) -> list[dict[str, Any]]:
        """PRs that contain a commit (GET /repos/{repo}/commits/{sha}/pulls)."""
        if not _SHA40.fullmatch(sha):
            raise GitHubError("pulls for a commit need a full commit sha")
        data = self._get(f"/repos/{self.repo}/commits/{sha}/pulls")
        if not isinstance(data, list):
            raise GitHubError("unexpected commit pulls payload")
        return [p for p in data if isinstance(p, dict)]

    def list_check_runs(self, sha: str) -> list[dict[str, Any]]:
        """All check runs on a commit (the endpoint wraps them in {"check_runs": [...]})."""
        if not _SHA40.fullmatch(sha):
            raise GitHubError("check runs need a full commit sha")
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self._get(
                f"/repos/{self.repo}/commits/{sha}/check-runs?per_page=100&page={page}"
            )
            batch = data.get("check_runs") if isinstance(data, dict) else None
            if not isinstance(batch, list):
                raise GitHubError("unexpected check runs payload")
            out += batch
            if len(batch) < 100:
                return out
            page += 1


class GitHubLike(Protocol):
    def get_pr(self, number: int) -> dict[str, Any]: ...
    def list_issue_comments(self, number: int) -> list[dict[str, Any]]: ...
    def list_open_pulls(self) -> list[dict[str, Any]]: ...
    def list_check_runs(self, sha: str) -> list[dict[str, Any]]: ...


class LinearLike(Protocol):
    def get_issue(self, identifier: str) -> LinearIssue | None: ...
    def create_comment(self, issue_id: str, body: str) -> None: ...
    def find_or_create_label(self) -> str: ...
    def add_label(self, issue_id: str, label_id: str) -> None: ...
    def remove_label(self, issue_id: str, label_id: str) -> None: ...
    def find_user_url(self, user_id: str | None = None, email: str | None = None) -> str | None: ...


# Orchestration


def other_low_prs(
    ident: str,
    pr_number: int,
    gh: GitHubLike,
    repo: str,
    pulls: list[dict[str, Any]],
    cache: dict[int, bool] | None = None,
) -> list[int]:
    """Open same-repo PRs, other than pr_number, that name ident and still have a low review."""
    cache = {} if cache is None else cache
    low: list[int] = []
    for p in pulls:
        number = _to_int(p.get("number"))
        if number is None or number == pr_number:
            continue
        head = p.get("head") or {}
        if (head.get("repo") or {}).get("full_name") != repo:
            continue  # fork PRs never get the label (sync skips them)
        if ident not in extract_issue_ids(head.get("ref"), p.get("title"), p.get("body")):
            continue
        if number not in cache:
            latest = latest_reviews(gh.list_issue_comments(number))
            cache[number] = label_action(latest) == "add"
        if cache[number]:
            low.append(number)
    return low


MentionSource = str | Callable[[], str]


def sync(
    pr_number: int,
    gh: GitHubLike,
    linear: LinearLike | None,
    repo: str,
    dry_run: bool = False,
    mention: MentionSource = "",
    event: str = "",
    payload: dict[str, Any] | None = None,
) -> int:
    """Post every alert for the PR that is not on its Linear issues yet, then sync the label.

    `mention` (a string, or a callable resolved at most once, only when something is
    posted) is put in front of every alert so Linear notifies that user.
    """
    pr = gh.get_pr(pr_number)
    head = pr.get("head") or {}
    head_repo = (head.get("repo") or {}).get("full_name")
    if head_repo != repo:
        log(f"PR #{pr_number} comes from a fork ({head_repo}); skipping")
        return 0
    ids = extract_issue_ids(head.get("ref"), pr.get("title"), pr.get("body"))
    if not ids:
        log(f"PR #{pr_number} names no MARKEYE issue; nothing to post")
        return 0
    comments = gh.list_issue_comments(pr_number)
    latest = latest_reviews(comments)
    reviews = [r for r in latest.values() if r is not None]
    title = str(pr.get("title") or "")
    url = str(pr.get("html_url") or f"https://github.com/{repo}/pull/{pr_number}")
    shared = [review_alert(r, pr_number, title, url, repo) for r in reviews]
    head_sha = _sha(head.get("sha"))
    if head_sha:
        verdict = parse_macroscope_checks(gh.list_check_runs(head_sha), head_sha)
        if verdict:
            blocking = macroscope_blocking(comments)
            shared.append(macroscope_alert(verdict, blocking, pr_number, url, repo))
    shared += [loop_alert(m, url) for m in parse_loop_markers(comments, pr_number)]
    merged = merged_alert(pr, pr_number, repo)
    if merged:
        shared.append(merged)

    def alerts_for(ident: str) -> list[Alert]:
        started = lifecycle_alert(event, payload or {}, pr, pr_number, ident)
        unique: dict[str, Alert] = {}  # a repeated marker must not post twice in one run
        for alert in ([started] if started else []) + shared:
            unique.setdefault(alert.key, alert)
        return list(unique.values())

    if not any(alerts_for(ident) for ident in ids):
        log(f"PR #{pr_number} has nothing to post yet; skipping")
        return 0
    action = label_action(latest)

    if dry_run or linear is None:
        for ident in ids:
            for alert in alerts_for(ident):
                print(f"--- {ident}\n{render_alert(alert)}\n")
            print(f"--- {ident} label: {action}\n")
        return 0

    resolved: list[str] = []

    def mention_text() -> str:
        if not resolved:
            resolved.append(mention() if callable(mention) else mention)
        return resolved[0]

    label_id: str | None = None
    open_pulls: list[dict[str, Any]] | None = None  # fetched once, only when removing
    low_cache: dict[int, bool] = {}
    for ident in ids:
        issue = linear.get_issue(ident)
        if issue is None:
            log(f"Linear issue {ident} not found; skipping it")
            continue
        for alert in alerts_for(ident):
            if is_posted(alert.key, issue.comment_bodies):
                log(f"{ident}: {alert.kind} already posted")
                continue
            linear.create_comment(issue.id, render_alert(alert, mention_text()))
            log(f"{ident}: posted {alert.kind}")
        has_label = LABEL_NAME in issue.labels
        if action == "add" and not has_label:
            label_id = label_id or linear.find_or_create_label()
            linear.add_label(issue.id, label_id)
            log(f"{ident}: added label {LABEL_NAME}")
        elif action == "remove" and has_label:
            if open_pulls is None:
                open_pulls = gh.list_open_pulls()
            still_low = other_low_prs(ident, pr_number, gh, repo, open_pulls, low_cache)
            if still_low:
                prs = ", ".join(f"#{n}" for n in still_low)
                log(f"{ident}: kept label {LABEL_NAME}, PR {prs} still low")
                continue
            linear.remove_label(issue.id, issue.labels[LABEL_NAME])
            log(f"{ident}: removed label {LABEL_NAME}")
    return 0


def _load_event() -> tuple[str, dict[str, Any]]:
    name = os.environ.get("GITHUB_EVENT_NAME", "")
    path = os.environ.get("GITHUB_EVENT_PATH")
    payload: Any = {}
    if path and Path(path).is_file():
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return name, payload if isinstance(payload, dict) else {}


def main(argv: list[str] | None = None, opener: Opener = urllib.request.urlopen) -> int:
    parser = argparse.ArgumentParser(description="Post bot PR reviews to Linear.")
    parser.add_argument("--pr", type=int, help="PR number (overrides the event payload)")
    parser.add_argument("--dry-run", action="store_true", help="print, do not call Linear")
    args = parser.parse_args(argv)

    env = os.environ
    repo = env.get("GITHUB_REPOSITORY") or DEFAULT_REPO
    token = env.get("GITHUB_TOKEN", "")
    event, payload = _load_event()
    if not token:
        print("GITHUB_TOKEN is not set", file=sys.stderr)
        return 1
    if not args.dry_run and not has_linear_credentials(env):
        print(MISSING_LINEAR, file=sys.stderr)
        return 1
    secrets = [env.get(name, "") for name in SECRET_ENV]
    gh = GitHubClient(token, repo, opener=opener)
    try:
        pr_number = args.pr or resolve_pr_number(event, payload, env.get("PR_NUMBER"))
        sha = check_run_head_sha(event, payload) if pr_number is None else None
        if sha is not None:  # GitHub left check_run.pull_requests empty: find it by commit
            pr_number = pr_for_commit(gh.list_pulls_for_commit(sha), sha, repo)
        if pr_number is None:
            log(f"event {event or 'none'} is not a bot review on a PR; nothing to do")
            return 0
        linear: LinearClient | None = None
        if not args.dry_run:
            auth = select_linear_auth(env, opener)
            if auth is None:
                print(MISSING_LINEAR, file=sys.stderr)
                return 1
            secrets.append(auth.token)
            linear = LinearClient(auth.token, opener=opener, bearer=auth.bearer)
        bot = linear

        def mention() -> str:
            return resolve_mention(bot, env) if bot is not None else ""

        return sync(
            pr_number,
            gh,
            linear,
            repo,
            dry_run=args.dry_run,
            mention=mention,
            event=event,
            payload=payload,
        )
    except LinearError as e:
        print(f"Linear API error: {redact(str(e), secrets)}", file=sys.stderr)
        return 1
    except GitHubError as e:
        print(f"GitHub API error: {redact(str(e), secrets)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
