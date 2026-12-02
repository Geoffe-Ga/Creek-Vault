"""No log call formats a caught exception into its message (#2211).

An exception's message can quote the owner's writing, and a log line is read
at a lower classification than the vault. On a managed vault
:mod:`creek_mcp.content_free_logs` rewrites an exception *object* passed to a
log call into its type name — but once the call site has already turned it
into text (``str(exc)``, ``f"{exc}"``), there is nothing left to recognise.
So the source is held to the same rule everywhere, managed or not: inside
``except ... as exc``, a log call may name ``type(exc).__name__`` or a
structured field of the exception, never the exception itself.

The walk is syntactic and deliberately narrow — a call whose method is a
logging level and whose receiver's name contains ``log``, inside the handler
that bound the name — so it fails on the real mistake and stays quiet on
``parser.error(str(exc))``, which goes to a terminal, not a log.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Final

import pytest

_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
"""The ``creek-tools`` directory."""

_PACKAGES: Final[tuple[str, ...]] = ("creek", "creek_mcp")
"""The shipped packages whose log calls are held to the rule."""

_LOG_METHODS: Final[frozenset[str]] = frozenset(
    {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
)
"""Method names that make a record."""

_SAFE_KEYWORDS: Final[frozenset[str]] = frozenset(
    {"exc_info", "stack_info", "stacklevel"}
)
"""Keyword arguments whose exception is rendered by the content-free rule."""

_TEXT_ATTRIBUTES: Final[frozenset[str]] = frozenset(
    {
        "args",
        "doc",
        "filename",
        "filename2",
        "message",
        "msg",
        "strerror",
        "__cause__",
        "__context__",
        "__notes__",
        "__str__",
        "__repr__",
    }
)
"""Exception attributes that carry free text, never a structured field."""


def _receiver_name(node: ast.expr) -> str:
    """Return the last identifier of a call's receiver expression."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _is_log_call(node: ast.AST) -> bool:
    """Report whether *node* is ``<something log-named>.<level>(...)``."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _LOG_METHODS
        and "log" in _receiver_name(node.func.value).lower()
    )


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    """Map every node of *tree* to its parent."""
    return {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }


def _leaks(name: ast.Name, parents: dict[ast.AST, ast.AST]) -> bool:
    """Report whether this use of the caught exception carries its text."""
    parent = parents.get(name)
    if isinstance(parent, ast.Attribute):
        return parent.attr in _TEXT_ATTRIBUTES
    return not (
        isinstance(parent, ast.Call)
        and isinstance(parent.func, ast.Name)
        and parent.func.id == "type"
    )


def _formatted_exceptions(source: str) -> list[int]:
    """Return the line of every log call that formats a caught exception.

    Args:
        source: A module's text.

    Returns:
        The offending calls' line numbers.
    """
    tree = ast.parse(source)
    parents = _parents(tree)
    offending: list[int] = []
    for handler in ast.walk(tree):
        if not isinstance(handler, ast.ExceptHandler) or handler.name is None:
            continue
        for call in filter(_is_log_call, ast.walk(handler)):
            assert isinstance(call, ast.Call)
            formatted = [
                *call.args,
                *(kw.value for kw in call.keywords if kw.arg not in _SAFE_KEYWORDS),
            ]
            if any(
                isinstance(node, ast.Name)
                and node.id == handler.name
                and _leaks(node, parents)
                for argument in formatted
                for node in ast.walk(argument)
            ):
                offending.append(call.lineno)
    return offending


@pytest.mark.parametrize(
    "snippet",
    [
        "logger.warning('failed: %s', exc)",
        "logger.error('failed: %s', str(exc))",
        "logger.info(f'failed: {exc}')",
        "_LOGGER.debug('failed: %r', repr(exc))",
        "self._logger.exception('failed: %s', exc.args)",
        "logging.warning('failed', extra={'why': exc})",
        "logger.log(30, 'failed: %s', exc.strerror)",
    ],
)
def test_the_walk_finds_a_formatted_exception(snippet: str) -> None:
    source = f"try:\n    pass\nexcept ValueError as exc:\n    {snippet}\n"
    assert _formatted_exceptions(source) == [4]


@pytest.mark.parametrize(
    "snippet",
    [
        "logger.warning('failed: %s', type(exc).__name__)",
        "logger.exception('failed', exc_info=exc)",
        "logger.warning('refused: %s', exc.reason)",
        "logger.warning('outcome=%s', exc.outcome.value)",
        "parser.error(str(exc))",
        "logger.warning('failed: %s', other)",
    ],
)
def test_the_walk_accepts_a_content_free_call(snippet: str) -> None:
    source = f"try:\n    pass\nexcept ValueError as exc:\n    {snippet}\n"
    assert _formatted_exceptions(source) == []


def test_no_shipped_log_call_formats_a_caught_exception() -> None:
    offending = [
        f"{path.relative_to(_ROOT)}:{line}"
        for package in _PACKAGES
        for path in sorted((_ROOT / package).rglob("*.py"))
        for line in _formatted_exceptions(path.read_text(encoding="utf-8"))
    ]
    assert offending == [], (
        f"log the exception's type and a fixed reason, never its text: {offending}"
    )
