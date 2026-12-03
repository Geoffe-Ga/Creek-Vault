"""Run an MCP tool's blocking body in a worker thread, never on the loop (#2194).

The managed-vault runtime serves ``/v1`` and ``/mcp`` from one process and one
asyncio loop. FastMCP calls a synchronous tool function inline on that loop
(``mcp.server.fastmcp.utilities.func_metadata``), so a ``creek.wheel`` walk
over a large vault stalled every ``/v1`` request until it returned — and the
``/mcp`` mount sits above the request deadline, so nothing bounded it.

:func:`off_loop_tool` is applied to every tool at registration
(:meth:`creek_mcp.server._BoundedFastMCP.add_tool`): a synchronous function is
replaced by a coroutine that awaits it in a worker thread, so a tool added
later cannot register a blocking body by accident. A coroutine tool is left as
it is and moves its own blocking work with :func:`run_off_loop`.

**A tool body is never abandoned.** Several tools mutate the vault, and this
module cannot tell which, so every body runs with
:data:`~creek_mcp.httpapi.deadline.WRITE_ABANDONS_ON_CANCEL`: a cancelled
caller waits for the body to finish rather than leaving a half-applied
mutation running behind an answer, the rule ``write_off_loop`` keeps for
``/v1``. Per-tool deadlines for ``/mcp`` are a separate question.

The worker runs in a copy of the caller's :mod:`contextvars` context, so a
request-scoped key or operator grant bound for the dispatch
(:mod:`creek_mcp.httpapi.mcp_request_key`, :mod:`creek_mcp.access_log`) is
visible to the body exactly as before.
"""

from __future__ import annotations

import inspect
from functools import partial, wraps
from typing import TYPE_CHECKING, Any, TypeVar

from anyio.to_thread import run_sync

from creek_mcp.httpapi.deadline import WRITE_ABANDONS_ON_CANCEL

if TYPE_CHECKING:
    from collections.abc import Callable

_T = TypeVar("_T")


async def run_off_loop(func: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    """Await *func* in a worker thread, to completion even if cancelled.

    Args:
        func: The blocking callable.
        *args: Its positional arguments.
        **kwargs: Its keyword arguments.

    Returns:
        Whatever *func* returned.
    """
    return await run_sync(
        partial(func, *args, **kwargs), abandon_on_cancel=WRITE_ABANDONS_ON_CANCEL
    )


def off_loop_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return *fn* as a coroutine whose body runs off the event loop.

    The wrapper keeps *fn*'s name, docstring, annotations and, through
    ``__wrapped__``, its signature, so FastMCP derives the same tool name,
    description, input schema and output schema from it.

    Args:
        fn: A tool function, synchronous or a coroutine function.

    Returns:
        *fn* itself when it is already a coroutine function, else the wrapper.
    """
    if inspect.iscoroutinefunction(fn):
        return fn

    @wraps(fn)
    async def _off_loop(*args: Any, **kwargs: Any) -> Any:
        return await run_off_loop(fn, *args, **kwargs)

    return _off_loop
