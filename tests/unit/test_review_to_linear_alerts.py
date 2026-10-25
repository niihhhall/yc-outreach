"""scripts/review_to_linear.py: PR lifecycle alerts for the operator's Linear inbox (MARKEYE-93)."""

from __future__ import annotations

import base64
import io
import json
import logging
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from scripts import linear_graphql
from scripts import review_to_linear as rtl

from tests.unit.test_review_to_linear import FakeGitHub, FakeLinear

ROOT = Path(__file__).resolve().parents[2]
FX = ROOT / "tests" / "fixtures" / "review_to_linear"
REPO = "niihhhall/yc-outreach"
KEY = "lin_api_TESTKEY"
BOT = "TESTBOTTOKENSTATIC42"
CLIENT_ID = "TESTCLIENTID77"
CLIENT_SECRET = "TESTCLIENTSECRET99"
ACCESS = "TESTBOTTOKEN0123456789"
GH_TOKEN = "ghs_TESTTOKEN"
LINEAR_VARS = (
    "LINEAR_API_KEY",
    "LINEAR_BOT_TOKEN",
    "LINEAR_BOT_CLIENT_ID",
    "LINEAR_BOT_CLIENT_SECRET",
    "LINEAR_ALERT_USER_ID",
    "LINEAR_ALERT_USER_EMAIL",
)


def fx(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


def fxj(name: str) -> Any:
    return json.loads(fx(name))


def gh_comment(login: str, body: str, id: int, assoc: str = "NONE") -> dict[str, Any]:
    return {
        "id": id,
        "user": {"login": login},
        "author_association": assoc,
        "body": body,
        "html_url": f"https://github.com/{REPO}/pull/6#issuecomment-{id}",
    }


Responder = Callable[[str, dict[str, Any]], Any]


def linear_ok(query: str, variables: dict[str, Any]) -> Any:
    """A Linear that has every issue, no comments yet, and accepts every mutation."""
    if "query Issue(" in query:
        ident = variables["id"]
        return {
            "data": {
                "issue": {
                    "id": f"uuid-{ident}",
                    "identifier": ident,
                    "labels": {"nodes": []},
                    "comments": {"nodes": []},
                }
            }
        }
    if "issueLabels(" in query:
        return {"data": {"issueLabels": {"nodes": [{"id": "l1", "name": rtl.LABEL_NAME}]}}}
    for field in ("commentCreate", "issueAddLabel", "issueRemoveLabel"):
        if field in query:
            return {"data": {field: {"success": True}}}
    raise AssertionError(query)


class Net:
    """Stands in for urllib.request.urlopen: GitHub by path, Linear by a responder."""

    def __init__(
        self,
        linear: Responder | Any = linear_ok,
        token: Any = None,
        github: dict[str, Any] | None = None,
    ) -> None:
        self.linear = linear
        self.token = token
        self.github = github if github is not None else pr6_github()
        self.requests: list[urllib.request.Request] = []

    def __call__(self, req: urllib.request.Request, timeout: float) -> io.BytesIO:
        self.requests.append(req)
        url = req.full_url
        if url == rtl.LINEAR_TOKEN_URL:
            resp = self.token
        elif url == rtl.LINEAR_URL:
            body = json.loads(req.data or b"{}")  # type: ignore[arg-type]
            resp = (
                self.linear(body["query"], body["variables"])
                if callable(self.linear)
                else self.linear
            )
        else:
            path = url.removeprefix(rtl.GITHUB_API).split("?", 1)[0]
            if path not in self.github:
                raise AssertionError(url)
            resp = self.github[path]
        if isinstance(resp, Exception):
            raise resp
        return io.BytesIO(json.dumps(resp).encode())

    def graphql(self) -> list[urllib.request.Request]:
        return [r for r in self.requests if r.full_url == rtl.LINEAR_URL]

    def queries(self) -> list[str]:
        return [json.loads(r.data or b"{}")["query"] for r in self.graphql()]  # type: ignore[arg-type]


def pr6_github() -> dict[str, Any]:
    return {
        f"/repos/{REPO}/pulls/6": fxj("pr6.json"),
        f"/repos/{REPO}/issues/6/comments": [gh_comment(rtl.ALEX, fx("alex_pr6.md"), 10)],
        f"/repos/{REPO}/commits/{fxj('pr6.json')['head']['sha']}/check-runs": {
            "total_count": 0,
            "check_runs": [],
        },
    }


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("GITHUB_TOKEN", GH_TOKEN)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    for name in (*LINEAR_VARS, "GITHUB_EVENT_NAME", "GITHUB_EVENT_PATH", "PR_NUMBER"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def http_error(url: str, code: int, body: str = "{}") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "err", None, io.BytesIO(body.encode()))  # type: ignore[arg-type]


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


# Linear credentials: bot token, client credentials, operator key fallback


@pytest.mark.parametrize(
    ("token", "header"),
    [
        ("lin_api_ABC", "lin_api_ABC"),
        ("abc123", "Bearer abc123"),
        ("Bearer abc123", "Bearer abc123"),
        ("bearer abc123", "Bearer abc123"),
        ("  abc123\n", "Bearer abc123"),
        ("Bearer lin_api_ABC", "lin_api_ABC"),
    ],
)
def test_auth_header_forms(token: str, header: str) -> None:
    assert rtl.auth_header(token) == header


def auth_headers(net: Net) -> set[str | None]:
    return {r.get_header("Authorization") for r in net.graphql()}


def test_bot_token_preferred_over_operator_key(env: pytest.MonkeyPatch) -> None:
    env.setenv("LINEAR_BOT_TOKEN", BOT)
    env.setenv("LINEAR_API_KEY", KEY)
    net = Net()
    assert rtl.main(["--pr", "6"], opener=net) == 0
    assert auth_headers(net) == {f"Bearer {BOT}"}
    assert any("commentCreate" in q for q in net.queries())


def test_bot_token_with_lin_api_prefix_sent_raw(env: pytest.MonkeyPatch) -> None:
    env.setenv("LINEAR_BOT_TOKEN", "lin_api_BOTKEY")
    net = Net()
    assert rtl.main(["--pr", "6"], opener=net) == 0
    assert auth_headers(net) == {"lin_api_BOTKEY"}


def test_bot_token_bearer_prefix_not_doubled(env: pytest.MonkeyPatch) -> None:
    env.setenv("LINEAR_BOT_TOKEN", f"Bearer {BOT}")
    net = Net()
    assert rtl.main(["--pr", "6"], opener=net) == 0
    assert auth_headers(net) == {f"Bearer {BOT}"}


def test_operator_key_sent_raw(env: pytest.MonkeyPatch) -> None:
    env.setenv("LINEAR_API_KEY", KEY)
    net = Net()
    assert rtl.main(["--pr", "6"], opener=net) == 0
    assert auth_headers(net) == {KEY}


def test_client_credentials_exchanged_once_per_run(env: pytest.MonkeyPatch) -> None:
    env.setenv("LINEAR_BOT_CLIENT_ID", CLIENT_ID)
    env.setenv("LINEAR_BOT_CLIENT_SECRET", CLIENT_SECRET)
    env.setenv("LINEAR_API_KEY", KEY)
    net = Net(token=fxj("linear_token_client_credentials.json"))
    assert rtl.main(["--pr", "6"], opener=net) == 0
    exchanges = [r for r in net.requests if r.full_url == rtl.LINEAR_TOKEN_URL]
    assert len(exchanges) == 1
    req = exchanges[0]
    assert req.get_method() == "POST"
    assert req.data == b"grant_type=client_credentials&scope=read%2Cwrite"
    assert req.get_header("Content-type") == "application/x-www-form-urlencoded"
    basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    assert req.get_header("Authorization") == f"Basic {basic}"
    assert net.requests.index(req) < net.requests.index(net.graphql()[0])
    assert auth_headers(net) == {f"Bearer {ACCESS}"}


def test_bot_token_wins_over_client_credentials(env: pytest.MonkeyPatch) -> None:
    env.setenv("LINEAR_BOT_TOKEN", BOT)
    env.setenv("LINEAR_BOT_CLIENT_ID", CLIENT_ID)
    env.setenv("LINEAR_BOT_CLIENT_SECRET", CLIENT_SECRET)
    net = Net()
    assert rtl.main(["--pr", "6"], opener=net) == 0
    assert not any(r.full_url == rtl.LINEAR_TOKEN_URL for r in net.requests)
    assert auth_headers(net) == {f"Bearer {BOT}"}


def test_missing_bot_token_falls_back_and_logs_once(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.setenv("LINEAR_API_KEY", KEY)
    net = Net()
    assert rtl.main(["--pr", "6"], opener=net) == 0
    out = capsys.readouterr().out
    assert out.count("bot_token_missing") == 1
    assert auth_headers(net) == {KEY}
    assert any("commentCreate" in q for q in net.queries())


def test_bot_mode_does_not_log_bot_token_missing(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.setenv("LINEAR_BOT_TOKEN", BOT)
    assert rtl.main(["--pr", "6"], opener=Net()) == 0
    assert "bot_token_missing" not in capsys.readouterr().out


def test_no_linear_credentials_fails(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    net = Net()
    assert rtl.main(["--pr", "6"], opener=net) == 1
    assert "LINEAR_API_KEY is not set" in capsys.readouterr().err
    assert net.requests == []


def test_only_one_client_credential_is_not_enough(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.setenv("LINEAR_BOT_CLIENT_ID", CLIENT_ID)
    assert rtl.main(["--pr", "6"], opener=Net()) == 1
    assert "LINEAR_API_KEY is not set" in capsys.readouterr().err


def test_dry_run_needs_no_linear_credentials(env: pytest.MonkeyPatch) -> None:
    net = Net()
    assert rtl.main(["--pr", "6", "--dry-run"], opener=net) == 0
    assert net.graphql() == []
    assert not any(r.full_url == rtl.LINEAR_TOKEN_URL for r in net.requests)


def test_token_exchange_failure_exits_1_without_secret(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.setenv("LINEAR_BOT_CLIENT_ID", CLIENT_ID)
    env.setenv("LINEAR_BOT_CLIENT_SECRET", CLIENT_SECRET)
    env.setenv("LINEAR_API_KEY", KEY)
    body = json.dumps({"error": f"invalid_client {CLIENT_ID} {CLIENT_SECRET}"})
    net = Net(token=http_error(rtl.LINEAR_TOKEN_URL, 401, body))
    assert rtl.main(["--pr", "6"], opener=net) == 1
    cap = capsys.readouterr()
    assert "Linear API error: token exchange failed (HTTP 401)" in cap.err
    for secret in (CLIENT_ID, CLIENT_SECRET, KEY):
        assert secret not in cap.out + cap.err
    assert net.graphql() == []  # no silent fallback to the operator key


@pytest.mark.parametrize("token", [{"token_type": "Bearer"}, {"access_token": ""}, ["x"]])
def test_token_exchange_without_access_token_fails(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], token: Any
) -> None:
    env.setenv("LINEAR_BOT_CLIENT_ID", CLIENT_ID)
    env.setenv("LINEAR_BOT_CLIENT_SECRET", CLIENT_SECRET)
    assert rtl.main(["--pr", "6"], opener=Net(token=token)) == 1
    assert "token exchange failed" in capsys.readouterr().err


def _echo(secret: str) -> Responder:
    def respond(query: str, variables: dict[str, Any]) -> Any:
        return {"errors": [{"message": f"Authentication failed for {secret}"}]}

    return respond


@pytest.mark.parametrize(
    ("variables", "secrets", "token"),
    [
        ({"LINEAR_BOT_TOKEN": BOT}, (BOT,), None),
        (
            {"LINEAR_BOT_CLIENT_ID": CLIENT_ID, "LINEAR_BOT_CLIENT_SECRET": CLIENT_SECRET},
            (CLIENT_ID, CLIENT_SECRET, ACCESS),
            fxj("linear_token_client_credentials.json"),
        ),
        ({"LINEAR_API_KEY": KEY}, (KEY,), None),
    ],
)
@pytest.mark.parametrize("failure", ["http", "graphql"])
def test_tokens_never_logged(
    env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    variables: dict[str, str],
    secrets: tuple[str, ...],
    token: Any,
    failure: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    for name, value in variables.items():
        env.setenv(name, value)
    leak = " ".join(secrets)
    linear: Any = (
        http_error(rtl.LINEAR_URL, 401, json.dumps({"errors": [{"message": leak}]}))
        if failure == "http"
        else _echo(leak)
    )
    assert rtl.main(["--pr", "6"], opener=Net(linear=linear, token=token)) == 1
    cap = capsys.readouterr()
    seen = cap.out + cap.err + caplog.text
    assert "Linear API error" in cap.err
    basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    for secret in (*secrets, basic, GH_TOKEN):
        assert secret not in seen


def test_auth_repr_hides_token_placeholder() -> None:
    assert "<token hidden>" in repr(rtl.LinearAuth(KEY, bearer=False, mode="operator"))


# The operator mention, from a recorded user lookup

USER_ID = "00000000-0000-4000-8000-000000000001"
USER_EMAIL = "operator@example.com"
MENTION = "https://linear.app/markeye/profiles/operator"


def bot_client(net: Net) -> rtl.LinearClient:
    return rtl.LinearClient(BOT, opener=net, bearer=True)


def sent(net: Net) -> list[dict[str, Any]]:
    return [json.loads(r.data or b"{}") for r in net.graphql()]  # type: ignore[arg-type]


def test_mention_from_user_id() -> None:
    net = Net(linear=fxj("linear_user_by_id.json"))
    got = rtl.resolve_mention(bot_client(net), {"LINEAR_ALERT_USER_ID": USER_ID})
    assert got == MENTION
    [call] = sent(net)
    assert call["query"] == linear_graphql.Q_USER_BY_ID
    assert call["variables"] == {"id": USER_ID}
    assert "user(id: $id)" in call["query"]


def test_mention_from_email_when_no_id() -> None:
    net = Net(linear=fxj("linear_users_by_email.json"))
    got = rtl.resolve_mention(bot_client(net), {"LINEAR_ALERT_USER_EMAIL": USER_EMAIL})
    assert got == MENTION
    [call] = sent(net)
    assert call["query"] == linear_graphql.Q_USER_BY_EMAIL
    assert call["variables"] == {"email": USER_EMAIL}
    assert "email: { eq: $email }" in call["query"]


def test_mention_prefers_id_over_email() -> None:
    net = Net(linear=fxj("linear_user_by_id.json"))
    env = {"LINEAR_ALERT_USER_ID": USER_ID, "LINEAR_ALERT_USER_EMAIL": USER_EMAIL}
    assert rtl.resolve_mention(bot_client(net), env) == MENTION
    assert [c["variables"] for c in sent(net)] == [{"id": USER_ID}]


def test_mention_missing_vars_logs_and_posts_without_mention(
    capsys: pytest.CaptureFixture[str],
) -> None:
    net = Net()
    assert rtl.resolve_mention(bot_client(net), {"LINEAR_ALERT_USER_ID": "  "}) == ""
    assert "alert_user_missing" in capsys.readouterr().out
    assert net.requests == []


@pytest.mark.parametrize(
    ("variables", "response"),
    [
        ({"LINEAR_ALERT_USER_ID": USER_ID}, "linear_user_not_found.json"),
        ({"LINEAR_ALERT_USER_EMAIL": USER_EMAIL}, {"data": {"users": {"nodes": []}}}),
        ({"LINEAR_ALERT_USER_ID": USER_ID}, {"data": {"user": {"id": USER_ID}}}),
        ({"LINEAR_ALERT_USER_ID": USER_ID}, {"data": {"user": {"url": "javascript:x"}}}),
        (
            {"LINEAR_ALERT_USER_ID": USER_ID},
            http_error(linear_graphql.LINEAR_URL, 500, json.dumps({"errors": [{"message": BOT}]})),
        ),
    ],
)
def test_mention_lookup_error_posts_without_mention(
    capsys: pytest.CaptureFixture[str], variables: dict[str, str], response: Any
) -> None:
    linear = fxj(response) if isinstance(response, str) else response
    net = Net(linear=linear)
    assert rtl.resolve_mention(bot_client(net), variables) == ""
    out = capsys.readouterr()
    assert "alert_user_lookup_failed" in out.out
    for value in (USER_ID, USER_EMAIL, BOT):
        assert value not in out.out + out.err


# Review comments are the alerts

SHA24 = "bd8c983a60cf9b650a2c1ca5bd6da8f16806be57"
SHA6 = "fe15a9f423926ae47828d518ece2f4654d82bdd5"
PR24_URL = f"https://github.com/{REPO}/pull/24"


def test_alex_alert_text_pr24() -> None:
    url = f"{PR24_URL}#issuecomment-501"
    r = rtl.parse_alex(fx("alex_pr24.md"), 501, url)
    assert r is not None
    body = rtl.build_body(r, 24, "B2 fast clicks", PR24_URL, REPO, mention=MENTION)
    lines = body.splitlines()
    assert lines[0] == f"{MENTION} Alex on PR #24 (bd8c983): 4/5, P1 0, P2 1"
    assert "No P1 findings." in lines
    assert f"PR: {PR24_URL} (B2 fast clicks)" in lines
    assert lines[-1] == f"review-to-linear: alex pr-24 {SHA24} r6"


def test_review_alert_without_mention_starts_with_headline() -> None:
    r = rtl.parse_alex(fx("alex_pr24.md"), 501, "u")
    assert r is not None
    body = rtl.build_body(r, 24, "t", PR24_URL, REPO)
    assert body.startswith("Alex on PR #24 (bd8c983): 4/5, P1 0, P2 1\n")


def fake_issue(identifier: str, bodies: tuple[str, ...] = ()) -> rtl.LinearIssue:
    return rtl.LinearIssue(f"uuid-{identifier}", identifier, {}, bodies)


def pr6_alex() -> list[dict[str, Any]]:
    return [gh_comment(rtl.ALEX, fx("alex_pr6.md"), 10)]


def posted(lin: FakeLinear, ident: str) -> tuple[str, ...]:
    return lin.issues[ident].comment_bodies


def test_sync_key_unchanged_so_old_posts_are_not_repeated() -> None:
    old = (
        "Alex review on PR #6: 3/5, 1 P1, 2 P2\n\nP1 findings:\n- x\n\n"
        f"review-to-linear: alex pr-6 {SHA6} r1"
    )
    lin = FakeLinear(
        {"MARKEYE-34": fake_issue("MARKEYE-34", (old,)), "MARKEYE-21": fake_issue("MARKEYE-21")}
    )
    gh = FakeGitHub(fxj("pr6.json"), pr6_alex())
    assert rtl.sync(6, gh, lin, REPO) == 0
    assert posted(lin, "MARKEYE-34") == (old,)
    assert len(posted(lin, "MARKEYE-21")) == 1


def test_key_match_is_a_whole_line() -> None:
    # A key ending in r1 must not count as posted because a comment holds r10.
    later = f"x\n\nreview-to-linear: alex pr-6 {SHA6} r10"
    lin = FakeLinear({"MARKEYE-34": fake_issue("MARKEYE-34", (later,))})
    p = fxj("pr6.json")
    p["body"] = "Refs MARKEYE-34"
    p["title"] = "run"
    rtl.sync(6, FakeGitHub(p, pr6_alex()), lin, REPO)
    assert len(posted(lin, "MARKEYE-34")) == 2


def test_mention_resolved_once_and_only_when_posting() -> None:
    calls: list[int] = []

    def mention() -> str:
        calls.append(1)
        return MENTION

    gh = FakeGitHub(
        fxj("pr6.json"), [*pr6_alex(), gh_comment(rtl.GREPTILE, fx("greptile_pr6.md"), 11)]
    )
    lin = FakeLinear(
        {"MARKEYE-34": fake_issue("MARKEYE-34"), "MARKEYE-21": fake_issue("MARKEYE-21")}
    )
    assert rtl.sync(6, gh, lin, REPO, mention=mention) == 0
    assert calls == [1]
    bodies = posted(lin, "MARKEYE-34") + posted(lin, "MARKEYE-21")
    assert len(bodies) == 4
    assert all(b.startswith(f"{MENTION} ") for b in bodies)

    assert rtl.sync(6, gh, lin, REPO, mention=mention) == 0
    assert calls == [1]  # everything already posted: no lookup


def test_dry_run_never_resolves_mention(capsys: pytest.CaptureFixture[str]) -> None:
    def mention() -> str:
        raise AssertionError("dry run must not call Linear")

    gh = FakeGitHub(fxj("pr6.json"), pr6_alex())
    assert rtl.sync(6, gh, None, REPO, dry_run=True, mention=mention) == 0
    assert "Alex on PR #6 (fe15a9f): 3/5, P1 1, P2 2" in capsys.readouterr().out


def user_and_ok(query: str, variables: dict[str, Any]) -> Any:
    if "query AlertUser(" in query:
        return fxj("linear_user_by_id.json")
    return linear_ok(query, variables)


def comment_bodies(net: Net) -> list[str]:
    return [c["variables"]["body"] for c in sent(net) if "commentCreate" in c["query"]]


def test_main_posts_alert_with_mention_as_bot(env: pytest.MonkeyPatch) -> None:
    env.setenv("LINEAR_BOT_TOKEN", BOT)
    env.setenv("LINEAR_ALERT_USER_ID", USER_ID)
    net = Net(linear=user_and_ok)
    assert rtl.main(["--pr", "6"], opener=net) == 0
    bodies = comment_bodies(net)
    assert len(bodies) == 2  # MARKEYE-34 and MARKEYE-21
    assert all(
        b.startswith(f"{MENTION} Alex on PR #6 (fe15a9f): 3/5, P1 1, P2 2\n") for b in bodies
    )
    assert sum("AlertUser" in q for q in net.queries()) == 1


# PR lifecycle: opened, reopened, ready for review, merged

HEAD24 = "98bbab7b03d90cd8dfe669915eda6771e7836162"
MERGE23 = "834ba0822e9bd8d0b91a2480e6ad612296044382"
TITLE24 = "MARKEYE-92 B2: fast, reliable Slack Approve and Reject"


def event_with(name: str, action: str) -> dict[str, Any]:
    data: dict[str, Any] = fxj(name)
    data["action"] = action
    return data


@pytest.mark.parametrize(
    ("name", "action", "expected"),
    [
        ("pr24_opened_event.json", "opened", 24),
        ("pr24_opened_event.json", "reopened", 24),
        ("pr24_opened_event.json", "ready_for_review", 24),
        ("pr24_opened_event.json", "synchronize", None),
        ("pr24_opened_event.json", "edited", None),
        ("pr23_closed_merged_event.json", "closed", 23),
        ("pr23_closed_unmerged_event.json", "closed", None),
    ],
)
def test_resolve_pr_number_pull_request(name: str, action: str, expected: int | None) -> None:
    assert rtl.resolve_pr_number("pull_request", event_with(name, action), None) == expected


def lifecycle_sync(
    event: dict[str, Any], lin: FakeLinear, comments: list[dict[str, Any]] | None = None
) -> int:
    pr = event["pull_request"]
    gh = FakeGitHub(pr, comments or [])
    return rtl.sync(
        int(pr["number"]), gh, lin, REPO, event="pull_request", payload=event, mention=MENTION
    )


def m92() -> FakeLinear:
    return FakeLinear({"MARKEYE-92": fake_issue("MARKEYE-92")})


def test_opened_alert_text() -> None:
    lin = m92()
    assert lifecycle_sync(fxj("pr24_opened_event.json"), lin) == 0
    [body] = posted(lin, "MARKEYE-92")
    assert body.splitlines() == [
        f"{MENTION} PR #24 opened for MARKEYE-92: {TITLE24}",
        "",
        f"PR: {PR24_URL}",
        "",
        f"review-to-linear: pr-24 opened {HEAD24} r1",
    ]


@pytest.mark.parametrize(
    ("action", "headline", "key"),
    [
        ("reopened", "PR #24 reopened for MARKEYE-92", "reopened"),
        ("ready_for_review", "PR #24 ready for review for MARKEYE-92", "ready"),
    ],
)
def test_reopened_and_ready_alert_texts(action: str, headline: str, key: str) -> None:
    lin = m92()
    lifecycle_sync(event_with("pr24_opened_event.json", action), lin)
    [body] = posted(lin, "MARKEYE-92")
    assert body.splitlines()[0] == f"{MENTION} {headline}: {TITLE24}"
    assert body.splitlines()[-1] == f"review-to-linear: pr-24 {key} {HEAD24} r1"


def _reopen(updated_at: str) -> dict[str, Any]:
    event = event_with("pr24_opened_event.json", "reopened")
    event["pull_request"]["updated_at"] = updated_at
    return event


def test_two_reopens_on_the_same_head_both_alert() -> None:
    """Each reopen is its own occurrence (the event's updated_at), not the live PR head."""
    lin = m92()
    lifecycle_sync(_reopen("2026-10-25T10:00:00Z"), lin)
    lifecycle_sync(_reopen("2026-10-25T11:30:00Z"), lin)
    bodies = posted(lin, "MARKEYE-92")
    assert len(bodies) == 2
    assert bodies[0].splitlines()[-1] != bodies[1].splitlines()[-1]


def test_a_replayed_event_after_a_new_push_does_not_duplicate() -> None:
    """The key comes from the event payload: a re-run of an older event, after the PR head
    moved on, finds its earlier alert and posts nothing."""
    lin = m92()
    event = _reopen("2026-10-25T10:00:00Z")
    lifecycle_sync(event, lin)
    moved = json.loads(json.dumps(event["pull_request"]))
    moved["head"]["sha"] = "f" * 40  # the live PR is on a newer commit now
    gh = FakeGitHub(moved, [])
    rtl.sync(24, gh, lin, REPO, event="pull_request", payload=event, mention=MENTION)
    assert len(posted(lin, "MARKEYE-92")) == 1
    assert f"reopened {HEAD24} " in posted(lin, "MARKEYE-92")[0].splitlines()[-1]


def test_lifecycle_alert_names_each_issue() -> None:
    event = fxj("pr24_opened_event.json")
    event["pull_request"]["body"] = "Refs MARKEYE-92\nRefs MARKEYE-93"
    lin = FakeLinear(
        {"MARKEYE-92": fake_issue("MARKEYE-92"), "MARKEYE-93": fake_issue("MARKEYE-93")}
    )
    lifecycle_sync(event, lin)
    assert (
        posted(lin, "MARKEYE-93")[0]
        .splitlines()[0]
        .endswith(f"PR #24 opened for MARKEYE-93: {TITLE24}")
    )


def test_merged_alert_text() -> None:
    lin = m92()
    assert lifecycle_sync(fxj("pr23_closed_merged_event.json"), lin) == 0
    [body] = posted(lin, "MARKEYE-92")
    assert body.splitlines() == [
        f"{MENTION} PR #23 merged as 834ba08",
        "",
        f"PR: https://github.com/{REPO}/pull/23",
        f"Merge commit: https://github.com/{REPO}/commit/{MERGE23}",
        "",
        f"review-to-linear: pr-23 merged {MERGE23} r1",
    ]


def test_merged_alert_recovered_by_dispatch() -> None:
    pr = fxj("pr23_closed_merged_event.json")["pull_request"]
    lin = m92()
    rtl.sync(23, FakeGitHub(pr, []), lin, REPO, event="workflow_dispatch", payload={})
    assert [b.splitlines()[0] for b in posted(lin, "MARKEYE-92")] == ["PR #23 merged as 834ba08"]


def test_unmerged_pr_gets_no_merged_alert() -> None:
    pr = fxj("pr23_closed_unmerged_event.json")["pull_request"]
    lin = m92()
    assert rtl.sync(23, FakeGitHub(pr, []), lin, REPO) == 0
    assert lin.calls == []


def test_closed_not_merged_posts_nothing(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "event.json"
    path.write_text(fx("pr23_closed_unmerged_event.json"), encoding="utf-8")
    env.setenv("GITHUB_EVENT_NAME", "pull_request")
    env.setenv("GITHUB_EVENT_PATH", str(path))
    env.setenv("LINEAR_BOT_TOKEN", BOT)
    net = Net(github={})
    assert rtl.main([], opener=net) == 0
    assert net.requests == []


def test_main_posts_opened_alert_from_event(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "event.json"
    event = fxj("pr24_opened_event.json")
    path.write_text(json.dumps(event), encoding="utf-8")
    env.setenv("GITHUB_EVENT_NAME", "pull_request")
    env.setenv("GITHUB_EVENT_PATH", str(path))
    env.setenv("LINEAR_BOT_TOKEN", BOT)
    net = Net(
        github={
            f"/repos/{REPO}/pulls/24": event["pull_request"],
            f"/repos/{REPO}/issues/24/comments": [],
            f"/repos/{REPO}/commits/{HEAD24}/check-runs": {"total_count": 0, "check_runs": []},
        }
    )
    assert rtl.main([], opener=net) == 0
    [body] = comment_bodies(net)
    assert body.startswith(f"PR #24 opened for MARKEYE-92: {TITLE24}\n")


def test_opened_alert_posted_once() -> None:
    lin = m92()
    event = fxj("pr24_opened_event.json")
    lifecycle_sync(event, lin)
    lifecycle_sync(event, lin)
    assert len(posted(lin, "MARKEYE-92")) == 1


def test_opened_alert_from_fork_skipped() -> None:
    event = fxj("pr24_opened_event.json")
    event["pull_request"]["head"]["repo"] = {"full_name": "someone/yc-outreach"}
    lin = m92()
    assert lifecycle_sync(event, lin) == 0
    assert lin.calls == []


def test_opened_alert_ignores_other_pr_event() -> None:
    event = fxj("pr24_opened_event.json")
    pr = dict(event["pull_request"], number=25)
    lin = m92()
    rtl.sync(25, FakeGitHub(pr, []), lin, REPO, event="pull_request", payload=event)
    assert lin.calls == []


def test_lifecycle_title_dashes_removed_and_cut() -> None:
    event = fxj("pr24_opened_event.json")
    event["pull_request"]["title"] = "MARKEYE-92 fast \u2014 clicks \u2013 now\n" + "x" * 300
    lin = m92()
    lifecycle_sync(event, lin)
    first = posted(lin, "MARKEYE-92")[0].splitlines()[0]
    assert "\u2014" not in first
    assert "\u2013" not in first
    title = first.split(": ", 1)[1]
    assert title.startswith("MARKEYE-92 fast - clicks - now x")
    assert len(title) == 120


# Macroscope: verdict and Correctness from the head check runs, blocking count from its comment


def runs(name: str = "macroscope_check_runs_pr24.json") -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = fxj(name)["check_runs"]
    return data


def test_parse_macroscope_checks_pr24() -> None:
    got = rtl.parse_macroscope_checks(runs(), HEAD24)
    assert got == rtl.MacroscopeResult(
        sha=HEAD24, verdict="Needs human approval", correctness="pass", runs=1
    )


def test_parse_macroscope_checks_in_progress_is_none() -> None:
    assert (
        rtl.parse_macroscope_checks(runs("macroscope_check_runs_in_progress.json"), HEAD24) is None
    )
    only_one = [r for r in runs() if r["name"] != rtl.MACROSCOPE_CORRECTNESS]
    assert rtl.parse_macroscope_checks(only_one, HEAD24) is None


def test_parse_macroscope_checks_other_sha_or_app_ignored() -> None:
    spoof = dict(runs()[0], id=999999999999, conclusion="success", app={"slug": "someapp"})
    stale = dict(runs()[1], id=999999999998, conclusion="failure", head_sha="a" * 40)
    got = rtl.parse_macroscope_checks([*runs(), spoof, stale], HEAD24)
    assert got is not None
    assert (got.verdict, got.correctness) == ("Needs human approval", "pass")
    assert rtl.parse_macroscope_checks(runs(), "b" * 40) is None


def test_parse_macroscope_checks_latest_run_wins() -> None:
    newer = dict(runs()[0], id=121137851314 + 10, conclusion="success")
    failed = dict(runs()[1], id=121137852882 + 10, conclusion="failure")
    got = rtl.parse_macroscope_checks([*runs(), newer, failed], HEAD24)
    assert got == rtl.MacroscopeResult(sha=HEAD24, verdict="Approved", correctness="fail", runs=2)


HEAD21 = "ca12aa770971862162a68f447747b6ae37ad47cb"


def test_macroscope_correctness_skipped_is_not_a_fail() -> None:
    # Recorded on PR 21: Correctness is `skipped` when the push has no new code to review.
    got = rtl.parse_macroscope_checks(runs("macroscope_check_runs_pr21.json"), HEAD21)
    assert got == rtl.MacroscopeResult(
        sha=HEAD21, verdict="Approved", correctness="skipped", runs=1
    )
    url = f"https://github.com/{REPO}/pull/21"
    alert = rtl.macroscope_alert(got, 0, 21, url, REPO)
    assert (
        alert.headline
        == "Macroscope on PR #21 (ca12aa7): Approved, Correctness skipped, 0 blocking"
    )


def mac_comment(body: str, id: int, updated: str, login: str = rtl.MACROSCOPE) -> dict[str, Any]:
    return dict(gh_comment(login, body, id), updated_at=updated, created_at="2026-10-25T08:39:00Z")


def test_macroscope_blocking_count() -> None:
    blocking = fx("macroscope_verdict_blocking.md")
    assert rtl.macroscope_blocking([mac_comment(blocking, 1, "2026-10-25T08:39:00Z")]) == 1
    for name in ("macroscope_verdict_needs.md", "macroscope_verdict_approved.md"):
        assert rtl.macroscope_blocking([mac_comment(fx(name), 1, "2026-10-25T08:39:00Z")]) == 0
    assert rtl.macroscope_blocking([]) == 0
    latest_wins = [
        mac_comment(fx("macroscope_verdict_needs.md"), 2, "2026-10-25T09:00:00Z"),
        mac_comment(blocking, 1, "2026-10-25T10:02:00Z"),
    ]
    assert rtl.macroscope_blocking(latest_wins) == 1
    quoted = [
        mac_comment(fx("macroscope_verdict_needs.md"), 1, "2026-10-25T08:39:00Z"),
        mac_comment(
            blocking.replace("- 1 blocking", "- 7 blocking"), 2, "2026-10-25T11:00:00Z", "ada"
        ),
    ]
    assert rtl.macroscope_blocking(quoted) == 0


def mac_sync(
    lin: FakeLinear, check_runs: list[dict[str, Any]], comments: list[dict[str, Any]]
) -> int:
    gh = FakeGitHub(fxj("pr24_opened_event.json")["pull_request"], comments)
    gh.check_runs = check_runs
    return rtl.sync(24, gh, lin, REPO, mention=MENTION)


def test_macroscope_alert_text() -> None:
    lin = m92()
    blocking = fx("macroscope_verdict_blocking.md").replace(" - see", " \u2014 see")
    mac_sync(lin, runs(), [mac_comment(blocking, 1, "2026-10-25T10:02:00Z")])
    [body] = posted(lin, "MARKEYE-92")
    assert body.splitlines() == [
        f"{MENTION} Macroscope on PR #24 (98bbab7): "
        "Needs human approval, Correctness pass, 1 blocking",
        "",
        f"PR: {PR24_URL}",
        f"Reviewed commit: 98bbab7 (https://github.com/{REPO}/commit/{HEAD24})",
        "",
        f"review-to-linear: pr-24 macroscope {HEAD24} r1",
    ]
    assert "\u2014" not in body


def test_macroscope_approved_alert_text() -> None:
    approved = [
        dict(r, conclusion="success") if "Approvability" in r["name"] else r for r in runs()
    ]
    lin = m92()
    mac_sync(lin, approved, [mac_comment(fx("macroscope_verdict_approved.md"), 1, "x")])
    assert posted(lin, "MARKEYE-92")[0].splitlines()[0] == (
        f"{MENTION} Macroscope on PR #24 (98bbab7): Approved, Correctness pass, 0 blocking"
    )


def test_macroscope_in_progress_posts_nothing() -> None:
    lin = m92()
    assert mac_sync(lin, runs("macroscope_check_runs_in_progress.json"), []) == 0
    assert lin.calls == []


def test_macroscope_alert_posted_once_per_sha_and_again_after_rereview() -> None:
    lin = m92()
    mac_sync(lin, runs(), [])
    mac_sync(lin, runs(), [])
    assert len(posted(lin, "MARKEYE-92")) == 1
    rerun = dict(runs()[0], id=121137851314 + 50)
    mac_sync(lin, [*runs(), rerun], [])
    bodies = posted(lin, "MARKEYE-92")
    assert len(bodies) == 2
    assert bodies[1].splitlines()[-1] == f"review-to-linear: pr-24 macroscope {HEAD24} r2"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, 24),
        ({"action": "created"}, None),
        ({"app": {"slug": "someapp"}}, None),
        ({"name": "Alex review"}, None),
        ({"pull_requests": []}, None),
    ],
)
def test_resolve_pr_number_check_run_macroscope(
    change: dict[str, Any], expected: int | None
) -> None:
    event = fxj("check_run_macroscope_event.json")
    if "action" in change:
        event["action"] = change.pop("action")
    event["check_run"].update(change)
    assert rtl.resolve_pr_number("check_run", event, None) == expected


def test_resolve_pr_number_macroscope_comment() -> None:
    payload = {
        "issue": {"number": 24, "pull_request": {"url": "x"}},
        "comment": {"user": {"login": rtl.MACROSCOPE}, "body": "x"},
    }
    assert rtl.resolve_pr_number("issue_comment", payload, None) == 24


def test_github_list_check_runs_paginates() -> None:
    page1 = {"total_count": 101, "check_runs": [dict(runs()[2], id=n) for n in range(100)]}
    page2 = {"total_count": 101, "check_runs": [runs()[0]]}
    pages = [page1, page2]
    requests: list[str] = []

    def opener(req: urllib.request.Request, timeout: float) -> io.BytesIO:
        requests.append(req.full_url)
        page = int(req.full_url.rsplit("page=", 1)[1])
        return io.BytesIO(json.dumps(pages[page - 1]).encode())

    got = rtl.GitHubClient(GH_TOKEN, REPO, opener=opener).list_check_runs(HEAD24)
    assert len(got) == 101
    assert requests[0].startswith(f"{rtl.GITHUB_API}/repos/{REPO}/commits/{HEAD24}/check-runs?")
    assert len(requests) == 2


def test_github_list_check_runs_rejects_bad_sha() -> None:
    with pytest.raises(rtl.GitHubError):
        rtl.GitHubClient(GH_TOKEN, REPO, opener=Net(github={})).list_check_runs("../x")


def test_main_posts_macroscope_alert(env: pytest.MonkeyPatch) -> None:
    env.setenv("LINEAR_BOT_TOKEN", BOT)
    pr = fxj("pr24_opened_event.json")["pull_request"]
    net = Net(
        github={
            f"/repos/{REPO}/pulls/24": pr,
            f"/repos/{REPO}/issues/24/comments": [
                mac_comment(fx("macroscope_verdict_blocking.md"), 7, "2026-10-25T10:02:00Z")
            ],
            f"/repos/{REPO}/commits/{HEAD24}/check-runs": fxj("macroscope_check_runs_pr24.json"),
        }
    )
    assert rtl.main(["--pr", "24"], opener=net) == 0
    [body] = comment_bodies(net)
    assert body.startswith(
        "Macroscope on PR #24 (98bbab7): Needs human approval, Correctness pass, 1 blocking\n"
    )


# Review loop rounds: the hidden <!-- review-loop: {...} --> marker


def loop_comments() -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = fxj("loop_markers_pr24.json")
    return data


def paused_comment() -> dict[str, Any]:
    return gh_comment("niihhhall", fx("loop_marker_paused.md"), 9010, assoc="OWNER")


def test_parse_loop_markers(capsys: pytest.CaptureFixture[str]) -> None:
    got = rtl.parse_loop_markers(loop_comments(), 24)
    assert got == [
        rtl.LoopMarker(pr=24, round=1, max=4, fixed=2, answered=0, state="running", head=HEAD24),
        rtl.LoopMarker(pr=24, round=2, max=4, fixed=1, answered=1, state="running", head=HEAD24),
        rtl.LoopMarker(pr=24, round=3, max=4, fixed=0, answered=0, state="clean", head=HEAD24),
    ]
    out = capsys.readouterr().out
    assert "loop_marker_invalid" in out
    assert "review-loop" not in out.replace("review-to-linear", "")  # no marker body printed


@pytest.mark.parametrize(
    "bad",
    [
        {"round": 0},
        {"round": 5},
        {"max": "4"},
        {"fixed": -1},
        {"answered": True},
        {"state": "done"},
        {"head": "98bbab7"},
        {"head": HEAD24.upper()},
    ],
)
def test_loop_marker_field_rules(bad: dict[str, Any]) -> None:
    data = {
        "pr": 24,
        "round": 1,
        "max": 4,
        "fixed": 0,
        "answered": 0,
        "state": "running",
        "head": HEAD24,
    }
    data.update(bad)
    body = f"<!-- review-loop: {json.dumps(data)} -->"
    assert rtl.parse_loop_markers([gh_comment("x", body, 1, assoc="MEMBER")], 24) == []


@pytest.mark.parametrize("assoc", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_loop_marker_trusted_authors(assoc: str) -> None:
    c = dict(paused_comment(), author_association=assoc)
    assert len(rtl.parse_loop_markers([c], 24)) == 1


def loop_sync(lin: FakeLinear, comments: list[dict[str, Any]]) -> int:
    gh = FakeGitHub(fxj("pr24_opened_event.json")["pull_request"], comments)
    return rtl.sync(24, gh, lin, REPO, mention=MENTION)


def test_loop_alert_texts() -> None:
    lin = m92()
    loop_sync(lin, [*loop_comments(), paused_comment()])
    bodies = [b.splitlines() for b in posted(lin, "MARKEYE-92")]
    assert [b[0] for b in bodies] == [
        f"{MENTION} Review loop round 1 of 4 on PR #24: fixed 2, answered 0",
        f"{MENTION} Review loop round 2 of 4 on PR #24: fixed 1, answered 1",
        f"{MENTION} Review loop clean after 3 rounds",
        f"{MENTION} Review loop paused after 4 rounds, needs you",
    ]
    assert bodies[1][2:4] == [f"PR: {PR24_URL}", "Head: 98bbab7"]
    assert [b[-1] for b in bodies] == [
        f"review-to-linear: pr-24 loop-running {HEAD24} r1",
        f"review-to-linear: pr-24 loop-running {HEAD24} r2",
        f"review-to-linear: pr-24 loop-clean {HEAD24} r3",
        f"review-to-linear: pr-24 loop-paused {HEAD24} r4",
    ]


def test_loop_clean_after_one_round() -> None:
    marker = {
        "pr": 24,
        "round": 1,
        "max": 4,
        "fixed": 0,
        "answered": 0,
        "state": "clean",
        "head": HEAD24,
    }
    c = gh_comment("niihhhall", f"<!-- review-loop: {json.dumps(marker)} -->", 1, "OWNER")
    lin = m92()
    loop_sync(lin, [c])
    assert posted(lin, "MARKEYE-92")[0].splitlines()[0] == (
        f"{MENTION} Review loop clean after 1 round"
    )


def test_loop_alerts_posted_once() -> None:
    lin = m92()
    comments = [*loop_comments(), paused_comment(), paused_comment()]  # a repeated marker too
    loop_sync(lin, comments)
    loop_sync(lin, comments)
    assert len(posted(lin, "MARKEYE-92")) == 4


@pytest.mark.parametrize(
    ("assoc", "body", "expected"),
    [
        ("OWNER", fx("loop_marker_paused.md"), 24),
        ("COLLABORATOR", fx("loop_marker_paused.md"), 24),
        ("NONE", fx("loop_marker_paused.md"), None),
        ("CONTRIBUTOR", fx("loop_marker_paused.md"), None),
        ("OWNER", "Thanks, merging after CI.", None),
    ],
)
def test_resolve_pr_number_loop_marker_comment(assoc: str, body: str, expected: int | None) -> None:
    payload = {
        "issue": {"number": 24, "pull_request": {"url": "x"}},
        "comment": {"user": {"login": "niihhhall"}, "author_association": assoc, "body": body},
    }
    assert rtl.resolve_pr_number("issue_comment", payload, None) == expected


def test_loop_marker_format_documented() -> None:
    doc = rtl.__doc__ or ""
    assert "<!-- review-loop:" in doc
    for field in ('"round"', '"max"', '"fixed"', '"answered"', '"state"', '"head"'):
        assert field in doc


def test_auth_repr_hides_token() -> None:
    auth = rtl.LinearAuth(BOT, bearer=True, mode="bot")
    assert BOT not in repr(auth)
    assert BOT not in str(auth)
    client = rtl.LinearClient(BOT, bearer=True)
    assert BOT not in repr(client)


# A Macroscope check run whose pull_requests list is empty (GitHub fills it at creation
# time, so it can be missing): the PR is found from the check run's head_sha instead.


def _empty_prs_event(tmp_path: Path, env: pytest.MonkeyPatch) -> None:
    event = fxj("check_run_macroscope_event.json")
    event["check_run"]["pull_requests"] = []
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event), encoding="utf-8")
    env.setenv("GITHUB_EVENT_NAME", "check_run")
    env.setenv("GITHUB_EVENT_PATH", str(path))


def _mac_github(pulls: list[dict[str, Any]]) -> dict[str, Any]:
    pr = fxj("pr24_opened_event.json")["pull_request"]
    return {
        f"/repos/{REPO}/commits/{HEAD24}/pulls": pulls,
        f"/repos/{REPO}/pulls/24": pr,
        f"/repos/{REPO}/issues/24/comments": [
            mac_comment(fx("macroscope_verdict_blocking.md"), 7, "2026-10-25T10:02:00Z")
        ],
        f"/repos/{REPO}/commits/{HEAD24}/check-runs": fxj("macroscope_check_runs_pr24.json"),
    }


def test_check_run_with_empty_pull_requests_finds_the_pr_by_head_sha(
    env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env.setenv("LINEAR_BOT_TOKEN", BOT)
    _empty_prs_event(tmp_path, env)
    pr = fxj("pr24_opened_event.json")["pull_request"]
    net = Net(github=_mac_github([dict(pr, state="open")]))
    assert rtl.main([], opener=net) == 0
    [body] = comment_bodies(net)
    assert body.startswith("Macroscope on PR #24 (98bbab7):")


def test_check_run_with_empty_pull_requests_ignores_a_fork_pr(
    env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env.setenv("LINEAR_BOT_TOKEN", BOT)
    _empty_prs_event(tmp_path, env)
    pr = fxj("pr24_opened_event.json")["pull_request"]
    fork = json.loads(json.dumps(pr))
    fork["head"]["repo"]["full_name"] = "someone/fork"
    net = Net(github=_mac_github([dict(fork, state="open")]))
    assert rtl.main([], opener=net) == 0
    assert comment_bodies(net) == []


def test_issue_query_filters_labels_by_name_so_no_page_can_hide_it() -> None:
    """Only the review-low label matters: the issue query asks for it by name, so an issue
    with more labels than one page can never hide it (no pagination needed)."""
    net = Net()
    rtl.LinearClient(BOT, opener=net).get_issue("MARKEYE-92")
    [req] = net.graphql()
    body = json.loads(req.data or b"{}")  # type: ignore[arg-type]
    assert "labels(filter: { name: { eq: $label } }" in body["query"]
    assert body["variables"] == {"id": "MARKEYE-92", "label": rtl.LABEL_NAME}
