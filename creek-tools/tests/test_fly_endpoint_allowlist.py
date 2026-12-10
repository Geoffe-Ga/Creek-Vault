"""The control plane calls only the Fly endpoints it needs (#2212).

The control plane holds a Fly token for the whole vault organisation. With it
the Machines API can run a command inside any vault Machine (``exec``), and
volume snapshots can be listed and restored. The driver calls none of these;
these tests make sure a future change cannot start to without a failing test
and an edit to :data:`~creek_mcp.provisioning.fly.FLY_API_ENDPOINTS` that a
reviewer sees.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Final

import httpx
import pytest

from creek_mcp.provisioning.driver import ProviderError
from creek_mcp.provisioning.fly import FLY_API_ENDPOINTS, fly_endpoint_of
from creek_mcp.provisioning.models import RoutableAllocation
from tests.fly_support import (
    API_BASE_URL,
    FakeFlyAPI,
    FakeSecretManager,
    fly_driver,
    fly_job,
)

_PROVISIONING: Final[Path] = (
    Path(__file__).resolve().parent.parent / "creek_mcp" / "provisioning"
)
"""The package whose code holds the org-wide Fly token."""

_FORBIDDEN_SEGMENTS: Final[tuple[str, ...]] = (
    "/exec",
    "/ssh",
    "/snapshots",
    "/fork",
    "/secrets",
)
"""Fly API capabilities the control plane must never reach."""

_GUEST_SECRET_MOUNT: Final[re.Pattern[str]] = re.compile(r"/run/secrets\b")
"""The Machine's own secret-file mount, not a Fly API path: the one carve-out."""

_INVENTORY: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("POST", "/v1/apps"),
        ("GET", "/v1/apps"),
        ("GET", "/v1/apps/{app}"),
        ("DELETE", "/v1/apps/{app}"),
        ("POST", "/v1/apps/{app}/machines"),
        ("GET", "/v1/apps/{app}/machines"),
        ("POST", "/v1/apps/{app}/machines/{machine}"),
        ("GET", "/v1/apps/{app}/machines/{machine}/wait"),
        ("POST", "/v1/apps/{app}/machines/{machine}/start"),
        ("POST", "/v1/apps/{app}/machines/{machine}/stop"),
        ("DELETE", "/v1/apps/{app}/machines/{machine}"),
        ("POST", "/v1/apps/{app}/volumes"),
        ("GET", "/v1/apps/{app}/volumes"),
        ("PUT", "/v1/apps/{app}/volumes/{volume}"),
        ("DELETE", "/v1/apps/{app}/volumes/{volume}"),
    }
)
"""Every Fly call the driver makes, written out here on purpose.

Adding an endpoint means editing both this set and the module's allowlist in
the same change — a visible, reviewed widening of what the token is used for.
"""


def test_the_allowlist_is_exactly_the_reviewed_inventory() -> None:
    assert FLY_API_ENDPOINTS == _INVENTORY


def test_no_allowlisted_endpoint_reaches_a_forbidden_capability() -> None:
    for _method, template in FLY_API_ENDPOINTS:
        assert not any(segment in template for segment in _FORBIDDEN_SEGMENTS)


def test_driver_calls_only_the_pinned_fly_endpoints() -> None:
    """A full lifecycle touches nothing outside the allowlist."""
    api = FakeFlyAPI()
    driver = fly_driver(api, FakeSecretManager(set()), discover_organization_apps=True)
    job = fly_job()

    allocation = driver.provision(job)
    driver.prepare_route(
        RoutableAllocation(
            job.job_id,
            job.activation_id,
            job.requester_identity,
            job.consumer_identity,
            allocation.allocation_id,
        )
    )
    driver.stop(job.activation_id)
    driver.start(job.activation_id)
    driver.list_resources([])
    driver.delete(job, allocation.allocation_id)

    called = {fly_endpoint_of(method, path) for method, path in api.requests}
    assert None not in called
    assert called <= FLY_API_ENDPOINTS


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/apps/creek-vault-a/machines/m1/exec"),
        ("GET", "/v1/apps/creek-vault-a/volumes/v1/snapshots"),
        ("POST", "/v1/apps/creek-vault-a/volumes/v1/snapshots"),
        ("PUT", "/v1/apps/creek-vault-a/volumes/snapshots"),
        ("PUT", "/v1/apps/creek-vault-a/volumes/v1/snapshots"),
        ("POST", "/v1/apps/creek-vault-a/volumes/v1/fork"),
        ("POST", "/v1/apps/creek-vault-a/secrets"),
        ("GET", "/v1/apps/creek-vault-a/machines/m1/ssh"),
        ("PUT", "/v1/apps/creek-vault-a"),
        ("GET", "/v1/apps/creek-vault-a/machines/../secrets"),
        ("POST", "/v1/apps/creek-vault-a/machines/exec"),
        ("POST", "/v1/apps/creek-vault-a/secrets/x/start"),
        ("GET", "/graphql"),
    ],
)
def test_request_refuses_an_unlisted_call_before_the_network(
    method: str, path: str
) -> None:
    """The refusal happens before any byte, and the token, leaves the process."""
    sent: list[httpx.Request] = []

    def _transport(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={}, request=request)

    api = FakeFlyAPI()
    driver = fly_driver(api)
    driver._client = httpx.Client(
        base_url=API_BASE_URL, transport=httpx.MockTransport(_transport)
    )

    with pytest.raises(ProviderError):
        driver._request(method, path, expected=(200,))

    assert sent == []


def _string_constants(tree: ast.AST) -> list[str]:
    """Return every string literal in *tree*, f-string fragments included."""
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def test_no_provisioning_code_builds_a_forbidden_fly_path() -> None:
    offending = [
        f"{path.name}: {text!r}"
        for path in sorted(_PROVISIONING.rglob("*.py"))
        for text in _string_constants(ast.parse(path.read_text(encoding="utf-8")))
        for segment in _FORBIDDEN_SEGMENTS
        if segment in _GUEST_SECRET_MOUNT.sub("", text)
    ]
    assert offending == []
