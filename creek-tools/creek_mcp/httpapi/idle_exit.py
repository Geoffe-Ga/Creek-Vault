"""A managed vault knows when it is idle and exits 0 (#2204).

The Fly proxy can see traffic but not work: a pipeline pass paced to 5% of a
core is a live thread that is mostly asleep, with no request in flight, for
hours. ADR-0013 gives shutdown to the worker for exactly that reason, so the
managed runtime (:mod:`creek_mcp.fly_vault_runtime`) decides for itself.

**Idle** means all of these hold at one check:

* no request is in flight on the public app — a long-lived ``/mcp`` stream is
  in flight for its whole life, and a synchronous write keeps its request open
  until its thread is done (:mod:`creek_mcp.httpapi.deadline`);
* the app's :class:`~creek_mcp.httpapi.job_runtime.JobRuntime` is
  :attr:`~creek_mcp.httpapi.job_runtime.JobRuntime.quiescent`: no task, no
  active job id, and the start-up resume (#2203) has settled;
* at least :data:`IDLE_EXIT_SECONDS` have passed since the latest of process
  start, the last request starting or finishing, and the last job ending.

The private alerts listener is a separate app on a separate server and is never
wrapped, so a vault that is only being pulled for owed alerts still exits.

**How it exits.** The watchdog runs on the server's own event loop — so it
reads loop-confined state without a lock — and sets ``should_exit`` on the
``uvicorn.Server``, the same way the alerts listener is stopped. That is
uvicorn's graceful shutdown: the listening socket closes, in-flight responses
finish, idle keep-alive connections close, the lifespan's shutdown runs, and
:func:`serve_until_idle` returns to a caller that unwinds normally to exit
status 0. A request that reaches the server after the decision is either
completed by that same shutdown or refused at the closed socket.

**Self-hosted vaults are untouched.** ``creek serve`` keeps calling
:func:`creek_mcp.httpapi.cli.serve`; only the managed runtime calls this
module.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Final, Protocol

import uvicorn

from creek_mcp.httpapi.cli import build_uvicorn_config

if TYPE_CHECKING:
    import argparse
    from collections.abc import Awaitable, Callable

    from starlette.applications import Starlette
    from starlette.types import ASGIApp, Receive, Scope, Send

    from creek_mcp.httpapi.job_runtime import JobRuntime

IDLE_EXIT_SECONDS: Final[float] = 300.0
"""How long a managed vault stays up with nothing to do before it exits."""

IDLE_CHECK_SECONDS: Final[float] = 15.0
"""How often the watchdog checks whether the vault is idle."""

IDLE_EXIT_LOGGER_NAME: Final[str] = __name__
"""The logger the single content-free exit line is written to."""

_REQUEST_SCOPES: Final[frozenset[str]] = frozenset({"http", "websocket"})
_LOGGER: Final[logging.Logger] = logging.getLogger(IDLE_EXIT_LOGGER_NAME)


class RequestActivity:
    """Outermost ASGI wrapper that counts the public app's requests.

    Every request counts from its first byte to its last, so a stream is in
    flight for as long as it is open. A ``lifespan`` scope is relayed and is
    not activity. Counters are touched on the event loop only.

    Attributes:
        app: The wrapped application.
        in_flight: Requests currently being served.
        last_activity: Clock reading of the last request start or finish, or of
            construction (process start) when none has arrived.
    """

    def __init__(self, app: ASGIApp, *, clock: Callable[[], float]) -> None:
        """Wrap *app*, starting the activity clock now.

        Args:
            app: The public application.
            clock: A monotonic clock, in seconds.
        """
        self.app = app
        self._clock = clock
        self.in_flight = 0
        self.last_activity = clock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one scope, counting it when it is a request.

        Args:
            scope: The ASGI scope.
            receive: The ASGI receive channel.
            send: The ASGI send channel.
        """
        if scope["type"] not in _REQUEST_SCOPES:
            await self.app(scope, receive, send)
            return
        self.in_flight += 1
        self.last_activity = self._clock()
        try:
            await self.app(scope, receive, send)
        finally:
            self.in_flight -= 1
            self.last_activity = self._clock()


class IdleMonitor:
    """Decides, at each check, whether the vault has been idle long enough."""

    def __init__(
        self,
        activity: RequestActivity,
        jobs: JobRuntime,
        *,
        clock: Callable[[], float],
        idle_seconds: float = IDLE_EXIT_SECONDS,
    ) -> None:
        """Watch *activity* and *jobs* from now.

        Args:
            activity: The public app's request counter.
            jobs: The public app's job runtime.
            clock: The same monotonic clock *activity* reads.
            idle_seconds: The window that must pass with nothing to do.
        """
        self._activity = activity
        self._jobs = jobs
        self._clock = clock
        self._idle_seconds = idle_seconds
        self._jobs_settled_at = clock()
        self._finished_seen = jobs.finished

    def idle_for(self) -> float | None:
        """Return how long the vault has been idle, once that is long enough.

        A job still running counts as ending now, and a job that ended since
        the previous check counts as ending at this one.

        Returns:
            Seconds since the latest activity when the vault is idle, or
            ``None`` while it has something to do or the window is still open.
        """
        now = self._clock()
        jobs = self._jobs
        if not jobs.quiescent or jobs.finished != self._finished_seen:
            self._finished_seen = jobs.finished
            self._jobs_settled_at = now
        if self._activity.in_flight or not jobs.quiescent:
            return None
        quiet = now - max(self._activity.last_activity, self._jobs_settled_at)
        return quiet if quiet >= self._idle_seconds else None


class StoppableServer(Protocol):
    """The part of ``uvicorn.Server`` the watchdog drives."""

    should_exit: bool

    async def serve(self) -> None:
        """Serve until ``should_exit`` is set, then shut down gracefully."""


async def watch_for_idle(
    server: StoppableServer,
    monitor: IdleMonitor,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    interval: float = IDLE_CHECK_SECONDS,
) -> None:
    """Check every *interval* seconds; ask *server* to exit once idle.

    Stands down without logging when the server is already stopping for
    another reason, such as a signal.

    Args:
        server: The server to stop.
        monitor: The idle decision.
        sleep: Waits between checks; injected by tests.
        interval: Seconds between checks.
    """
    while True:
        await sleep(interval)
        if server.should_exit:
            return
        idle = monitor.idle_for()
        if idle is not None:
            # Content-free: a duration, never a path, consumer or job id.
            _LOGGER.info("idle exit after %ds", int(idle))
            server.should_exit = True
            return


async def serve_and_watch(
    server: StoppableServer,
    monitor: IdleMonitor,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    interval: float = IDLE_CHECK_SECONDS,
) -> None:
    """Serve on this loop with the idle watchdog beside it.

    Args:
        server: The server to run.
        monitor: The idle decision.
        sleep: The watchdog's wait between checks; injected by tests.
        interval: Seconds between the watchdog's checks.
    """
    watchdog = asyncio.create_task(
        watch_for_idle(server, monitor, sleep=sleep, interval=interval)
    )
    try:
        await server.serve()
    finally:
        watchdog.cancel()
        await asyncio.wait({watchdog})


def build_idle_server(
    app: Starlette,
    args: argparse.Namespace,
    *,
    clock: Callable[[], float] = time.monotonic,
    idle_seconds: float = IDLE_EXIT_SECONDS,
) -> tuple[uvicorn.Server, IdleMonitor]:
    """Build the managed server for *app* and the monitor that can stop it.

    Args:
        app: The public ``/v1`` and ``/mcp`` application.
        args: Host, port and TLS material, as :func:`cli.serve` takes them.
        clock: A monotonic clock, in seconds.
        idle_seconds: The window that must pass with nothing to do.

    Returns:
        A server whose app is *app* wrapped in :class:`RequestActivity`, under
        the same configuration ``creek serve`` uses, and its idle monitor.
    """
    activity = RequestActivity(app, clock=clock)
    jobs: JobRuntime = app.state.pipeline_jobs
    server = uvicorn.Server(build_uvicorn_config(activity, args))
    monitor = IdleMonitor(activity, jobs, clock=clock, idle_seconds=idle_seconds)
    return server, monitor


def serve_until_idle(
    app: Starlette,
    args: argparse.Namespace,
    *,
    idle_seconds: float = IDLE_EXIT_SECONDS,
    interval: float = IDLE_CHECK_SECONDS,
) -> None:
    """Serve *app* until it is idle, then return after a graceful shutdown.

    The managed runtime passes neither window; tests shorten both, so this
    seam runs against a real server without waiting out the shipped one.

    Args:
        app: The public application.
        args: Host, port and TLS material.
        idle_seconds: The window that must pass with nothing to do.
        interval: Seconds between checks.
    """
    server, monitor = build_idle_server(app, args, idle_seconds=idle_seconds)
    with asyncio.Runner(loop_factory=server.config.get_loop_factory()) as runner:
        runner.run(serve_and_watch(server, monitor, interval=interval))
