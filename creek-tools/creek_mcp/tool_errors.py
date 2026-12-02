"""What an MCP client is told when a Creek tool fails unexpectedly (#2255).

The pinned SDK wraps any exception a tool raises as ``ToolError(f"Error
executing tool {name}: {e}")`` and serves that string to the client as
``isError`` content. An exception's message can quote what the failing code was
processing — a fragment's title or body, a journal entry, an upload's text — and
the client is often a model, possibly on a cloud route. Served verbatim, that
text would bypass the tier gating every route otherwise enforces.

So every dispatch goes through :func:`call_content_free`, which replaces that
error with one naming only the tool and the exception's type, for example
``creek.classify failed (ValueError)``: never the message, ``args`` or
traceback. It applies on every transport and every vault, managed or
self-hosted. The client channel is not an operator log, so there is no opt-out.

Deliberate refusals (#2091, :mod:`creek_mcp.config_refusal`) are answers a tool
*returns*, so they pass through untouched with their fixed text. A
``ToolError`` the SDK raises with no underlying exception — ``Unknown tool:``
for a name nothing registered — carries only the caller's own argument and is
re-raised unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypeVar

from mcp.server.fastmcp.exceptions import ToolError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_T = TypeVar("_T")


def content_free_message(tool: str, failure: BaseException) -> str:
    """Return the client-visible text for *tool* failing with *failure*.

    Args:
        tool: The registered tool's name.
        failure: What the tool raised. Only its type name is used.

    Returns:
        ``"<tool> failed (<TypeName>)"``.
    """
    return f"{tool} failed ({type(failure).__name__})"


async def call_content_free(tool: str, dispatch: Callable[[], Awaitable[_T]]) -> _T:
    """Run *dispatch*, turning an exception inside *tool* into fixed text.

    Args:
        tool: The tool being dispatched, named in the replacement error.
        dispatch: Runs the tool and returns its answer.

    Returns:
        The tool's answer, unchanged.

    Raises:
        ToolError: ``<tool> failed (<TypeName>)`` when the tool raised; the
            SDK's own error unchanged when no tool body raised at all.
    """
    try:
        return await dispatch()
    except ToolError as error:
        failure = error.__cause__
        if failure is None:
            raise
        raise ToolError(content_free_message(tool, failure)) from error
