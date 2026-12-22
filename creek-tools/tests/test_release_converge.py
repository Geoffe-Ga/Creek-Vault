"""The control plane converges stopped vault Machines after a release (#2208).

Owner decisions (2026-12-22):

1. the control plane converges stopped Machines on its own after a release,
   a few at a time;
2. a Machine mid-job (running) is not interrupted: it waits on the old image
   until it next stops, then is converged;
3. continue past failures and report the Machines that failed;
4. canary first: converge one vault, confirm it healthy, then the rest in
   small batches.

Invariant: routing never trusts a Machine whose identity (app, volume,
secrets) does not match its allocation.  Every value here is synthetic, and
the Fly API is the in-memory fake: no network.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from threading import Event
from typing import TYPE_CHECKING, Any, Final, cast

import pytest

from creek_mcp.provisioning import (
    fleet_cli,
    pilot_cli,
    release_converge,
    vault_converge,
)
from creek_mcp.provisioning.alert_relay import AdmissionGate, AlertRelay
from creek_mcp.provisioning.driver import ProviderError
from creek_mcp.provisioning.models import FailureReason, RoutableAllocation
from creek_mcp.provisioning.provider_auth import ProviderAuthState
from creek_mcp.provisioning.release_converge import (
    CANARY_CONFIRMATIONS,
    CANARY_SIZE,
    RELEASE_BATCH_SIZE,
    ReleaseConverger,
    ReleasePhase,
)
from creek_mcp.provisioning.store import ProvisioningStore
from creek_mcp.provisioning.vault_converge import ConvergeJournal, ConvergeOutcome
from tests.fly_support import (
    IMAGE,
    FakeFlyAPI,
    FakeSecretManager,
    fly_driver,
    fly_job,
)

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

    from creek_mcp.provisioning.fly import FlyProviderDriver

_OLD_IMAGE: Final[str] = "registry.example/creek@sha256:" + "9" * 64
_CONSUMER: Final[str] = "adepthood-user-001"
_NOW: Final[datetime] = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)


class _Allocations:
    """The store's operator listing of every routable allocation."""

    def __init__(self, allocations: tuple[RoutableAllocation, ...]) -> None:
        self.allocations = allocations

    def list_routable_allocations(self) -> tuple[RoutableAllocation, ...]:
        """Return the fixed allocation set."""
        return self.allocations


def _activation(index: int) -> str:
    """Return the *index*-th synthetic activation id."""
    return f"activation-release-{index:03d}"


def _fleet(
    count: int,
) -> tuple[FakeFlyAPI, FlyProviderDriver, _Allocations]:
    """Provision *count* stopped vaults under the old image; return the new driver."""
    api = FakeFlyAPI()
    secrets = FakeSecretManager(set())
    old = fly_driver(api, secrets, fly_replay_enabled=True, image=_OLD_IMAGE)
    for index in range(count):
        old.provision(fly_job(_activation(index)))
    new = fly_driver(api, secrets, fly_replay_enabled=True)
    allocations = tuple(
        RoutableAllocation(
            f"job-{_activation(index)}",
            _activation(index),
            "adepthood",
            _CONSUMER,
            new.expected_allocation_id(_activation(index)),
        )
        for index in range(count)
    )
    return api, new, _Allocations(allocations)


def _app_name(allocations: _Allocations, index: int) -> str:
    """Return the Fly app of the *index*-th allocation."""
    allocation_id = allocations.allocations[index].provider_allocation_id
    return "creek-vault-" + allocation_id.removeprefix("fly-")


def _machine(api: FakeFlyAPI, allocations: _Allocations, index: int) -> Any:
    """Return the one Machine of the *index*-th allocation."""
    (machine,) = api.machines[_app_name(allocations, index)]
    return machine


def _machine_path(api: FakeFlyAPI, allocations: _Allocations, index: int) -> str:
    """Return the *index*-th Machine's API path, unique across apps."""
    machine_id = _machine(api, allocations, index)["id"]
    return f"/apps/{_app_name(allocations, index)}/machines/{machine_id}"


def _images(api: FakeFlyAPI, allocations: _Allocations) -> list[str]:
    """Return every Machine's image, in allocation order."""
    return [
        _machine(api, allocations, index)["config"]["image"]
        for index in range(len(allocations.allocations))
    ]


def _stop_all(api: FakeFlyAPI, allocations: _Allocations) -> None:
    """Let every vault exit by itself when idle (#2204), back to zero."""
    for index in range(len(allocations.allocations)):
        _machine(api, allocations, index)["state"] = "stopped"


def _converger(
    allocations: _Allocations,
    driver: FlyProviderDriver,
    journal_path: Path,
    *,
    batch_size: int = RELEASE_BATCH_SIZE,
) -> ReleaseConverger:
    """Return a release converger over the fake fleet and a fixed clock."""
    return ReleaseConverger(
        allocations,
        driver,
        journal_path,
        batch_size=batch_size,
        clock=lambda: _NOW,
    )


def _outcomes(result: release_converge.ReleasePass) -> list[ConvergeOutcome]:
    """Return the per-allocation outcomes of one pass's report."""
    assert result.report is not None
    return [entry.outcome for entry in result.report.allocations]


# --------------------------------------------------------------------------- #
# Named constants
# --------------------------------------------------------------------------- #


def test_the_batch_constants_are_a_canary_of_one_then_a_few() -> None:
    """Decision 4: one vault first; decision 1: then a few at a time."""
    assert CANARY_SIZE == 1
    assert 1 < RELEASE_BATCH_SIZE <= 10
    assert CANARY_CONFIRMATIONS >= 1


# --------------------------------------------------------------------------- #
# Decision 4: canary first
# --------------------------------------------------------------------------- #


def test_the_first_pass_converges_only_the_canary(tmp_path: Path) -> None:
    """One vault is converged alone; the rest wait on the old image."""
    api, driver, allocations = _fleet(3)
    journal_path = tmp_path / "release.json"

    result = _converger(allocations, driver, journal_path).run_pass()

    assert result.phase is ReleasePhase.CANARY
    canary_id = allocations.allocations[0].provider_allocation_id
    assert result.canary == canary_id
    assert _images(api, allocations) == [IMAGE, _OLD_IMAGE, _OLD_IMAGE]
    assert len(api.updates) == 1
    assert result.settled is False
    journal = ConvergeJournal(journal_path)
    assert journal.canary == vault_converge.CanaryState(canary_id)
    assert journal.last_pass is not None
    assert journal.last_pass["phase"] == "canary"
    assert journal.last_pass["at"] == _NOW.isoformat()


def test_the_canary_must_be_confirmed_healthy_before_the_rest(
    tmp_path: Path,
) -> None:
    """The next pass re-proves the canary healthy, then converges a batch."""
    api, driver, allocations = _fleet(3)
    journal_path = tmp_path / "release.json"
    converger = _converger(allocations, driver, journal_path)
    converger.run_pass()
    _stop_all(api, allocations)
    starts_before = _starts(api)

    result = converger.run_pass()

    assert result.phase is ReleasePhase.BATCH
    assert _starts(api) > starts_before
    assert _images(api, allocations) == [IMAGE] * 3
    assert len(api.updates) == 3
    assert ConvergeJournal(journal_path).canary == vault_converge.CanaryState(
        allocations.allocations[0].provider_allocation_id, CANARY_CONFIRMATIONS
    )
    assert result.settled is True


def _starts(api: FakeFlyAPI) -> int:
    """Return how many Machine starts the provider has seen."""
    return sum(1 for method, path in api.requests if path.endswith("/start"))


def test_an_unhealthy_canary_holds_the_fleet(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A canary that fails its health check keeps every other vault untouched."""
    api, driver, allocations = _fleet(3)
    journal_path = tmp_path / "release.json"
    converger = _converger(allocations, driver, journal_path)
    converger.run_pass()
    _stop_all(api, allocations)
    api.fail_once("GET", _machine_path(api, allocations, 0) + "/wait")

    with caplog.at_level(logging.WARNING):
        converger()

    assert _images(api, allocations)[1:] == [_OLD_IMAGE, _OLD_IMAGE]
    assert len(api.updates) == 1
    journal = ConvergeJournal(journal_path)
    assert journal.last_pass is not None
    assert journal.last_pass["phase"] == "canary-unhealthy"
    canary_id = allocations.allocations[0].provider_allocation_id
    assert journal.last_pass["failed"] == [
        {
            "provider_allocation_id": canary_id,
            "outcome": "failed-retryable",
            "reason": FailureReason.PROVIDER_UNAVAILABLE.value,
        }
    ]
    assert journal.canary == vault_converge.CanaryState(canary_id)
    assert f"canary {canary_id} is not healthy" in caplog.text

    _stop_all(api, allocations)
    recovered = converger.run_pass()

    assert recovered.phase is ReleasePhase.BATCH
    assert _images(api, allocations) == [IMAGE] * 3


def test_a_canary_whose_config_drifted_again_is_not_healthy(tmp_path: Path) -> None:
    """Health includes still being exactly on policy, not only readiness."""
    api, driver, allocations = _fleet(2)
    journal_path = tmp_path / "release.json"
    converger = _converger(allocations, driver, journal_path)
    converger.run_pass()
    _stop_all(api, allocations)
    _machine(api, allocations, 0)["config"]["guest"]["cpus"] = 2

    result = converger.run_pass()

    assert result.phase is ReleasePhase.CANARY_UNHEALTHY
    assert [entry.document() for entry in result.failed] == [
        {
            "provider_allocation_id": allocations.allocations[0].provider_allocation_id,
            "outcome": "failed",
            "reason": "drift",
            "drift": ["guest"],
        }
    ]
    assert _images(api, allocations)[1] == _OLD_IMAGE


def test_a_canary_whose_identity_changed_is_refused_not_trusted(
    tmp_path: Path,
) -> None:
    """The invariant: a foreign identity is never routed nor confirmed."""
    api, driver, allocations = _fleet(2)
    journal_path = tmp_path / "release.json"
    converger = _converger(allocations, driver, journal_path)
    converger.run_pass()
    _stop_all(api, allocations)
    _machine(api, allocations, 0)["config"]["mounts"][0]["volume"] = "vol-foreign"

    result = converger.run_pass()

    assert result.phase is ReleasePhase.CANARY_UNHEALTHY
    assert [entry.outcome for entry in result.failed] == [
        ConvergeOutcome.REFUSED_IDENTITY
    ]
    with pytest.raises(ProviderError) as raised:
        driver.prepare_replay(allocations.allocations[0])
    assert raised.value.reason is FailureReason.PROVIDER_REJECTED


def test_a_canary_whose_converge_failed_is_retried_alone(tmp_path: Path) -> None:
    """A failed canary update is retried on the canary, never on another vault."""
    api, driver, allocations = _fleet(2)
    journal_path = tmp_path / "release.json"
    converger = _converger(allocations, driver, journal_path)
    api.fail_once("POST", _machine_path(api, allocations, 0))

    first = converger.run_pass()

    assert first.phase is ReleasePhase.CANARY
    assert _outcomes(first) == [ConvergeOutcome.FAILED_RETRYABLE]
    assert api.updates == []

    second = converger.run_pass()

    assert second.phase is ReleasePhase.CANARY
    assert _outcomes(second) == [ConvergeOutcome.CONVERGED]
    assert _images(api, allocations) == [IMAGE, _OLD_IMAGE]


def test_a_deleted_canary_is_replaced(tmp_path: Path) -> None:
    """A canary whose allocation left the fleet is chosen afresh."""
    api, driver, allocations = _fleet(2)
    journal_path = tmp_path / "release.json"
    _converger(allocations, driver, journal_path).run_pass()
    remaining = _Allocations(allocations.allocations[1:])

    result = _converger(remaining, driver, journal_path).run_pass()

    assert result.phase is ReleasePhase.CANARY
    assert result.canary == allocations.allocations[1].provider_allocation_id
    assert _images(api, allocations) == [IMAGE] * 2


def test_more_than_one_confirmation_waits_another_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The confirmation count is honored as named, not assumed to be one."""
    monkeypatch.setattr(release_converge, "CANARY_CONFIRMATIONS", 2)
    api, driver, allocations = _fleet(2)
    converger = _converger(allocations, driver, tmp_path / "release.json")
    converger.run_pass()
    _stop_all(api, allocations)

    once = converger.run_pass()

    assert once.phase is ReleasePhase.CANARY
    assert _images(api, allocations)[1] == _OLD_IMAGE
    _stop_all(api, allocations)
    assert converger.run_pass().phase is ReleasePhase.BATCH
    assert _images(api, allocations)[1] == IMAGE


# --------------------------------------------------------------------------- #
# Decision 1: a few at a time; settles when done
# --------------------------------------------------------------------------- #


def test_the_rest_converge_a_bounded_batch_per_pass(tmp_path: Path) -> None:
    """After the canary, each pass updates at most the batch size."""
    api, driver, allocations = _fleet(6)
    converger = _converger(allocations, driver, tmp_path / "release.json", batch_size=2)
    converger.run_pass()
    _stop_all(api, allocations)

    first_batch = converger.run_pass()

    assert first_batch.phase is ReleasePhase.BATCH
    assert len(api.updates) == 3
    assert first_batch.settled is False
    _stop_all(api, allocations)
    converger.run_pass()
    _stop_all(api, allocations)
    last = converger.run_pass()
    assert len(api.updates) == 6
    assert last.settled is True
    assert _images(api, allocations) == [IMAGE] * 6


def test_a_settled_release_makes_no_provider_request(tmp_path: Path) -> None:
    """Once nothing is left, later passes cost the provider nothing."""
    api, driver, allocations = _fleet(1)
    converger = _converger(allocations, driver, tmp_path / "release.json")
    converger.run_pass()
    _stop_all(api, allocations)
    assert converger.run_pass().settled is True
    requests = len(api.requests)

    result = converger.run_pass()

    assert result.phase is ReleasePhase.SETTLED
    assert result.report is None
    assert len(api.requests) == requests


def test_a_current_fleet_settles_without_a_canary(tmp_path: Path) -> None:
    """A release that changed nothing a vault runs updates nothing."""
    api = FakeFlyAPI()
    driver = fly_driver(api, fly_replay_enabled=True)
    driver.provision(fly_job(_activation(0)))
    allocations = _Allocations(
        (
            RoutableAllocation(
                "job-0",
                _activation(0),
                "adepthood",
                _CONSUMER,
                driver.expected_allocation_id(_activation(0)),
            ),
        )
    )

    result = _converger(allocations, driver, tmp_path / "release.json").run_pass()

    assert result.phase is ReleasePhase.CANARY
    assert result.canary is None
    assert result.settled is True
    assert api.updates == []


# --------------------------------------------------------------------------- #
# Decision 2: a running Machine is never interrupted
# --------------------------------------------------------------------------- #


def test_a_running_machine_waits_until_it_stops(tmp_path: Path) -> None:
    """A Machine mid-job keeps its old image until it next stops."""
    api, driver, allocations = _fleet(2)
    converger = _converger(allocations, driver, tmp_path / "release.json")
    converger.run_pass()
    _stop_all(api, allocations)
    busy = _machine(api, allocations, 1)
    busy["state"] = "started"

    running = converger.run_pass()

    assert _outcomes(running) == [ConvergeOutcome.SKIPPED_RUNNING]
    assert busy["config"]["image"] == _OLD_IMAGE
    assert busy["state"] == "started"
    assert running.settled is False
    busy["state"] = "stopped"

    stopped = converger.run_pass()

    assert _outcomes(stopped) == [ConvergeOutcome.CONVERGED]
    assert busy["config"]["image"] == IMAGE
    assert stopped.settled is True


# --------------------------------------------------------------------------- #
# Decision 3: continue past failures and report them
# --------------------------------------------------------------------------- #


def test_a_failed_vault_never_halts_the_batch_and_is_reported(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The rest of the batch converges; the failure is journaled and logged."""
    api, driver, allocations = _fleet(4)
    journal_path = tmp_path / "release.json"
    converger = _converger(allocations, driver, journal_path)
    converger.run_pass()
    _stop_all(api, allocations)
    api.fail_once("POST", _machine_path(api, allocations, 1), status=422)

    with caplog.at_level(logging.WARNING):
        converger()

    assert _images(api, allocations) == [
        IMAGE,
        _OLD_IMAGE,
        IMAGE,
        IMAGE,
    ]
    failed_id = allocations.allocations[1].provider_allocation_id
    journal = ConvergeJournal(journal_path)
    assert journal.last_pass is not None
    (failure,) = journal.last_pass["failed"]
    assert failure["provider_allocation_id"] == failed_id
    assert failure["outcome"] == "failed"
    assert journal.settled is True
    assert failed_id in caplog.text
    assert "settled with 1 failed vault" in caplog.text


def test_a_retryable_failure_is_retried_after_fresh_vaults(tmp_path: Path) -> None:
    """A vault that failed waits behind vaults not yet tried, so none starve."""
    api, driver, allocations = _fleet(4)
    converger = _converger(allocations, driver, tmp_path / "release.json", batch_size=1)
    converger.run_pass()
    _stop_all(api, allocations)
    api.fail_once("POST", _machine_path(api, allocations, 1))
    failed = converger.run_pass()
    assert _outcomes(failed) == [ConvergeOutcome.FAILED_RETRYABLE]
    _stop_all(api, allocations)

    fresh = converger.run_pass()

    assert _outcomes(fresh) == [ConvergeOutcome.CONVERGED]
    assert _machine(api, allocations, 2)["config"]["image"] == IMAGE
    assert _machine(api, allocations, 1)["config"]["image"] == _OLD_IMAGE
    _stop_all(api, allocations)
    converger.run_pass()
    _stop_all(api, allocations)
    assert converger.run_pass().settled is True
    assert _images(api, allocations) == [IMAGE] * 4


def test_a_foreign_identity_is_reported_and_never_updated(tmp_path: Path) -> None:
    """The invariant holds for the batch: identity drift is never converged."""
    api, driver, allocations = _fleet(3)
    converger = _converger(allocations, driver, tmp_path / "release.json")
    converger.run_pass()
    _stop_all(api, allocations)
    _machine(api, allocations, 2)["config"]["mounts"][0]["volume"] = "vol-foreign"

    result = converger.run_pass()

    assert [entry.outcome for entry in result.failed] == [
        ConvergeOutcome.REFUSED_IDENTITY
    ]
    assert _machine(api, allocations, 2)["config"]["image"] == _OLD_IMAGE
    assert result.settled is True
    with pytest.raises(ProviderError) as raised:
        driver.prepare_replay(allocations.allocations[2])
    assert raised.value.reason is FailureReason.PROVIDER_REJECTED


# --------------------------------------------------------------------------- #
# Operator interplay: rollback, a held journal, unusable journals
# --------------------------------------------------------------------------- #


def test_a_rolled_back_release_is_never_reconverged(tmp_path: Path) -> None:
    """After an operator rollback the converger leaves the release alone."""
    api, driver, allocations = _fleet(1)
    journal_path = tmp_path / "release.json"
    converger = _converger(allocations, driver, journal_path)
    converger.run_pass()
    _stop_all(api, allocations)
    vault_converge.rollback_fleet(
        allocations, driver, ConvergeJournal(journal_path), apply=True, limit=1
    )
    assert _images(api, allocations) == [_OLD_IMAGE]
    updates = len(api.updates)

    result = converger.run_pass()

    assert result.phase is ReleasePhase.ROLLED_BACK
    assert len(api.updates) == updates
    assert _images(api, allocations) == [_OLD_IMAGE]


def test_a_held_journal_skips_the_pass(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """While an operator's run holds the journal, the converger waits."""
    api, driver, allocations = _fleet(1)
    journal_path = tmp_path / "release.json"
    converger = _converger(allocations, driver, journal_path)

    with caplog.at_level(logging.INFO), vault_converge.journal_lock(journal_path):
        converger()

    assert api.updates == []
    assert "journal in use" in caplog.text


def test_an_unusable_journal_is_logged_never_raised(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The scheduler must outlive a bad journal: the pass logs and returns."""
    api, driver, allocations = _fleet(1)
    journal_path = tmp_path / "release.json"
    journal_path.write_text("{}", encoding="utf-8")
    journal_path.chmod(0o600)

    with caplog.at_level(logging.WARNING):
        _converger(allocations, driver, journal_path)()

    assert api.updates == []
    assert "release converge: pass failed (ValueError)" in caplog.text


def test_the_journal_directory_is_created_owner_only(tmp_path: Path) -> None:
    """The release journals live in a private directory on the data volume."""
    _api, driver, allocations = _fleet(1)
    journal_path = tmp_path / "vault-converge" / "release.json"

    _converger(allocations, driver, journal_path).run_pass()

    assert (journal_path.parent.stat().st_mode & 0o777) == 0o700
    assert journal_path.exists()


def test_the_pass_document_is_content_free(tmp_path: Path) -> None:
    """The journal's pass record names allocations, outcomes and fields only."""
    _api, driver, allocations = _fleet(1)
    journal_path = tmp_path / "release.json"

    _converger(allocations, driver, journal_path).run_pass()

    last_pass = json.dumps(ConvergeJournal(journal_path).last_pass)
    assert _CONSUMER not in last_pass
    assert _OLD_IMAGE not in last_pass
    assert IMAGE not in last_pass


# --------------------------------------------------------------------------- #
# One journal per release
# --------------------------------------------------------------------------- #


def test_the_release_key_changes_with_the_policy_and_the_control_image() -> None:
    """A new vault image, runtime policy or control-plane image is a release."""
    base = release_converge.release_key("policy-a", "control@sha256:1")

    assert base == release_converge.release_key("policy-a", "control@sha256:1")
    assert base != release_converge.release_key("policy-b", "control@sha256:1")
    assert base != release_converge.release_key("policy-a", "control@sha256:2")
    assert base != release_converge.release_key("policy-a", None)


def test_the_journal_path_is_named_for_the_release(tmp_path: Path) -> None:
    """Each release gets its own journal, so a rollback restores its priors."""
    key = release_converge.release_key("policy-a", None)

    path = release_converge.release_journal_path(tmp_path, key)

    assert path.parent == tmp_path
    assert path.name == f"release-{key[:16]}.json"


def test_the_policy_fingerprint_tracks_the_vault_policy() -> None:
    """The driver's policy fingerprint changes when what it writes changes."""
    api = FakeFlyAPI()
    current = fly_driver(api, fly_replay_enabled=True)
    older = fly_driver(api, fly_replay_enabled=True, image=_OLD_IMAGE)

    assert current.policy_fingerprint() == current.policy_fingerprint()
    assert current.policy_fingerprint() != older.policy_fingerprint()
    assert len(current.policy_fingerprint()) == 64


def test_the_release_journal_is_valid_for_the_operator_command(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The operator's one-shot reads the converger's journal unchanged."""
    api, driver, allocations = _fleet(2)
    journal_path = tmp_path / "release.json"
    _converger(allocations, driver, journal_path).run_pass()
    _stop_all(api, allocations)

    status = vault_converge.run(
        allocations,
        driver,
        vault_converge.ConvergeRequest(journal_path, apply=False),
    )

    document = json.loads(capsys.readouterr().out)
    assert document["counts"] == {"already-current": 1, "would-converge": 1}
    assert status == vault_converge.EXIT_PENDING


# --------------------------------------------------------------------------- #
# The operator's view: log lines for every phase
# --------------------------------------------------------------------------- #


def test_every_phase_is_logged_for_the_operator(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Canary, batch, settled and rolled-back passes each leave a log line."""
    api, driver, allocations = _fleet(2)
    journal_path = tmp_path / "release.json"
    converger = ReleaseConverger(allocations, driver, journal_path)

    with caplog.at_level(logging.INFO):
        converger()
        _stop_all(api, allocations)
        converger()
        converger()

    assert "phase=canary" in caplog.text
    assert "phase=batch" in caplog.text
    assert "release converge: settled" in caplog.text
    assert str(journal_path) in caplog.text
    caplog.clear()
    _stop_all(api, allocations)
    vault_converge.rollback_fleet(
        allocations, driver, ConvergeJournal(journal_path), apply=True, limit=2
    )

    with caplog.at_level(logging.INFO):
        converger()

    assert "held, the release was rolled back" in caplog.text


def test_a_canary_the_provider_rejects_is_not_healthy(tmp_path: Path) -> None:
    """A non-retryable provider answer on the health check holds the fleet."""
    api, driver, allocations = _fleet(2)
    converger = _converger(allocations, driver, tmp_path / "release.json")
    converger.run_pass()
    _stop_all(api, allocations)
    api.fail_once("POST", _machine_path(api, allocations, 0) + "/start", status=422)

    result = converger.run_pass()

    assert result.phase is ReleasePhase.CANARY_UNHEALTHY
    (failure,) = result.failed
    assert failure.outcome is ConvergeOutcome.FAILED
    assert _machine(api, allocations, 1)["config"]["image"] == _OLD_IMAGE


def test_a_batch_size_must_be_positive(tmp_path: Path) -> None:
    """A batch of nothing would never finish a release."""
    _api, driver, allocations = _fleet(1)

    with pytest.raises(ValueError, match="batch size"):
        ReleaseConverger(allocations, driver, tmp_path / "j.json", batch_size=0)


# --------------------------------------------------------------------------- #
# The pilot runs it on its own: one pass after each completed fleet report
# --------------------------------------------------------------------------- #


def _pilot_args(tmp_path: Path, *extra: str) -> argparse.Namespace:
    """Parse pilot arguments over a private state directory."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    return pilot_cli.build_parser().parse_args(
        [
            "--database",
            str(state / "jobs.sqlite3"),
            "--secret-state-directory",
            str(state / "runtime-secrets"),
            "--fleet-interval-seconds",
            "0.001",
            *extra,
        ]
    )


def test_the_scheduler_runs_a_release_pass_after_a_completed_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decision 1: no operator command; the scheduler drives the release."""
    args = _pilot_args(tmp_path)
    stop = Event()
    order: list[str] = []

    def fake_main(arguments: list[str], **_kwargs: object) -> int:
        order.append(arguments[0])
        return 0

    def release() -> None:
        order.append("release")
        if order.count("release") == 2:
            stop.set()

    monkeypatch.setattr(pilot_cli.fleet_cli, "main", fake_main)

    pilot_cli._run_scheduler(args, stop, release=release)

    assert order == ["report", "release", "report", "release"]


def test_the_scheduler_skips_the_release_pass_when_the_provider_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A degraded report touches no vault: the release waits for a clean one."""
    args = _pilot_args(tmp_path)
    stop = Event()
    released: list[str] = []

    def refused(_arguments: list[str], **_kwargs: object) -> int:
        stop.set()
        return fleet_cli.EXIT_PROVIDER_AUTH_FAILED

    monkeypatch.setattr(pilot_cli.fleet_cli, "main", refused)
    relay = AlertRelay(
        ProvisioningStore(args.database),
        AdmissionGate(),
        lambda _kinds: None,
        backoff_seconds=args.fleet_interval_seconds,
    )

    pilot_cli._run_scheduler(
        args,
        stop,
        None,
        relay,
        ProviderAuthState(),
        release=lambda: released.append("release"),
    )

    assert released == []


def test_the_pilot_composes_a_converger_for_this_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The journal is named for the policy and the control image, on /data."""
    control_image = "registry.example/control@sha256:" + "1" * 64
    monkeypatch.setenv("FLY_IMAGE_REF", control_image)
    args = _pilot_args(tmp_path)
    driver = fly_driver(FakeFlyAPI(), fly_replay_enabled=True)
    records = FakeSecretManager(set())
    monkeypatch.setattr(
        pilot_cli, "ReadOnlyFlySecretManager", lambda *_a, **_kw: records
    )

    converger = pilot_cli._release_converger(args, driver)

    key = release_converge.release_key(driver.policy_fingerprint(), control_image)
    assert converger.journal_path == release_converge.release_journal_path(
        args.database.parent / "vault-converge", key
    )


def test_the_pilot_release_step_composes_once_and_runs_each_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scheduler's step opens the records on its first pass only."""
    args = _pilot_args(tmp_path)
    api, driver, _allocations = _fleet(1)
    opened: list[object] = []

    def records(*_a: object, **_kw: object) -> FakeSecretManager:
        opened.append(object())
        return FakeSecretManager(set())

    monkeypatch.setattr(pilot_cli, "ReadOnlyFlySecretManager", records)
    step = pilot_cli._deferred_release(args, cast("Any", _Worker(driver)))
    assert step is not None

    step()
    step()

    assert len(opened) == 1
    (journal_path,) = (args.database.parent / "vault-converge").glob("release-*.json")
    assert ConvergeJournal(journal_path).last_pass is not None
    assert api.requests


class _Worker:
    """The one attribute of the worker bundle the release step reads."""

    def __init__(self, driver: FlyProviderDriver) -> None:
        self.driver = driver


def test_the_pilot_release_converger_can_be_switched_off(tmp_path: Path) -> None:
    """An operator can stop automatic convergence during an incident."""
    args = _pilot_args(tmp_path, "--disable-release-converge")

    assert pilot_cli._deferred_release(args, cast("Any", object())) is None
