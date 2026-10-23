"""Graceful worker shutdown on SIGTERM / SIGINT (Render sends SIGTERM on deploy and stop).
Plain asyncio with a fake worker: no Temporal server needed."""

from __future__ import annotations

import asyncio
import logging
import signal
from typing import Any

import pytest

from outreach.config import EnvSettings, load_config
from outreach.workers import worker as worker_mod
from outreach.workers.worker import (
    GRACEFUL_SHUTDOWN,
    build_worker,
    run_worker,
    serve,
    shutdown_signals,
)
from outreach.workflows.contract import ACTIVITY_TIMEOUT
from tests.conftest import REPO_CONFIG

FAKE_KEY = "tmprl-fake-key"


class FakeWorker:
    def __init__(self, fail: BaseException | None = None) -> None:
        self.fail = fail
        self.shutdown_calls = 0
        self.finished = False
        self._done = asyncio.Event()

    async def run(self) -> None:
        if self.fail is not None:
            raise self.fail
        await self._done.wait()
        self.finished = True

    async def shutdown(self) -> None:
        self.shutdown_calls += 1
        self._done.set()


def test_serve_calls_shutdown_once_on_stop() -> None:
    async def main() -> FakeWorker:
        fake, stop = FakeWorker(), asyncio.Event()
        stop.set()
        await serve(fake, stop)
        return fake

    fake = asyncio.run(main())
    assert fake.shutdown_calls == 1
    assert fake.finished


def test_serve_reraises_fatal_worker_error() -> None:
    async def main() -> set[asyncio.Task[Any]]:
        with pytest.raises(RuntimeError, match="fatal"):
            await serve(FakeWorker(fail=RuntimeError("fatal")), asyncio.Event())
        await asyncio.sleep(0)
        return {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}

    assert asyncio.run(main()) == set()


class SlowCancelWorker(FakeWorker):
    """run() needs a few loop turns to unwind after cancellation (like worker.run())."""

    def __init__(self) -> None:
        super().__init__()
        self.unwound = False

    async def run(self) -> None:
        try:
            await self._done.wait()
        except asyncio.CancelledError:
            for _ in range(5):  # more loop turns than serve's own cleanup takes
                await asyncio.sleep(0)
            self.unwound = True
            raise


def test_serve_awaits_cancelled_run_task() -> None:
    """Cancelling serve() must consume the run task's cancellation before re-raising."""

    async def main() -> tuple[SlowCancelWorker, set[asyncio.Task[Any]]]:
        fake = SlowCancelWorker()
        task = asyncio.ensure_future(serve(fake, asyncio.Event()))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert fake.unwound  # checked before any extra loop turn
        pending = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
        return fake, pending

    fake, pending = asyncio.run(main())
    assert fake.unwound
    assert pending == set()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_sigterm_sets_stop_event_and_restores_handler(sig: signal.Signals) -> None:
    before = signal.getsignal(sig)

    async def main() -> list[str]:
        stop = asyncio.Event()
        with shutdown_signals(stop, asyncio.get_running_loop()) as received:
            signal.raise_signal(sig)
            await asyncio.wait_for(stop.wait(), 1)
        return received

    assert asyncio.run(main()) == [sig.name]
    assert signal.getsignal(sig) == before


def test_run_worker_stops_on_sigterm(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeWorker()
    monkeypatch.setattr(worker_mod, "build_worker", lambda *_a, **_k: fake)

    class Client:
        namespace = "ns.acct"

    async def main() -> None:
        task = asyncio.ensure_future(
            run_worker(Client(), "pipeline", load_config(REPO_CONFIG), EnvSettings())  # type: ignore[arg-type]
        )
        while not any(r.getMessage() == "worker_started" for r in caplog.records):
            await asyncio.sleep(0.01)
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(task, 5)

    with caplog.at_level(logging.INFO, logger="outreach.workers.worker"):
        asyncio.run(main())
    records = [r for r in caplog.records if r.name == "outreach.workers.worker"]
    assert [r.getMessage() for r in records] == [
        "worker_started",
        "worker_stopping",
        "worker_stopped",
    ]
    stopping = records[1]
    assert getattr(stopping, "signal", None) == "SIGTERM"
    assert fake.shutdown_calls == 1
    assert all(FAKE_KEY not in str(r.__dict__) for r in caplog.records)


def test_build_worker_sets_graceful_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(worker_mod, "Worker", lambda *_a, **k: calls.append(k))

    class Acts:
        def all(self) -> list[Any]:
            return []

    cfg = load_config(REPO_CONFIG)
    for queue in ("pipeline", "social"):
        build_worker(object(), queue, cfg, EnvSettings(), executor=object(), pipeline=Acts())  # type: ignore[arg-type]
    assert GRACEFUL_SHUTDOWN == ACTIVITY_TIMEOUT
    assert [c["graceful_shutdown_timeout"] for c in calls] == [GRACEFUL_SHUTDOWN] * 2
