"""A corrupt secret record that wedges a deletion raises its own alert (#1919).

``revoke`` must decrypt an activation's record to name its pool credential to
the vendor.  A corrupt record therefore fails every attempt, on purpose: a
receipt would claim a revocation nobody made.  Before this, the operator saw
only a deletion that never finished; now the fleet report says why, from the
first pass after the failure, and says nothing about the record's content.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from creek_mcp.provisioning import pilot_cli
from creek_mcp.provisioning.budget import Alert, AlertKind
from creek_mcp.provisioning.driver import FakeOneTimeHandoff
from creek_mcp.provisioning.models import (
    Disposition,
    Divergence,
    DivergenceKind,
    FailureReason,
    JobState,
    ResourceClass,
)
from creek_mcp.provisioning.production_secrets import (
    EncryptedFileFlySecretManager,
    ReadOnlyFlySecretManager,
)
from creek_mcp.provisioning.reconcile import FleetReconciler, FleetReport
from creek_mcp.provisioning.store import ProvisioningStore
from creek_mcp.provisioning.worker import ProvisioningWorker
from tests.fly_support import FakeFlyAPI, fly_driver
from tests.test_pool_runtime_bundle import FakePoolBundleIssuer, FakeVendorAdminAPI
from tests.test_provisioning_production_adapters import _NOW, _ca_files, _owner_file
from tests.test_provisioning_reconcile import _policy

if TYPE_CHECKING:
    from pathlib import Path

    from creek_mcp.provisioning.fly import FlyProviderDriver
    from creek_mcp.provisioning.reconcile import RuntimeSecretHealth

_ACTIVATION = "activation-unreadable-secret-001"


@dataclass
class _Wedged:
    """One live allocation, its real encrypted record and its real worker."""

    store: ProvisioningStore
    driver: FlyProviderDriver
    worker: ProvisioningWorker
    vendor: FakeVendorAdminAPI
    state: Path
    master: Path
    job_id: str

    def corrupt(self) -> None:
        """Flip the record's last byte, so authenticated decryption fails."""
        (record,) = self.state.glob("*.bundle")
        body = record.read_bytes()
        record.write_bytes(body[:-1] + bytes([body[-1] ^ 1]))

    def delete(self) -> None:
        """Request the deletion and let the worker try it once."""
        self.store.request_delete(self.job_id, "adepthood", now=_NOW)
        assert self.worker.run_once(now=_NOW)

    def health(self) -> ReadOnlyFlySecretManager:
        """Return the read-only view a fleet pass asks."""
        return ReadOnlyFlySecretManager(self.state, master_key_file=self.master)

    def report(self, health: RuntimeSecretHealth | None) -> FleetReport:
        """Run one report-only pass."""
        return FleetReconciler(
            self.store, self.driver, self.driver, _policy(), secret_health=health
        ).run_once(now=_NOW, repair=False)


@pytest.fixture
def wedged(tmp_path: Path) -> _Wedged:
    """Provision one allocation over the real encrypted secret manager."""
    state = tmp_path / "runtime-secrets"
    state.mkdir(mode=0o700)
    certificate, key = _ca_files(tmp_path)
    master = _owner_file(tmp_path / "master-key", b"m" * 32)
    vendor = FakeVendorAdminAPI()
    manager = EncryptedFileFlySecretManager(
        state,
        master_key_file=master,
        ca_certificate_file=certificate,
        ca_private_key_file=key,
        app_prefix="creek-vault",
        clock=lambda: _NOW,
        pool_bundles=FakePoolBundleIssuer(vendor),
    )
    driver = fly_driver(FakeFlyAPI(), manager)
    store = ProvisioningStore(tmp_path / "provisioning.sqlite3")
    worker = ProvisioningWorker(store, driver, FakeOneTimeHandoff())
    job = store.submit(
        _ACTIVATION, "adepthood-user-001", requester_identity="adepthood", now=_NOW
    )
    assert worker.run_once(now=_NOW)
    created = store.get(job.job_id, "adepthood")
    assert created is not None and created.state is JobState.READY
    return _Wedged(store, driver, worker, vendor, state, master, job.job_id)


def test_a_corrupt_record_wedges_the_deletion_and_raises_its_own_alert(
    wedged: _Wedged, caplog: pytest.LogCaptureFixture
) -> None:
    """The deletion fails closed, and the first report names why."""
    caplog.set_level(logging.DEBUG)
    wedged.corrupt()
    wedged.delete()
    failed = wedged.store.get(wedged.job_id, "adepthood")
    assert failed is not None and failed.state is JobState.FAILED
    assert failed.failure_reason is FailureReason.INTERNAL_ERROR
    assert wedged.vendor.deleted == []

    report = wedged.report(wedged.health())

    assert report.alerts == (
        Alert(AlertKind.RUNTIME_BUNDLE_UNREADABLE, wedged.job_id, 0, None, None),
    )
    assert (
        Divergence(
            DivergenceKind.UNREADABLE_BUNDLE,
            Disposition.REPORTED,
            wedged.driver.expected_allocation_id(_ACTIVATION),
            ResourceClass.CREDENTIAL,
            wedged.job_id,
            0,
        )
        in report.divergences
    )
    (credential,) = wedged.vendor.created
    rendered = json.dumps(report.to_dict()) + caplog.text
    assert credential not in rendered
    assert _ACTIVATION not in rendered


def test_a_readable_record_behind_a_failed_deletion_is_not_blamed(
    wedged: _Wedged,
) -> None:
    """A vendor outage fails the same deletion with a record that reads fine."""
    wedged.vendor.delete_fails = True
    wedged.delete()
    failed = wedged.store.get(wedged.job_id, "adepthood")
    assert failed is not None and failed.state is JobState.FAILED

    assert wedged.report(wedged.health()).alerts == ()


def test_a_corrupt_record_is_quiet_until_a_deletion_has_failed(
    wedged: _Wedged,
) -> None:
    """The alert names a wedged deletion, so a live or queued one raises none."""
    wedged.corrupt()
    assert wedged.report(wedged.health()).alerts == ()

    wedged.store.request_delete(wedged.job_id, "adepthood", now=_NOW)

    assert wedged.report(wedged.health()).alerts == ()


def test_a_pass_without_the_secret_mount_reports_what_it_always_did(
    wedged: _Wedged,
) -> None:
    """The standalone operator CLI holds no secret state and claims nothing."""
    wedged.corrupt()
    wedged.delete()

    assert wedged.report(None).alerts == ()


def test_a_missing_or_deleted_record_is_not_unreadable(
    wedged: _Wedged, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absence is not corruption, even when the file goes mid-read."""
    health = wedged.health()
    assert not health.runtime_secret_is_unreadable("activation-never-issued")
    assert not health.runtime_secret_is_unreadable(_ACTIVATION)

    def vanish(_cipher: object, path: Path, _digest: str) -> None:
        path.unlink()
        raise ValueError("runtime secret state is invalid")

    monkeypatch.setattr(
        "creek_mcp.provisioning.production_secrets._load_document", vanish
    )

    assert not health.runtime_secret_is_unreadable(_ACTIVATION)


# --------------------------------------------------------------------------
# The supervised pilot is the process that holds the secret mount.
# --------------------------------------------------------------------------


@dataclass
class _Arguments:
    """The two parsed arguments the pilot's reader takes."""

    secret_state_directory: Path
    secret_master_key_file: Path


def test_the_pilot_reader_opens_the_records_only_when_asked(
    wedged: _Wedged, tmp_path: Path
) -> None:
    """Composing it touches nothing; asking it gives the records' own answer."""
    pilot_cli._DeferredSecretHealth(_Arguments(tmp_path / "no", tmp_path / "no"))
    health = pilot_cli._DeferredSecretHealth(_Arguments(wedged.state, wedged.master))
    assert not health.runtime_secret_is_unreadable(_ACTIVATION)

    wedged.corrupt()

    assert health.runtime_secret_is_unreadable(_ACTIVATION)


def test_a_mount_that_no_longer_opens_is_alerted_not_raised(
    wedged: _Wedged, tmp_path: Path
) -> None:
    """A lost master key leaves every record unreadable; the scheduler lives."""
    lost = _Arguments(wedged.state, tmp_path / "missing-master-key")

    health = pilot_cli._DeferredSecretHealth(lost)

    assert health.runtime_secret_is_unreadable(_ACTIVATION)


@dataclass
class _RecordingMain:
    """Stands for the fleet CLI and keeps what each pass was handed."""

    received: list[dict[str, object]] = field(default_factory=list)

    def __call__(self, _arguments: list[str], **kwargs: object) -> int:
        """Record one pass and answer clean."""
        self.received.append(kwargs)
        return 0


def test_the_fleet_pass_hands_the_reader_on_only_when_composed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fleet CLI keeps its own default when the pilot has no reader."""
    main = _RecordingMain()
    monkeypatch.setattr(pilot_cli.fleet_cli, "main", main)
    monkeypatch.setattr(pilot_cli, "_fleet_arguments", lambda *_: [])
    args = _Arguments(tmp_path, tmp_path)
    health = pilot_cli._DeferredSecretHealth(args)

    pilot_cli._run_fleet_pass(args, "report", None)
    pilot_cli._run_fleet_pass(args, "report", None, secret_health=health)

    assert "secret_health" not in main.received[0]
    assert main.received[1]["secret_health"] is health
