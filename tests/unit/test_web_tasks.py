"""Background task registry and app shutdown (MARKEYE-92 slice B2)."""

from __future__ import annotations

import asyncio
import logging

import pytest

from outreach.config import AppConfig, EnvSettings, load_config
from outreach.web.deps import TaskRegistry
from tests.conftest import REPO_CONFIG
from tests.unit.web_helpers import Web, web_env

pytestmark = pytest.mark.asyncio


async def test_spawned_task_is_kept_until_it_finishes() -> None:
    tasks = TaskRegistry()
    gate = asyncio.Event()
    done: list[int] = []

    async def work() -> None:
        await gate.wait()
        done.append(1)

    tasks.spawn(work())
    assert tasks.pending == 1  # referenced, so it cannot be garbage collected
    gate.set()
    await tasks.drain()
    assert (done, tasks.pending) == ([1], 0)


async def test_task_exception_is_logged_with_its_type_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tasks = TaskRegistry()

    async def boom() -> None:
        raise RuntimeError("secret draft text")

    with caplog.at_level(logging.ERROR):
        tasks.spawn(boom())
        await tasks.drain()
    assert "review_task_failed" in caplog.text
    assert [r.__dict__.get("error") for r in caplog.records] == ["RuntimeError"]
    assert "secret draft text" not in caplog.text
    assert tasks.pending == 0


async def test_drain_with_timeout_cancels_what_is_left() -> None:
    tasks = TaskRegistry()

    async def forever() -> None:
        await asyncio.sleep(3600)

    tasks.spawn(forever())
    await tasks.drain(timeout=0.05)
    assert tasks.pending == 0


async def test_shutdown_waits_for_pending_tasks_and_closes_the_slack_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg: AppConfig = load_config(REPO_CONFIG)
    env: EnvSettings = web_env(monkeypatch)
    web = Web(cfg, env)
    deps = web.app.state.deps
    finished: list[str] = []
    gate = asyncio.Event()

    async def slow() -> None:
        await gate.wait()
        finished.append("done")
        assert web.slack_views.closed is False  # the client closes after the tasks

    async with web.app.router.lifespan_context(web.app):
        deps.tasks.spawn(slow())
        asyncio.get_running_loop().call_later(0.05, gate.set)
    assert finished == ["done"]
    assert web.slack_views.closed is True


async def test_drain_waits_for_tasks_that_finish_inside_the_window() -> None:
    tasks = TaskRegistry()
    done: list[str] = []

    async def quick() -> None:
        await asyncio.sleep(0.05)
        done.append("quick")

    tasks.spawn(quick())
    await tasks.drain(timeout=2.0)
    assert done == ["quick"]


async def test_drain_cancels_a_slow_task_and_waits_for_its_cleanup() -> None:
    tasks = TaskRegistry()
    cleaned: list[str] = []

    async def slow() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)  # best-effort restore
            cleaned.append("restored")
            raise

    tasks.spawn(slow())
    await tasks.drain(timeout=0.05)
    assert cleaned == ["restored"]
    assert tasks.pending == 0


def test_shutdown_wait_is_bounded_but_long_enough_for_a_reject() -> None:
    from outreach.web.app import SHUTDOWN_WAIT

    assert 10.0 <= SHUTDOWN_WAIT <= 30.0
