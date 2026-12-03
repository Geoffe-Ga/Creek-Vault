"""The worker and the router share one Fly Machine size (#2196).

The worker creates each vault Machine at the size its ``--fly-*`` flags
name, and the router verifies a Machine's guest and volume against its own
policy before routing to it. Both policies must come from the same flags, or
a fleet deployed at a non-default size is refused as unroutable.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx
import pytest

from creek_mcp.provisioning import pilot_cli, routing_cli, worker_cli
from creek_mcp.provisioning.fly import FlyProviderPolicy
from creek_mcp.provisioning.models import RoutableAllocation
from tests.fly_support import (
    API_BASE_URL,
    IMAGE,
    ORGANIZATION,
    PROVIDER_TOKEN,
    FakeFlyAPI,
    fly_job,
)
from tests.test_provisioning_production_adapters import (
    _NOW,
    _ca_files,
    _owner_file,
)

if TYPE_CHECKING:
    from pathlib import Path

_SIZE_FIELDS = ("cpu_kind", "cpus", "memory_mb", "rootfs_size_gb", "volume_size_gb")
_RESIZED = (
    "--fly-cpu-kind",
    "performance",
    "--fly-cpus",
    "2",
    "--fly-memory-mb",
    "2048",
    "--fly-rootfs-size-gb",
    "2",
    "--fly-volume-size-gb",
    "20",
)
_RESIZED_VALUES = {
    "cpu_kind": "performance",
    "cpus": 2,
    "memory_mb": 2048,
    "rootfs_size_gb": 2,
    "volume_size_gb": 20,
}


def _pilot_arguments(tmp_path: Path) -> list[str]:
    """Return one pilot argument set whose files the composition can read."""
    state = tmp_path / "runtime-secrets"
    state.mkdir(mode=0o700)
    cert, key = _ca_files(tmp_path)
    return [
        "--database",
        str(tmp_path / "jobs.sqlite3"),
        "--fly-token-file",
        str(_owner_file(tmp_path / "fly-token", PROVIDER_TOKEN.encode())),
        "--fly-organization",
        ORGANIZATION,
        "--fly-image",
        IMAGE,
        "--fly-token-expires-at",
        (_NOW + timedelta(days=1)).isoformat(),
        "--fly-api-base-url",
        API_BASE_URL,
        "--secret-state-directory",
        str(state),
        "--secret-master-key-file",
        str(_owner_file(tmp_path / "master-key", b"m" * 32)),
        "--tls-ca-certificate-file",
        str(cert),
        "--tls-ca-private-key-file",
        str(key),
        "--handoff-url",
        "https://adepthood.test/internal/vault-provisioning/completions",
        "--handoff-token-file",
        str(_owner_file(tmp_path / "handoff-token", b"handoff-token")),
    ]


def _size(policy: FlyProviderPolicy) -> dict[str, object]:
    """Return *policy*'s Machine-size settings by field name."""
    return {name: getattr(policy, name) for name in _SIZE_FIELDS}


def test_a_resized_vault_provisioned_by_the_worker_is_routed_by_the_router(
    tmp_path: Path,
) -> None:
    """One pilot argument set provisions at a non-default size, then routes."""
    parser = pilot_cli.build_parser()
    args = parser.parse_args([*_pilot_arguments(tmp_path), *_RESIZED])
    # What ``pilot_cli.compose`` derives before composing either half.
    args.routing_public_url = "https://creek-control-pilot.fly.dev"
    # The pilot parser does not yet register the router's revocation flags;
    # their absent defaults are what ``routing_cli.build_parser`` gives.
    args.oauth_agent_token_status_url = None
    args.oauth_agent_token_status_bearer_file = None
    api = FakeFlyAPI()
    transport = httpx.MockTransport(api.handle)
    worker = worker_cli.compose(
        args, parser, clock=lambda: _NOW, transport=transport, fly_replay_enabled=True
    )
    router = routing_cli.compose_replay(
        args, parser, clock=lambda: _NOW, provider_transport=transport
    )
    try:
        job = fly_job()
        allocation = worker.driver.provision(job)
        (machines,) = api.machines.values()
        assert machines[0]["config"]["guest"]["memory_mb"] == 2048
        (volumes,) = api.volumes.values()
        assert volumes[0]["size_gb"] == 20

        target = router.driver.prepare_replay(
            RoutableAllocation(
                job.job_id,
                job.activation_id,
                job.requester_identity,
                job.consumer_identity,
                allocation.allocation_id,
            )
        )

        assert target.machine_id == machines[0]["id"]
        assert _size(worker.driver._policy) == _RESIZED_VALUES
        assert _size(router.driver._policy) == _size(worker.driver._policy)
    finally:
        router.close()
        worker.close()


def _routing_arguments(tmp_path: Path) -> list[str]:
    """Return a standalone router argument set whose files it can read."""
    state = tmp_path / "runtime-secrets"
    state.mkdir(mode=0o700)
    ca_certificate, _ = _ca_files(tmp_path)
    return [
        "--database",
        str(tmp_path / "jobs.sqlite3"),
        "--fly-token-file",
        str(_owner_file(tmp_path / "fly-token", PROVIDER_TOKEN.encode())),
        "--fly-organization",
        ORGANIZATION,
        "--fly-image",
        IMAGE,
        "--fly-token-expires-at",
        (_NOW + timedelta(days=1)).isoformat(),
        "--secret-state-directory",
        str(state),
        "--secret-master-key-file",
        str(_owner_file(tmp_path / "master-key", b"m" * 32)),
        "--private-tls-ca-certificate-file",
        str(ca_certificate),
    ]


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("resized", [False, True])
def test_the_standalone_router_takes_the_size_the_worker_takes(
    tmp_path: Path, replay: bool, resized: bool
) -> None:
    """Both router compositions accept the worker's size flags and defaults."""
    worker_parser = worker_cli.build_parser()
    worker_args = worker_parser.parse_args(
        [
            "--database",
            "jobs.sqlite3",
            "--fly-token-file",
            "fly-token",
            "--fly-organization",
            ORGANIZATION,
            "--fly-image",
            IMAGE,
            "--fly-token-expires-at",
            _NOW.isoformat(),
            "--secret-state-directory",
            "state",
            "--secret-master-key-file",
            "master-key",
            "--tls-ca-certificate-file",
            "ca.crt",
            "--tls-ca-private-key-file",
            "ca.key",
            "--routing-public-url",
            "https://vault-router.example.com",
            "--routing-readiness-timeout-seconds",
            "20",
            "--handoff-url",
            "https://adepthood.test/callback",
            "--handoff-token-file",
            "handoff-token",
            *(_RESIZED if resized else ()),
        ]
    )
    parser = routing_cli.build_parser()
    args = parser.parse_args(
        [*_routing_arguments(tmp_path), *(_RESIZED if resized else ())]
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(404))

    if replay:
        replay_bundle = routing_cli.compose_replay(
            args, parser, clock=lambda: _NOW, provider_transport=transport
        )
        policy = replay_bundle.driver._policy
        replay_bundle.close()
    else:
        bundle = routing_cli.compose(
            args,
            parser,
            clock=lambda: _NOW,
            provider_transport=transport,
            private_transport=transport,
        )
        policy = bundle.driver._policy
        asyncio.run(bundle.aclose())

    expected = (
        _RESIZED_VALUES
        if resized
        else _size(FlyProviderPolicy(organization=ORGANIZATION, image=IMAGE))
    )
    assert _size(policy) == expected
    assert {name: getattr(worker_args, f"fly_{name}") for name in _SIZE_FIELDS} == (
        expected
    )
