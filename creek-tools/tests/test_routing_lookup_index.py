"""Authenticating a routing token decrypts one bundle, not the fleet (#2207).

Before this, every presented token was compared against every vault's bundle:
the verifier globbed the state directory and AES-GCM-decrypted each
``*.bundle`` on every request, a random token included, so authentication
cost grew with the fleet. Now the verifier keeps, in memory only, a keyed
HMAC of each bundle's credential (under a key derived from the master key),
finds the candidate by constant-time comparison of that lookup key, and fully
decrypts and verifies only the candidate. The refusals of #2198 and before
are unchanged: no bundle, a revoked bundle and two owners all fail closed.
"""

from __future__ import annotations

import hmac
import logging
from typing import TYPE_CHECKING

import pytest

from creek_mcp.provisioning import production_secrets
from creek_mcp.provisioning.production_secrets import (
    EncryptedFileFlySecretManager,
    EncryptedFileRoutingCredentialVerifier,
)
from creek_mcp.provisioning.routing import RoutingPrincipal
from tests.test_provisioning_production_adapters import (
    _REQUESTER,
    _corrupt,
    _secret_manager,
    _tombstone_without_unlink,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_FLEET_SIZE = 100
"""The fleet the owner asked the next version to carry (epic #2188)."""
_SAMPLED = (0, 1, 49, 98, 99)
"""Vaults authenticated in the 100-vault test: both ends and the middle."""
_RANDOM_TOKEN = "an-unissued-routing-credential-of-plausible-length-000"


class _DecryptCounter:
    """Count every bundle decrypt the routing verifier performs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls = 0
        self._load = production_secrets._load_document
        monkeypatch.setattr(production_secrets, "_load_document", self)

    def __call__(
        self, cipher: AESGCM, path: Path, digest: str
    ) -> production_secrets._BundleDocument:
        self.calls += 1
        return self._load(cipher, path, digest)

    def during(self) -> _Window:
        """Return a counter of the decrypts after this point."""
        return _Window(self, self.calls)


class _Window:
    """The decrypts a counter saw since one point."""

    def __init__(self, counter: _DecryptCounter, start: int) -> None:
        self._counter = counter
        self._start = start

    @property
    def calls(self) -> int:
        """Return the decrypts since the window opened."""
        return self._counter.calls - self._start


def _issue(
    manager: EncryptedFileFlySecretManager, count: int
) -> list[tuple[str, RoutingPrincipal]]:
    """Issue *count* vaults; return each one's credential and owner."""
    issued = []
    for number in range(count):
        consumer = f"consumer-load-{number:03d}"
        bundle = manager.issue(
            f"activation-load-{number:03d}", consumer, requester_identity=_REQUESTER
        )
        issued.append(
            (
                bundle.consumer_credential,
                RoutingPrincipal(_REQUESTER, consumer, bundle.replay_state),
            )
        )
    return issued


def _verifier(tmp_path: Path) -> EncryptedFileRoutingCredentialVerifier:
    return EncryptedFileRoutingCredentialVerifier(
        tmp_path / "runtime-secrets", master_key_file=tmp_path / "master-key"
    )


def _tree(tmp_path: Path) -> dict[str, bytes]:
    """Return every file under *tmp_path* with its bytes."""
    return {
        str(path.relative_to(tmp_path)): path.read_bytes()
        for path in sorted(tmp_path.rglob("*"))
        if path.is_file()
    }


@pytest.mark.asyncio
async def test_one_hundred_vaults_cost_one_decrypt_per_authenticated_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The acceptance test: 100 allocations, one decrypt per request, none for noise."""
    manager = _secret_manager(tmp_path)
    fleet = _issue(manager, _FLEET_SIZE)
    decrypts = _DecryptCounter(monkeypatch)
    verifier = _verifier(tmp_path)

    for index in _SAMPLED:
        credential, principal = fleet[index]
        window = decrypts.during()
        assert await verifier.verify_credential(credential) == principal
        assert window.calls == 1
    window = decrypts.during()
    assert await verifier.verify_credential(_RANDOM_TOKEN) is None
    assert window.calls == 0


@pytest.mark.asyncio
async def test_a_random_token_is_never_compared_with_any_bundle_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token that maps to no bundle meets only fixed-length lookup keys."""
    manager = _secret_manager(tmp_path)
    _issue(manager, 3)
    verifier = _verifier(tmp_path)
    compared: list[tuple[bytes, bytes]] = []
    compare_digest = hmac.compare_digest

    def tracked(left: bytes, right: bytes) -> bool:
        compared.append((left, right))
        return compare_digest(left, right)

    monkeypatch.setattr(production_secrets.hmac, "compare_digest", tracked)

    assert await verifier.verify_credential(_RANDOM_TOKEN) is None

    assert len(compared) == 3
    assert all(len(left) == len(right) == 32 for left, right in compared)
    assert all(_RANDOM_TOKEN.encode() not in pair for pair in compared)


@pytest.mark.asyncio
async def test_agent_subjects_also_cost_one_decrypt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent-token route (#1963) uses the same one-candidate lookup."""
    manager = _secret_manager(tmp_path)
    fleet = _issue(manager, 20)
    decrypts = _DecryptCounter(monkeypatch)
    verifier = _verifier(tmp_path)
    _, principal = fleet[7]

    window = decrypts.during()
    owner = await verifier.principal_for_consumer(principal.consumer_identity)
    stranger = await verifier.principal_for_consumer("consumer-never-issued")

    assert owner == principal
    assert stranger is None
    assert window.calls == 1


@pytest.mark.asyncio
async def test_the_index_follows_issue_and_revoke_after_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vault issued after start authenticates; a revoked one is refused."""
    manager = _secret_manager(tmp_path)
    fleet = _issue(manager, 3)
    decrypts = _DecryptCounter(monkeypatch)
    verifier = _verifier(tmp_path)
    late = manager.issue("activation-late", "consumer-late", requester_identity="r")

    assert await verifier.verify_credential(late.consumer_credential) == (
        RoutingPrincipal("r", "consumer-late", late.replay_state)
    )
    window = decrypts.during()
    assert await verifier.verify_credential(late.consumer_credential) is not None
    assert window.calls == 1

    manager.revoke("activation-late")
    manager.revoke("activation-load-001")

    assert await verifier.verify_credential(late.consumer_credential) is None
    assert await verifier.verify_credential(fleet[1][0]) is None
    assert await verifier.principal_for_consumer("consumer-late") is None
    assert await verifier.verify_credential(fleet[2][0]) == fleet[2][1]


@pytest.mark.asyncio
async def test_a_bundle_replaced_in_place_is_read_again(
    tmp_path: Path,
) -> None:
    """A rolled record (a new file at the same path) is re-indexed, never stale."""
    manager = _secret_manager(tmp_path)
    manager.issue("activation-roll", "consumer-roll", requester_identity="r")
    verifier = _verifier(tmp_path)
    assert await verifier.principal_for_consumer("consumer-roll") is not None
    bundle_path = next((tmp_path / "runtime-secrets").glob("*.bundle"))

    _corrupt(bundle_path)

    assert await verifier.principal_for_consumer("consumer-roll") is None


@pytest.mark.asyncio
async def test_a_tombstone_written_after_indexing_still_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash-left tombstone wins over a bundle the index already holds (#2198)."""
    manager = _secret_manager(tmp_path)
    issued = manager.issue("activation-tomb", "consumer-tomb", requester_identity="r")
    verifier = _verifier(tmp_path)
    assert await verifier.verify_credential(issued.consumer_credential) is not None
    decrypts = _DecryptCounter(monkeypatch)
    bundle_path = next((tmp_path / "runtime-secrets").glob("*.bundle"))

    _tombstone_without_unlink(bundle_path)

    assert await verifier.verify_credential(issued.consumer_credential) is None
    assert decrypts.calls == 0


@pytest.mark.asyncio
async def test_two_bundles_for_one_token_still_refuse_both(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A credential the index finds twice is decrypted twice and refused."""
    manager = _secret_manager(tmp_path)
    original_urandom = production_secrets.os.urandom

    def repeated_credential(size: int) -> bytes:
        return b"c" * size if size == 32 else original_urandom(size)

    monkeypatch.setattr(production_secrets.os, "urandom", repeated_credential)
    first = manager.issue("activation-twin-a", "twin-a", requester_identity="a")
    manager.issue("activation-twin-b", "twin-b", requester_identity="b")
    monkeypatch.setattr(production_secrets.os, "urandom", original_urandom)
    _issue(manager, 5)
    decrypts = _DecryptCounter(monkeypatch)
    verifier = _verifier(tmp_path)

    window = decrypts.during()
    assert await verifier.verify_credential(first.consumer_credential) is None
    assert window.calls == 2


@pytest.mark.asyncio
async def test_the_lookup_map_never_reaches_disk_or_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Building and using the index writes nothing and logs no token material."""
    manager = _secret_manager(tmp_path)
    fleet = _issue(manager, 3)
    before = _tree(tmp_path)

    with caplog.at_level(logging.DEBUG):
        verifier = _verifier(tmp_path)
        for credential, principal in fleet:
            assert await verifier.verify_credential(credential) == principal
        assert await verifier.verify_credential(_RANDOM_TOKEN) is None

    assert _tree(tmp_path) == before
    rendered = repr(verifier) + str(vars(verifier)) + caplog.text
    for credential, principal in fleet:
        assert credential not in rendered
        assert principal.replay_state not in rendered
        assert principal.consumer_identity not in rendered
    assert _RANDOM_TOKEN not in rendered
