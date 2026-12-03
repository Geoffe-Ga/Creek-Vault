"""No MCP tool body runs on the event loop that also serves ``/v1`` (#2194).

The managed-vault runtime serves ``/v1`` and ``/mcp`` from one process, on one
asyncio loop. FastMCP calls a synchronous tool function inline on that loop,
so a ``creek.wheel`` walk over a large vault froze every ``/v1`` request until
it returned. Every registered tool is now a coroutine whose blocking body runs
in a worker thread, through one shared wrapper applied at registration, so a
tool added later cannot register a blocking body by accident.

The concurrency tests drive a blocked tool and a ``/v1`` request on one loop,
ordered by events. The only timeout is the safety bound on the blocked tool:
it is reached only when the loop is frozen, which is the failure under test.
"""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, Any, Final

import httpx
import pytest

from creek_mcp import server as server_module
from creek_mcp.server import Transport, build_server
from tests.v1_api_support import HEALTH_PATH, build_app, headers, seed_vault

if TYPE_CHECKING:
    from pathlib import Path

    from mcp.server.fastmcp import FastMCP

_EVENT_WAIT_SECONDS: Final[float] = 10.0
"""Upper bound on an event wait; a correct run never comes near it."""


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded, empty vault."""
    return seed_vault(tmp_path / "vault")


def test_every_registered_tool_is_a_coroutine(vault: Path) -> None:
    """A synchronous registration would run its body on the loop."""
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    blocking = sorted(
        tool.name for tool in server._tool_manager.list_tools() if not tool.is_async
    )

    assert blocking == []


def test_an_offloaded_tool_keeps_its_name_schema_and_answer(vault: Path) -> None:
    """The wrapper moves where the body runs, nothing a client can see."""
    server = build_server(transport=Transport.STDIO, vault_path=vault)
    [wheel] = [t for t in server._tool_manager.list_tools() if t.name == "creek.wheel"]

    answer = asyncio.run(server.call_tool("creek.wheel", {}))

    assert list(wheel.parameters["properties"]) == ["privacy_tier_ceiling"]
    assert wheel.description.startswith("Return a per-frequency balance read")
    assert isinstance(answer, tuple)
    assert answer[1]["status"] == "ok"


class _BlockedBody:
    """A tool body that holds until released, and says whether it had to wait."""

    def __init__(self) -> None:
        """Start unreleased."""
        self.started = threading.Event()
        self.release = threading.Event()
        self.timed_out = False

    def __call__(self, **_kwargs: Any) -> dict[str, Any]:
        """Signal the start, hold, then answer."""
        self.started.set()
        self.timed_out = not self.release.wait(timeout=_EVENT_WAIT_SECONDS)
        return {"status": "ok"}


async def _health_during(
    server: FastMCP, tool: str, body: _BlockedBody, vault: Path
) -> int:
    """Return the ``/v1`` health status served while *tool* is in flight."""
    call = asyncio.create_task(server.call_tool(tool, {}))
    assert await asyncio.to_thread(body.started.wait, _EVENT_WAIT_SECONDS)
    transport = httpx.ASGITransport(app=build_app(vault_path=vault))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
        response = await api.get(HEALTH_PATH, headers=headers())
    body.release.set()
    await call
    return response.status_code


@pytest.mark.parametrize(
    ("tool", "body_name"),
    [("creek.wheel", "wheel_tool"), ("creek.handshake", "handshake_tool")],
    ids=["sync-tool", "async-tool"],
)
def test_a_v1_request_is_answered_while_a_slow_tool_runs(
    vault: Path, monkeypatch: pytest.MonkeyPatch, tool: str, body_name: str
) -> None:
    """The loop serves ``/v1`` while the tool's body holds its worker thread."""
    body = _BlockedBody()
    monkeypatch.setattr(server_module, body_name, body)
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    status = asyncio.run(_health_during(server, tool, body, vault))

    assert status == httpx.codes.OK
    assert body.timed_out is False
