"""The idle exit against a real uvicorn server on loopback (#2204).

The unit tests in ``test_idle_exit.py`` drive a stand-in server. This one runs
the real ``uvicorn.Server`` the managed runtime builds, so the graceful half of
the promise is observed rather than assumed: the in-flight response finishes,
the lifespan's shutdown runs, ``serve`` returns, and a request that arrives
after the decision is completed or refused at the socket, never half-answered.

The watchdog's clock and sleep are still injected: the test decides when each
check happens and how much time it sees, so nothing waits on wall time. The one
exception is ``serve_until_idle`` itself, the seam the managed runtime calls: it
runs whole, on the loop uvicorn's own config picks, with a window of a few
hundredths of a second (#2317).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from creek_mcp.httpapi.idle_exit import (
    IDLE_EXIT_LOGGER_NAME,
    IDLE_EXIT_SECONDS,
    RequestActivity,
    build_idle_server,
    serve_and_watch,
    serve_until_idle,
)
from creek_mcp.httpapi.job_runtime import JobRuntime

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from starlette.requests import Request

pytestmark = pytest.mark.integration

_STARTUP_TIMEOUT_SECONDS = 10.0
"""A bound on waiting for the server to bind, so a fault fails, never hangs."""

_BODY = b"answered in full"


class _Watchdog:
    """An injected watchdog sleep that returns only when the test says so."""

    def __init__(self) -> None:
        """Start with the clock at zero and no check allowed."""
        self.now = 0.0
        self._turns: asyncio.Queue[float] = asyncio.Queue()
        self.checked = asyncio.Event()

    def clock(self) -> float:
        """Return the injected time."""
        return self.now

    async def sleep(self, _seconds: float) -> None:
        """Signal the previous check is done, then wait for the next turn."""
        self.checked.set()
        self.now += await self._turns.get()

    def allow_check_after(self, seconds: float) -> None:
        """Let one check happen *seconds* later, without waiting for it."""
        self.checked.clear()
        self._turns.put_nowait(seconds)

    async def check_after(self, seconds: float) -> None:
        """Let one check happen *seconds* later, and wait until it has."""
        self.allow_check_after(seconds)
        await self.checked.wait()


def _app(release: asyncio.Event, phases: list[str]) -> Starlette:
    """Return a public app with a slow route, a quick one and a lifespan."""

    async def slow(_request: Request) -> PlainTextResponse:
        await release.wait()
        return PlainTextResponse(_BODY.decode())

    async def quick(_request: Request) -> PlainTextResponse:
        return PlainTextResponse(_BODY.decode())

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        phases.append("startup")
        yield
        phases.append("shutdown")

    app = Starlette(
        routes=[Route("/slow", slow), Route("/quick", quick)], lifespan=lifespan
    )
    app.state.pipeline_jobs = JobRuntime()
    return app


def _loopback() -> argparse.Namespace:
    """Return serve arguments for an ephemeral loopback port, without TLS."""
    return argparse.Namespace(host="127.0.0.1", port=0, tls_cert=None, tls_key=None)


async def _request(port: int, path: str) -> bytes:
    """Send one ``GET`` on a fresh connection and read until it closes."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"GET {path} HTTP/1.1\r\nHost: vault\r\nConnection: close\r\n\r\n".encode()
    )
    await writer.drain()
    answer = await reader.read()
    writer.close()
    return answer


def _complete(answer: bytes) -> bool:
    """Return whether *answer* is a whole ``200`` with the whole body."""
    head, _, body = answer.partition(b"\r\n\r\n")
    return head.startswith(b"HTTP/1.1 200") and body == _BODY


async def _late_request(port: int) -> bytes | None:
    """Request after the exit decision; ``None`` when the socket refused it."""
    try:
        return await _request(port, "/quick")
    except ConnectionError:
        return None


async def _scenario() -> tuple[list[str], bytes, bool, bytes | None]:
    """Hold a request across a window, then go idle and send one more."""
    release = asyncio.Event()
    phases: list[str] = []
    watchdog = _Watchdog()
    server, monitor = build_idle_server(
        _app(release, phases), _loopback(), clock=watchdog.clock
    )
    serving = asyncio.create_task(
        serve_and_watch(server, monitor, sleep=watchdog.sleep)
    )
    await asyncio.wait_for(watchdog.checked.wait(), _STARTUP_TIMEOUT_SECONDS)
    while not server.started:
        await asyncio.sleep(0)
    port = server.servers[0].sockets[0].getsockname()[1]
    activity = server.config.app
    assert isinstance(activity, RequestActivity)

    in_flight = asyncio.create_task(_request(port, "/slow"))
    while activity.in_flight == 0:
        await asyncio.sleep(0)
    await watchdog.check_after(IDLE_EXIT_SECONDS * 2)
    held_up = not server.should_exit
    release.set()
    slow_answer = await in_flight

    watchdog.allow_check_after(IDLE_EXIT_SECONDS)
    while not server.should_exit:
        await asyncio.sleep(0)
    late = await _late_request(port)
    await serving
    return phases, slow_answer, held_up, late


def test_an_idle_exit_is_graceful_on_a_real_server() -> None:
    """In-flight work finishes, the lifespan shuts down, a late call is whole."""
    phases, slow_answer, held_up, late = asyncio.run(_scenario())

    assert held_up is True
    assert _complete(slow_answer)
    assert phases == ["startup", "shutdown"]
    assert late is None or late == b"" or _complete(late)


def test_serve_until_idle_returns_after_a_whole_server_lifetime(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#2317: the managed runtime's own entry point, run rather than replaced.

    Nothing here depends on how fast the machine is. uvicorn finishes starting
    and then shuts down whenever ``should_exit`` was set, so a slow start only
    moves the idle decision earlier in the same sequence.
    """
    phases: list[str] = []
    caplog.set_level(logging.INFO, logger=IDLE_EXIT_LOGGER_NAME)

    serve_until_idle(
        _app(asyncio.Event(), phases), _loopback(), idle_seconds=0.02, interval=0.01
    )

    assert phases == ["startup", "shutdown"]
    exits = [r for r in caplog.records if r.name == IDLE_EXIT_LOGGER_NAME]
    assert [record.getMessage() for record in exits] == ["idle exit after 0s"]
