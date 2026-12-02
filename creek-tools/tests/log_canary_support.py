"""Shared support for the content-free log tests (#2211).

One sentinel, one probe and one capture, so the entry-point tests and the
end-to-end canary agree on what "the owner's writing reached a log" means.
"""

from __future__ import annotations

import logging
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator

SENTINEL: Final[str] = "SYNTHETIC_FRAGMENT_CANARY_20261130"
"""Stands in for the owner's writing wherever a test plants it."""

_PROBE_LOGGER: Final[str] = "tests.log_canary_support.probe"
"""The logger :func:`records_are_content_free_now` makes its record on."""


def records_are_content_free_now() -> bool:
    """Report whether a record made right now loses an exception's message.

    Makes, but never emits, one record carrying an exception whose message is
    :data:`SENTINEL`, through the process's current record factory, and
    formats it as a default handler would.

    Returns:
        ``True`` when the formatted record does not contain the sentinel.
    """
    try:
        raise ValueError(SENTINEL)
    except ValueError:
        record = logging.getLogger(_PROBE_LOGGER).makeRecord(
            _PROBE_LOGGER,
            logging.ERROR,
            __file__,
            0,
            "probe %s",
            (sys.exc_info()[1],),
            sys.exc_info(),
        )
    return SENTINEL not in logging.Formatter().format(record)


class _Keep(logging.Handler):
    """Keep every record and its default formatting."""

    def __init__(self) -> None:
        """Start empty, accepting every level."""
        super().__init__(level=logging.DEBUG)
        self.texts: list[str] = []
        self.setFormatter(
            logging.Formatter("%(levelname)s %(name)s %(message)s %(request_id)s")
        )

    def emit(self, record: logging.LogRecord) -> None:
        """Keep *record*'s full rendering, including its ``extra`` fields."""
        record.__dict__.setdefault("request_id", "-")
        text = self.format(record)
        fields = " ".join(f"{key}={value!r}" for key, value in vars(record).items())
        self.texts.append(f"{text}\n{fields}")


@contextmanager
def every_log_record() -> Iterator[list[str]]:
    """Capture every record any logger emits at DEBUG and above.

    Attaches to the root logger and to every logger that does not propagate
    to it (uvicorn's, for one), and lowers every logger to DEBUG for the block.

    Yields:
        The rendered records, each with every attribute of the record.
    """
    handler = _Keep()
    loggers = [logging.getLogger()]
    loggers.extend(
        logger
        for logger in logging.root.manager.loggerDict.values()
        if isinstance(logger, logging.Logger)
    )
    attached = [loggers[0], *(logger for logger in loggers if not logger.propagate)]
    levels = [(logger, logger.level) for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.DEBUG)
    for logger in attached:
        logger.addHandler(handler)
    try:
        yield handler.texts
    finally:
        for logger in attached:
            logger.removeHandler(handler)
        for logger, level in levels:
            logger.setLevel(level)
