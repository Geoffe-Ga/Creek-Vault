"""A secret-bearing dataclass refuses to be serialized (#1919).

``field(repr=False)`` hides a field from ``repr`` only: ``dataclasses.asdict``
returned the vendor key, the consumer credential and the TLS private key in
clear.  Every value here is a synthetic canary.
"""

from __future__ import annotations

import copy
import dataclasses
import pickle
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from creek_mcp.provisioning.driver import ProviderAllocation
from creek_mcp.provisioning.fly import (
    FlyCredential,
    FlyCredentialScope,
    FlyRuntimeSecrets,
)
from creek_mcp.provisioning.production_secrets import _BundleDocument
from creek_mcp.provisioning.routing import RoutingPrincipal
from creek_mcp.provisioning.secret_guard import (
    SERIALIZATION_GUARD,
    SerializationGuard,
)
from creek_mcp.provisioning.vault_alert_pull import VaultAlertTarget
from tests.fly_support import (
    CONSUMER_TOKEN,
    NOW,
    ORGANIZATION,
    POOL_VENDOR_KEY,
    PROVIDER_TOKEN,
    TLS_KEY,
    pool_bundle,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_REPLAY = "r" * 64
_REFUSAL = "a secret-bearing record is never serialized"


def _runtime(*, pooled: bool = True) -> FlyRuntimeSecrets:
    """Return one synthetic runtime bundle, with or without a pool."""
    return FlyRuntimeSecrets(
        consumer_credential=CONSUMER_TOKEN,
        replay_state=_REPLAY,
        consumer_registry=f"user={CONSUMER_TOKEN}\n".encode(),
        tls_certificate=b"test-certificate",
        tls_private_key=TLS_KEY.encode(),
        pool=pool_bundle() if pooled else None,
    )


def _document() -> _BundleDocument:
    """Return the plaintext record the encrypted manager holds in memory."""
    secrets = _runtime()
    return _BundleDocument(
        "activation-1",
        "adepthood",
        "user",
        secrets.consumer_credential,
        secrets.replay_state,
        secrets.consumer_registry,
        secrets.tls_certificate,
        secrets.tls_private_key,
        secrets.pool,
    )


_SECRET_RECORDS = {
    "runtime": _runtime,
    "runtime_without_pool": lambda: _runtime(pooled=False),
    "pool_bundle": pool_bundle,
    "pool_credential": lambda: pool_bundle().credential,
    "stored_document": _document,
    "provider_allocation": lambda: ProviderAllocation(
        "fly-1", "https://vault.example/v1", CONSUMER_TOKEN
    ),
    "fly_credential": lambda: FlyCredential(
        PROVIDER_TOKEN, ORGANIZATION, FlyCredentialScope.ORG_DEPLOY, NOW
    ),
    "routing_principal": lambda: RoutingPrincipal("adepthood", "user", _REPLAY),
    "vault_alert_target": lambda: VaultAlertTarget(
        "fly-1", "http://vault.internal:8081", _REPLAY, CONSUMER_TOKEN
    ),
}


@pytest.mark.parametrize("name", sorted(_SECRET_RECORDS))
@pytest.mark.parametrize(
    "serialize", [dataclasses.asdict, dataclasses.astuple, pickle.dumps, copy.deepcopy]
)
def test_every_secret_bearing_record_refuses_every_serialization(
    name: str, serialize: Callable[[object], object]
) -> None:
    """The refusal is total, and its message carries no value."""
    record = _SECRET_RECORDS[name]()

    with pytest.raises(TypeError) as refused:
        serialize(record)

    assert str(refused.value) == _REFUSAL


@pytest.mark.parametrize(
    ("field_name", "canary"),
    [
        ("pool", POOL_VENDOR_KEY),
        ("consumer_credential", CONSUMER_TOKEN),
        ("tls_private_key", TLS_KEY),
    ],
)
def test_the_guard_is_what_stops_each_field_name(field_name: str, canary: str) -> None:
    """Without the guard ``asdict`` yields the field in clear; with it, nothing.

    The unguarded twin is the proof the refusal is needed: it holds the same
    value under the same ``repr=False`` and hands it over.
    """

    @dataclass(frozen=True, slots=True)
    class _Unguarded:
        value: object = field(repr=False)

    held = getattr(_runtime(), field_name)
    plain = held.credential.files if field_name == "pool" else held
    assert canary in str(dataclasses.asdict(_Unguarded(plain)))

    @dataclass(frozen=True, slots=True)
    class _Guarded:
        value: object = field(repr=False)
        serialization_guard: SerializationGuard = field(
            default=SERIALIZATION_GUARD, init=False, repr=False, compare=False
        )

    with pytest.raises(TypeError, match=_REFUSAL):
        dataclasses.asdict(_Guarded(plain))
    with pytest.raises(TypeError, match=_REFUSAL):
        dataclasses.asdict(_runtime())


def test_a_record_that_nests_a_secret_refuses_too() -> None:
    """A report that ever carried a bundle would fail loudly, not leak."""

    @dataclass(frozen=True, slots=True)
    class _Report:
        count: int
        bundles: tuple[object, ...]

    with pytest.raises(TypeError, match=_REFUSAL):
        dataclasses.asdict(_Report(1, (pool_bundle(),)))


def test_the_guard_leaves_construction_equality_replace_and_repr_alone() -> None:
    """The driver and the roll depend on these four, so they must not move."""
    secrets = _runtime()

    assert secrets == _runtime()
    assert hash(secrets) == hash(_runtime())
    replaced = dataclasses.replace(secrets, consumer_credential="another-canary")
    assert replaced.consumer_credential == "another-canary"
    assert replaced.pool == secrets.pool
    assert replaced != secrets
    assert repr(secrets) == "FlyRuntimeSecrets()"
    with pytest.raises(TypeError, match=_REFUSAL):
        dataclasses.asdict(replaced)
