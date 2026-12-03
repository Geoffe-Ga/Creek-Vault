"""The cold wake's budgets agree with each other (#2197).

A route to a stopped vault asks Fly's ``wait`` endpoint to hold the request
open for the readiness budget.  The HTTP client that carries that call must
not give up first, and the bounds the router derives from its timeouts must
cover every provider call the cold path makes.

The fake models time rather than spending it: a ``wait`` call "takes" as long
as the Machine's boot (or Fly's own timeout, whichever is shorter), and the
transport raises the read timeout the real one would whenever the client's
read budget for that request is shorter.  No test sleeps.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import httpx
import pytest

from creek_mcp.provisioning import routing_cli
from creek_mcp.provisioning.driver import ProviderError
from creek_mcp.provisioning.fly import READINESS_WAIT_MARGIN_SECONDS
from creek_mcp.provisioning.models import FailureReason, RoutableAllocation
from tests.fly_support import (
    API_BASE_URL,
    IMAGE,
    NOW,
    ORGANIZATION,
    PROVIDER_TOKEN,
    FakeFlyAPI,
    FakeSecretManager,
    fly_driver,
    fly_job,
)
from tests.test_provisioning_production_adapters import _ca_files, _owner_file

if TYPE_CHECKING:
    from pathlib import Path

    from creek_mcp.provisioning.fly import FlyProviderDriver

_PILOT_PROVIDER_TIMEOUT_SECONDS = 10.0
_PILOT_READINESS_SECONDS = 20
_PILOT_REQUEST_TIMEOUT_SECONDS = 20.0


class SlowBootFlyAPI(FakeFlyAPI):
    """A Fly API whose Machine reaches ``started`` *boot_seconds* after start.

    Every request's read budget is recorded, so a test can show that only the
    ``wait`` call was given a longer one.
    """

    def __init__(self, boot_seconds: float) -> None:
        super().__init__()
        self.boot_seconds = boot_seconds
        self.read_budgets: list[tuple[str, float | None]] = []
        self.client_read_timeouts = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer like Fly, raising the client's own read timeout when due."""
        read_budget = request.extensions["timeout"]["read"]
        self.read_budgets.append((request.url.path, read_budget))
        if request.url.path.endswith("/wait"):
            fly_wait = float(request.url.params["timeout"])
            answers_after = min(self.boot_seconds, fly_wait)
            if read_budget is not None and read_budget < answers_after:
                self.client_read_timeouts += 1
                raise httpx.ReadTimeout("modelled read timeout", request=request)
            if self.boot_seconds > fly_wait:
                return httpx.Response(408, request=request)
        return super().handle(request)


def _routed(api: FakeFlyAPI, secrets: FakeSecretManager) -> RoutableAllocation:
    """Provision one stopped allocation into *api* and return its route."""
    job = fly_job()
    allocation = fly_driver(api, secrets, fly_replay_enabled=True).provision(job)
    return RoutableAllocation(
        job.job_id,
        job.activation_id,
        job.requester_identity,
        job.consumer_identity,
        allocation.allocation_id,
    )


def _pilot_arguments(tmp_path: Path, *extra: str) -> list[str]:
    """Return replay-router arguments at the pilot's provider budgets."""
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
        "--fly-api-base-url",
        API_BASE_URL,
        "--fly-token-expires-at",
        (NOW + timedelta(days=1)).isoformat(),
        "--secret-state-directory",
        str(state),
        "--secret-master-key-file",
        str(_owner_file(tmp_path / "master-key", b"m" * 32)),
        "--private-tls-ca-certificate-file",
        str(ca_certificate),
        "--provider-timeout-seconds",
        str(_PILOT_PROVIDER_TIMEOUT_SECONDS),
        "--routing-readiness-timeout-seconds",
        str(_PILOT_READINESS_SECONDS),
        "--request-timeout-seconds",
        str(_PILOT_REQUEST_TIMEOUT_SECONDS),
        *extra,
    ]


def _pilot_driver(
    tmp_path: Path, api: FakeFlyAPI, secrets: FakeSecretManager
) -> tuple[routing_cli.ReplayRoutingBundle, FlyProviderDriver]:
    """Compose the replay router over *api*, exactly as the pilot does."""
    parser = routing_cli.build_parser()
    bundle = routing_cli.compose_replay(
        parser.parse_args(_pilot_arguments(tmp_path)),
        parser,
        clock=lambda: NOW,
        provider_transport=httpx.MockTransport(api.handle),
    )
    return bundle, bundle.driver.with_secret_manager(secrets)


def test_a_machine_started_fifteen_seconds_after_start_is_routed(
    tmp_path: Path,
) -> None:
    """A 15 s boot fits the 20 s readiness budget on a 10 s provider client."""
    api = SlowBootFlyAPI(boot_seconds=15)
    secrets = FakeSecretManager(set())
    routed = _routed(api, secrets)
    bundle, driver = _pilot_driver(tmp_path, api, secrets)
    api.read_budgets.clear()

    target = driver.prepare_replay(routed)

    assert target.machine_id == api.machines[target.app_name][0]["id"]
    wait_budgets = {
        budget for path, budget in api.read_budgets if path.endswith("/wait")
    }
    other_budgets = {
        budget for path, budget in api.read_budgets if not path.endswith("/wait")
    }
    assert wait_budgets == {_PILOT_READINESS_SECONDS + READINESS_WAIT_MARGIN_SECONDS}
    assert other_budgets == {_PILOT_PROVIDER_TIMEOUT_SECONDS}
    bundle.close()


def test_a_boot_past_the_readiness_budget_is_fly_s_timeout_not_the_client_s(
    tmp_path: Path,
) -> None:
    """Fly's own 408 answers inside the read budget: one bounded, retryable miss."""
    api = SlowBootFlyAPI(boot_seconds=60)
    secrets = FakeSecretManager(set())
    routed = _routed(api, secrets)
    bundle, driver = _pilot_driver(tmp_path, api, secrets)

    with pytest.raises(ProviderError) as raised:
        driver.prepare_replay(routed)

    assert raised.value.reason is FailureReason.PROVIDER_UNAVAILABLE
    assert raised.value.retryable is True
    assert api.client_read_timeouts == 0
    bundle.close()


def test_the_route_bound_counts_every_provider_call_of_a_cold_wake(
    tmp_path: Path,
) -> None:
    """The token-expiry window covers each bounded call a cold route makes."""
    api = SlowBootFlyAPI(boot_seconds=1)
    secrets = FakeSecretManager(set())
    routed = _routed(api, secrets)
    bundle, driver = _pilot_driver(tmp_path, api, secrets)
    api.requests.clear()

    driver.prepare_replay(routed)

    bounded_by_provider_timeout = [
        path for _, path in api.requests if not path.endswith("/wait")
    ]
    assert len(bounded_by_provider_timeout) == (
        routing_cli._MAX_PROVIDER_BOUNDARIES_PER_ROUTE
    )
    assert bundle.minimum_route_validity == timedelta(
        seconds=routing_cli._MAX_PROVIDER_BOUNDARIES_PER_ROUTE
        * _PILOT_PROVIDER_TIMEOUT_SECONDS
        + _PILOT_READINESS_SECONDS
        + READINESS_WAIT_MARGIN_SECONDS
        + _PILOT_REQUEST_TIMEOUT_SECONDS
    )
    bundle.close()


@pytest.mark.parametrize("compose_name", ["compose", "compose_replay"])
def test_startup_refuses_a_request_timeout_shorter_than_the_readiness_budget(
    tmp_path: Path,
    compose_name: str,
) -> None:
    """A request deadline shorter than the wake it waits on can never route."""
    parser = routing_cli.build_parser()
    args = parser.parse_args(
        _pilot_arguments(
            tmp_path,
            "--request-timeout-seconds",
            str(_PILOT_READINESS_SECONDS - 1),
        )
    )

    with pytest.raises(SystemExit) as raised:
        getattr(routing_cli, compose_name)(args, parser, clock=lambda: NOW)

    assert raised.value.code == 2
