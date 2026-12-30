"""Verify the access log once per start, after the first answers (#2389).

:func:`creek_mcp.access_log.alert_on_tampering` reads and hashes the whole log.
Run while the app was being built, it spent the small CPU balance a woken vault
has on a check nobody was waiting for, before answering the person who woke it
(``docs/rca/reflection-deadline-on-a-throttled-vault.md``). So the app's
lifespan does it in two steps:

* **At start** it marks where the log ends
  (:func:`~creek_mcp.access_log.mark_log_end`): a file size and the one-line
  anchor, no row.
* **:data:`ACCESS_LOG_CHECK_DELAY_SECONDS` later** it checks the rows up to that
  mark, on a worker thread. The rows this process writes in between lie after
  the mark, so they cannot raise an alert, and cannot hide one either.

**A vault that stops first is checked on its way out.** Every start is checked,
however short. Leaving it to the next start would let a vault that is only ever
woken briefly go unchecked for good. By then no request is being answered, so
the CPU is free, and an idle exit has no deadline to miss. A process killed
before the check ends is the exception: its next start finds the same damage,
except a missing anchor that an append has renewed since.

**The check is not work.** It is not a request and not one of the
:class:`~creek_mcp.httpapi.job_runtime.JobRuntime`'s jobs, so the idle watchdog
(:mod:`creek_mcp.httpapi.idle_exit`) does not see it, and a vault is never kept
up for it.

An app whose lifespan never runs, built to be inspected or by a test, reads
nothing of the log and checks nothing.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Final

from creek_mcp.access_log import alert_on_tampering, mark_log_end

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from starlette.applications import Starlette

    from creek_mcp.access_log import LogMark

logger = logging.getLogger(__name__)

ACCESS_LOG_CHECK_DELAY_SECONDS: Final[float] = 60.0
"""How long after a start the log is checked: past the first answers, and well
inside the time an idle vault stays up."""


def _marked(vault: Path) -> LogMark | None:
    """Return where *vault*'s log ends now, or ``None`` when that cannot be told.

    Never raises, so a damaged anchor cannot stop the server from starting. The
    failure is not logged here: without a mark the check looks for the end of
    the log itself, and reports what is still wrong then.
    """
    try:
        return mark_log_end(vault)
    except Exception:
        return None


async def _check_after(
    delay: asyncio.Task[None], vault: Path, mark: LogMark | None
) -> None:
    """Check the log off the event loop once *delay* has ended or been cancelled.

    Args:
        delay: The wait; cancelling it brings the check forward.
        vault: The vault root.
        mark: Where the log ended at start.
    """
    await asyncio.wait({delay})
    try:
        await asyncio.to_thread(alert_on_tampering, vault, mark)
    except Exception as exc:
        # Nothing waits on this result, so a fault here has no other way to be
        # seen, and it must not stop the app from serving or shutting down.
        logger.exception("access log integrity check failed (%s)", type(exc).__name__)


def access_log_checking_lifespan(
    vault: Path,
    inner: Callable[[Starlette], AbstractAsyncContextManager[None]],
    *,
    sleep: Callable[[float], Coroutine[None, None, None]] = asyncio.sleep,
) -> Callable[[Starlette], AbstractAsyncContextManager[None]]:
    """Return a lifespan that runs *inner* and checks *vault*'s access log once.

    Args:
        vault: The vault the app serves.
        inner: The rest of the app's lifespan. The mark is taken before it
            starts, so before anything it runs can write a row, and an early
            check waits until it has stopped.
        sleep: Waits out the delay; injected by tests.

    Returns:
        A Starlette lifespan factory.
    """

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        """Mark the log, serve, and see that the check has run before leaving.

        Args:
            app: The application, handed on to *inner*.

        Yields:
            Control, for as long as the application serves.
        """
        delay = asyncio.create_task(sleep(ACCESS_LOG_CHECK_DELAY_SECONDS))
        check = asyncio.create_task(_check_after(delay, vault, _marked(vault)))
        try:
            async with inner(app):
                yield
        finally:
            delay.cancel()
            await check

    return lifespan
