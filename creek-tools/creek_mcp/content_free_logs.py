"""Exception text never reaches a managed vault's logs (#2211).

A managed vault's stdout and stderr are collected by Fly into a log stream that
every member of the Fly organisation can read. An exception's *message* is the
one part of a traceback that can carry the owner's writing: a parser that
quotes the line it choked on, a provider that echoes the prompt back, an
``OSError`` naming a file whose name is a fragment title. The frames — file,
line, function — and the exception's type are the code's, never the vault's.

So, on a managed vault, every log record is rewritten as it is *made*:

* an attached exception becomes a content-free rendering of its whole chain
  (``__cause__`` and ``__context__`` included) — frames as
  ``file:line function`` and each exception as its type name alone;
* an exception passed as the message or as a ``%s`` argument becomes its type
  name.

The record itself survives: the operator still learns that something failed,
where, and for which job. Only the message, ``args``, chained messages and
locals are gone.

**Why the record factory, not a handler's formatter or a logger's filter.** A
filter on a logger skips records that propagate into it from a child logger,
and a formatter on a handler misses every handler configured later — uvicorn
installs its own when its ``Config`` is built, after this runs. The record
factory is the one hook every record passes through, whichever logger made it
and whichever handler ships it. :class:`ContentFreeRecordFilter` is the rule;
:func:`content_free_logging` installs it there.

**Uncaught exceptions too.** A thread or the main thread dying on an exception
prints its traceback straight to stderr, bypassing logging, so the same
rendering replaces :data:`sys.excepthook` and :data:`threading.excepthook`
while the context is held.

**Self-hosted vaults keep full tracebacks** unless their operator opts in with
:data:`CONTENT_FREE_LOGS_ENV`: there the operator *is* the owner, and the
message is the fastest route to a diagnosis. A managed vault cannot opt out.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import traceback
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

from creek.classify.llm.consent import CONSENT_TRUTHY, is_managed_vault

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from types import TracebackType

CONTENT_FREE_LOGS_ENV: Final[str] = "CREEK_CONTENT_FREE_LOGS"
"""A self-hosted operator's opt-in to content-free logs.

Read as affirmative only for a :data:`~creek.classify.llm.consent.CONSENT_TRUTHY`
value. A managed vault ignores it: its logs are always content-free.
"""

TRACEBACK_HEADER: Final[str] = "Traceback (most recent call last):"
"""The first line of each rendered exception in a chain, as Python prints it."""

PAYLOAD_LOGGERS: Final[tuple[str, ...]] = ("mcp", "sse_starlette")
"""Third-party logger trees that put request and response payloads in records.

``sse_starlette`` logs every streamed chunk at DEBUG — an MCP tool's whole
answer, fragment text included — and ``mcp`` logs every received message and
formats exceptions into f-strings. Their records keep their logger, level and
template; every argument becomes its type name, and a message they formatted
themselves, which can no longer be told apart from its payload, becomes
:data:`WITHHELD_MESSAGE`.
"""

WITHHELD_MESSAGE: Final[str] = "message withheld: formatted by a third-party logger"
"""What a payload logger's preformatted message is replaced with."""

CAUSE_SEPARATOR: Final[str] = (
    "The above exception was the direct cause of the following exception:"
)
"""Printed between an exception and the one it was raised ``from``."""

CONTEXT_SEPARATOR: Final[str] = (
    "During handling of the above exception, another exception occurred:"
)
"""Printed between an exception and the one raised while handling it."""


def content_free_logs_enabled(
    environ: Mapping[str, str] | None = None,
    *,
    managed: bool | None = None,
) -> bool:
    """Report whether this process's logs must be content-free.

    Args:
        environ: Environment to inspect; defaults to :data:`os.environ`.
        managed: Whether the process serves a managed vault, when the caller
            already knows; ``None`` reads the managed-vault marker.

    Returns:
        ``True`` on a managed vault, or when the operator opted in.
    """
    source = os.environ if environ is None else environ
    if is_managed_vault(source) if managed is None else managed:
        return True
    return source.get(CONTENT_FREE_LOGS_ENV, "").strip().lower() in CONSENT_TRUTHY


def exception_type_name(exc: BaseException) -> str:
    """Return *exc*'s type name, module-qualified unless it is a builtin.

    Args:
        exc: Any exception.

    Returns:
        ``ValueError`` for a builtin, ``package.module.Error`` otherwise.
    """
    kind = type(exc)
    if kind.__module__ == "builtins":
        return kind.__qualname__
    return f"{kind.__module__}.{kind.__qualname__}"


def _frames(tb: TracebackType | None) -> list[str]:
    """Render *tb*'s frames as ``file:line function``, outermost first.

    Walks the frames directly rather than through :class:`traceback.StackSummary`
    so neither source lines nor locals are ever looked up.
    """
    return [
        f"  {frame.f_code.co_filename}:{lineno} {frame.f_code.co_name}"
        for frame, lineno in traceback.walk_tb(tb)
    ]


def _chain(exc: BaseException) -> list[tuple[BaseException, str | None]]:
    """Return *exc*'s chain, oldest first, each with the separator after it.

    Follows ``__cause__`` first and an unsuppressed ``__context__`` otherwise,
    exactly as the interpreter does, and stops at a cycle.
    """
    chain: list[tuple[BaseException, str | None]] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    separator: str | None = None
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append((current, separator))
        if current.__cause__ is not None:
            current, separator = current.__cause__, CAUSE_SEPARATOR
        elif current.__context__ is not None and not current.__suppress_context__:
            current, separator = current.__context__, CONTEXT_SEPARATOR
        else:
            current = None
    chain.reverse()
    return chain


def render_exception(exc: BaseException) -> str:
    """Render *exc* and its chain with frames and type names, never messages.

    Args:
        exc: The exception to render.

    Returns:
        A traceback in the interpreter's shape whose every exception line is
        the type name alone.
    """
    lines: list[str] = []
    for item, separator in _chain(exc):
        lines.extend((TRACEBACK_HEADER, *_frames(item.__traceback__)))
        lines.append(exception_type_name(item))
        if separator is not None:
            lines.extend(("", separator, ""))
    return "\n".join(lines)


def _scrubbed(value: object) -> object:
    """Return *value*, or its type name when it is an exception."""
    if isinstance(value, BaseException):
        return exception_type_name(value)
    return value


def _type_named(value: object) -> object:
    """Return *value*'s type name, whatever it is."""
    if isinstance(value, BaseException):
        return exception_type_name(value)
    return type(value).__name__


def _from_payload_logger(name: str) -> bool:
    """Report whether logger *name* is in a :data:`PAYLOAD_LOGGERS` tree."""
    return any(name == root or name.startswith(f"{root}.") for root in PAYLOAD_LOGGERS)


class ContentFreeRecordFilter(logging.Filter):
    """Rewrite a record so no exception message survives in it.

    Never drops a record: :meth:`filter` always returns ``True``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Scrub *record* in place.

        Args:
            record: The record being made.

        Returns:
            ``True``, always.
        """
        exc_info = record.exc_info
        if exc_info is not None and exc_info[1] is not None:
            record.exc_text = render_exception(exc_info[1])
        record.exc_info = None
        rule = _scrubbed
        if _from_payload_logger(record.name):
            rule = _type_named
            if not record.args:
                record.msg = WITHHELD_MESSAGE
        record.msg = _scrubbed(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(rule(arg) for arg in record.args)
        elif record.args:
            record.args = {key: rule(arg) for key, arg in record.args.items()}
        return True


def _write_uncaught(exc: BaseException | None) -> None:
    """Write an uncaught exception's content-free rendering to stderr."""
    if exc is not None:
        sys.stderr.write(render_exception(exc) + "\n")


def _excepthook(
    _kind: type[BaseException],
    exc: BaseException,
    _tb: TracebackType | None,
) -> None:
    """Replace :data:`sys.excepthook` while content-free logging is held."""
    _write_uncaught(exc)


def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
    """Replace :data:`threading.excepthook` while content-free logging is held."""
    _write_uncaught(args.exc_value)


def _content_free_factory(
    previous: Callable[..., logging.LogRecord],
    rule: ContentFreeRecordFilter,
) -> Callable[..., logging.LogRecord]:
    """Wrap *previous* so every record it makes passes through *rule*."""

    def factory(
        name: str,
        level: int,
        pathname: str,
        lineno: int,
        msg: object,
        args: object,
        exc_info: object,
        func: str | None = None,
        sinfo: str | None = None,
    ) -> logging.LogRecord:
        record = previous(
            name, level, pathname, lineno, msg, args, exc_info, func, sinfo
        )
        rule.filter(record)
        return record

    return factory


@contextmanager
def content_free_logging(enabled: bool) -> Iterator[None]:
    """Hold content-free logging for the ``with`` block when *enabled*.

    Restores the previous record factory and exception hooks on exit, so a
    test that enters it leaves the process as it found it.

    Args:
        enabled: Usually :func:`content_free_logs_enabled`'s answer. ``False``
            makes this a no-op.

    Yields:
        Nothing.
    """
    if not enabled:
        yield
        return
    previous_factory = logging.getLogRecordFactory()
    previous_hook = sys.excepthook
    previous_thread_hook = threading.excepthook
    logging.setLogRecordFactory(
        _content_free_factory(previous_factory, ContentFreeRecordFilter())
    )
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook
    try:
        yield
    finally:
        logging.setLogRecordFactory(previous_factory)
        sys.excepthook = previous_hook
        threading.excepthook = previous_thread_hook
