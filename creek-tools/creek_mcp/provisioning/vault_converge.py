"""Batch converge of vault Machines after an upgrade (#1869, #2208).

Publishing a new vault image, or changing the runtime config the control plane
writes, leaves every existing vault Machine behind policy.  Routing refuses
such a Machine retryably and never changes it; this module is the single
mutator.  The pilot's scheduler runs it on its own after a release, canary
first (:mod:`creek_mcp.provisioning.release_converge`, #2208), and an
operator runs it through ``--converge-vault-machines`` on the worker or the
pilot (owner decision R2-1, 2026-10-27).

The safety rule is the driver's: a Machine is converged only when its
identity is exact and only policy-owned fields differ, only while it is
stopped, never detaching or replacing its volume, and only with secret files
read from its existing record (the run's records are read-only, so the
consumer credential cannot rotate).  On top of it this module adds:

* a dry run by default, listing each allocation's drifted field names;
* ``apply``, bounded to ``limit`` Machine updates per run;
* a write-ahead journal recording each Machine's prior config (secret file
  values only as digests) before it is updated, so a re-run after any
  interruption resumes — finishing what was started and no-oping what is
  done — and a rollback run can restore the prior config exactly;
* post-update verification: the driver re-verifies the Machine exactly, and
  this module then proves readiness the way a route does;
* a run that carries on past a Machine whose update or verification failed and
  reports it (owner decision 3 of #2208, 2026-12-22): a failure never halts
  the batch.  A bad image is caught instead by the release converger's canary
  (:mod:`creek_mcp.provisioning.release_converge`), or, run by hand, by the
  default ``limit`` of one;
* an exclusive lock beside the journal (:func:`journal_lock`), so the release
  converger and an operator run never write one journal at once;
* the volume's snapshot settings (#2215): a volume whose snapshot retention
  or automatic backup differs from policy is updated, and the answer
  verified, after its Machine's pass.  Only those settings change — the
  volume is never detached, resized or replaced — and the update needs no
  stopped Machine and does not count against ``limit``.  The journal records
  the volume (its id, the drifted setting names and whether it converged)
  before and after.  A rollback leaves snapshot settings alone.

The printed document names allocation ids, outcomes and field names only —
never an identity, image, address or secret.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
from dataclasses import dataclass, field
from enum import StrEnum, unique
from typing import TYPE_CHECKING, Any, Final, Protocol

from creek._fsio import atomic_write_text
from creek_mcp.provisioning.driver import ProviderError
from creek_mcp.provisioning.fly import config_fingerprint
from creek_mcp.provisioning.production_secrets import read_owner_only_file

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from creek_mcp.provisioning.fly import FlyProviderDriver, VaultMachinePlan
    from creek_mcp.provisioning.models import RoutableAllocation

_LOGGER = logging.getLogger(__name__)

EXIT_CURRENT: Final[int] = 0
"""Nothing left to do: every allocation is current (or restored)."""

EXIT_REFUSED: Final[int] = 2
"""An identity refusal, an unusable journal, or a non-retryable failure."""

EXIT_PENDING: Final[int] = 3
"""Work remains: a dry run found some, or the batch limit was reached."""

EXIT_RETRY: Final[int] = 75
"""A Machine was running or a provider call failed retryably (``EX_TEMPFAIL``)."""

_JOURNAL_VERSION: Final[int] = 1
_MAX_JOURNAL_BYTES: Final[int] = 4 * 1024 * 1024
_JOURNAL_REASON: Final[str] = "journal"
_READINESS_DRIFT: Final[str] = "readiness"
_VOLUMES_KEY: Final[str] = "volumes"
_RELEASE_KEY: Final[str] = "release"
_LOCK_SUFFIX: Final[str] = ".lock"
_OWNER_ONLY: Final[int] = 0o600


class ConvergeJournalBusyError(RuntimeError):
    """Another run holds the journal's lock; try again later."""


@contextlib.contextmanager
def journal_lock(path: Path) -> Iterator[None]:
    """Hold the exclusive, non-blocking lock beside the journal at *path*.

    The release converger inside the control process and an operator's
    one-shot run in another process may name the same journal.  Each loads
    it, acts and rewrites it whole, so two at once would lose one's record;
    the lock makes the second wait for a later pass instead (#2208).

    Args:
        path: The journal file; the lock is ``<path>.lock`` beside it.

    Yields:
        Nothing; the lock is held for the ``with`` block.

    Raises:
        ConvergeJournalBusyError: When another run holds the lock.
    """
    descriptor = os.open(
        f"{path}{_LOCK_SUFFIX}", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, _OWNER_ONLY
    )
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConvergeJournalBusyError("converge journal is in use") from exc
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


@unique
class ConvergeOutcome(StrEnum):
    """What one allocation's pass did, or would do."""

    WOULD_CONVERGE = "would-converge"
    CONVERGED = "converged"
    WOULD_RESTORE = "would-restore"
    RESTORED = "restored"
    ALREADY_CURRENT = "already-current"
    SKIPPED_RUNNING = "skipped-running"
    REFUSED_IDENTITY = "refused-identity"
    FAILED_RETRYABLE = "failed-retryable"
    FAILED = "failed"


_RETRY_OUTCOMES: Final[frozenset[ConvergeOutcome]] = frozenset(
    {ConvergeOutcome.SKIPPED_RUNNING, ConvergeOutcome.FAILED_RETRYABLE}
)
_REFUSED_OUTCOMES: Final[frozenset[ConvergeOutcome]] = frozenset(
    {ConvergeOutcome.REFUSED_IDENTITY, ConvergeOutcome.FAILED}
)
_PENDING_OUTCOMES: Final[frozenset[ConvergeOutcome]] = frozenset(
    {ConvergeOutcome.WOULD_CONVERGE, ConvergeOutcome.WOULD_RESTORE}
)
_VOLUME_STEP_OUTCOMES: Final[frozenset[ConvergeOutcome]] = frozenset(
    {
        ConvergeOutcome.ALREADY_CURRENT,
        ConvergeOutcome.CONVERGED,
        ConvergeOutcome.WOULD_CONVERGE,
        ConvergeOutcome.SKIPPED_RUNNING,
    }
)
"""Machine outcomes after which the allocation's volume is converged too."""


@dataclass(frozen=True, slots=True)
class AllocationReport:
    """One allocation's content-free outcome.

    Attributes:
        allocation_id: The provider allocation id (a digest, not an identity).
        outcome: What happened.
        reason: For a failure, the provider reason value or ``journal``.
        drift: The drifted field names the plan found.
        volume: What happened to the volume's snapshot settings when they
            drifted.  Separate from *outcome*, because a volume is updated
            even while its Machine is ``skipped-running`` (#2321).
    """

    allocation_id: str
    outcome: ConvergeOutcome
    reason: str | None = None
    drift: tuple[str, ...] = ()
    volume: ConvergeOutcome | None = None

    def document(self) -> dict[str, object]:
        """Return the JSON-ready form."""
        entry: dict[str, object] = {
            "provider_allocation_id": self.allocation_id,
            "outcome": self.outcome.value,
        }
        if self.reason is not None:
            entry["reason"] = self.reason
        if self.drift:
            entry["drift"] = list(self.drift)
        if self.volume is not None:
            entry["volume"] = self.volume.value
        return entry


@dataclass(frozen=True, slots=True)
class FleetReport:
    """One run's per-allocation outcomes.

    Attributes:
        mode: ``converge`` or ``rollback``.
        applied: Whether the run could mutate (``--converge-apply``).
        allocations: Each reported allocation, in store order.
        limit_reached: Whether the run stopped at its update bound.
    """

    mode: str
    applied: bool
    allocations: tuple[AllocationReport, ...]
    limit_reached: bool = False

    @property
    def exit_status(self) -> int:
        """Return the process exit status this run maps to."""
        outcomes = {entry.outcome for entry in self.allocations}
        if outcomes & _REFUSED_OUTCOMES:
            return EXIT_REFUSED
        if outcomes & _RETRY_OUTCOMES:
            return EXIT_RETRY
        if self.limit_reached or outcomes & _PENDING_OUTCOMES:
            return EXIT_PENDING
        return EXIT_CURRENT

    def document(self) -> dict[str, object]:
        """Return the JSON-ready, content-free run document."""
        counts: dict[str, int] = {}
        for entry in self.allocations:
            counts[entry.outcome.value] = counts.get(entry.outcome.value, 0) + 1
        return {
            "mode": self.mode,
            "applied": self.applied,
            "limit_reached": self.limit_reached,
            "counts": counts,
            "allocations": [entry.document() for entry in self.allocations],
        }


class RoutableAllocationSet(Protocol):
    """The store's operator listing of every ownership-bound allocation."""

    def list_routable_allocations(self) -> tuple[RoutableAllocation, ...]:
        """Return every ready, provider-managed allocation, in a fixed order."""


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """One Machine's recorded upgrade state.

    Attributes:
        machine_id: The Machine the prior was read from.
        prior: Its content-free config before the converge.
        prior_fingerprint: :func:`config_fingerprint` of *prior*.
        converged_fingerprint: The verified post-update fingerprint, once known.
        verified: Whether readiness was proven after the update.
    """

    machine_id: str
    prior: Mapping[str, Any] = field(repr=False)
    prior_fingerprint: str
    converged_fingerprint: str | None = None
    verified: bool = False

    def document(self) -> dict[str, object]:
        """Return the JSON-ready form."""
        return {
            "machine_id": self.machine_id,
            "prior": dict(self.prior),
            "prior_fingerprint": self.prior_fingerprint,
            "converged_fingerprint": self.converged_fingerprint,
            "verified": self.verified,
        }


@dataclass(frozen=True, slots=True)
class VolumeJournalEntry:
    """One volume's recorded snapshot-settings converge (#2215).

    Attributes:
        volume_id: The volume that was planned.
        drift: The snapshot setting names that differed from policy.
        converged: Whether the provider's answer was verified on policy.
    """

    volume_id: str
    drift: tuple[str, ...]
    converged: bool = False

    def document(self) -> dict[str, object]:
        """Return the JSON-ready form."""
        return {
            "volume_id": self.volume_id,
            "drift": list(self.drift),
            "converged": self.converged,
        }


@dataclass(frozen=True, slots=True)
class CanaryState:
    """The release converger's canary for one release (#2208).

    Attributes:
        allocation_id: The allocation converged first, alone.
        confirmations: Later passes at which it was re-proven healthy.
    """

    allocation_id: str
    confirmations: int = 0

    def document(self) -> dict[str, object]:
        """Return the JSON-ready form."""
        return {
            "allocation_id": self.allocation_id,
            "confirmations": self.confirmations,
        }


@dataclass(slots=True)
class _ReleaseRecord:
    """The release converger's own section of a journal (#2208).

    Attributes:
        canary: The canary, once one is chosen.
        rolled_back: Whether an operator applied a rollback from this journal;
            the release converger then never touches it again.
        settled: Whether the converger found nothing more it may do.
        last_pass: The last pass's content-free document.
    """

    canary: CanaryState | None = None
    rolled_back: bool = False
    settled: bool = False
    last_pass: dict[str, Any] | None = None

    def document(self) -> dict[str, object]:
        """Return the JSON-ready form."""
        return {
            "canary": None if self.canary is None else self.canary.document(),
            "rolled_back": self.rolled_back,
            "settled": self.settled,
            "last_pass": self.last_pass,
        }


class ConvergeJournal:
    """The owner-only write-ahead record of one upgrade's prior configs.

    One journal belongs to one upgrade: an entry is written once, before its
    Machine is first updated, and never overwritten with a later prior, so a
    rollback always restores the config from before this upgrade.  The
    release converger (#2208) keeps its canary and its last pass in the same
    file, so an operator reads one record of the release.
    """

    def __init__(self, path: Path) -> None:
        """Load *path*, or start empty when it does not exist yet.

        Args:
            path: The journal file; its directory must exist.

        Raises:
            ValueError: When the file is not owner-only and regular, or is not
                a journal whose every prior matches its recorded fingerprint.
        """
        self._path = path
        self._entries: dict[str, JournalEntry] = {}
        self._volumes: dict[str, VolumeJournalEntry] = {}
        self._release = _ReleaseRecord()
        if os.path.lexists(path):
            self._entries, self._volumes, self._release = _load_document(
                read_owner_only_file(path, maximum=_MAX_JOURNAL_BYTES)
            )

    def entry(self, allocation_id: str) -> JournalEntry | None:
        """Return the entry recorded for *allocation_id*, if any."""
        return self._entries.get(allocation_id)

    def allocation_ids(self) -> frozenset[str]:
        """Return every allocation with a recorded Machine entry."""
        return frozenset(self._entries)

    @property
    def canary(self) -> CanaryState | None:
        """Return the release converger's canary, if one is chosen."""
        return self._release.canary

    @property
    def rolled_back(self) -> bool:
        """Return whether an operator applied a rollback from this journal."""
        return self._release.rolled_back

    @property
    def settled(self) -> bool:
        """Return whether the release converger has nothing more to do."""
        return self._release.settled

    @property
    def last_pass(self) -> dict[str, Any] | None:
        """Return the release converger's last pass document, if any."""
        return self._release.last_pass

    def record_canary(self, canary: CanaryState | None) -> None:
        """Durably record the release converger's canary (or clear it).

        Args:
            canary: The new canary state, or ``None`` to choose afresh.
        """
        self._release.canary = canary
        self._write()

    def mark_rolled_back(self) -> None:
        """Durably record, before any restore, that this release is rolled back."""
        if not self._release.rolled_back:
            self._release.rolled_back = True
            self._write()

    def record_pass(self, document: dict[str, Any], *, settled: bool) -> None:
        """Durably record one release-converger pass.

        Args:
            document: The pass's content-free document.
            settled: Whether the converger has nothing more it may do.
        """
        self._release.last_pass = document
        self._release.settled = settled
        self._write()

    def record(self, allocation_id: str, entry: JournalEntry) -> None:
        """Durably write *entry* before the caller acts on it.

        Args:
            allocation_id: The provider allocation id.
            entry: Its new state.
        """
        self._entries[allocation_id] = entry
        self._write()

    def volume_entry(self, allocation_id: str) -> VolumeJournalEntry | None:
        """Return the volume entry recorded for *allocation_id*, if any."""
        return self._volumes.get(allocation_id)

    def record_volume(self, allocation_id: str, entry: VolumeJournalEntry) -> None:
        """Durably write one volume's state before the caller acts on it.

        Args:
            allocation_id: The provider allocation id.
            entry: Its new state.
        """
        self._volumes[allocation_id] = entry
        self._write()

    def _write(self) -> None:
        """Atomically replace the journal file with the current state."""
        document = {
            "version": _JOURNAL_VERSION,
            "entries": {
                key: value.document() for key, value in sorted(self._entries.items())
            },
            _VOLUMES_KEY: {
                key: value.document() for key, value in sorted(self._volumes.items())
            },
            _RELEASE_KEY: self._release.document(),
        }
        atomic_write_text(self._path, json.dumps(document, indent=2, sort_keys=True))


def _load_document(
    raw: bytes,
) -> tuple[dict[str, JournalEntry], dict[str, VolumeJournalEntry], _ReleaseRecord]:
    """Parse and integrity-check one journal document.

    A journal written before #2215 has no volume section and loads with none;
    one written before #2208 has no release section and loads with an empty one.

    Raises:
        ValueError: When the document is not a valid journal.
    """
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("converge journal is not valid JSON") from exc
    if not isinstance(document, dict) or document.get("version") != _JOURNAL_VERSION:
        raise ValueError("converge journal has no supported version")
    entries = document.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("converge journal has no entries")
    volumes = document.get(_VOLUMES_KEY, {})
    if not isinstance(volumes, dict):
        raise ValueError("converge journal volume section is invalid")
    return (
        {str(key): _load_entry(value) for key, value in entries.items()},
        {str(key): _load_volume_entry(value) for key, value in volumes.items()},
        _load_release(document.get(_RELEASE_KEY, {})),
    )


def _load_release(value: object) -> _ReleaseRecord:
    """Parse the release converger's section, refusing any unexpected shape."""
    if not isinstance(value, dict):
        raise ValueError("converge journal release section is invalid")
    last_pass = value.get("last_pass")
    if last_pass is not None and not isinstance(last_pass, dict):
        raise ValueError("converge journal release section is invalid")
    return _ReleaseRecord(
        canary=_load_canary(value.get("canary")),
        rolled_back=value.get("rolled_back") is True,
        settled=value.get("settled") is True,
        last_pass=last_pass,
    )


def _load_canary(value: object) -> CanaryState | None:
    """Parse the recorded canary, if any."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("converge journal canary is invalid")
    allocation_id = value.get("allocation_id")
    confirmations = value.get("confirmations")
    if not isinstance(allocation_id, str) or type(confirmations) is not int:
        raise ValueError("converge journal canary is invalid")
    return CanaryState(allocation_id, confirmations)


def _load_volume_entry(value: object) -> VolumeJournalEntry:
    """Parse one volume entry, refusing any field of the wrong shape."""
    if not isinstance(value, dict):
        raise ValueError("converge journal volume entry is invalid")
    drift = value.get("drift")
    if not isinstance(drift, list) or not all(isinstance(n, str) for n in drift):
        raise ValueError("converge journal volume entry is invalid")
    return VolumeJournalEntry(
        volume_id=str(value.get("volume_id")),
        drift=tuple(drift),
        converged=value.get("converged") is True,
    )


def _load_entry(value: object) -> JournalEntry:
    """Parse one entry, refusing a prior that no longer matches its digest."""
    if not isinstance(value, dict):
        raise ValueError("converge journal entry is invalid")
    prior = value.get("prior")
    converged = value.get("converged_fingerprint")
    entry = JournalEntry(
        machine_id=str(value.get("machine_id")),
        prior=prior if isinstance(prior, dict) else {},
        prior_fingerprint=str(value.get("prior_fingerprint")),
        converged_fingerprint=None if converged is None else str(converged),
        verified=value.get("verified") is True,
    )
    if not isinstance(prior, dict) or config_fingerprint(prior) != (
        entry.prior_fingerprint
    ):
        raise ValueError("converge journal prior does not match its fingerprint")
    return entry


@dataclass
class _Batch:
    """Mutable state of one bounded run."""

    driver: FlyProviderDriver
    journal: ConvergeJournal | None
    apply: bool
    limit: int
    updates: int = 0
    reports: list[AllocationReport] = field(default_factory=list)
    limit_reached: bool = False

    def admit_update(self) -> bool:
        """Return whether one more update fits, marking the limit otherwise."""
        if self.updates >= self.limit:
            self.limit_reached = True
            return False
        self.updates += 1
        return True

    def require_journal(self) -> ConvergeJournal:
        """Return the journal every mutation records into."""
        if self.journal is None:
            raise ValueError("an applied converge or rollback needs a journal")
        return self.journal


def converge_fleet(
    allocations: RoutableAllocationSet,
    driver: FlyProviderDriver,
    journal: ConvergeJournal | None,
    *,
    apply: bool,
    limit: int,
) -> FleetReport:
    """Plan, or converge at most *limit* of, every allocation's Machine.

    Args:
        allocations: The store's ownership-bound allocation set.
        driver: A Fly driver over read-only records.
        journal: The upgrade's journal; required when *apply* is set.
        apply: Whether to update Machines; otherwise only plan.
        limit: The most Machine updates this run may make.

    Returns:
        The run's report; a refusal or failure is reported, never raised.

    Raises:
        ValueError: When *apply* is set without a journal.
    """
    batch = _Batch(driver, journal, apply, limit)
    if apply:
        batch.require_journal()
    return _run(batch, allocations, "converge", _converge_one)


def rollback_fleet(
    allocations: RoutableAllocationSet,
    driver: FlyProviderDriver,
    journal: ConvergeJournal,
    *,
    apply: bool,
    limit: int,
) -> FleetReport:
    """Plan, or restore at most *limit* of, every journaled Machine.

    Args:
        allocations: The store's ownership-bound allocation set.
        driver: A Fly driver over read-only records.
        journal: The journal of the upgrade to roll back.
        apply: Whether to update Machines; otherwise only plan.
        limit: The most Machine updates this run may make.

    Returns:
        The run's report; allocations the journal never recorded are omitted.
    """
    batch = _Batch(driver, journal, apply, limit)
    return _run(batch, allocations, "rollback", _rollback_one)


def _run(
    batch: _Batch,
    allocations: RoutableAllocationSet,
    mode: str,
    step: Callable[[_Batch, RoutableAllocation], AllocationReport | None],
) -> FleetReport:
    """Run *step* over the allocation set until it ends or is bounded.

    A failed allocation is reported and the run carries on (#2208).
    """
    for allocation in allocations.list_routable_allocations():
        if batch.limit_reached:
            break
        try:
            report = step(batch, allocation)
        except ProviderError as exc:
            report = _failure(allocation.provider_allocation_id, exc)
        if report is not None:
            batch.reports.append(report)
    return FleetReport(mode, batch.apply, tuple(batch.reports), batch.limit_reached)


def _failure(allocation_id: str, exc: ProviderError) -> AllocationReport:
    """Report one provider failure by its public reason only."""
    outcome = (
        ConvergeOutcome.FAILED_RETRYABLE if exc.retryable else ConvergeOutcome.FAILED
    )
    return AllocationReport(allocation_id, outcome, exc.reason.value)


def _converge_one(
    batch: _Batch, allocation: RoutableAllocation
) -> AllocationReport | None:
    """Converge one allocation's Machine, then its volume's snapshot settings."""
    report = _converge_machine(batch, allocation)
    if report is None or report.outcome not in _VOLUME_STEP_OUTCOMES:
        return report
    return _converge_volume(batch, allocation, report)


def _converge_volume(
    batch: _Batch, allocation: RoutableAllocation, report: AllocationReport
) -> AllocationReport:
    """Plan and, when applying, update one volume's snapshot settings (#2215).

    Args:
        batch: The run's state.
        allocation: The allocation whose Machine pass produced *report*.
        report: The Machine pass's report, which the volume's drift extends.

    Returns:
        *report*, with the volume's drift and outcome folded in.
    """
    allocation_id = allocation.provider_allocation_id
    plan = batch.driver.plan_vault_volume(allocation)
    if not plan.drift:
        _settle_volume(batch, allocation_id)
        return report
    drift = report.drift + plan.drift
    if batch.apply:
        journal = batch.require_journal()
        journal.record_volume(
            allocation_id, VolumeJournalEntry(plan.volume_id, plan.drift)
        )
        try:
            batch.driver.converge_vault_volume(allocation, plan)
        except ProviderError as exc:
            failure = _failure(allocation_id, exc)
            return AllocationReport(
                allocation_id, failure.outcome, failure.reason, drift, failure.outcome
            )
        journal.record_volume(
            allocation_id,
            VolumeJournalEntry(plan.volume_id, plan.drift, converged=True),
        )
    volume = (
        ConvergeOutcome.CONVERGED if batch.apply else ConvergeOutcome.WOULD_CONVERGE
    )
    outcome = report.outcome
    if outcome is ConvergeOutcome.ALREADY_CURRENT:
        outcome = volume
    return AllocationReport(allocation_id, outcome, report.reason, drift, volume)


def _settle_volume(batch: _Batch, allocation_id: str) -> None:
    """Mark a volume an interrupted run left pending converged, now it is current."""
    if not batch.apply or batch.journal is None:
        return
    entry = batch.journal.volume_entry(allocation_id)
    if entry is not None and not entry.converged:
        batch.journal.record_volume(
            allocation_id,
            VolumeJournalEntry(entry.volume_id, entry.drift, converged=True),
        )


def _converge_machine(
    batch: _Batch, allocation: RoutableAllocation
) -> AllocationReport | None:
    """Plan one allocation's Machine and, when applying, converge and verify it."""
    allocation_id = allocation.provider_allocation_id
    plan = batch.driver.plan_vault_machine(allocation)
    if not plan.identity_exact:
        return AllocationReport(allocation_id, ConvergeOutcome.REFUSED_IDENTITY)
    entry = None if batch.journal is None else batch.journal.entry(allocation_id)
    if not plan.drift:
        return _finish_current(batch, allocation, plan, entry)
    if not plan.stopped:
        return AllocationReport(
            allocation_id, ConvergeOutcome.SKIPPED_RUNNING, drift=plan.drift
        )
    if not batch.apply:
        return AllocationReport(
            allocation_id, ConvergeOutcome.WOULD_CONVERGE, drift=plan.drift
        )
    if entry is not None and (
        entry.machine_id != plan.machine_id
        or entry.prior_fingerprint != plan.fingerprint
    ):
        return AllocationReport(
            allocation_id, ConvergeOutcome.FAILED, _JOURNAL_REASON, plan.drift
        )
    if not batch.admit_update():
        return None
    return _apply_converge(batch, allocation, plan)


def _finish_current(
    batch: _Batch,
    allocation: RoutableAllocation,
    plan: VaultMachinePlan,
    entry: JournalEntry | None,
) -> AllocationReport | None:
    """Report a current Machine, finishing a converge an interruption left.

    Returns:
        The report, or ``None`` when the run's bound left no room to re-prove.
    """
    allocation_id = allocation.provider_allocation_id
    if entry is None or entry.verified:
        return AllocationReport(allocation_id, ConvergeOutcome.ALREADY_CURRENT)
    if not batch.apply:
        return AllocationReport(
            allocation_id, ConvergeOutcome.WOULD_CONVERGE, drift=(_READINESS_DRIFT,)
        )
    if entry.machine_id != plan.machine_id:
        return AllocationReport(allocation_id, ConvergeOutcome.FAILED, _JOURNAL_REASON)
    # A re-proof starts the Machine and waits for it: bounded like an update.
    if not batch.admit_update():
        return None
    journal = batch.require_journal()
    pending = JournalEntry(
        entry.machine_id, entry.prior, entry.prior_fingerprint, plan.fingerprint
    )
    journal.record(allocation_id, pending)
    return _prove_ready(batch, allocation, pending, plan.drift)


def _apply_converge(
    batch: _Batch,
    allocation: RoutableAllocation,
    plan: VaultMachinePlan,
) -> AllocationReport:
    """Record the prior, update the Machine, then prove it ready."""
    allocation_id = allocation.provider_allocation_id
    journal = batch.require_journal()
    entry = JournalEntry(plan.machine_id, plan.config, plan.fingerprint)
    journal.record(allocation_id, entry)
    try:
        converged = batch.driver.converge_vault_machine(allocation, plan)
    except ProviderError as exc:
        return _failure(allocation_id, exc)
    pending = JournalEntry(
        entry.machine_id, entry.prior, entry.prior_fingerprint, converged.fingerprint
    )
    journal.record(allocation_id, pending)
    return _prove_ready(batch, allocation, pending, plan.drift)


def _prove_ready(
    batch: _Batch,
    allocation: RoutableAllocation,
    entry: JournalEntry,
    drift: tuple[str, ...],
) -> AllocationReport:
    """Run the route's readiness proof and record that it held."""
    allocation_id = allocation.provider_allocation_id
    try:
        batch.driver.verify_vault_machine_ready(allocation)
    except ProviderError as exc:
        return _failure(allocation_id, exc)
    batch.require_journal().record(
        allocation_id,
        JournalEntry(
            entry.machine_id,
            entry.prior,
            entry.prior_fingerprint,
            entry.converged_fingerprint,
            verified=True,
        ),
    )
    return AllocationReport(allocation_id, ConvergeOutcome.CONVERGED, drift=drift)


def _rollback_one(
    batch: _Batch, allocation: RoutableAllocation
) -> AllocationReport | None:
    """Plan one journaled allocation's rollback and, when applying, restore it."""
    allocation_id = allocation.provider_allocation_id
    entry = batch.require_journal().entry(allocation_id)
    if entry is None:
        return None
    plan = batch.driver.plan_vault_machine(allocation)
    if plan.fingerprint == entry.prior_fingerprint:
        return AllocationReport(allocation_id, ConvergeOutcome.ALREADY_CURRENT)
    if entry.converged_fingerprint is None:
        return AllocationReport(allocation_id, ConvergeOutcome.FAILED, _JOURNAL_REASON)
    if (
        plan.machine_id != entry.machine_id
        or plan.fingerprint != entry.converged_fingerprint
    ):
        return AllocationReport(allocation_id, ConvergeOutcome.REFUSED_IDENTITY)
    if not plan.stopped:
        return AllocationReport(allocation_id, ConvergeOutcome.SKIPPED_RUNNING)
    if not batch.apply:
        return AllocationReport(allocation_id, ConvergeOutcome.WOULD_RESTORE)
    if not batch.admit_update():
        return None
    return _apply_restore(batch, allocation, entry)


def _apply_restore(
    batch: _Batch,
    allocation: RoutableAllocation,
    entry: JournalEntry,
) -> AllocationReport:
    """Restore one Machine and mark its entry as no longer converged."""
    allocation_id = allocation.provider_allocation_id
    batch.require_journal().mark_rolled_back()
    try:
        batch.driver.restore_vault_machine(
            allocation,
            entry.prior,
            prior_fingerprint=entry.prior_fingerprint,
            converged_fingerprint=str(entry.converged_fingerprint),
        )
    except ProviderError as exc:
        return _failure(allocation_id, exc)
    batch.require_journal().record(
        allocation_id,
        JournalEntry(entry.machine_id, entry.prior, entry.prior_fingerprint),
    )
    return AllocationReport(allocation_id, ConvergeOutcome.RESTORED)


@dataclass(frozen=True, slots=True)
class ConvergeRequest:
    """What one operator run asked for.

    Attributes:
        journal_path: The upgrade's journal file, if any.
        rollback: Whether to roll back instead of converging.
        apply: Whether to update Machines; otherwise a dry run.
        limit: The most Machine updates this run may make.
    """

    journal_path: Path | None
    rollback: bool = False
    apply: bool = False
    limit: int = 1


def run(
    allocations: RoutableAllocationSet,
    driver: FlyProviderDriver,
    request: ConvergeRequest,
) -> int:
    """Run one converge or rollback pass and print its content-free document.

    Args:
        allocations: The store's ownership-bound allocation set.
        driver: A Fly driver over read-only records.
        request: The operator's options.

    Returns:
        One of :data:`EXIT_CURRENT`, :data:`EXIT_REFUSED`,
        :data:`EXIT_PENDING` or :data:`EXIT_RETRY`.
    """
    try:
        with _locked(request.journal_path):
            report = _report(allocations, driver, request)
    except ConvergeJournalBusyError:
        _LOGGER.warning("vault converge: retry(journal in use)")
        print(json.dumps({"error": "converge journal is in use"}))
        return EXIT_RETRY
    except ValueError:
        _LOGGER.warning("vault converge: refused(journal)")
        print(json.dumps({"error": "converge journal is unusable"}))
        return EXIT_REFUSED
    document = report.document()
    _LOGGER.info("vault converge: %s %s", report.mode, document["counts"])
    print(json.dumps(document, indent=2, sort_keys=True))
    return report.exit_status


def _locked(path: Path | None) -> contextlib.AbstractContextManager[None]:
    """Return the journal's lock, or a no-op for a dry run without a journal."""
    return contextlib.nullcontext() if path is None else journal_lock(path)


def _report(
    allocations: RoutableAllocationSet,
    driver: FlyProviderDriver,
    request: ConvergeRequest,
) -> FleetReport:
    """Load the journal and run the pass *request* selects.

    Raises:
        ValueError: When the journal is unusable or a mutation lacks one.
    """
    path = request.journal_path
    journal = None if path is None else ConvergeJournal(path)
    if not request.rollback:
        return converge_fleet(
            allocations, driver, journal, apply=request.apply, limit=request.limit
        )
    if journal is None:
        raise ValueError("a rollback needs the upgrade's journal")
    return rollback_fleet(
        allocations, driver, journal, apply=request.apply, limit=request.limit
    )
