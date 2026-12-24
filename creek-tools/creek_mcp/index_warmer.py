"""Bring a served vault's fragment index up to date without making anyone wait.

A reflection is on a person's screen in seconds or it is not worth having, and
building the index of a large vault takes longer than that. So a server's
reflections use the index only when it is ready
(:func:`creek.vault.index.open_ready_index`), and hand everything slower to one
:class:`IndexWarmer`:

* an index that is **missing, outdated or marked stale** is rebuilt in the
  background, once, while reflections go ahead without past notes;
* an index in use is **checked against the folder** now and then, so a note
  written in Obsidian or a text editor is found without a reflection paying for
  a look at every file.

Neither starts while a reflection is being answered
(:meth:`IndexWarmer.answering`). "In the background" is not free on a managed
vault's sixteenth of a core: a refresh started beside a reflection takes the
CPU its reader is waiting on, and the two together have run past the request's
30 seconds.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

from creek.vault.index import open_index

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

logger = logging.getLogger(__name__)

RECHECK_SECONDS: Final[float] = 900.0
"""Least time between two background checks of a vault whose index is ready."""

WARMER_THREAD_NAME: Final[str] = "creek-index-warmer"
"""The name every background refresh runs under, so it can be found and awaited."""


def _in_background(work: Callable[[], None]) -> None:
    """Run *work* on a daemon thread, so it never holds up a shutdown.

    An interrupted refresh costs nothing: it commits in batches and is finished
    by the next one.
    """
    threading.Thread(target=work, name=WARMER_THREAD_NAME, daemon=True).start()


class IndexWarmer:
    """One server's background index upkeep: one refresh at a time.

    Args:
        run: Starts the work; a daemon thread in production.
        clock: Monotonic seconds, for :data:`RECHECK_SECONDS`.
    """

    def __init__(
        self,
        *,
        run: Callable[[Callable[[], None]], None] = _in_background,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create a warmer that has refreshed nothing yet."""
        self._run = run
        self._clock = clock
        self._busy = threading.Lock()
        self._checked: dict[Path, float] = {}
        self._queue = threading.Lock()
        self._answering = 0
        self._due: set[Path] = set()

    @contextmanager
    def answering(self) -> Iterator[None]:
        """Hold upkeep back while a reflection is being answered.

        What comes due inside the block starts once, when the last such block
        ends, however it ends. Upkeep already running is not interrupted.

        Yields:
            Nothing; the hold lasts for the block.
        """
        with self._queue:
            self._answering += 1
        try:
            yield
        finally:
            with self._queue:
                self._answering -= 1
                due = set() if self._answering else self._due
                if due:
                    self._due = set()
            for vault_path in due:
                self._start_after_answer(vault_path)

    def rebuild(self, vault_path: Path) -> None:
        """Bring *vault_path*'s index up to date, unless that is under way.

        Starts now, or once nobody is waiting for a reflection.

        Args:
            vault_path: Vault root.
        """
        with self._queue:
            if self._answering:
                self._due.add(vault_path)
                return
        self._start(vault_path)

    def _start_after_answer(self, vault_path: Path) -> None:
        """Start held-back upkeep; a thread that will not start costs no answer."""
        try:
            self._start(vault_path)
        except RuntimeError as exc:
            logger.warning(
                "The fragment index refresh could not be started (%s)",
                type(exc).__name__,
            )

    def _start(self, vault_path: Path) -> None:
        """Start one refresh, unless one is running."""
        if not self._busy.acquire(blocking=False):
            return
        try:
            self._run(lambda: self._refresh(vault_path))
        except BaseException:
            self._busy.release()
            raise

    def recheck(self, vault_path: Path) -> None:
        """Check a ready index against the folder if the last check is old enough.

        Args:
            vault_path: Vault root.
        """
        last = self._checked.get(vault_path)
        if last is None or self._clock() - last >= RECHECK_SECONDS:
            self.rebuild(vault_path)

    def _refresh(self, vault_path: Path) -> None:
        """Refresh the index, logging a failure by its type only."""
        try:
            with open_index(vault_path) as index:
                index.refresh()
            self._checked[vault_path] = self._clock()
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "The fragment index could not be refreshed in the background (%s)",
                type(exc).__name__,
            )
        finally:
            self._busy.release()
