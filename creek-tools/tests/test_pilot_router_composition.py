"""The pilot's own argument set composes its real replay router (#2297).

``pilot_cli.compose`` hands its parsed arguments straight to
``routing_cli.compose_replay``. Every setting the router reads must therefore
exist on the pilot's namespace, or the pilot cannot start. These tests use the
real pilot parser and the real router composition; ``compose_replay`` is never
patched. The last runs ``pilot_cli.compose`` itself, faking only the control
plane and the worker, whose real compositions other tests cover.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx
import pytest

from creek_mcp.provisioning import pilot_cli, routing_cli
from creek_mcp.provisioning.models import mcp_resource_url, public_vault_url
from tests.test_fly_machine_size_parity import _pilot_arguments
from tests.test_provisioning_pilot_cli import _app, _arguments, _WorkerBundle
from tests.test_provisioning_production_adapters import _NOW, _owner_file

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

_EDGE = "https://creek-control-pilot.fly.dev"
_ISSUER = ("--oauth-authorization-server", "https://api.adepthood.example")
_STATUS_URL = (
    "https://api.adepthood.example/internal/vault-provisioning/agent-token-status"
)


def _pilot_namespace(tmp_path: Path, *extra: str) -> argparse.Namespace:
    """Parse *extra* with the pilot parser and derive what its compose does."""
    args = pilot_cli.build_parser().parse_args([*_pilot_arguments(tmp_path), *extra])
    args.routing_public_url = _EDGE
    args.oauth_resource_url = mcp_resource_url(public_vault_url(_EDGE))
    return args


def _compose(args: argparse.Namespace) -> routing_cli.ReplayRoutingBundle:
    """Compose the real replay router over *args* without a network."""
    return routing_cli.compose_replay(
        args,
        pilot_cli.build_parser(),
        clock=lambda: _NOW,
        provider_transport=httpx.MockTransport(
            lambda request: httpx.Response(404, request=request)
        ),
    )


@pytest.mark.parametrize("issuer", [(), _ISSUER])
def test_the_pilot_arguments_compose_the_replay_router(
    tmp_path: Path, issuer: tuple[str, ...]
) -> None:
    """Without the status flags the router starts, with or without an issuer."""
    args = _pilot_namespace(tmp_path, *issuer)

    bundle = _compose(args)

    assert args.oauth_agent_token_status_url is None
    assert args.oauth_agent_token_status_bearer_file is None
    bundle.close()


def test_the_pilot_status_flags_turn_on_the_edge_revocation_check(
    tmp_path: Path,
) -> None:
    """The pilot passes ``--oauth-agent-token-status-*`` through to its edge."""
    bearer = _owner_file(tmp_path / "status-bearer", b"unit-test-status-" + b"s" * 20)
    args = _pilot_namespace(
        tmp_path,
        *_ISSUER,
        "--oauth-agent-token-status-url",
        _STATUS_URL,
        "--oauth-agent-token-status-bearer-file",
        str(bearer),
    )
    bundle = _compose(args)

    agent = routing_cli.agent_routing(args, bundle.verifier)

    assert agent is not None
    assert agent.verifier.revocation_enforced is True
    bundle.close()


def test_the_pilot_composes_its_real_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pilot_cli.compose`` builds its edge over the unpatched replay router."""
    parser = pilot_cli.build_parser()
    args = parser.parse_args(_arguments(tmp_path))
    args.secret_state_directory.mkdir(mode=0o700, parents=True)
    _owner_file(args.fly_token_file, b"fly-pilot-token")
    _owner_file(args.secret_master_key_file, b"m" * 32)
    args.fly_token_expires_at = (datetime.now(tz=UTC) + timedelta(days=1)).isoformat()
    worker = _WorkerBundle(object(), datetime.now(tz=UTC), timedelta(seconds=1))
    monkeypatch.setattr(
        pilot_cli.control_cli, "compose", lambda *_args, **_kwargs: _app("control")
    )
    monkeypatch.setattr(pilot_cli.worker_cli, "compose", lambda *_a, **_k: worker)

    bundle = pilot_cli.compose(args, parser)

    assert isinstance(bundle.router, routing_cli.ReplayRoutingBundle)
    assert bundle.router.driver._policy.fly_replay_enabled is True
    bundle.close()
    assert worker.closed is True
