"""App factory: healthz, no docs, fail fast on secrets, size limits, safe errors and logs."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from outreach.config import load_config
from outreach.errors import ConfigError
from outreach.log import JsonFormatter
from outreach.web import agentmail, contextdev, create_app, slack
from outreach.web.deps import WebDeps
from tests.conftest import REPO_CONFIG
from tests.unit.test_track import setup
from tests.unit.test_web_agentmail import post, received
from tests.unit.web_helpers import SECRET_VALUES, Web, web_env


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.setFormatter(JsonFormatter())
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Web:
    store, _ = setup()
    return Web(load_config(REPO_CONFIG), web_env(monkeypatch), store=store)


def test_healthz_is_open_and_minimal(web: Web) -> None:
    resp = web.client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert resp.content == b'{"ok":true}'


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_no_api_docs(web: Web, path: str) -> None:
    assert web.client.get(path).status_code == 404


@pytest.mark.parametrize("name", ["DASHBOARD_PASSWORD", "DASHBOARD_USER", "SLACK_SIGNING_SECRET",
                                  "AGENTMAIL_WEBHOOK_SECRET", "WEBHOOK_SECRET",
                                  "TEMPORAL_API_KEY"])  # fmt: skip
def test_refuses_to_start_without_secrets(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    env = web_env(monkeypatch, **{name: None})
    with pytest.raises(ConfigError, match=name):
        create_app(load_config(REPO_CONFIG), env)


def test_airtable_store_needs_its_env(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config(REPO_CONFIG)
    assert cfg.settings.providers.store == "airtable"
    with pytest.raises(ConfigError, match="AIRTABLE_TOKEN"):
        create_app(cfg, web_env(monkeypatch))


@pytest.mark.parametrize(("route", "limit"), [("/webhooks/agentmail", 262_144),
                                              ("/webhooks/slack", 65_536),
                                              ("/webhooks/contextdev", 65_536)])  # fmt: skip
def test_declared_body_over_limit_is_413_before_verification(
    web: Web, monkeypatch: pytest.MonkeyPatch, route: str, limit: int
) -> None:
    called: list[str] = []
    for module, name in ((agentmail, "verify_svix"), (slack, "verify_slack"),
                         (contextdev, "verify_context")):  # fmt: skip
        monkeypatch.setattr(module, name, lambda *_a, _n=name: called.append(_n) or False)
    resp = web.client.post(route, content=b"x" * (limit + 1))
    assert (resp.status_code, resp.json()) == (413, {"ok": False})
    assert called == []


def test_streamed_body_over_limit_is_413(web: Web) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(5):
            yield b"x" * 20_000

    resp = web.client.post("/webhooks/slack", content=chunks())  # chunked: no Content-Length
    assert resp.status_code == 413


def test_unhandled_error_is_500_without_detail(web: Web, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self: WebDeps) -> float:
        raise RuntimeError("detail that must not leak")

    monkeypatch.setattr(WebDeps, "unix", boom)
    resp = web.client.post("/webhooks/slack", content=b"x")
    assert (resp.status_code, resp.json()) == (500, {"ok": False})
    assert "leak" not in resp.text


def test_logs_are_json_with_context_and_no_secrets_or_text(
    web: Web, caplog: pytest.LogCaptureFixture
) -> None:
    reply_text = "unsubscribe me, my phone is 555-0100"
    handler = _Lines()  # formats at emit time, like the real stdout handler
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with caplog.at_level(logging.DEBUG):
            assert post(web, received(text=reply_text)).status_code == 200
            web.client.get("/dashboard")
    finally:
        root.removeHandler(handler)
    lines = [json.loads(x) for x in handler.lines]
    triaged = next(x for x in lines if x["msg"] == "webhook_triaged")
    company = web.store.list_companies()[0].id
    assert triaged["company_id"] == company
    assert triaged["workflow_id"] == f"founder-sequence-{company}"
    assert triaged["reply_class"] == "unsubscribe"
    assert all({"workflow_id", "company_id"} <= x.keys() for x in lines)
    text = "\n".join(handler.lines)
    assert "555-0100" not in text
    assert "ada0@example.com" not in text
    assert not any(v in text for v in SECRET_VALUES)
    request_line = next(x for x in lines if x["msg"] == "request")
    assert request_line["route"] == "/webhooks/agentmail"


def test_test_client_raises_nothing_on_unknown_route(web: Web) -> None:
    client = TestClient(web.app, raise_server_exceptions=False)
    assert client.get("/nope").status_code == 404


def test_shutdown_closes_the_slack_views_client(web: Web) -> None:
    assert web.slack_views.closed is False
    with TestClient(web.app):
        assert web.slack_views.closed is False
    assert web.slack_views.closed is True


def test_shutdown_closes_the_slack_client_even_when_the_drain_fails(
    web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    deps: WebDeps = web.app.state.deps

    async def broken_drain(timeout: float | None = None) -> None:
        raise RuntimeError("drain broke")

    monkeypatch.setattr(deps.tasks, "drain", broken_drain)
    with pytest.raises(RuntimeError), TestClient(web.app):
        pass
    assert web.slack_views.closed is True
