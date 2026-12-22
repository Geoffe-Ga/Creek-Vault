"""The Fly-Replay router refuses every scope it does not serve (#2258).

The single-vault app pins the ASGI scope allowlist layer by layer in
``tests/test_v1_api_hardening.py``; this is the same pin over the replay
router's own stack. Every layer defers to
:func:`creek_mcp.httpapi.context.pass_through`, so ``lifespan`` is the one
non-``http`` scope relayed downstream and a ``websocket`` is refused. A layer
that waved a ``websocket`` through would be a hole the moment the stack was
reordered or the class reused, even while the layers above it happen to
refuse first.

With ``agent=`` set the router also mounts the three OAuth resource layers
(#2267), so both compositions are pinned.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import pytest
from anyio import run as run_async

from creek_mcp.httpapi.context import LIFESPAN_SCOPE, UnsupportedScopeError
from creek_mcp.httpapi.middleware.access_log import AccessLogMiddleware
from creek_mcp.httpapi.middleware.boundary import ErrorBoundaryMiddleware
from creek_mcp.httpapi.middleware.ceiling import CeilingAdmissionMiddleware
from creek_mcp.httpapi.middleware.limits import (
    ConcurrencyLimitMiddleware,
    DeclaredBodySizeLimitMiddleware,
    RequestTimeoutMiddleware,
)
from creek_mcp.httpapi.routing import (
    AgentRouting,
    RoutingAuthMiddleware,
    build_fly_replay_routing_app,
)
from creek_mcp.oauth_resource import (
    AllocationResourceMiddleware,
    ProtectedResourceMetadataMiddleware,
    ResourceChallengeMiddleware,
)
from creek_mcp.provisioning.routing import FlyReplayTarget, RoutingPrincipal
from creek_mcp.provisioning.store import ProvisioningStore
from tests.agent_token_support import agent_verifier
from tests.test_per_allocation_edge_routing import (
    _EDGE_MCP_URL,
    _FakeAllocations,
    _FakeSharedPrincipals,
)
from tests.test_provisioning_routing import FakeRoutingVerifier

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.applications import Starlette
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from creek_mcp.provisioning.models import RoutableAllocation

_WEBSOCKET_SCOPE: Final[str] = "websocket"
"""The non-``http`` scope type Starlette's router already serves."""

_PATH: Final[str] = "/v1/classifications"
"""A published route the replay router would otherwise answer."""

_SMALL_CAP: Final[int] = 1
"""A body cap every request declaring a body would exceed."""

_PLAIN: Final[str] = "agent=None"
"""The composition with no agent route."""

_AGENT: Final[str] = "agent"
"""The composition with per-allocation agent routing (#1963, #2003)."""

_EXPECTED_STACKS: Final[dict[str, tuple[object, ...]]] = {
    _PLAIN: (
        AccessLogMiddleware,
        ErrorBoundaryMiddleware,
        ConcurrencyLimitMiddleware,
        RequestTimeoutMiddleware,
        RoutingAuthMiddleware,
        DeclaredBodySizeLimitMiddleware,
        CeilingAdmissionMiddleware,
    ),
    _AGENT: (
        AccessLogMiddleware,
        ErrorBoundaryMiddleware,
        ProtectedResourceMetadataMiddleware,
        ResourceChallengeMiddleware,
        AllocationResourceMiddleware,
        ConcurrencyLimitMiddleware,
        RequestTimeoutMiddleware,
        RoutingAuthMiddleware,
        DeclaredBodySizeLimitMiddleware,
        CeilingAdmissionMiddleware,
    ),
}
"""The replay router's middleware per composition, in mounted order."""

_LAYERS: Final[tuple[tuple[str, int], ...]] = tuple(
    (composition, index)
    for composition, stack in _EXPECTED_STACKS.items()
    for index in range(len(stack))
)
"""Every mounted layer, as its composition and position."""

_LAYER_IDS: Final[tuple[str, ...]] = tuple(
    f"{composition}-{getattr(_EXPECTED_STACKS[composition][index], '__name__', index)}"
    for composition, index in _LAYERS
)


class _ScopeSpy:
    """An ASGI app that records the scope types it was handed.

    Attributes:
        seen: The ``scope["type"]`` of every call, in arrival order.
    """

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.seen: list[str] = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Record the scope type and answer nothing.

        Args:
            scope: The ASGI scope.
            receive: Unused.
            send: Unused.
        """
        del receive, send
        self.seen.append(str(scope["type"]))


class _ReplayProvider:
    """Answer one fixed replay target."""

    def prepare_replay(self, allocation: RoutableAllocation) -> FlyReplayTarget:
        """Return the target for any allocation.

        Args:
            allocation: Ignored.

        Returns:
            A fixed replay target.
        """
        del allocation
        return FlyReplayTarget("creek-vault-a1b2", "0" * 14)


async def _no_messages() -> Message:
    """Return a disconnect, so no layer can block waiting on the channel.

    Returns:
        A single ``http.disconnect`` message.
    """
    return {"type": "http.disconnect"}


async def _discard(message: Message) -> None:
    """Drop an outgoing ASGI message.

    Args:
        message: The message a layer tried to send; deliberately unread.
    """
    del message


def _agent_routing() -> AgentRouting:
    """Return an agent route with per-allocation resources and no records.

    Returns:
        The route; no request in this module gets as far as asking it.
    """
    return AgentRouting(
        agent_verifier(resource_url=_EDGE_MCP_URL),
        _FakeSharedPrincipals(),
        allocations=_FakeAllocations({}),
    )


def _replay_app(tmp_path: Path, composition: str) -> Starlette:
    """Return the replay router as it is assembled for the Fly edge.

    Args:
        tmp_path: Pytest's per-test directory, for the provisioning store.
        composition: :data:`_PLAIN` or :data:`_AGENT`.

    Returns:
        The assembled replay app.
    """
    store = ProvisioningStore(tmp_path / "routing.sqlite3")
    verifier = FakeRoutingVerifier(RoutingPrincipal("adepthood", "user-001", "s" * 64))
    agent = _agent_routing() if composition == _AGENT else None
    return build_fly_replay_routing_app(store, verifier, _ReplayProvider(), agent=agent)


def _wrap(tmp_path: Path, composition: str, index: int, spy: ASGIApp) -> ASGIApp:
    """Wrap *spy* in the replay stack's layer at *index*, as it is configured.

    Args:
        tmp_path: Pytest's per-test directory.
        composition: Which composition's stack to take the layer from.
        index: The layer's position in the mounted order.
        spy: The app below.

    Returns:
        The layer, built with the same arguments the replay app gives it.
    """
    layer = _replay_app(tmp_path, composition).user_middleware[index]
    factory: object = layer.cls
    assert factory is _EXPECTED_STACKS[composition][index]
    built: ASGIApp = layer.cls(spy, *layer.args, **layer.kwargs)
    return built


@pytest.mark.parametrize("composition", _EXPECTED_STACKS)
def test_the_scope_tests_cover_the_whole_replay_stack(
    tmp_path: Path, composition: str
) -> None:
    """The parametrization below *is* the replay stack, in order.

    The non-vacuity twin: a layer added to the stack and missing here would
    otherwise go untested while every listed layer kept reporting green.

    Args:
        tmp_path: Pytest's per-test directory.
        composition: The composition under test.
    """
    app = _replay_app(tmp_path, composition)
    mounted: tuple[object, ...] = tuple(layer.cls for layer in app.user_middleware)
    assert mounted == _EXPECTED_STACKS[composition]


@pytest.mark.parametrize(("composition", "index"), _LAYERS, ids=_LAYER_IDS)
def test_a_websocket_scope_never_reaches_the_app_below(
    tmp_path: Path, composition: str, index: int
) -> None:
    """Every replay layer refuses a ``websocket`` rather than relaying it.

    Args:
        tmp_path: Pytest's per-test directory.
        composition: The composition the layer is mounted in.
        index: The layer under test.
    """
    spy = _ScopeSpy()
    scope = {"type": _WEBSOCKET_SCOPE, "path": _PATH}
    with pytest.raises(UnsupportedScopeError):
        run_async(
            _wrap(tmp_path, composition, index, spy), scope, _no_messages, _discard
        )
    assert spy.seen == []


@pytest.mark.parametrize(("composition", "index"), _LAYERS, ids=_LAYER_IDS)
def test_a_lifespan_scope_still_passes_through(
    tmp_path: Path, composition: str, index: int
) -> None:
    """The one allowed passthrough stays allowed on every replay layer.

    Args:
        tmp_path: Pytest's per-test directory.
        composition: The composition the layer is mounted in.
        index: The layer under test.
    """
    spy = _ScopeSpy()
    run_async(
        _wrap(tmp_path, composition, index, spy),
        {"type": LIFESPAN_SCOPE},
        _no_messages,
        _discard,
    )
    assert spy.seen == [LIFESPAN_SCOPE]


def test_the_declared_body_cap_refuses_a_websocket_on_its_own() -> None:
    """The header-only cap defers to the shared allowlist, not to the stack.

    Pinned on the class itself, so reusing it in front of a different stack, or
    reordering this one, cannot reopen the relay.
    """
    spy = _ScopeSpy()
    layer = DeclaredBodySizeLimitMiddleware(spy, max_body_bytes=_SMALL_CAP)
    scope: dict[str, Any] = {"type": _WEBSOCKET_SCOPE, "path": _PATH}
    with pytest.raises(UnsupportedScopeError):
        run_async(layer, scope, _no_messages, _discard)
    assert spy.seen == []


def test_the_declared_body_cap_passes_a_lifespan_through() -> None:
    """``lifespan`` still reaches the app below the header-only cap."""
    spy = _ScopeSpy()
    layer = DeclaredBodySizeLimitMiddleware(spy, max_body_bytes=_SMALL_CAP)
    run_async(layer, {"type": LIFESPAN_SCOPE}, _no_messages, _discard)
    assert spy.seen == [LIFESPAN_SCOPE]


@pytest.mark.parametrize("composition", _EXPECTED_STACKS)
def test_a_websocket_scope_does_not_reach_the_assembled_replay_app(
    tmp_path: Path, composition: str
) -> None:
    """End to end: the assembled replay app refuses and sends nothing.

    Args:
        tmp_path: Pytest's per-test directory.
        composition: The composition under test.
    """
    sent: list[str] = []

    async def observed_send(message: Message) -> None:
        """Record any message the app tried to send.

        Args:
            message: The outgoing ASGI message.
        """
        sent.append(str(message["type"]))

    scope: dict[str, Any] = {
        "type": _WEBSOCKET_SCOPE,
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "path": _PATH,
        "raw_path": _PATH.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 40000),
        "server": ("127.0.0.1", 443),
    }
    with pytest.raises(UnsupportedScopeError):
        run_async(
            _replay_app(tmp_path, composition), scope, _no_messages, observed_send
        )
    assert sent == []
