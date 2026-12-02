"""A managed vault's logs carry exception types and frames, never messages (#2211).

These pin :mod:`creek_mcp.content_free_logs` piece by piece: the opt-in rule,
the chain rendering, the record rewrite, its installation as the record factory
and its removal, and the two uncaught-exception hooks. The end-to-end proof —
every failure path of a served vault with a sentinel in its fragments — is
:mod:`tests.test_log_content_canary`.
"""

from __future__ import annotations

import io
import logging
import sys
import threading
from typing import TYPE_CHECKING, Final

import pytest

from creek.classify.llm.consent import MANAGED_VAULT_ENV
from creek_mcp.content_free_logs import (
    CAUSE_SEPARATOR,
    CONTENT_FREE_LOGS_ENV,
    CONTEXT_SEPARATOR,
    TRACEBACK_HEADER,
    WITHHELD_MESSAGE,
    ContentFreeRecordFilter,
    content_free_logging,
    content_free_logs_enabled,
    exception_type_name,
    render_exception,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import TracebackType

    _ExcInfo = (
        tuple[type[BaseException], BaseException, TracebackType | None]
        | tuple[None, None, None]
        | None
    )

SENTINEL: Final[str] = "SYNTHETIC_FRAGMENT_CANARY_20261130"
"""Stands in for the owner's writing inside an exception message."""


class _VaultError(Exception):
    """A non-builtin exception type, to pin module qualification."""


def _raise_chain() -> BaseException:
    """Return a raised exception whose cause and context carry the sentinel."""
    try:
        try:
            raise KeyError(f"context {SENTINEL}")
        except KeyError:
            try:
                raise OSError(2, f"cause {SENTINEL}", f"/vault/{SENTINEL}.md")
            except OSError as cause:
                raise _VaultError(f"outer {SENTINEL}") from cause
    except _VaultError as exc:
        return exc
    raise AssertionError("unreachable")  # pragma: no cover


@pytest.fixture
def captured() -> Iterator[list[logging.LogRecord]]:
    """Capture every record reaching a throwaway logger at DEBUG and above."""
    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("tests.content_free_logs")
    handler = _Keep(level=logging.DEBUG)
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.removeHandler(handler)


def _formatted(record: logging.LogRecord) -> str:
    """Render *record* the way a default stream handler would."""
    return logging.Formatter("%(levelname)s %(name)s %(message)s").format(record)


# --------------------------------------------------------------------------- #
# Opt-in rule
# --------------------------------------------------------------------------- #


def test_managed_vault_is_always_content_free() -> None:
    assert content_free_logs_enabled({MANAGED_VAULT_ENV: "1"})


def test_managed_vault_cannot_opt_out() -> None:
    environ = {MANAGED_VAULT_ENV: "1", CONTENT_FREE_LOGS_ENV: "0"}
    assert content_free_logs_enabled(environ)


def test_self_hosted_vault_keeps_full_tracebacks_by_default() -> None:
    assert not content_free_logs_enabled({})


@pytest.mark.parametrize("value", ["1", "true", " YES "])
def test_self_hosted_operator_can_opt_in(value: str) -> None:
    assert content_free_logs_enabled({CONTENT_FREE_LOGS_ENV: value})


@pytest.mark.parametrize("value", ["", "0", "false", "no"])
def test_a_non_affirmative_opt_in_is_off(value: str) -> None:
    assert not content_free_logs_enabled({CONTENT_FREE_LOGS_ENV: value})


def test_an_explicit_managed_flag_overrides_the_marker() -> None:
    assert content_free_logs_enabled({}, managed=True)
    assert not content_free_logs_enabled({MANAGED_VAULT_ENV: "1"}, managed=False)


def test_the_default_environment_is_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MANAGED_VAULT_ENV, raising=False)
    monkeypatch.setenv(CONTENT_FREE_LOGS_ENV, "1")
    assert content_free_logs_enabled()


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def test_type_name_is_bare_for_builtins_and_qualified_otherwise() -> None:
    assert exception_type_name(ValueError("x")) == "ValueError"
    assert exception_type_name(_VaultError("x")) == f"{__name__}._VaultError"


def test_rendering_names_every_exception_in_the_chain_and_no_message() -> None:
    rendered = render_exception(_raise_chain())

    assert SENTINEL not in rendered
    assert rendered.count(TRACEBACK_HEADER) == 3
    lines = rendered.splitlines()
    assert "KeyError" in lines
    assert "FileNotFoundError" in lines
    assert lines[-1] == f"{__name__}._VaultError"
    assert rendered.index(CONTEXT_SEPARATOR) < rendered.index(CAUSE_SEPARATOR)


def test_frames_are_file_line_function_only() -> None:
    rendered = render_exception(_raise_chain())

    frame_lines = [line for line in rendered.splitlines() if line.startswith("  ")]
    assert frame_lines
    for line in frame_lines:
        location, function = line.strip().rsplit(" ", 1)
        path, lineno = location.rsplit(":", 1)
        assert path.endswith(".py")
        assert lineno.isdigit()
        assert function == "_raise_chain"


def test_suppressed_context_is_not_rendered() -> None:
    try:
        try:
            raise KeyError(SENTINEL)
        except KeyError:
            raise ValueError(SENTINEL) from None
    except ValueError as exc:
        rendered = render_exception(exc)

    assert rendered.count(TRACEBACK_HEADER) == 1
    assert "KeyError" not in rendered


def test_a_cyclic_chain_terminates() -> None:
    first, second = ValueError(SENTINEL), KeyError(SENTINEL)
    first.__context__, second.__context__ = second, first

    rendered = render_exception(first)

    assert rendered.count(TRACEBACK_HEADER) == 2
    assert SENTINEL not in rendered


def test_an_unraised_exception_renders_with_no_frames() -> None:
    assert render_exception(ValueError(SENTINEL)) == f"{TRACEBACK_HEADER}\nValueError"


# --------------------------------------------------------------------------- #
# The record rewrite
# --------------------------------------------------------------------------- #


def _record(
    msg: object,
    args: tuple[object, ...],
    exc_info: _ExcInfo = None,
) -> logging.LogRecord:
    """Build a record with *msg*, *args* and *exc_info*, as a logger would."""
    return logging.LogRecord("tests", logging.ERROR, __file__, 1, msg, args, exc_info)


def test_the_filter_never_drops_a_record() -> None:
    assert ContentFreeRecordFilter().filter(_record("plain", ()))


def test_an_attached_exception_becomes_its_content_free_rendering() -> None:
    exc = _raise_chain()
    record = _record("job %s failed", ("abc",), (type(exc), exc, exc.__traceback__))

    ContentFreeRecordFilter().filter(record)

    assert record.exc_info is None
    assert record.exc_text == render_exception(exc)
    text = _formatted(record)
    assert "job abc failed" in text
    assert SENTINEL not in text


def test_an_exception_argument_becomes_its_type_name() -> None:
    record = _record("failed: %s (%r)", (ValueError(SENTINEL), "abc"))

    ContentFreeRecordFilter().filter(record)

    assert record.getMessage() == "failed: ValueError ('abc')"


def test_an_exception_in_mapping_arguments_becomes_its_type_name() -> None:
    record = _record("failed: %(why)s", ({"why": ValueError(SENTINEL)},))

    ContentFreeRecordFilter().filter(record)

    assert record.getMessage() == "failed: ValueError"


def test_an_exception_as_the_message_becomes_its_type_name() -> None:
    record = _record(ValueError(SENTINEL), ())

    ContentFreeRecordFilter().filter(record)

    assert record.getMessage() == "ValueError"


def test_an_exc_info_with_no_exception_is_cleared() -> None:
    record = _record("plain", (), (None, None, None))

    ContentFreeRecordFilter().filter(record)

    assert record.exc_info is None
    assert record.exc_text is None


# --------------------------------------------------------------------------- #
# Installation
# --------------------------------------------------------------------------- #


def test_installed_logging_scrubs_every_record(
    captured: list[logging.LogRecord],
) -> None:
    logger = logging.getLogger("tests.content_free_logs.child")
    with content_free_logging(enabled=True):
        try:
            raise ValueError(SENTINEL)
        except ValueError as exc:
            logger.exception("job %s failed: %s", "abc", exc)

    (record,) = captured
    text = _formatted(record)
    assert "job abc failed: ValueError" in text
    assert "ValueError" in text.splitlines()
    assert SENTINEL not in text


def test_disabled_logging_keeps_the_full_traceback(
    captured: list[logging.LogRecord],
) -> None:
    logger = logging.getLogger("tests.content_free_logs")
    with content_free_logging(enabled=False):
        try:
            raise ValueError(SENTINEL)
        except ValueError:
            logger.exception("job failed")

    assert SENTINEL in _formatted(captured[0])


def test_leaving_the_context_restores_the_factory_and_hooks() -> None:
    factory = logging.getLogRecordFactory()
    hook = sys.excepthook
    thread_hook = threading.excepthook

    with content_free_logging(enabled=True):
        assert logging.getLogRecordFactory() is not factory
        assert sys.excepthook is not hook
        assert threading.excepthook is not thread_hook

    assert logging.getLogRecordFactory() is factory
    assert sys.excepthook is hook
    assert threading.excepthook is thread_hook


def test_an_uncaught_exception_is_written_content_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    exc = _raise_chain()

    with content_free_logging(enabled=True):
        sys.excepthook(type(exc), exc, exc.__traceback__)

    assert stderr.getvalue() == render_exception(exc) + "\n"


def test_an_uncaught_thread_exception_is_written_content_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)

    def _die() -> None:
        raise ValueError(SENTINEL)

    with content_free_logging(enabled=True):
        thread = threading.Thread(target=_die)
        thread.start()
        thread.join()

    written = stderr.getvalue()
    assert "ValueError" in written.splitlines()
    assert SENTINEL not in written


@pytest.mark.parametrize("name", ["sse_starlette.sse", "mcp", "mcp.server.lowlevel"])
def test_a_payload_logger_keeps_its_template_but_no_argument(name: str) -> None:
    record = logging.LogRecord(
        name, logging.DEBUG, __file__, 1, "chunk: %s", (SENTINEL.encode(),), None
    )

    ContentFreeRecordFilter().filter(record)

    assert record.getMessage() == "chunk: bytes"


def test_a_payload_logger_mapping_argument_becomes_its_type_name() -> None:
    record = logging.LogRecord(
        "mcp", logging.INFO, __file__, 1, "got %(m)s", ({"m": SENTINEL},), None
    )

    ContentFreeRecordFilter().filter(record)

    assert record.getMessage() == "got str"


def test_a_payload_loggers_preformatted_message_is_withheld() -> None:
    record = _record(f"Received exception from stream: {SENTINEL}", ())
    record.name = "mcp.server.lowlevel.server"

    ContentFreeRecordFilter().filter(record)

    assert record.getMessage() == WITHHELD_MESSAGE


def test_a_lookalike_logger_name_is_not_a_payload_logger() -> None:
    record = _record("plain %s", ("kept",))
    record.name = "mcpx"

    ContentFreeRecordFilter().filter(record)

    assert record.getMessage() == "plain kept"
