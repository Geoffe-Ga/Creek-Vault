"""Vault volumes keep a short, stated snapshot retention (#2215).

Fly takes a daily snapshot of every volume and keeps it 5 days unless told
otherwise, and there is no way to delete a snapshot sooner. A snapshot is a
full copy of the vault, so the policy sets the shortest retention Fly allows
(1 day) on every new volume, and the operator's converge batch brings existing
volumes onto it. Routing never refuses a vault over its snapshot settings, and
deleting an account never waits on or calls anything to do with snapshots.
Every value here is synthetic.
"""

from __future__ import annotations

import argparse
import json
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek_mcp.provisioning import vault_converge
from creek_mcp.provisioning.fly import (
    DEFAULT_VOLUME_SNAPSHOT_RETENTION_DAYS,
    FlyProviderPolicy,
)
from creek_mcp.provisioning.fly_machine_size import (
    add_fly_machine_size_arguments,
    fly_machine_size,
)
from creek_mcp.provisioning.models import FailureReason, RoutableAllocation
from creek_mcp.provisioning.vault_converge import ConvergeJournal, ConvergeOutcome
from tests.fly_support import (
    FLY_DEFAULT_SNAPSHOT_RETENTION,
    IMAGE,
    ORGANIZATION,
    FakeFlyAPI,
    FakeSecretManager,
    fly_driver,
    fly_job,
)

if TYPE_CHECKING:
    from pathlib import Path

    from creek_mcp.provisioning.fly import FlyProviderDriver

_ACTIVATIONS: Final[tuple[str, ...]] = (
    "activation-snapshot-001",
    "activation-snapshot-002",
)
_RETENTION_DRIFT: Final[str] = "volume.snapshot_retention"
_BACKUP_DRIFT: Final[str] = "volume.auto_backup_enabled"
_BEHIND_IMAGE: Final[str] = "registry.fly.io/creek-vault@sha256:" + "e" * 64


class _Allocations:
    """The store's operator listing of every routable allocation."""

    def __init__(self, allocations: tuple[RoutableAllocation, ...]) -> None:
        self.allocations = allocations

    def list_routable_allocations(self) -> tuple[RoutableAllocation, ...]:
        """Return the fixed allocation set."""
        return self.allocations


def _routable(driver: FlyProviderDriver, activation_id: str) -> RoutableAllocation:
    """Return the store-owned routing record for *activation_id*."""
    return RoutableAllocation(
        f"job-{activation_id}",
        activation_id,
        "adepthood",
        "adepthood-user-001",
        driver.expected_allocation_id(activation_id),
    )


def _fleet(
    count: int = 1,
) -> tuple[FakeFlyAPI, FlyProviderDriver, _Allocations]:
    """Provision *count* current vaults and return their listing."""
    api = FakeFlyAPI()
    driver = fly_driver(api, FakeSecretManager(set()), fly_replay_enabled=True)
    for activation_id in _ACTIVATIONS[:count]:
        driver.provision(fly_job(activation_id))
    listing = tuple(_routable(driver, a) for a in _ACTIVATIONS[:count])
    return api, driver, _Allocations(listing)


def _volume(api: FakeFlyAPI, driver: FlyProviderDriver, index: int = 0) -> Any:
    """Return the one volume of the *index*-th allocation."""
    allocation_id = driver.expected_allocation_id(_ACTIVATIONS[index])
    (volume,) = api.volumes["creek-vault-" + allocation_id.removeprefix("fly-")]
    return volume


def _make_stale(volume: dict[str, Any]) -> None:
    """Put *volume* back on Fly's defaults, as a volume from before #2215."""
    volume["snapshot_retention"] = FLY_DEFAULT_SNAPSHOT_RETENTION
    volume["auto_backup_enabled"] = True


def _converge(
    allocations: _Allocations,
    driver: FlyProviderDriver,
    journal: ConvergeJournal | None,
    *,
    apply: bool = True,
) -> vault_converge.FleetReport:
    """Run one converge pass."""
    return vault_converge.converge_fleet(
        allocations, driver, journal, apply=apply, limit=10
    )


def _volume_puts(api: FakeFlyAPI) -> list[str]:
    """Return the path of every volume update sent so far."""
    return [path for method, path in api.requests if method == "PUT"]


# --------------------------------------------------------------------------- #
# Policy
# --------------------------------------------------------------------------- #


def test_the_default_retention_is_one_day() -> None:
    assert DEFAULT_VOLUME_SNAPSHOT_RETENTION_DAYS == 1
    policy = FlyProviderPolicy(organization=ORGANIZATION, image=IMAGE)
    assert policy.volume_snapshot_retention_days == 1


@pytest.mark.parametrize("days", [1, 60])
def test_the_policy_accepts_fly_s_range(days: int) -> None:
    policy = FlyProviderPolicy(
        organization=ORGANIZATION, image=IMAGE, volume_snapshot_retention_days=days
    )
    assert policy.volume_snapshot_retention_days == days


@pytest.mark.parametrize("days", [0, 61, -1, True])
def test_the_policy_refuses_a_retention_outside_fly_s_range(days: int) -> None:
    with pytest.raises(ValueError, match="snapshot retention"):
        FlyProviderPolicy(
            organization=ORGANIZATION,
            image=IMAGE,
            volume_snapshot_retention_days=days,
        )


def test_the_flag_reaches_the_policy_and_defaults_to_one_day() -> None:
    parser = argparse.ArgumentParser()
    add_fly_machine_size_arguments(parser)

    default = fly_machine_size(parser.parse_args([]))
    chosen = fly_machine_size(
        parser.parse_args(["--fly-volume-snapshot-retention-days", "7"])
    )

    assert default["volume_snapshot_retention_days"] == 1
    assert chosen["volume_snapshot_retention_days"] == 7
    policy = FlyProviderPolicy(organization=ORGANIZATION, image=IMAGE, **chosen)
    assert policy.volume_snapshot_retention_days == 7


@pytest.mark.parametrize("value", ["0", "61", "seven"])
def test_the_flag_refuses_a_retention_outside_fly_s_range(value: str) -> None:
    parser = argparse.ArgumentParser()
    add_fly_machine_size_arguments(parser)

    with pytest.raises(SystemExit):
        parser.parse_args(["--fly-volume-snapshot-retention-days", value])


# --------------------------------------------------------------------------- #
# Create
# --------------------------------------------------------------------------- #


def test_a_new_volume_is_created_with_the_policy_retention_and_backups_on() -> None:
    api, driver, _allocations = _fleet()

    volume = _volume(api, driver)

    assert volume["snapshot_retention"] == 1
    assert volume["auto_backup_enabled"] is True
    assert _volume_puts(api) == []


# --------------------------------------------------------------------------- #
# Routing and deletion never depend on snapshots
# --------------------------------------------------------------------------- #


def test_routing_admits_a_volume_whose_snapshot_settings_are_stale() -> None:
    """Nobody is locked out of their vault by a stale snapshot setting."""
    api, driver, allocations = _fleet()
    _make_stale(_volume(api, driver))
    _volume(api, driver)["auto_backup_enabled"] = False

    driver.prepare_replay(allocations.allocations[0])

    assert _volume_puts(api) == []
    assert _volume(api, driver)["snapshot_retention"] == (
        FLY_DEFAULT_SNAPSHOT_RETENTION
    )


def test_deletion_sends_no_volume_update_and_no_snapshot_call() -> None:
    api, driver, _allocations = _fleet()
    _make_stale(_volume(api, driver))
    job = fly_job(_ACTIVATIONS[0])

    driver.delete(job, driver.expected_allocation_id(_ACTIVATIONS[0]))

    assert _volume_puts(api) == []
    assert not any("snapshot" in path for _, path in api.requests)
    assert not api.volumes
    assert not api.apps


# --------------------------------------------------------------------------- #
# The operator converge batch
# --------------------------------------------------------------------------- #


def test_a_dry_run_reports_the_stale_volume_and_changes_nothing(
    tmp_path: Path,
) -> None:
    api, driver, allocations = _fleet()
    _make_stale(_volume(api, driver))
    journal_path = tmp_path / "converge.json"

    report = _converge(allocations, driver, ConvergeJournal(journal_path), apply=False)

    (entry,) = report.allocations
    assert entry.outcome is ConvergeOutcome.WOULD_CONVERGE
    assert entry.drift == (_RETENTION_DRIFT,)
    assert _volume_puts(api) == []
    assert not journal_path.exists()
    assert report.exit_status == vault_converge.EXIT_PENDING


def test_apply_updates_a_stale_volume_and_leaves_a_current_one_alone(
    tmp_path: Path,
) -> None:
    api, driver, allocations = _fleet(2)
    _make_stale(_volume(api, driver, 0))
    _volume(api, driver, 0)["auto_backup_enabled"] = False
    journal_path = tmp_path / "converge.json"

    report = _converge(allocations, driver, ConvergeJournal(journal_path))

    stale, current = report.allocations
    assert stale.outcome is ConvergeOutcome.CONVERGED
    assert stale.drift == (_BACKUP_DRIFT, _RETENTION_DRIFT)
    assert current.outcome is ConvergeOutcome.ALREADY_CURRENT
    assert api.volume_updates == [
        {"snapshot_retention": 1, "auto_backup_enabled": True}
    ]
    assert len(_volume_puts(api)) == 1
    assert _volume(api, driver, 0)["snapshot_retention"] == 1
    assert _volume(api, driver, 0)["auto_backup_enabled"] is True
    assert report.exit_status == vault_converge.EXIT_CURRENT
    assert _converge(
        allocations, driver, ConvergeJournal(journal_path)
    ).exit_status == (vault_converge.EXIT_CURRENT)
    assert len(_volume_puts(api)) == 1


@pytest.mark.parametrize(
    ("apply", "volume_outcome", "retention"),
    [
        pytest.param(
            False,
            ConvergeOutcome.WOULD_CONVERGE,
            FLY_DEFAULT_SNAPSHOT_RETENTION,
            id="dry-run",
        ),
        pytest.param(True, ConvergeOutcome.CONVERGED, 1, id="apply"),
    ],
)
def test_a_volume_change_shows_beside_a_skipped_running_machine(
    tmp_path: Path,
    apply: bool,
    volume_outcome: ConvergeOutcome,
    retention: int,
) -> None:
    """#2321: the Machine is skipped, its volume is not, and both are printed."""
    api, driver, allocations = _fleet()
    (machine,) = (m for machines in api.machines.values() for m in machines)
    machine["state"] = "started"
    machine["config"]["image"] = _BEHIND_IMAGE
    _make_stale(_volume(api, driver))

    report = _converge(
        allocations, driver, ConvergeJournal(tmp_path / "converge.json"), apply=apply
    )

    (entry,) = report.allocations
    assert entry.outcome is ConvergeOutcome.SKIPPED_RUNNING
    assert entry.volume is volume_outcome
    (printed,) = report.document()["allocations"]
    assert printed["outcome"] == "skipped-running"
    assert printed["volume"] == volume_outcome.value
    assert _RETENTION_DRIFT in printed["drift"]
    assert api.updates == []
    assert _volume(api, driver)["snapshot_retention"] == retention
    # The Machine still needs its pass, so the run still asks for a re-run.
    assert report.exit_status == vault_converge.EXIT_RETRY


def test_a_current_volume_adds_no_volume_line(tmp_path: Path) -> None:
    """The line appears only when a volume changed, would change or failed."""
    _api, driver, allocations = _fleet()

    report = _converge(allocations, driver, ConvergeJournal(tmp_path / "c.json"))

    (printed,) = report.document()["allocations"]
    assert printed["outcome"] == "already-current"
    assert "volume" not in printed


def test_the_journal_records_the_converged_volume_content_free(
    tmp_path: Path,
) -> None:
    api, driver, allocations = _fleet()
    _make_stale(_volume(api, driver))
    journal_path = tmp_path / "converge.json"

    _converge(allocations, driver, ConvergeJournal(journal_path))

    document = json.loads(journal_path.read_text(encoding="utf-8"))
    allocation_id = allocations.allocations[0].provider_allocation_id
    assert document["volumes"] == {
        allocation_id: {
            "volume_id": _volume(api, driver)["id"],
            "drift": [_RETENTION_DRIFT],
            "converged": True,
        }
    }
    assert ConvergeJournal(journal_path).volume_entry(allocation_id) is not None


def test_a_volume_update_the_provider_did_not_take_fails_and_carries_on(
    tmp_path: Path,
) -> None:
    """Each failed volume is reported; the batch never halts at one (#2208)."""
    api, driver, allocations = _fleet(2)
    _make_stale(_volume(api, driver, 0))
    _make_stale(_volume(api, driver, 1))
    api.volume_update_ignored = True
    journal_path = tmp_path / "converge.json"

    report = _converge(allocations, driver, ConvergeJournal(journal_path))

    assert [entry.outcome for entry in report.allocations] == [
        ConvergeOutcome.FAILED
    ] * 2
    for entry in report.allocations:
        assert entry.reason == FailureReason.PROVIDER_REJECTED.value
        assert entry.volume is ConvergeOutcome.FAILED
        assert entry.drift == (_RETENTION_DRIFT,)
    assert len(_volume_puts(api)) == 2
    assert report.exit_status == vault_converge.EXIT_REFUSED
    document = json.loads(journal_path.read_text(encoding="utf-8"))
    for allocation in allocations.allocations:
        volume = document["volumes"][allocation.provider_allocation_id]
        assert volume["converged"] is False


def test_a_rerun_settles_a_volume_an_interruption_left_pending(
    tmp_path: Path,
) -> None:
    api, driver, allocations = _fleet()
    _make_stale(_volume(api, driver))
    api.volume_update_ignored = True
    journal_path = tmp_path / "converge.json"
    _converge(allocations, driver, ConvergeJournal(journal_path))
    _volume(api, driver)["snapshot_retention"] = 1

    report = _converge(allocations, driver, ConvergeJournal(journal_path))

    assert [entry.outcome for entry in report.allocations] == [
        ConvergeOutcome.ALREADY_CURRENT
    ]
    document = json.loads(journal_path.read_text(encoding="utf-8"))
    allocation_id = allocations.allocations[0].provider_allocation_id
    assert document["volumes"][allocation_id]["converged"] is True


def test_a_running_machine_still_gets_its_volume_converged(
    tmp_path: Path,
) -> None:
    """The volume update does not restart anything, so it need not wait."""
    api, driver, allocations = _fleet()
    _make_stale(_volume(api, driver))
    driver.prepare_replay(allocations.allocations[0])

    report = _converge(allocations, driver, ConvergeJournal(tmp_path / "j.json"))

    (entry,) = report.allocations
    assert entry.outcome is ConvergeOutcome.CONVERGED
    assert _volume(api, driver)["snapshot_retention"] == 1


def test_a_provider_outage_on_the_volume_update_is_retryable(
    tmp_path: Path,
) -> None:
    api, driver, allocations = _fleet()
    _make_stale(_volume(api, driver))
    api.fail_once("PUT", _volume(api, driver)["id"])

    report = _converge(allocations, driver, ConvergeJournal(tmp_path / "j.json"))

    (entry,) = report.allocations
    assert entry.outcome is ConvergeOutcome.FAILED_RETRYABLE
    assert report.exit_status == vault_converge.EXIT_RETRY


def test_a_journal_without_a_volume_section_still_loads(tmp_path: Path) -> None:
    """A journal written before #2215 has no ``volumes`` key."""
    journal_path = tmp_path / "converge.json"
    journal_path.write_text(json.dumps({"version": 1, "entries": {}}), encoding="utf-8")
    journal_path.chmod(0o600)

    journal = ConvergeJournal(journal_path)

    assert journal.volume_entry("fly-any") is None


@pytest.mark.parametrize(
    "volumes",
    [
        [],
        {"fly-a": []},
        {"fly-a": {"volume_id": "vol-1", "drift": "x", "converged": True}},
    ],
)
def test_a_malformed_volume_section_is_refused(tmp_path: Path, volumes: object) -> None:
    journal_path = tmp_path / "converge.json"
    journal_path.write_text(
        json.dumps({"version": 1, "entries": {}, "volumes": volumes}),
        encoding="utf-8",
    )
    journal_path.chmod(0o600)

    with pytest.raises(ValueError, match="journal"):
        ConvergeJournal(journal_path)
