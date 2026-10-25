"""scripts/review_to_linear.py: bot review summaries on a PR become Linear comments."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from scripts import review_to_linear as rtl

FX = Path(__file__).resolve().parents[1] / "fixtures" / "review_to_linear"
REPO = "niihhhall/yc-outreach"
SHA3 = "d4bc330e8a957a9fa21f12ebd300a3c508a14e4e"
SHA4 = "6326e86cce1a9c0ec0ce509e607af4fadaba43c1"
SHA5 = "a300ad49d4973edd1401bd8be5421d2af296f7ca"
SHA6 = "fe15a9f423926ae47828d518ece2f4654d82bdd5"
KEY = "lin_api_TESTKEY"


def fx(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


def pr6() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(fx("pr6.json"))
    return data


def comment(login: str, body: str, id: int) -> dict[str, Any]:
    return {
        "id": id,
        "user": {"login": login},
        "body": body,
        "html_url": f"https://github.com/{REPO}/pull/6#issuecomment-{id}",
    }


def review(bot: str = "greptile", score: int = 4, p1: tuple[str, ...] = ()) -> rtl.Review:
    return rtl.Review(
        bot=bot,
        score=score,
        p1_titles=p1,
        p2_count=0,
        commit="a" * 40,
        reviews_n=1,
        comment_id=1,
        comment_url="https://github.com/x/y/pull/1#issuecomment-1",
    )


# Parsing


@pytest.mark.parametrize(
    ("pr", "score", "p1", "p2", "commit"),
    [(3, 1, 4, 2, SHA3), (4, 2, 3, 3, SHA4), (5, 0, 8, 2, SHA5), (6, 0, 8, 1, SHA6)],
)
def test_greptile_score_and_counts(pr: int, score: int, p1: int, p2: int, commit: str) -> None:
    r = rtl.parse_greptile(fx(f"greptile_pr{pr}.md"), 1, "u")
    assert r is not None
    assert (r.bot, r.score, r.p1, r.p2_count, r.commit, r.reviews_n) == (
        "greptile",
        score,
        p1,
        p2,
        commit,
        1,
    )


def test_greptile_titles_unescaped_and_security_badge_skipped() -> None:
    r = rtl.parse_greptile(fx("greptile_pr5.md"), 1, "u")
    assert r is not None
    assert r.p1_titles[:2] == ("False mail blocks founders", "Failed opt-outs never retry")


@pytest.mark.parametrize(
    ("pr", "p1", "p2", "commit"),
    [(3, 1, 5, SHA3), (4, 1, 5, SHA4), (5, 0, 1, SHA5), (6, 1, 2, SHA6)],
)
def test_alex_score_counts_titles(pr: int, p1: int, p2: int, commit: str) -> None:
    r = rtl.parse_alex(fx(f"alex_pr{pr}.md"), 1, "u")
    assert r is not None
    assert (r.bot, r.score, r.p1, r.p2_count, r.commit, r.reviews_n) == (
        "alex",
        3,
        p1,
        p2,
        commit,
        1,
    )
    if pr == 6:
        assert r.p1_titles == ("Pasted canonical YC URLs skipped as duplicates",)
    if pr == 3:
        assert r.p1_titles == ("Empty-token fact disables the `no_fact` rule",)


def test_alex_clean_fixture() -> None:
    r = rtl.parse_alex(fx("alex_clean.md"), 1, "u")
    assert r is not None
    assert (r.score, r.p1, r.p2_count, r.commit, r.reviews_n) == (5, 0, 0, "1" * 40, 2)


def test_no_score_returns_none() -> None:
    assert rtl.parse_greptile(fx("greptile_partial.md"), 1, "u") is None
    assert rtl.parse_alex("<!-- alex-summary -->\n## Alex review\n", 1, "u") is None


def test_latest_summary_per_bot() -> None:
    comments = [
        comment(rtl.GREPTILE, fx("greptile_pr3.md"), 1),
        comment(rtl.GREPTILE, fx("greptile_pr4.md"), 2),
        comment("someone", fx("greptile_pr5.md"), 3),  # human quoting a summary
        comment(rtl.GREPTILE, "Thanks, will look again.", 4),  # not a summary
        comment(rtl.ALEX, fx("alex_pr6.md"), 5),
    ]
    latest = rtl.latest_reviews(comments)
    g, a = latest["greptile"], latest["alex"]
    assert g is not None
    assert (g.comment_id, g.score, g.commit) == (2, 2, SHA4)
    assert g.comment_url.endswith("#issuecomment-2")
    assert a is not None
    assert a.comment_id == 5


def test_latest_summary_missing_bot_is_none() -> None:
    latest = rtl.latest_reviews([comment(rtl.ALEX, fx("alex_pr6.md"), 5)])
    assert latest["greptile"] is None


# Linear issue IDs


def test_issue_ids_from_branch_title_body() -> None:
    body = (
        "Mentions MARKEYE-5 in passing.\n"
        "Refs MARKEYE-34, markeye-21\r\n"
        "Fixes MARKEYE-7\n"
        "Part of MARKEYE-8\n"
        "Closes Markeye-9\n"
    )
    ids = rtl.extract_issue_ids("markeye-35-review", "MARKEYE-34 run", body)
    assert ids == ["MARKEYE-35", "MARKEYE-34", "MARKEYE-21", "MARKEYE-7", "MARKEYE-8", "MARKEYE-9"]


def test_issue_ids_from_real_pr() -> None:
    p = pr6()
    assert rtl.extract_issue_ids(p["head"]["ref"], p["title"], p["body"]) == [
        "MARKEYE-34",
        "MARKEYE-21",
    ]


def test_no_issue_ids_returns_empty() -> None:
    assert rtl.extract_issue_ids("t10-action-draft", "T10 draft", "Based on MARKEYE-5.") == []
    assert rtl.extract_issue_ids("main", "x", None) == []


# Event to PR number

ISSUE_PR = {"number": 6, "pull_request": {"url": "x"}}


@pytest.mark.parametrize(
    ("event", "payload", "pr_input", "expected"),
    [
        ("issue_comment", {"issue": ISSUE_PR, "comment": {"user": {"login": rtl.ALEX}}}, None, 6),
        (
            "issue_comment",
            {"issue": {"number": 7}, "comment": {"user": {"login": rtl.ALEX}}},
            None,
            None,
        ),
        ("issue_comment", {"issue": ISSUE_PR, "comment": {"user": {"login": "ada"}}}, None, None),
        (
            "pull_request_review",
            {"pull_request": {"number": 4}, "review": {"user": {"login": rtl.GREPTILE}}},
            None,
            4,
        ),
        (
            "check_run",
            {"check_run": {"name": "Alex review", "pull_requests": [{"number": 5}]}},
            None,
            None,
        ),
        (
            "check_run",
            {"check_run": {"name": "test", "pull_requests": [{"number": 5}]}},
            None,
            None,
        ),
        ("workflow_dispatch", {"inputs": {"pr_number": "6"}}, None, 6),
        ("workflow_dispatch", {}, "6", 6),
        ("push", {}, None, None),
    ],
)
def test_resolve_pr_number(
    event: str, payload: dict[str, Any], pr_input: str | None, expected: int | None
) -> None:
    assert rtl.resolve_pr_number(event, payload, pr_input) == expected


# Posted text

EXPECTED_PR4 = """Greptile on PR #4 (6326e86): 2/5, P1 3, P2 3

P1 findings:
- Failed runs can resend emails
- Fresh address checks become optional
- Midnight bypasses daily limits

PR: https://github.com/niihhhall/yc-outreach/pull/4 (T12: send, status, notify)
Reviewed commit: 6326e86 (https://github.com/niihhhall/yc-outreach/commit/6326e86cce1a9c0ec0ce509e607af4fadaba43c1)
Summary comment: https://github.com/niihhhall/yc-outreach/pull/4#issuecomment-6340911621

review-to-linear: greptile pr-4 6326e86cce1a9c0ec0ce509e607af4fadaba43c1 r1"""


def test_sync_key_and_body() -> None:
    url = "https://github.com/niihhhall/yc-outreach/pull/4#issuecomment-6340911621"
    r = rtl.parse_greptile(fx("greptile_pr4.md"), 6340911621, url)
    assert r is not None
    assert rtl.sync_key(r, 4) == f"review-to-linear: greptile pr-4 {SHA4} r1"
    pr_url = "https://github.com/niihhhall/yc-outreach/pull/4"
    assert rtl.build_body(r, 4, "T12: send, status, notify", pr_url, REPO) == EXPECTED_PR4


def test_key_without_commit_uses_comment_id() -> None:
    r = replace(review(), commit=None, reviews_n=None, comment_id=42)
    assert rtl.sync_key(r, 9) == "review-to-linear: greptile pr-9 c42 r0"
    body = rtl.build_body(r, 9, "t", "https://github.com/x/y/pull/9", REPO)
    assert "Reviewed commit" not in body
    assert body.startswith("Greptile on PR #9: 4/5, P1 0, P2 0\n")
    assert "No P1 findings." in body


def test_body_has_no_em_or_en_dash() -> None:
    r = review(bot="alex", score=2, p1=("Sends twice \u2014 on retry", "Range 1\u20132 off"))
    body = rtl.build_body(
        r, 6, "Run \u2014 all \u2013 stages", "https://github.com/x/y/pull/6", REPO
    )
    assert "\u2014" not in body
    assert "\u2013" not in body
    assert "\u00b7" not in body
    assert "Sends twice - on retry" in body


def test_posted_bodies_from_real_fixtures_have_no_dashes() -> None:
    for name in ("greptile_pr5.md", "alex_pr3.md", "alex_pr6.md"):
        parse = rtl.parse_alex if name.startswith("alex") else rtl.parse_greptile
        r = parse(fx(name), 1, "u")
        assert r is not None
        body = rtl.build_body(r, 6, "t", "u", REPO)
        assert not any(ch in body for ch in ("\u2014", "\u2013", "\u00b7"))


# Label rule


@pytest.mark.parametrize(
    ("g", "a", "expected"),
    [
        (review(score=2), None, "add"),
        (None, review("alex", 5, ("x",)), "add"),
        (review(score=4), review("alex", 5), "remove"),
        (review(score=4), None, "keep"),
        (review(score=5), review("alex", 3), "add"),
        (None, None, "keep"),
    ],
)
def test_label_action(g: rtl.Review | None, a: rtl.Review | None, expected: str) -> None:
    assert rtl.label_action({"greptile": g, "alex": a}) == expected


# sync with fakes


class FakeGitHub:
    def __init__(
        self,
        pr: dict[str, Any],
        comments: list[dict[str, Any]],
        open_pulls: list[dict[str, Any]] | None = None,
        comments_by_pr: dict[int, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.pr = pr
        self.comments = comments
        self.open_pulls = open_pulls or []
        self.comments_by_pr = comments_by_pr or {}
        self.open_pulls_calls = 0

    def get_pr(self, number: int) -> dict[str, Any]:
        return self.pr

    def list_issue_comments(self, number: int) -> list[dict[str, Any]]:
        return self.comments_by_pr.get(number, self.comments)

    def list_open_pulls(self) -> list[dict[str, Any]]:
        self.open_pulls_calls += 1
        return self.open_pulls

    check_runs: list[dict[str, Any]] = []  # noqa: RUF012 (tests replace it per instance)

    def list_check_runs(self, sha: str) -> list[dict[str, Any]]:
        return self.check_runs


@dataclass
class FakeLinear:
    issues: dict[str, rtl.LinearIssue]
    label_exists: bool = True
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def get_issue(self, identifier: str) -> rtl.LinearIssue | None:
        self.calls.append(("get_issue", identifier))
        return self.issues.get(identifier)

    def _by_id(self, issue_id: str) -> str:
        return next(k for k, v in self.issues.items() if v.id == issue_id)

    def create_comment(self, issue_id: str, body: str) -> None:
        self.calls.append(("comment", issue_id))
        k = self._by_id(issue_id)
        i = self.issues[k]
        self.issues[k] = replace(i, comment_bodies=(*i.comment_bodies, body))

    def find_or_create_label(self) -> str:
        self.calls.append(("find_or_create_label",) if self.label_exists else ("create_label",))
        self.label_exists = True
        return "lbl-1"

    def add_label(self, issue_id: str, label_id: str) -> None:
        self.calls.append(("add_label", issue_id, label_id))
        k = self._by_id(issue_id)
        i = self.issues[k]
        self.issues[k] = replace(i, labels={**i.labels, rtl.LABEL_NAME: label_id})

    def find_user_url(self, user_id: str | None = None, email: str | None = None) -> str | None:
        self.calls.append(("find_user_url",))
        return None

    def remove_label(self, issue_id: str, label_id: str) -> None:
        self.calls.append(("remove_label", issue_id, label_id))
        k = self._by_id(issue_id)
        i = self.issues[k]
        self.issues[k] = replace(
            i, labels={n: v for n, v in i.labels.items() if n != rtl.LABEL_NAME}
        )


def issue(identifier: str, labels: dict[str, str] | None = None) -> rtl.LinearIssue:
    return rtl.LinearIssue(
        id=f"uuid-{identifier}", identifier=identifier, labels=labels or {}, comment_bodies=()
    )


def pr6_comments() -> list[dict[str, Any]]:
    return [
        comment(rtl.ALEX, fx("alex_pr6.md"), 10),
        comment(rtl.GREPTILE, fx("greptile_pr6.md"), 11),
    ]


def test_sync_posts_once_per_bot_and_is_idempotent() -> None:
    gh = FakeGitHub(pr6(), pr6_comments())
    lin = FakeLinear({"MARKEYE-34": issue("MARKEYE-34"), "MARKEYE-21": issue("MARKEYE-21")})
    assert rtl.sync(6, gh, lin, REPO) == 0
    comments = [c for c in lin.calls if c[0] == "comment"]
    assert sorted(comments) == sorted(
        [("comment", "uuid-MARKEYE-34")] * 2 + [("comment", "uuid-MARKEYE-21")] * 2
    )
    assert ("add_label", "uuid-MARKEYE-34", "lbl-1") in lin.calls
    assert ("add_label", "uuid-MARKEYE-21", "lbl-1") in lin.calls
    bodies = lin.issues["MARKEYE-34"].comment_bodies
    assert any(b.startswith("Greptile on PR #6 (fe15a9f): 0/5, P1 8, P2 1") for b in bodies)
    assert any(b.startswith("Alex on PR #6 (fe15a9f): 3/5, P1 1, P2 2") for b in bodies)

    lin.calls.clear()
    assert rtl.sync(6, gh, lin, REPO) == 0
    assert [c for c in lin.calls if c[0] in ("comment", "add_label", "remove_label")] == []


def test_sync_new_commit_posts_again() -> None:
    gh = FakeGitHub(pr6(), pr6_comments())
    lin = FakeLinear({"MARKEYE-34": issue("MARKEYE-34"), "MARKEYE-21": issue("MARKEYE-21")})
    rtl.sync(6, gh, lin, REPO)
    gh.comments = [comment(rtl.ALEX, fx("alex_clean.md"), 10), pr6_comments()[1]]
    lin.calls.clear()
    rtl.sync(6, gh, lin, REPO)
    assert len([c for c in lin.calls if c[0] == "comment"]) == 2  # only the new Alex review


def clean_comments() -> list[dict[str, Any]]:
    clean_g = fx("greptile_pr4.md").replace(
        "<!-- greptile_confidence_score:2 -->", "<!-- greptile_confidence_score:5 -->"
    )
    clean_g = "\n".join(ln for ln in clean_g.splitlines() if 'alt="P1"' not in ln)
    return [comment(rtl.GREPTILE, clean_g, 1), comment(rtl.ALEX, fx("alex_clean.md"), 2)]


def low_comments() -> list[dict[str, Any]]:
    return [comment(rtl.ALEX, fx("alex_pr6.md"), 20)]


def open_pull(
    number: int, ref: str, title: str = "t", body: str = "", repo: str = REPO
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "body": body,
        "head": {"ref": ref, "repo": {"full_name": repo}},
    }


def test_sync_removes_label_when_both_clean() -> None:
    gh = FakeGitHub(pr6(), clean_comments())
    lin = FakeLinear(
        {
            "MARKEYE-34": issue("MARKEYE-34", {rtl.LABEL_NAME: "lbl-9"}),
            "MARKEYE-21": issue("MARKEYE-21"),
        }
    )
    rtl.sync(6, gh, lin, REPO)
    assert ("remove_label", "uuid-MARKEYE-34", "lbl-9") in lin.calls
    assert not any(c[0] == "remove_label" and c[1] == "uuid-MARKEYE-21" for c in lin.calls)
    assert not any(c[0] in ("add_label", "find_or_create_label", "create_label") for c in lin.calls)


def test_sync_keeps_label_when_other_pr_still_low() -> None:
    gh = FakeGitHub(
        pr6(),
        clean_comments(),
        open_pulls=[open_pull(6, "markeye-34-run"), open_pull(8, "markeye-34-other")],
        comments_by_pr={8: low_comments()},
    )
    lin = FakeLinear(
        {
            "MARKEYE-34": issue("MARKEYE-34", {rtl.LABEL_NAME: "lbl-9"}),
            "MARKEYE-21": issue("MARKEYE-21"),
        }
    )
    rtl.sync(6, gh, lin, REPO)
    assert not any(c[0] == "remove_label" for c in lin.calls)


def test_sync_removes_label_when_no_other_pr_low() -> None:
    gh = FakeGitHub(
        pr6(),
        clean_comments(),
        open_pulls=[
            open_pull(8, "markeye-34-other"),  # same issue, clean
            open_pull(9, "markeye-34-fork", repo="someone/yc-outreach"),  # fork, low
            open_pull(10, "markeye-99-other", body="Refs MARKEYE-99"),  # other issue, low
        ],
        comments_by_pr={8: clean_comments(), 9: low_comments(), 10: low_comments()},
    )
    lin = FakeLinear(
        {
            "MARKEYE-34": issue("MARKEYE-34", {rtl.LABEL_NAME: "lbl-9"}),
            "MARKEYE-21": issue("MARKEYE-21"),
        }
    )
    rtl.sync(6, gh, lin, REPO)
    assert ("remove_label", "uuid-MARKEYE-34", "lbl-9") in lin.calls
    assert gh.open_pulls_calls == 1


def test_sync_creates_label_only_when_adding() -> None:
    gh = FakeGitHub(pr6(), pr6_comments())
    lin = FakeLinear(
        {
            "MARKEYE-34": issue("MARKEYE-34", {rtl.LABEL_NAME: "lbl-9"}),
            "MARKEYE-21": issue("MARKEYE-21"),
        },
        label_exists=False,
    )
    rtl.sync(6, gh, lin, REPO)
    assert ("create_label",) in lin.calls
    assert not any(c[0] == "add_label" and c[1] == "uuid-MARKEYE-34" for c in lin.calls)


def test_sync_without_ids_posts_nothing() -> None:
    p = pr6()
    p["head"]["ref"], p["title"], p["body"] = "run-pipeline", "outreach run", "no refs"
    lin = FakeLinear({})
    assert rtl.sync(6, FakeGitHub(p, pr6_comments()), lin, REPO) == 0
    assert lin.calls == []


def test_sync_without_score_posts_nothing() -> None:
    gh = FakeGitHub(pr6(), [comment(rtl.GREPTILE, fx("greptile_partial.md"), 1)])
    lin = FakeLinear({"MARKEYE-34": issue("MARKEYE-34"), "MARKEYE-21": issue("MARKEYE-21")})
    assert rtl.sync(6, gh, lin, REPO) == 0
    assert lin.calls == []


def test_sync_skips_fork_pr() -> None:
    p = pr6()
    p["head"]["repo"] = {"full_name": "someone/yc-outreach"}
    lin = FakeLinear({"MARKEYE-34": issue("MARKEYE-34")})
    assert rtl.sync(6, FakeGitHub(p, pr6_comments()), lin, REPO) == 0
    p["head"]["repo"] = None
    assert rtl.sync(6, FakeGitHub(p, pr6_comments()), lin, REPO) == 0
    assert lin.calls == []


def test_unknown_linear_issue_is_skipped() -> None:
    gh = FakeGitHub(pr6(), pr6_comments())
    lin = FakeLinear({"MARKEYE-21": issue("MARKEYE-21")})
    assert rtl.sync(6, gh, lin, REPO) == 0
    assert [c for c in lin.calls if c[0] == "comment"] == [("comment", "uuid-MARKEYE-21")] * 2


def test_dry_run_makes_no_linear_calls(capsys: pytest.CaptureFixture[str]) -> None:
    lin = FakeLinear({"MARKEYE-34": issue("MARKEYE-34")})
    assert rtl.sync(6, FakeGitHub(pr6(), pr6_comments()), lin, REPO, dry_run=True) == 0
    assert lin.calls == []
    out = capsys.readouterr().out
    assert "Alex on PR #6 (fe15a9f): 3/5, P1 1, P2 2" in out
    assert "label: add" in out


# Real clients with a fake opener


class Opener:
    """Stands in for urllib.request.urlopen: GitHub from fixtures, Linear scripted."""

    def __init__(self, linear: Any, pulls_pages: list[list[dict[str, Any]]] | None = None) -> None:
        # linear: one response (dict or exception) for every call, or a list served in order.
        self.linear = linear
        self.pulls_pages = pulls_pages or []
        self.requests: list[urllib.request.Request] = []

    def __call__(self, req: urllib.request.Request, timeout: float) -> io.BytesIO:
        self.requests.append(req)
        url = req.full_url
        if url.startswith(rtl.LINEAR_URL):
            resp = self.linear.pop(0) if isinstance(self.linear, list) else self.linear
            if isinstance(resp, Exception):
                raise resp
            return io.BytesIO(json.dumps(resp).encode())
        if "/pulls?state=open" in url:
            page = int(url.rsplit("page=", 1)[1])
            batch = self.pulls_pages[page - 1] if page <= len(self.pulls_pages) else []
            return io.BytesIO(json.dumps(batch).encode())
        if url.endswith("/pulls/6"):
            return io.BytesIO(json.dumps(pr6()).encode())
        if "/check-runs" in url:
            return io.BytesIO(json.dumps({"total_count": 0, "check_runs": []}).encode())
        if "/issues/6/comments" in url:
            return io.BytesIO(json.dumps(pr6_comments()).encode())
        raise AssertionError(url)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_TESTTOKEN")
    monkeypatch.setenv("LINEAR_API_KEY", KEY)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.delenv("PR_NUMBER", raising=False)


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize(
    "linear",
    [
        urllib.error.HTTPError(rtl.LINEAR_URL, 401, "Unauthorized", None, io.BytesIO(b"{}")),  # type: ignore[arg-type]
        {"errors": [{"message": "Authentication required"}]},
    ],
)
def test_linear_error_never_prints_key(linear: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert rtl.main(["--pr", "6"], opener=Opener(linear)) == 1
    cap = capsys.readouterr()
    assert "Linear API error" in cap.err
    assert KEY not in cap.out + cap.err
    assert "ghs_TESTTOKEN" not in cap.out + cap.err


def test_linear_error_message_has_no_key() -> None:
    client = rtl.LinearClient(KEY, opener=Opener({"errors": [{"message": f"bad {KEY}"}]}))
    with pytest.raises(rtl.LinearError) as exc:
        client.get_issue("MARKEYE-1")
    assert KEY not in str(exc.value)
    assert KEY not in repr(client)


def test_linear_sends_raw_authorization_header() -> None:
    opener = Opener({"data": {"issue": None}, "errors": [{"message": "Entity not found: Issue"}]})
    client = rtl.LinearClient(KEY, opener=opener)
    assert client.get_issue("MARKEYE-1") is None
    req = opener.requests[0]
    assert req.get_header("Authorization") == KEY
    assert json.loads(req.data or b"{}")["variables"] == {  # type: ignore[arg-type]
        "id": "MARKEYE-1",
        "label": rtl.LABEL_NAME,  # the issue query asks for the review-low label by name
    }


def test_linear_get_issue_parses_nodes() -> None:
    data = {
        "data": {
            "issue": {
                "id": "uuid-1",
                "identifier": "MARKEYE-1",
                "url": "u",
                "labels": {"nodes": [{"id": "l1", "name": "review-low"}]},
                "comments": {"nodes": [{"body": "hello"}]},
            }
        }
    }
    got = rtl.LinearClient(KEY, opener=Opener(data)).get_issue("MARKEYE-1")
    assert got == rtl.LinearIssue("uuid-1", "MARKEYE-1", {"review-low": "l1"}, ("hello",))


def _vars(req: urllib.request.Request) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(req.data or b"{}")  # type: ignore[arg-type]
    return data


def test_linear_get_issue_reads_all_comment_pages() -> None:
    key_line = f"review-to-linear: alex pr-7 {'b' * 40} r1"
    page1 = {
        "data": {
            "issue": {
                "id": "uuid-1",
                "identifier": "MARKEYE-1",
                "url": "u",
                "labels": {"nodes": []},
                "comments": {
                    "nodes": [{"body": "a"}],
                    "pageInfo": {"hasNextPage": True, "endCursor": "cur-1"},
                },
            }
        }
    }
    page2 = {
        "data": {
            "issue": {
                "comments": {
                    "nodes": [{"body": key_line}],
                    "pageInfo": {"hasNextPage": False, "endCursor": "cur-2"},
                }
            }
        }
    }
    opener = Opener([page1, page2])
    got = rtl.LinearClient(KEY, opener=opener).get_issue("MARKEYE-1")
    assert got is not None
    assert got.comment_bodies == ("a", key_line)
    assert len(opener.requests) == 2
    assert _vars(opener.requests[1])["variables"] == {"id": "MARKEYE-1", "after": "cur-1"}


def test_linear_get_issue_stops_on_repeated_cursor() -> None:
    def page(cursor: str) -> dict[str, Any]:
        return {
            "data": {
                "issue": {
                    "id": "uuid-1",
                    "identifier": "MARKEYE-1",
                    "comments": {
                        "nodes": [{"body": "x"}],
                        "pageInfo": {"hasNextPage": True, "endCursor": cursor},
                    },
                }
            }
        }

    opener = Opener([page("c1"), page("c1")])
    got = rtl.LinearClient(KEY, opener=opener).get_issue("MARKEYE-1")
    assert got is not None
    assert len(opener.requests) == 2


def test_find_or_create_label_ignores_team_label() -> None:
    lookup = {
        "data": {
            "issueLabels": {
                "nodes": [{"id": "team-lbl", "name": rtl.LABEL_NAME, "team": {"id": "t1"}}]
            }
        }
    }
    created = {"data": {"issueLabelCreate": {"success": True, "issueLabel": {"id": "ws-lbl"}}}}
    opener = Opener([lookup, created])
    assert rtl.LinearClient(KEY, opener=opener).find_or_create_label() == "ws-lbl"
    assert len(opener.requests) == 2
    second = _vars(opener.requests[1])
    assert "issueLabelCreate" in second["query"]
    assert "teamId" not in second["variables"]


def test_find_or_create_label_prefers_workspace_label() -> None:
    lookup = {
        "data": {
            "issueLabels": {
                "nodes": [
                    {"id": "team-lbl", "name": rtl.LABEL_NAME, "team": {"id": "t1"}},
                    {"id": "ws-lbl", "name": rtl.LABEL_NAME, "team": None},
                ]
            }
        }
    }
    opener = Opener([lookup])
    assert rtl.LinearClient(KEY, opener=opener).find_or_create_label() == "ws-lbl"
    assert len(opener.requests) == 1


def test_github_list_open_pulls_paginates() -> None:
    page1 = [open_pull(n, f"b{n}") for n in range(1, 101)]
    page2 = [open_pull(101, "b101")]
    opener = Opener({}, pulls_pages=[page1, page2])
    got = rtl.GitHubClient("ghs_TESTTOKEN", REPO, opener=opener).list_open_pulls()
    assert len(got) == 101
    assert all("state=open" in r.full_url for r in opener.requests)
    assert len(opener.requests) == 2


def test_linear_mutation_success_false_is_error() -> None:
    client = rtl.LinearClient(KEY, opener=Opener({"data": {"commentCreate": {"success": False}}}))
    with pytest.raises(rtl.LinearError):
        client.create_comment("uuid-1", "x")


def test_missing_linear_key_fails(
    monkeypatch: pytest.MonkeyPatch, env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LINEAR_API_KEY")
    assert rtl.main(["--pr", "6"], opener=Opener({})) == 1
    assert "LINEAR_API_KEY is not set" in capsys.readouterr().err


@pytest.mark.usefixtures("env")
def test_main_without_pr_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    assert rtl.main([], opener=Opener({})) == 0


@pytest.mark.parametrize("label", [None, {}, {"id": None}, {"id": ""}])
def test_label_create_without_id_raises_linear_error(label: Any) -> None:
    no_labels = {"data": {"issueLabels": {"nodes": []}}}
    created = {"data": {"issueLabelCreate": {"success": True, "issueLabel": label}}}
    client = rtl.LinearClient(KEY, opener=Opener([no_labels, created]))
    with pytest.raises(rtl.LinearError, match="no label id"):
        client.find_or_create_label()
