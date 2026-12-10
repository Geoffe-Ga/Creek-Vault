"""A managed vault exits by itself when it is idle (#2204).

Every test runs on an injected clock and an injected watchdog sleep, so no test
waits on wall time: the clock advances exactly as far as the watchdog asks it
to, and a check that would have happened fifteen minutes from now happens on
the next loop turn.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from typing import TYPE_CHECKING

import pytest
from starlette.testclient import TestClient

from creek_mcp.httpapi.idle_exit import (
    IDLE_CHECK_SECONDS,
    IDLE_EXIT_LOGGER_NAME,
    IDLE_EXIT_SECONDS,
    IdleMonitor,
    RequestActivity,
    build_idle_server,
    serve_and_watch,
    watch_for_idle,
)
from creek_mcp.httpapi.job_runtime import JobRuntime
from tests.v1_api_support import build_app, headers, seed_vault

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from starlette.types import Message, Receive, Scope, Send

_WINDOWS_A_PACED_JOB_OUTLIVES = 4
"""How many whole idle windows the paced job runs past with no request."""


class _Clock:
    """A monotonic clock that moves only when a test moves it."""

    def __init__(self, start: float = 1_000.0) -> None:
        """Start the clock at *start* seconds."""
        self.now = start

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the clock forward by *seconds*."""
        self.now += seconds


class _FakeServer:
    """Stands in for ``uvicorn.Server``: serves until ``should_exit`` is set."""

    def __init__(self) -> None:
        """Start serving, with no exit requested."""
        self.should_exit = False

    async def serve(self) -> None:
        """Yield to the loop until an exit is requested."""
        while not self.should_exit:
            await asyncio.sleep(0)


def _clocked_sleep(
    clock: _Clock, on_check: Callable[[], None] | None = None
) -> Callable[[float], Awaitable[None]]:
    """Return a watchdog sleep that advances *clock* instead of waiting.

    Args:
        clock: The clock to advance by each requested interval.
        on_check: Called after each advance, before the watchdog checks.

    Returns:
        An awaitable sleep.
    """

    async def sleep(seconds: float) -> None:
        clock.advance(seconds)
        if on_check is not None:
            on_check()
        await asyncio.sleep(0)

    return sleep


async def _idle_app(scope: Scope, receive: Receive, send: Send) -> None:
    """Answer any request with an empty ``204``."""
    del scope, receive
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def _monitor(
    clock: _Clock, jobs: JobRuntime | None = None
) -> tuple[IdleMonitor, RequestActivity, JobRuntime]:
    """Return a monitor over a fresh activity counter and job runtime."""
    runtime = JobRuntime() if jobs is None else jobs
    activity = RequestActivity(_idle_app, clock=clock)
    return IdleMonitor(activity, runtime, clock=clock), activity, runtime


def test_the_idle_window_is_five_minutes_and_checked_every_fifteen_seconds() -> None:
    """The defaults the issue names are the published constants."""
    assert IDLE_EXIT_SECONDS == 300.0
    assert IDLE_CHECK_SECONDS == 15.0


@pytest.mark.parametrize(
    ("elapsed", "idle"),
    [(0.0, False), (IDLE_EXIT_SECONDS - 1, False), (IDLE_EXIT_SECONDS, True)],
)
def test_a_fresh_process_is_idle_only_after_the_window_since_it_started(
    elapsed: float, idle: bool
) -> None:
    """With nothing ever received, the window runs from process start."""
    clock = _Clock()
    monitor, _activity, _jobs = _monitor(clock)

    clock.advance(elapsed)

    assert (monitor.idle_for() is not None) is idle


def test_idle_for_reports_the_seconds_since_the_last_activity() -> None:
    """The reported duration is measured from the latest activity."""
    clock = _Clock()
    monitor, _activity, _jobs = _monitor(clock)

    clock.advance(IDLE_EXIT_SECONDS + 42)

    assert monitor.idle_for() == IDLE_EXIT_SECONDS + 42


def test_a_finished_request_restarts_the_window() -> None:
    """A request finishing at t restarts the window at t, not at start."""
    clock = _Clock()
    monitor, activity, _jobs = _monitor(clock)
    clock.advance(IDLE_EXIT_SECONDS - 10)

    TestClient(activity).get("/anything")
    clock.advance(IDLE_EXIT_SECONDS - 1)
    still_quiet = monitor.idle_for()
    clock.advance(1)

    assert still_quiet is None
    assert monitor.idle_for() == IDLE_EXIT_SECONDS


def test_a_request_in_flight_keeps_the_process_up_however_long_it_lasts() -> None:
    """A long-lived stream, such as ``/mcp``, is activity for its whole life."""
    clock = _Clock()
    observed: list[float | None] = []

    async def stream(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive
        clock.advance(IDLE_EXIT_SECONDS * _WINDOWS_A_PACED_JOB_OUTLIVES)
        observed.append(monitor.idle_for())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"done"})

    activity = RequestActivity(stream, clock=clock)
    monitor = IdleMonitor(activity, JobRuntime(), clock=clock)

    response = TestClient(activity).get("/mcp")

    assert response.text == "done"
    assert observed == [None]
    assert activity.in_flight == 0


def test_a_failing_request_still_leaves_the_in_flight_count() -> None:
    """An application fault cannot strand the counter above zero."""
    clock = _Clock()

    async def broken(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        raise RuntimeError

    activity = RequestActivity(broken, clock=clock)

    with pytest.raises(RuntimeError):
        TestClient(activity).get("/")

    assert activity.in_flight == 0


def test_lifespan_is_relayed_and_is_not_activity() -> None:
    """Starting and stopping the app is not a request."""
    clock = _Clock()
    seen: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])
        if scope["type"] == "lifespan":
            message: Message = await receive()
            await send({"type": "lifespan.startup.complete"})
            message = await receive()
            assert message["type"] == "lifespan.shutdown"
            await send({"type": "lifespan.shutdown.complete"})

    activity = RequestActivity(app, clock=clock)
    clock.advance(IDLE_EXIT_SECONDS)

    with TestClient(activity):
        pass

    assert seen == ["lifespan"]
    assert activity.last_activity == clock.now - IDLE_EXIT_SECONDS


@pytest.mark.parametrize("state", ["task", "active_job_id", "resume_pending"])
def test_a_job_running_queued_or_awaiting_resume_is_never_idle(state: str) -> None:
    """Each of the three job signals holds the process up on its own."""
    clock = _Clock()

    async def scenario() -> float | None:
        jobs = JobRuntime()
        never = asyncio.Event()
        task = asyncio.create_task(never.wait())
        if state == "task":
            jobs.tasks.add(task)
        elif state == "active_job_id":
            jobs.active_job_ids.add("job-1")
        else:
            jobs.resume_pending = True
        monitor, _activity, _jobs = _monitor(clock, jobs)
        clock.advance(IDLE_EXIT_SECONDS * _WINDOWS_A_PACED_JOB_OUTLIVES)
        idle = monitor.idle_for()
        task.cancel()
        return idle

    assert asyncio.run(scenario()) is None


def test_the_window_restarts_when_the_last_job_ends() -> None:
    """A job ending between two checks restarts the window at that check."""
    clock = _Clock()

    async def scenario() -> tuple[float | None, float | None, float | None]:
        jobs = JobRuntime()
        monitor, _activity, _jobs = _monitor(clock, jobs)
        job_done = asyncio.Event()
        jobs.track("adepthood", "job-1", asyncio.create_task(job_done.wait()))
        clock.advance(IDLE_EXIT_SECONDS - 5)
        job_done.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        clock.advance(10)
        first = monitor.idle_for()
        clock.advance(IDLE_EXIT_SECONDS - 1)
        second = monitor.idle_for()
        clock.advance(1)
        return first, second, monitor.idle_for()

    first, second, third = asyncio.run(scenario())

    assert first is None
    assert second is None
    assert third == IDLE_EXIT_SECONDS


def test_a_paced_job_with_no_traffic_keeps_the_process_up_past_several_windows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A mostly-asleep job holds the vault up, and its end starts the window."""
    clock = _Clock()
    checks_while_running = int(
        _WINDOWS_A_PACED_JOB_OUTLIVES * IDLE_EXIT_SECONDS / IDLE_CHECK_SECONDS
    )

    async def scenario() -> tuple[list[bool], float, float]:
        jobs = JobRuntime()
        monitor, _activity, _jobs = _monitor(clock, jobs)
        paced_job_done = asyncio.Event()
        jobs.track(
            "adepthood",
            "job-1",
            asyncio.create_task(paced_job_done.wait()),
            vault_pass=True,
        )
        server = _FakeServer()
        exits_while_running: list[bool] = []
        ended_at: list[float] = []

        def on_check() -> None:
            if not paced_job_done.is_set():
                exits_while_running.append(server.should_exit)
            if len(exits_while_running) == checks_while_running and not ended_at:
                paced_job_done.set()
                ended_at.append(clock.now)

        await serve_and_watch(server, monitor, sleep=_clocked_sleep(clock, on_check))
        return exits_while_running, ended_at[0], clock.now

    with caplog.at_level(logging.INFO, logger=IDLE_EXIT_LOGGER_NAME):
        exits_while_running, ended_at, exited_at = asyncio.run(scenario())

    assert len(exits_while_running) == checks_while_running
    assert not any(exits_while_running)
    assert (
        IDLE_EXIT_SECONDS
        <= exited_at - ended_at
        <= (IDLE_EXIT_SECONDS + 2 * IDLE_CHECK_SECONDS)
    )
    assert [r.getMessage() for r in caplog.records] == ["idle exit after 300s"]


def test_an_idle_vault_logs_one_content_free_line_and_requests_exit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The exit is recorded once, with a duration and nothing else."""
    clock = _Clock()
    monitor, _activity, _jobs = _monitor(clock)
    server = _FakeServer()

    with caplog.at_level(logging.INFO, logger=IDLE_EXIT_LOGGER_NAME):
        asyncio.run(watch_for_idle(server, monitor, sleep=_clocked_sleep(clock)))

    assert server.should_exit is True
    assert [r.getMessage() for r in caplog.records] == ["idle exit after 300s"]
    assert caplog.records[0].args == (300,)


def test_the_watchdog_stands_down_when_the_server_is_already_stopping(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A signal-driven stop is not reported as an idle exit."""
    clock = _Clock()
    monitor, _activity, _jobs = _monitor(clock)
    server = _FakeServer()

    def stop() -> None:
        server.should_exit = True

    with caplog.at_level(logging.INFO, logger=IDLE_EXIT_LOGGER_NAME):
        asyncio.run(watch_for_idle(server, monitor, sleep=_clocked_sleep(clock, stop)))

    assert caplog.records == []


def test_the_watchdog_is_cancelled_when_the_server_stops_first() -> None:
    """A server that stops by other means does not leave the watchdog running."""
    clock = _Clock()
    monitor, _activity, _jobs = _monitor(clock)

    class _StopsAtOnce(_FakeServer):
        async def serve(self) -> None:
            await asyncio.sleep(0)

    async def scenario() -> int:
        await serve_and_watch(_StopsAtOnce(), monitor, sleep=asyncio.sleep)
        return len(asyncio.all_tasks()) - 1

    assert asyncio.run(scenario()) == 0


def test_build_idle_server_counts_public_requests_against_the_apps_own_jobs(
    tmp_path: Path,
) -> None:
    """The managed server wraps the public app and watches its job runtime."""
    clock = _Clock()
    app = build_app(vault_path=seed_vault(tmp_path))
    args = argparse.Namespace(host="127.0.0.1", port=0, tls_cert=None, tls_key=None)

    server, monitor = build_idle_server(app, args, clock=clock)
    served = server.config.app
    clock.advance(IDLE_EXIT_SECONDS - 1)
    with TestClient(served) as http:
        health = http.get("/v1/health", headers=headers())
        app.state.pipeline_jobs.resume_pending = True
        clock.advance(IDLE_EXIT_SECONDS)
        while_resuming = monitor.idle_for()
        app.state.pipeline_jobs.resume_pending = False
    settling = monitor.idle_for()
    clock.advance(IDLE_EXIT_SECONDS)

    assert isinstance(served, RequestActivity)
    assert served.app is app
    assert server.config.access_log is False
    assert health.status_code == 200
    assert while_resuming is None
    assert settling is None
    assert monitor.idle_for() == IDLE_EXIT_SECONDS


def test_only_the_managed_runtime_wires_the_idle_exit() -> None:
    """Self-hosted vaults are unaffected: ``creek serve`` never imports it."""
    import ast
    from pathlib import Path

    import creek_mcp

    package = Path(creek_mcp.__file__).parent
    importers = sorted(
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if any(
            isinstance(node, ast.ImportFrom)
            and node.module == "creek_mcp.httpapi.idle_exit"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    )

    assert importers == ["fly_vault_runtime.py"]
