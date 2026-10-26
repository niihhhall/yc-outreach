"""App factory for the webhooks + dashboard service (`outreach web`, docs/web.md).

create_app reads every secret first and raises ConfigError (names only) when one is missing
or malformed, so the service refuses to start without them. Routes reach their
dependencies through app.state.deps (tests inject fakes). The request log carries method,
route, status and duration only: never headers, query strings or bodies. Any unhandled
error is answered 500 `{"ok": false}` with only its type logged.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, Request
from starlette.responses import JSONResponse, Response

from outreach.actions.track import Tracker
from outreach.adapters.crm import CRM
from outreach.adapters.judge import ReplyClassifier
from outreach.adapters.mailer import InboxReader, Notifier
from outreach.adapters.state import StateStore
from outreach.adapters.store import Store
from outreach.config import AppConfig, EnvSettings, load_config
from outreach.sandbox.policy import sandbox_target
from outreach.services import factory
from outreach.web import agentmail, contextdev, dashboard, slack
from outreach.web.body import PayloadTooLargeError
from outreach.web.dedupe import ProcessedEvents
from outreach.web.deps import WebDeps
from outreach.web.responses import reply
from outreach.web.settings import WebSettings
from outreach.web.signals import Signaler, TemporalSignaler
from outreach.web.slack_api import HttpxSlackViews, SlackViews
from outreach.web.slack_update import SlackUpdate, post_to_response_url
from outreach.workers.client import TemporalSettings

log = logging.getLogger(__name__)

WEBHOOK_ALERT_CLASSES = ("human",)
SHUTDOWN_WAIT = 15.0  # seconds the shutdown waits for pending review tasks (a Reject can take ~8)


def _now() -> datetime:
    return datetime.now(UTC)


def _views(settings: WebSettings) -> SlackViews | None:
    token = settings.slack_bot_token
    return HttpxSlackViews(token.get_secret_value()) if token else None


def create_app(
    cfg: AppConfig | None = None,
    env: EnvSettings | None = None,
    *,
    store: Store | None = None,
    signaler: Signaler | None = None,
    inbox: InboxReader | None = None,
    state: StateStore | None = None,
    now: Callable[[], datetime] | None = None,
    classifier: ReplyClassifier | None = None,
    notifier: Notifier | None = None,
    slack_update: SlackUpdate | None = None,
    slack_views: SlackViews | None = None,
    crm: CRM | None = None,
) -> FastAPI:
    env = env or EnvSettings()
    cfg = cfg or load_config(env.OUTREACH_CONFIG_DIR)
    sandbox = sandbox_target(env) is not None  # ConfigError: refuse to start
    settings = WebSettings.from_env(env)  # ConfigError: refuse to start
    temporal = TemporalSettings.from_env(env)
    store = store or factory.build_store(cfg, env)
    inbox = inbox or factory.build_inbox(env)
    state = state or factory.build_state_store()
    signaler = signaler or TemporalSignaler(temporal)
    clock = now or _now
    classifier = classifier or factory.build_reply_classifier(cfg, env)  # None: rules only
    notifier = notifier or factory.build_notifier(env)
    # Only `human` alerts here: founder_sequence already alerts on interested and referral.
    tracker = Tracker(store, inbox, cfg.guardrails, sender_address=settings.inbox, now=clock,
                      classifier=classifier, min_confidence=cfg.settings.jev.reply_min_confidence,
                      notifier=notifier, alert_classes=WEBHOOK_ALERT_CLASSES,
                      crm=crm or factory.build_crm(cfg, env))  # fmt: skip

    def unix() -> float:
        return clock().timestamp()

    deps = WebDeps(
        settings=settings, cfg=cfg, store=store, inbox=inbox, signaler=signaler, state=state,
        now=clock,
        tracker=tracker,
        dedupe_agentmail=ProcessedEvents(state, "webhook_dedupe_agentmail", unix),
        dedupe_contextdev=ProcessedEvents(state, "webhook_dedupe_contextdev", unix),
        slack_update=slack_update or post_to_response_url,
        slack_views=slack_views or _views(settings),
    )  # fmt: skip

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        try:
            await deps.tasks.drain(timeout=SHUTDOWN_WAIT)  # answered clicks finish first
        finally:  # a failing drain never leaks the Slack connection pool
            if deps.slack_views is not None:
                await deps.slack_views.aclose()

    app = FastAPI(title="outreach", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)  # fmt: skip
    app.state.deps = deps

    @app.middleware("http")
    async def request_log(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception as exc:  # never a traceback with request data, never detail
            log.error("request_failed", extra={"error": type(exc).__name__})
            response = reply(500)
        route = request.scope.get("route")
        log.info("request", extra={
            "method": request.method,
            "route": getattr(route, "path", "unmatched"),
            "status": response.status_code,
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
        })  # fmt: skip
        return response

    @app.exception_handler(PayloadTooLargeError)
    async def too_large(_request: Request, _exc: PayloadTooLargeError) -> JSONResponse:
        log.warning("request_too_large")
        return reply(413)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"ok": True})

    for router in (agentmail.router, slack.router, contextdev.router, dashboard.router):
        app.include_router(router)
    log.info("web_started", extra={"sandbox": sandbox})
    return app
