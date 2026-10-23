"""http retry/rate limit, logging, errors, runner, layering rules."""

from __future__ import annotations

import ast
import io
import json
import logging
import random
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from outreach.actions.runner import run_stage
from outreach.domain import RecordKind, Stage, StageResult
from outreach.errors import (
    AuthError,
    CheckpointError,
    ConfigError,
    GuardrailError,
    LLMParseError,
    NotFoundError,
    VendorError,
)
from outreach.log import JsonFormatter, current_context, log_context
from outreach.services.http import RateLimiter, RetryPolicy, send_with_retry
from outreach.services.memory_store import InMemoryStore
from tests.conftest import make_company
from tests.unit.test_airtable import Recorder

SRC = Path(__file__).resolve().parents[2] / "src" / "outreach"


# ---------- http ----------


def _send(
    rec: Recorder, *, idempotent: bool, sleeps: list[float], **policy: float
) -> httpx.Response:
    client = httpx.Client(transport=httpx.MockTransport(rec))
    return send_with_retry(
        client,
        client.build_request("POST" if not idempotent else "GET", "https://api.example.com/x"),
        vendor="t",
        policy=RetryPolicy(jitter=0.0, **policy),  # type: ignore[arg-type]
        idempotent=idempotent,
        sleep=sleeps.append,
        rng=random.Random(1),
    )


def test_backoff_and_retry_after() -> None:
    sleeps: list[float] = []
    rec = Recorder(
        httpx.Response(503),
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.Response(500),
        httpx.Response(200),
    )
    assert _send(rec, idempotent=True, sleeps=sleeps).status_code == 200
    assert sleeps == [1.0, 7.0, 4.0]


def test_backoff_cap_and_jitter() -> None:
    p = RetryPolicy(base=1.0, factor=2.0, cap=30.0, jitter=0.2)
    rng = random.Random(3)
    for attempt in range(8):
        d = p.backoff(attempt, rng)
        assert d <= 36.0
    assert RetryPolicy(jitter=0.0).backoff(10, rng) == 30.0


def test_post_retried_on_connect_error_only() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def read_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    sleeps: list[float] = []
    assert (
        _send(Recorder(boom, httpx.Response(201)), idempotent=False, sleeps=sleeps).status_code
        == 201
    )
    with pytest.raises(VendorError) as info:
        _send(Recorder(read_fail), idempotent=False, sleeps=sleeps)
    assert info.value.retryable is False
    assert _send(Recorder(httpx.Response(500)), idempotent=False, sleeps=sleeps).status_code == 500


def test_retries_exhausted() -> None:
    rec = Recorder(*[httpx.Response(503) for _ in range(4)])
    with pytest.raises(VendorError) as info:
        _send(rec, idempotent=True, sleeps=[])
    assert info.value.retryable is True
    assert info.value.status == 503
    assert len(rec.requests) == 4


def test_rate_limiter_spacing() -> None:
    t = [0.0]
    sleeps: list[float] = []

    def sleep(s: float) -> None:
        sleeps.append(s)
        t[0] += s

    lim = RateLimiter(rate=5.0, clock=lambda: t[0], sleep=sleep)
    for _ in range(3):
        lim.acquire()
    assert sleeps == pytest.approx([0.2, 0.2])


# ---------- logging ----------


def _capture() -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("outreach.test." + str(id(stream)))
    logger.handlers[:] = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger, stream


def test_json_log_shape_and_context() -> None:
    logger, stream = _capture()
    with log_context(company_id="recC", stage="intake"):
        with log_context(founder_id="recF", stage="research"):
            logger.info("inner", extra={"api_key": "secret-value", "attempt": 2})
        logger.info("outer")
    logger.info("bare")
    lines = [json.loads(x) for x in stream.getvalue().splitlines()]
    assert lines[0]["msg"] == "inner"
    assert lines[0]["stage"] == "research"
    assert lines[0]["founder_id"] == "recF"
    assert lines[0]["company_id"] == "recC"
    assert lines[0]["api_key"] == "[redacted]"
    assert lines[0]["attempt"] == 2
    assert lines[1]["stage"] == "intake"
    assert lines[1]["founder_id"] is None
    assert {"ts", "level", "logger", "workflow_id"} <= lines[2].keys()
    assert lines[2]["company_id"] is None


def test_setup_logging_stdout_stream(capsys: pytest.CaptureFixture[str]) -> None:
    """T16: the Render worker logs JSON to stdout; secrets stay redacted."""
    from outreach.log import setup_logging

    try:
        setup_logging(stream="stdout")
        logging.getLogger("outreach.test.stdout").info("hello", extra={"api_key": "x-secret"})
        out, err = capsys.readouterr()
    finally:
        setup_logging()
    (line,) = [json.loads(x) for x in out.splitlines()]
    assert line["msg"] == "hello"
    assert line["api_key"] == "[redacted]"
    assert "x-secret" not in out
    assert err == ""


def test_log_context_is_thread_local() -> None:
    seen: list[str | None] = []
    with log_context(company_id="recMain"):
        t = threading.Thread(target=lambda: seen.append(current_context()["company_id"]))
        t.start()
        t.join()
    assert seen == [None]


def test_log_context_rejects_unknown() -> None:
    with pytest.raises(ValueError, match="unknown"), log_context(email="x"):
        pass


# ---------- errors ----------


def test_retryable_flags() -> None:
    for exc in (
        ConfigError("x"),
        AuthError("x"),
        CheckpointError("x"),
        NotFoundError("x"),
        GuardrailError(["a"]),
        LLMParseError("r", "m", [], ""),
    ):
        assert exc.retryable is False
    assert VendorError("v", 503, "x", retryable=True).retryable is True
    assert GuardrailError(["a", "b"]).reasons == ("a", "b")


# ---------- runner ----------


def test_runner_skip_mark_and_failure() -> None:
    store = InMemoryStore()
    c = store.create_company(make_company())
    assert c.id is not None
    calls: list[int] = []

    def ok() -> StageResult:
        calls.append(1)
        return StageResult(ok=True, cost=0.01)

    assert run_stage(store, RecordKind.COMPANY, c.id, Stage.INTAKE, ok).ok
    assert store.get_stage(RecordKind.COMPANY, c.id) is Stage.INTAKE
    skipped = run_stage(store, RecordKind.COMPANY, c.id, Stage.INTAKE, ok)
    assert skipped.data == {"skipped": True}
    assert calls == [1]

    failed = run_stage(
        store, RecordKind.COMPANY, c.id, Stage.RESEARCH, lambda: StageResult(ok=False, error="x")
    )
    assert not failed.ok
    assert store.get_stage(RecordKind.COMPANY, c.id) is Stage.INTAKE

    def raises() -> StageResult:
        raise AuthError("bad key")

    with pytest.raises(AuthError):
        run_stage(store, RecordKind.COMPANY, c.id, Stage.RESEARCH, raises)
    with pytest.raises(ValueError, match="belongs to"):
        run_stage(store, RecordKind.FOUNDER, c.id, Stage.INTAKE, ok)


# ---------- layering ----------


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_file_state_store_roundtrip(tmp_path: Path) -> None:
    from outreach.services.statefile import FileStateStore

    state = FileStateStore(tmp_path / "state")
    assert state.get("inbox_cursor") is None  # missing key, no directory yet
    state.put("inbox_cursor", '{"v": 1}')
    state.put("inbox_cursor", '{"v": 2}')
    assert state.get("inbox_cursor") == '{"v": 2}'
    assert FileStateStore(tmp_path / "state").get("inbox_cursor") == '{"v": 2}'  # durable
    for bad in ("../x", "Inbox", "", "a" * 65):
        with pytest.raises(ValueError, match="bad state key"):
            state.put(bad, "x")
    assert sorted(p.name for p in (tmp_path / "state").iterdir()) == ["inbox_cursor.json"]


def test_file_state_store_concurrent_writers_do_not_clobber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from outreach.errors import StateError
    from outreach.services import statefile

    state = statefile.FileStateStore(tmp_path / "state")
    real_replace = os.replace
    nested: list[str] = []

    def interleaved(src: Any, dst: Any) -> None:
        # Writer B runs its whole put() between writer A's temp write and A's replace.
        if not nested:
            nested.append("b")
            state.put("inbox_cursor", '{"writer": "b"}')
        real_replace(src, dst)

    monkeypatch.setattr(statefile.os, "replace", interleaved)
    state.put("inbox_cursor", '{"writer": "a"}')  # must not raise or write B's bytes as A's
    assert state.get("inbox_cursor") == '{"writer": "a"}'  # last replace wins, whole file
    assert sorted(p.name for p in (tmp_path / "state").iterdir()) == ["inbox_cursor.json"]

    def broken(src: Any, dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(statefile.os, "replace", broken)
    with pytest.raises(StateError):
        state.put("inbox_cursor", '{"writer": "c"}')
    assert state.get("inbox_cursor") == '{"writer": "a"}'
    assert sorted(p.name for p in (tmp_path / "state").iterdir()) == ["inbox_cursor.json"]


@pytest.mark.parametrize("layer", ["domain", "actions", "adapters"])
def test_layers_never_import_vendor_clients(layer: str) -> None:
    for path in (SRC / layer).rglob("*.py"):
        for name in _imports(path):
            assert not name.startswith(("httpx", "outreach.services", "openai")), (path, name)


def test_domain_imports_only_stdlib_pydantic_domain() -> None:
    import sys

    for path in (SRC / "domain").rglob("*.py"):
        for name in _imports(path):
            top = name.split(".")[0]
            ok = (
                top in sys.stdlib_module_names
                or top == "pydantic"
                or name.startswith("outreach.domain")
                or name == "__future__"
            )
            assert ok, (path, name)


def test_workflows_import_only_stdlib_temporalio_contract() -> None:
    """Keeps config, env, httpx, services, actions and adapters out of the workflow sandbox."""
    import sys

    paths = list((SRC / "workflows").rglob("*.py"))
    assert {p.name for p in paths} >= {"contract.py", "founder_sequence.py", "daily_batch.py"}
    for path in paths:
        for name in _imports(path):
            top = name.split(".")[0]
            ok = (
                top in sys.stdlib_module_names
                or top == "temporalio"
                or name.startswith("outreach.workflows")
                or name == "__future__"
            )
            assert ok, (path, name)


def test_daily_budget_objects_on_one_file_keep_every_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (Greptile P1): parallel activities build separate DailyBudget objects for the
    same file. Writer B starts while writer A sits between its temp write and os.replace;
    neither may lose the other's spend or remove the other's temp file."""
    import os
    from zoneinfo import ZoneInfo

    from outreach.services import budget

    tz = ZoneInfo("Asia/Kolkata")
    a = budget.DailyBudget("reoon_checks", 100, tz=tz, directory=tmp_path)
    b = budget.DailyBudget("reoon_checks", 100, tz=tz, directory=tmp_path)
    real_replace = os.replace
    errors: list[BaseException] = []

    def run_b() -> None:
        try:
            b.consume(2)
        except BaseException as exc:  # surfaced by the assert below
            errors.append(exc)

    thread_b = threading.Thread(target=run_b)

    def interleaved(src: Any, dst: Any) -> None:
        if not thread_b.is_alive() and thread_b.ident is None:
            thread_b.start()
            thread_b.join(timeout=0.5)  # B finishes here unless it waits for A's lock
        real_replace(src, dst)

    monkeypatch.setattr(budget.os, "replace", interleaved)
    a.consume(1)
    thread_b.join(timeout=5)
    assert errors == []
    assert a.used() == b.used() == 3
    assert sorted(p.name for p in tmp_path.iterdir()) == ["reoon_checks.json"]


def test_ci_cancels_superseded_runs_and_has_a_timeout() -> None:
    """Review (Alex P2 x2): concurrency group with cancel-in-progress, and a job timeout."""
    import yaml

    ci = yaml.safe_load((SRC.parents[1] / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    conc = ci["concurrency"]
    assert "github.ref" in conc["group"]
    assert "cancel-in-progress" in conc
    assert 0 < int(ci["jobs"]["test"]["timeout-minutes"]) <= 30


def test_file_state_store_corrupt_utf8_raises_state_error(tmp_path: Path) -> None:
    from outreach.errors import StateError
    from outreach.services.statefile import FileStateStore

    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "inbox_cursor.json").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(StateError, match="UnicodeDecodeError"):
        FileStateStore(tmp_path / "state").get("inbox_cursor")


def test_run_lock_does_not_remove_a_newer_runs_lock(tmp_path: Path) -> None:
    # Operator deletes a stale lock while run A is still alive; run B takes the lock.
    # When A exits it must leave B's lock in place, or a third run could start.
    from outreach.errors import LockHeldError
    from outreach.services.lockfile import FileRunLock

    lock = FileRunLock(tmp_path)
    path = tmp_path / "send.lock"
    with lock.hold("send"):
        path.unlink()
        path.write_text("pid=999 started=x token=run-b\n", encoding="utf-8")
    assert path.read_text(encoding="utf-8") == "pid=999 started=x token=run-b\n"
    with pytest.raises(LockHeldError), lock.hold("send"):
        pass
    path.unlink()
    with lock.hold("send"):
        assert path.exists()
    assert not path.exists()  # own lock still removed on exit


def test_run_lock_non_utf8_existing_lock_raises_lock_held(tmp_path: Path) -> None:
    from outreach.errors import LockHeldError
    from outreach.services.lockfile import FileRunLock

    (tmp_path / "send.lock").write_bytes(b"\xff\xfe\x00junk")
    with pytest.raises(LockHeldError, match="unknown"), FileRunLock(tmp_path).hold("send"):
        pass


@pytest.mark.parametrize("short", [False, True])
def test_run_lock_failed_write_leaves_no_stale_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short: bool
) -> None:
    from outreach.services import lockfile

    def bad_write(_fd: int, data: bytes) -> int:
        if short:
            return len(data) - 1
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(lockfile.os, "write", bad_write)
    with (
        pytest.raises(OSError, match=r"short write|No space left"),
        lockfile.FileRunLock(tmp_path).hold("send"),
    ):
        pass
    assert not (tmp_path / "send.lock").exists()


def test_file_state_store_closes_fd_when_fdopen_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from outreach.errors import StateError
    from outreach.services import statefile

    closed: list[int] = []
    real_close = os.close

    def bad_fdopen(*_a: Any, **_k: Any) -> Any:
        raise OSError(24, "Too many open files")

    def track_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(statefile.os, "fdopen", bad_fdopen)
    monkeypatch.setattr(statefile.os, "close", track_close)
    with pytest.raises(StateError, match="OSError"):
        statefile.FileStateStore(tmp_path / "state").put("inbox_cursor", "{}")
    assert len(closed) == 1  # the mkstemp descriptor is not leaked
    assert list((tmp_path / "state").iterdir()) == []  # temp file removed too
