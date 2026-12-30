"""When the access log is verified: after a start's first answers (#2389).

The lifespan is driven directly, with the wait injected: nothing sleeps, and
every step waits on an event the check itself sets.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Final

import pytest
from starlette.applications import Starlette

from creek_mcp.access_log import ACCESS_HEAD_RELPATH, ACCESS_LOG_RELPATH
from creek_mcp.audit import MCPAuditLog
from creek_mcp.httpapi import access_log_check
from creek_mcp.httpapi.access_log_check import (
    ACCESS_LOG_CHECK_DELAY_SECONDS,
    access_log_checking_lifespan,
)
from creek_mcp.httpapi.idle_exit import IDLE_EXIT_SECONDS
from creek_mcp.tier_ceiling import TierCeiling

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from creek_mcp.access_log import AccessLogVerdict, LogMark

    _Inner = Callable[[Starlette], AbstractAsyncContextManager[None]]

_MISSING_ANCHOR_ALERT: Final[str] = (
    "access log integrity alert type=head_missing count=1"
)
"""What the vaults here, whose anchor is deleted before the start, raise."""

_SECRET: Final[str] = "a line of my journal"
"""Stands in for text an exception could carry."""


_HELD_AT_MOST_SECONDS: Final[float] = 30.0
"""A bound for a check the test releases itself; reaching it is a failure."""


class _Delay:
    """A wait that lasts until the test ends it, recording what was asked."""

    def __init__(self) -> None:
        """Start with no wait asked for."""
        self.asked: list[float] = []
        self.over = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        """Record *seconds*, then wait for the test."""
        self.asked.append(seconds)
        await self.over.wait()


class _Checks:
    """Runs the real check, telling the loop when each one has ended."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stand in front of the module's check."""
        self.threads: list[int] = []
        self.ended = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._real = access_log_check.alert_on_tampering
        monkeypatch.setattr(access_log_check, "alert_on_tampering", self)

    def __call__(self, vault: Path, mark: LogMark | None) -> AccessLogVerdict:
        """Check, noting the thread it ran on."""
        self.threads.append(threading.get_ident())
        try:
            return self._real(vault, mark)
        finally:
            self._loop.call_soon_threadsafe(self.ended.set)


@asynccontextmanager
async def _serving(_app: Starlette) -> AsyncIterator[None]:
    """An inner lifespan with nothing to start or stop."""
    yield


def _append(vault: Path) -> None:
    """Write one audited call."""
    MCPAuditLog(vault).append(
        tool="creek.wheel", args={}, tier_ceiling=TierCeiling.OPEN, consumer="adepthood"
    )


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """A vault whose access log has lost its anchor."""
    _append(tmp_path)
    (tmp_path / ACCESS_HEAD_RELPATH).unlink()
    return tmp_path


@pytest.fixture(name="alerts")
def _alerts(caplog: pytest.LogCaptureFixture) -> Callable[[], list[str]]:
    """Return every message logged at WARNING or above so far."""
    caplog.set_level(logging.WARNING)
    return lambda: [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("creek_mcp")
    ]


def _started(
    vault: Path, delay: _Delay, inner: _Inner = _serving
) -> AbstractAsyncContextManager[None]:
    """Return *vault*'s lifespan, ready to be entered."""
    return access_log_checking_lifespan(vault, inner, sleep=delay)(Starlette())


def test_the_check_waits_a_minute_and_comes_before_an_idle_exit() -> None:
    """Late enough for the first answers, early enough to run while serving."""
    assert ACCESS_LOG_CHECK_DELAY_SECONDS == 60.0
    assert ACCESS_LOG_CHECK_DELAY_SECONDS < IDLE_EXIT_SECONDS


def test_the_log_is_checked_once_the_delay_has_passed(
    vault: Path,
    alerts: Callable[[], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While serving, off the event loop, and not again at shutdown."""

    async def scenario() -> tuple[_Delay, _Checks, list[str], list[str]]:
        delay, checks = _Delay(), _Checks(monkeypatch)
        async with _started(vault, delay):
            _append(vault)  # The first request of the process, before the check.
            before = alerts()
            delay.over.set()
            await checks.ended.wait()
            during = alerts()
        return delay, checks, before, during

    delay, checks, before, during = asyncio.run(scenario())

    assert delay.asked == [ACCESS_LOG_CHECK_DELAY_SECONDS]
    assert (before, during) == ([], [_MISSING_ANCHOR_ALERT])
    assert alerts() == during
    assert len(checks.threads) == 1
    assert checks.threads != [threading.get_ident()]


def test_a_vault_that_stops_before_the_delay_is_checked_on_its_way_out(
    vault: Path, alerts: Callable[[], list[str]]
) -> None:
    """Nothing is waiting for an answer by then, and no start goes unchecked."""
    order: list[str] = []

    @asynccontextmanager
    async def inner(_app: Starlette) -> AsyncIterator[None]:
        yield
        order.extend(["stopped", *alerts()])

    async def scenario() -> None:
        async with _started(vault, _Delay(), inner):
            order.extend(["served", *alerts()])

    asyncio.run(scenario())

    assert order == ["served", "stopped"]
    assert alerts() == [_MISSING_ANCHOR_ALERT]


def test_a_stop_waits_for_a_check_already_running(
    vault: Path,
    alerts: Callable[[], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check is not cut off, and not started a second time."""
    release = threading.Event()
    calls: list[Path] = []
    real = access_log_check.alert_on_tampering

    async def scenario() -> list[str]:
        delay, running = _Delay(), asyncio.Event()
        loop = asyncio.get_running_loop()

        def held(checked: Path, mark: LogMark | None) -> AccessLogVerdict:
            calls.append(checked)
            loop.call_soon_threadsafe(running.set)
            release.wait(_HELD_AT_MOST_SECONDS)
            return real(checked, mark)

        monkeypatch.setattr(access_log_check, "alert_on_tampering", held)
        started = _started(vault, delay)
        await started.__aenter__()
        delay.over.set()
        await running.wait()
        stopping = asyncio.ensure_future(started.__aexit__(None, None, None))
        stopped, _ = await asyncio.wait({stopping}, timeout=0)
        release.set()
        await stopping
        assert not stopped
        return alerts()

    assert asyncio.run(scenario()) == [_MISSING_ANCHOR_ALERT]
    assert calls == [vault]


def test_a_check_that_fails_is_logged_and_the_vault_goes_on_serving(
    vault: Path,
    alerts: Callable[[], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> list[str]:
        delay, failed = _Delay(), asyncio.Event()
        loop = asyncio.get_running_loop()

        def broken(_vault: Path, _mark: LogMark | None) -> AccessLogVerdict:
            loop.call_soon_threadsafe(failed.set)
            raise ValueError(_SECRET)

        monkeypatch.setattr(access_log_check, "alert_on_tampering", broken)
        async with _started(vault, delay):
            delay.over.set()
            await failed.wait()
            return ["still serving"]

    assert asyncio.run(scenario()) == ["still serving"]
    assert alerts() == ["access log integrity check failed (ValueError)"]


def test_an_anchor_that_cannot_be_parsed_does_not_stop_the_vault_starting(
    vault: Path, alerts: Callable[[], list[str]]
) -> None:
    """Python refuses a number this long with an error of its own kind."""
    (vault / ACCESS_HEAD_RELPATH).write_text(
        '{"seq": ' + "9" * 5_000 + "}", encoding="utf-8"
    )

    async def scenario() -> None:
        async with _started(vault, _Delay()):
            assert alerts() == []

    asyncio.run(scenario())

    assert alerts() == ["access log integrity check failed (ValueError)"]


def test_a_start_that_fails_still_says_why(
    vault: Path, alerts: Callable[[], list[str]]
) -> None:
    """The inner lifespan's own error is the one that reaches the server."""

    @asynccontextmanager
    async def inner(_app: Starlette) -> AsyncIterator[None]:
        raise RuntimeError("cannot start")
        yield

    async def scenario() -> None:
        async with _started(vault, _Delay(), inner):
            pytest.fail("the app must not serve")

    with pytest.raises(RuntimeError, match="cannot start"):
        asyncio.run(scenario())
    assert alerts() == [_MISSING_ANCHOR_ALERT]


def test_a_vault_with_no_log_yet_is_clean(
    tmp_path: Path, alerts: Callable[[], list[str]]
) -> None:
    async def scenario() -> None:
        async with _started(tmp_path, _Delay()):
            _append(tmp_path)

    asyncio.run(scenario())

    assert (tmp_path / ACCESS_LOG_RELPATH).exists()
    assert alerts() == []
