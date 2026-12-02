"""The Fly-Replay router never reads, buffers or logs a request body (#2212).

Every managed-vault request reaches the control plane first, which answers
``307`` with a ``Fly-Replay`` header; Fly's proxy then replays the original
request to the owner's vault. The body is never needed here, so it is never
received: these tests drive the router's ASGI app with a ``receive`` callable
that records every call and holds a sentinel body, and assert it is never
called — and that the sentinel is in no response and no log record. An
over-cap body is refused from its declared ``Content-Length`` alone.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Final

from creek_mcp.httpapi.middleware.limits import DEFAULT_MAX_BODY_BYTES
from creek_mcp.httpapi.routing import build_fly_replay_routing_app
from creek_mcp.provisioning.routing import FlyReplayTarget, RoutingPrincipal
from creek_mcp.provisioning.store import ProvisioningStore
from tests.log_canary_support import SENTINEL, every_log_record
from tests.test_provisioning_routing import (
    _HEADERS,
    FakeRoutingVerifier,
    _ready_allocation,
)

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.types import Message

    from creek_mcp.provisioning.models import RoutableAllocation

_HTTP_REPLAY: Final[int] = 307
"""The router's answer: replay this request to the owner's vault."""

_HTTP_TOO_LARGE: Final[int] = 422
"""The published refusal for an over-cap body."""

_BODY: Final[bytes] = f'{{"content": "{SENTINEL}"}}'.encode()
"""A request body carrying the owner's writing."""


class _ReplayProvider:
    """Answer one fixed replay target and count the calls."""

    def __init__(self) -> None:
        """Start uncalled."""
        self.calls = 0

    def prepare_replay(self, allocation: RoutableAllocation) -> FlyReplayTarget:
        """Return the target for any allocation."""
        del allocation
        self.calls += 1
        return FlyReplayTarget("creek-vault-a1b2", "0" * 14)


def _scope(path: str, headers: dict[str, str]) -> dict[str, Any]:
    """Return an HTTP ``POST`` scope for *path* carrying *headers*."""
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in headers.items()
        ],
        "client": ("203.0.113.7", 40000),
        "server": ("edge.example", 443),
    }


def _drive(
    tmp_path: Path, path: str, headers: dict[str, str]
) -> tuple[int, list[Message], list[str], _ReplayProvider]:
    """Send one request through the replay app; return what was observed.

    Returns:
        How many times ``receive`` was called, every message sent back, every
        log record emitted, and the provider.
    """
    store = ProvisioningStore(tmp_path / "routing.sqlite3")
    _ready_allocation(store)
    provider = _ReplayProvider()
    verifier = FakeRoutingVerifier(RoutingPrincipal("adepthood", "user-001", "s" * 64))
    app = build_fly_replay_routing_app(store, verifier, provider)
    received: list[int] = []
    sent: list[Message] = []

    async def receive() -> Message:
        received.append(1)
        return {"type": "http.request", "body": _BODY, "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    with every_log_record() as logs:
        asyncio.run(app(_scope(path, headers), receive, send))
    return len(received), sent, logs, provider


def _status(sent: list[Message]) -> int:
    """Return the status the app answered with."""
    (start,) = (message for message in sent if message["type"] == "http.response.start")
    status: int = start["status"]
    return status


def test_a_replayed_request_never_receives_its_body(tmp_path: Path) -> None:
    headers = {**_HEADERS, "Content-Length": str(len(_BODY))}

    received, sent, logs, provider = _drive(tmp_path, "/v1/classifications", headers)

    assert _status(sent) == _HTTP_REPLAY
    assert received == 0
    assert provider.calls == 1
    assert SENTINEL not in repr(sent)
    assert not any(SENTINEL in text for text in logs)


def test_an_undeclared_length_body_is_replayed_unread(tmp_path: Path) -> None:
    headers = {**_HEADERS, "Transfer-Encoding": "chunked"}

    received, sent, _logs, _provider = _drive(tmp_path, "/v1/uploads", headers)

    assert _status(sent) == _HTTP_REPLAY
    assert received == 0


def test_an_over_cap_declared_length_is_refused_from_the_header(
    tmp_path: Path,
) -> None:
    headers = {**_HEADERS, "Content-Length": str(DEFAULT_MAX_BODY_BYTES + 1)}

    received, sent, logs, provider = _drive(tmp_path, "/v1/uploads", headers)

    assert _status(sent) == _HTTP_TOO_LARGE
    assert received == 0
    assert provider.calls == 0
    assert "Fly-Replay" not in repr(sent)
    assert not any(SENTINEL in text for text in logs)
