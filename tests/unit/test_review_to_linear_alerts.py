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


def test_auth_repr_hides_token() -> None:
    auth = rtl.LinearAuth(BOT, bearer=True, mode="bot")
    assert BOT not in repr(auth)
    assert BOT not in str(auth)
    client = rtl.LinearClient(BOT, bearer=True)
    assert BOT not in repr(client)
