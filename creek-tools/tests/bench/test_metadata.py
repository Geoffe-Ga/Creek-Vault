"""Pinned run and host metadata for a reproducible, content-free report.

A live run must be reproducible from its report: it names the exact model
weights by digest and the exact harness by git sha, and it refuses to start
without both. Host metadata describes capacity (cores, memory, disk) and
nothing that identifies the machine or its paths.
"""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from creek_mcp.bench import HARNESS_VERSION
from creek_mcp.bench.metadata import (
    HostMetadata,
    RunMetadata,
    capture_host,
)

if TYPE_CHECKING:
    from pathlib import Path

_DIGEST = "sha256:" + "a" * 64
# pragma: allowlist nextline secret
_SHA = "0123456789abcdef0123456789abcdef01234567"


def _run(**overrides: object) -> RunMetadata:
    """Build run metadata with valid live defaults, overridden by *overrides*."""
    fields: dict[str, object] = {
        "mode": "live",
        "provider": "ollama",
        "endpoint_scope": "loopback",
        "grounding": "default",
        "model_tag": "mistral:7b",
        "weights_digest": _DIGEST,
        "num_ctx": 4096,
        "num_predict": 128,
        "harness_version": HARNESS_VERSION,
        "git_sha": _SHA,
    }
    fields.update(overrides)
    return RunMetadata.model_validate(fields)


def test_live_run_requires_digest() -> None:
    """A live run without a model digest is refused."""
    with pytest.raises(ValidationError, match="digest"):
        _run(weights_digest=None)


def test_live_run_requires_git_sha() -> None:
    """A live run without the harness git sha is refused."""
    with pytest.raises(ValidationError, match="git_sha"):
        _run(git_sha=None)


def test_fake_run_allows_missing_digest() -> None:
    """The hermetic fake mode has no weights to pin."""
    run = _run(
        mode="fake",
        provider="fake",
        endpoint_scope="fake",
        weights_digest=None,
        git_sha=None,
    )
    assert run.pinned_digest is None
    assert run.endpoint_scope == "fake"


def test_endpoint_scope_must_agree_with_mode() -> None:
    """A live run names where it sent requests; a fake run sent none."""
    with pytest.raises(ValidationError, match="endpoint_scope"):
        _run(endpoint_scope="fake")
    with pytest.raises(ValidationError, match="endpoint_scope"):
        _run(mode="fake", provider="fake", weights_digest=None, git_sha=None)
    assert _run(endpoint_scope="remote").endpoint_scope == "remote"


def _pool(**overrides: object) -> RunMetadata:
    """Build live pool-provider metadata, overridden by *overrides*."""
    fields: dict[str, object] = {
        "provider": "pool",
        "endpoint_scope": "remote",
        "model_tag": "gpt-oss-120b",
        "pool_vendor": "tinfoil",
        "pool_identity": "tinfoil/gpt-oss-120b@v3",
        "weights_digest": None,
        "measurement_set_digest": _DIGEST,
    }
    fields.update(overrides)
    return _run(**fields)


def test_pool_provider_records_vendor_and_identity() -> None:
    """A pool run names the vendor and the identity it pinned (ADR-0016 D7)."""
    run = _pool()
    assert run.provider == "pool"
    assert run.pool_vendor == "tinfoil"
    assert run.pool_identity == "tinfoil/gpt-oss-120b@v3"
    assert run.endpoint_scope == "remote"


@pytest.mark.parametrize("missing", ["pool_vendor", "pool_identity"])
def test_pool_provider_requires_both_pool_fields(missing: str) -> None:
    """A pool run that cannot be attributed to a pinned pool is refused."""
    with pytest.raises(ValidationError, match="pool"):
        _pool(**{missing: None})


@pytest.mark.parametrize("field", ["pool_vendor", "pool_identity"])
def test_pool_fields_are_refused_for_other_providers(field: str) -> None:
    """Only a pool run carries pool fields, so the report cannot mislead."""
    with pytest.raises(ValidationError, match="pool"):
        _run(**{field: "tinfoil"})


@pytest.mark.parametrize("vendor", ["Tinfoil Inc", "pool.vendor.example", ""])
def test_pool_vendor_pattern_admits_no_hostname_or_free_text(vendor: str) -> None:
    """The vendor id is a short label: never a hostname, never a sentence."""
    with pytest.raises(ValidationError, match="pool_vendor"):
        _pool(pool_vendor=vendor)


def test_pool_identity_rejects_free_text() -> None:
    """An identity with spaces could carry content; the pattern refuses it."""
    with pytest.raises(ValidationError, match="pool_identity"):
        _pool(pool_identity="the quick brown fox jumps over the lazy dog")


def test_fake_pool_run_is_pinned_without_a_digest() -> None:
    """``--provider pool --mode fake`` records the identity it drove."""
    run = _pool(
        mode="fake", endpoint_scope="fake", measurement_set_digest=None, git_sha=None
    )
    assert run.provider == "pool"
    assert run.pool_identity == "tinfoil/gpt-oss-120b@v3"


@pytest.mark.parametrize("digest", ["mistral", "sha256:" + "a" * 63, "A" * 64])
def test_digest_pattern_rejects_bare_tag(digest: str) -> None:
    """Only a full ``sha256:<64 hex>`` digest pins anything, under either name."""
    with pytest.raises(ValidationError, match="weights_digest"):
        _run(weights_digest=digest)
    with pytest.raises(ValidationError, match="measurement_set_digest"):
        _pool(measurement_set_digest=digest)


def test_the_two_digests_are_never_the_same_field() -> None:
    """A pool run and a weights run cannot be digest-compared by accident (#1915).

    Both runs pin the same 64 hex characters. As one ``digest`` field they read
    as "the same weights"; as two, each run leaves the other's field empty.
    """
    weights, pool = _run(), _pool()
    assert weights.pinned_digest == pool.pinned_digest == _DIGEST
    assert (weights.weights_digest, weights.measurement_set_digest) == (_DIGEST, None)
    assert (pool.weights_digest, pool.measurement_set_digest) == (None, _DIGEST)
    assert "digest" not in weights.model_dump()
    assert "pinned_digest" not in weights.model_dump()


def test_a_digest_under_the_wrong_name_is_refused() -> None:
    """Weights nobody hashed and attestations nobody made cannot be recorded."""
    with pytest.raises(ValidationError, match="weights_digest does not apply"):
        _pool(weights_digest=_DIGEST)
    with pytest.raises(ValidationError, match="belong to the pool"):
        _run(measurement_set_digest=_DIGEST)


def test_a_live_pool_run_requires_its_measurement_set_digest() -> None:
    """The pool's pin is required live, and the refusal says which one."""
    with pytest.raises(ValidationError, match="measurement_set_digest for the pool"):
        _pool(measurement_set_digest=None)


def test_license_id_rejects_free_text() -> None:
    """A license *text* (with spaces) can never reach the report."""
    with pytest.raises(ValidationError, match="license_id"):
        _run(license_id="Apache License Version 2.0")


def test_num_ctx_must_be_positive() -> None:
    """The context window the run pins is a positive token count."""
    with pytest.raises(ValidationError, match="num_ctx"):
        _run(num_ctx=0)


def test_metadata_is_frozen_and_closed() -> None:
    """Unknown fields are refused and fields cannot be reassigned."""
    with pytest.raises(ValidationError, match="extra"):
        _run(prompt="anything")
    run = _run()
    with pytest.raises(ValidationError, match="frozen"):
        run.weights_digest = None


def test_host_metadata_has_no_identifying_fields(tmp_path: Path) -> None:
    """Host capture names capacity only — no hostname, no path."""
    host = capture_host(tmp_path)
    assert set(HostMetadata.model_fields) == {
        "scope",
        "describes_model_host",
        "disk_scope",
        "cpu_count",
        "cpu_arch",
        "cpu_kind",
        "kernel_release",
        "ram_bytes",
        "disk_free_bytes",
    }
    rendered = host.model_dump_json()
    assert socket.gethostname() not in rendered
    assert str(tmp_path) not in rendered
    assert host.disk_free_bytes is not None
    assert host.disk_free_bytes > 0
    assert host.cpu_kind == "unknown"
    assert host.scope == "harness"
    assert host.disk_scope == "harness_temp"
    assert host.describes_model_host is False


def test_capture_host_labels_a_model_store_and_a_local_runtime(tmp_path: Path) -> None:
    """The operator's model-store path and a local runtime are labelled as such."""
    host = capture_host(tmp_path, model_store=True, describes_model_host=True)
    assert host.disk_scope == "model_store"
    assert host.describes_model_host is True


def test_capture_host_records_operator_cpu_kind(tmp_path: Path) -> None:
    """The Fly CPU kind cannot be detected locally, so the operator names it."""
    assert capture_host(tmp_path, cpu_kind="shared").cpu_kind == "shared"


def test_capture_host_degrades_unreadable_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknowable values become ``None`` / ``unknown``, never a crash."""

    def _no_sysconf(name: str) -> int:
        raise ValueError(name)

    monkeypatch.setattr("creek_mcp.bench.metadata.os.sysconf", _no_sysconf)
    monkeypatch.setattr("creek_mcp.bench.metadata.os.cpu_count", lambda: None)
    monkeypatch.setattr(
        "creek_mcp.bench.metadata.platform.release", lambda: "has spaces in it"
    )
    monkeypatch.setattr("creek_mcp.bench.metadata.platform.machine", lambda: "")
    host = capture_host(tmp_path / "missing")
    assert host.ram_bytes is None
    assert host.cpu_count is None
    assert host.kernel_release == "unknown"
    assert host.cpu_arch == "unknown"
    assert host.disk_free_bytes is None
