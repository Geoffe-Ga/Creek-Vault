"""The control plane converges stopped vault Machines after a release (#2208).

Before #2208 a release that changed the vault image or runtime config left
every existing vault behind policy, and routing refuses such a Machine
(retryably) until an operator converged it over ``fly ssh console``, one per
run by default (owner decision R2-1, made for a 15-vault pilot).  At about
100 vaults that is a release-length outage.  The owner's decisions of
2026-12-22 replace it:

1. **The control plane converges stopped Machines on its own**, a few at a
   time.  The pilot's scheduler runs one :class:`ReleaseConverger` pass after
   each completed fleet report: the same serialized loop that already owns
   every scheduled provider pass, so no new process, timer or credential is
   introduced and a pass never overlaps the reconcile.
2. **A running Machine is not interrupted.**  It is ``skipped-running`` and
   keeps its old image; a later pass converges it once the vault's own idle
   exit (#2204) has stopped it (its proxy autostop is off, #2310).
3. **Failures never halt the batch.**  Each failed Machine is reported in the
   pass's log lines and in the journal's ``release.last_pass.failed`` list.
4. **Canary first.**  The first pass converges :data:`CANARY_SIZE` vault.
   Later passes re-prove it healthy (:data:`CANARY_CONFIRMATIONS` times)
   before any other vault is touched; then each pass converges at most
   :data:`RELEASE_BATCH_SIZE`.

The mutation itself is :mod:`creek_mcp.provisioning.vault_converge`, unchanged
in its safety rule: only an identity-exact, stopped Machine is updated, only
in policy-owned fields, with secret files from its own read-only record, and
routing still trusts only an exact Machine.  Each release has its own
write-ahead journal (:func:`release_journal_path`), so the operator's
``--converge-rollback`` restores this release's priors from it, and an applied
rollback holds the converger off that release for good.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum, unique
from typing import TYPE_CHECKING, Final

from creek_mcp.provisioning.driver import ProviderError
from creek_mcp.provisioning.vault_converge import (
    AllocationReport,
    CanaryState,
    ConvergeJournal,
    ConvergeJournalBusyError,
    ConvergeOutcome,
    FleetReport,
    converge_fleet,
    journal_lock,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek_mcp.provisioning.fly import FlyProviderDriver
    from creek_mcp.provisioning.models import RoutableAllocation
    from creek_mcp.provisioning.vault_converge import RoutableAllocationSet

_LOGGER = logging.getLogger(__name__)

CANARY_SIZE: Final[int] = 1
"""Vaults converged before any other is touched (owner decision 4).

One: the smallest blast radius that still exercises the new image and
runtime config end to end on a real vault.
"""

CANARY_CONFIRMATIONS: Final[int] = 1
"""Later passes at which the canary must be re-proven healthy first.

The health check is the route's own admission test, run again on a pass
*after* the one that converged the canary: the Machine is still
identity-exact, has no policy drift, and starts and reaches ``started``
within the routing readiness timeout.  One later pass puts at least one
scheduler interval (``--fleet-interval-seconds``, 300 s by default) between
the converge and the confirmation, so a vault that boots and then crashes,
or that something else changed, is caught before the rest follow.  More
passes would only lengthen the outage of the vaults still waiting.
"""

RELEASE_BATCH_SIZE: Final[int] = 5
"""The most Machines one pass updates once the canary is confirmed.

"A few at a time" (owner decision 1).  Each update is serial and ends in a
start-and-wait readiness proof bounded by the routing readiness timeout
(20 s by default) plus a handful of Fly calls, so five keep a pass's
mutations to a couple of minutes and inside the scheduler's 300 s cadence:
the fleet report that marks health fresh is never pushed past its 600 s
bound.  At 100 vaults a release converges in about 20 passes.
"""

_JOURNAL_DIRECTORY_MODE: Final[int] = 0o700
_JOURNAL_PREFIX: Final[str] = "release-"
_JOURNAL_KEY_CHARS: Final[int] = 16
_DRIFT_REASON: Final[str] = "drift"
_FAILED_OUTCOMES: Final[frozenset[ConvergeOutcome]] = frozenset(
    {
        ConvergeOutcome.REFUSED_IDENTITY,
        ConvergeOutcome.FAILED,
        ConvergeOutcome.FAILED_RETRYABLE,
    }
)
_UNFINISHED_OUTCOMES: Final[frozenset[ConvergeOutcome]] = frozenset(
    {
        ConvergeOutcome.WOULD_CONVERGE,
        ConvergeOutcome.SKIPPED_RUNNING,
        ConvergeOutcome.FAILED_RETRYABLE,
    }
)
"""Outcomes a later pass can still finish without an operator."""


@unique
class ReleasePhase(StrEnum):
    """Where one release stands after a pass."""

    CANARY = "canary"
    CANARY_UNHEALTHY = "canary-unhealthy"
    BATCH = "batch"
    SETTLED = "settled"
    ROLLED_BACK = "rolled-back"


@dataclass(frozen=True, slots=True)
class ReleasePass:
    """One pass's content-free result.

    Attributes:
        phase: Where the release stands.
        report: The converge run's report, when the pass ran one.
        canary: The canary's allocation id, once one is chosen.
        failed: The Machines this pass failed or refused.
        settled: Whether nothing is left that a later pass could do.
    """

    phase: ReleasePhase
    report: FleetReport | None = None
    canary: str | None = None
    failed: tuple[AllocationReport, ...] = ()
    settled: bool = False

    def document(self, at: datetime) -> dict[str, object]:
        """Return the JSON-ready record the journal keeps of this pass.

        Args:
            at: When the pass ran.

        Returns:
            Allocation ids, outcomes, reasons and field names only.
        """
        return {
            "phase": self.phase.value,
            "at": at.isoformat(),
            "canary": self.canary,
            "settled": self.settled,
            "failed": [entry.document() for entry in self.failed],
            "report": None if self.report is None else self.report.document(),
        }


def release_key(policy_fingerprint: str, control_image: str | None) -> str:
    """Return the identity of one release of the control plane.

    Args:
        policy_fingerprint: :meth:`FlyProviderDriver.policy_fingerprint`,
            which covers the vault image and every policy value a vault
            Machine is created with.
        control_image: The control Machine's own image (Fly's
            ``FLY_IMAGE_REF``), which covers a code change to the runtime
            config it writes; ``None`` when unknown.

    Returns:
        A lowercase hex digest.  A wrong key costs only liveness: a key that
        changes needlessly starts a journal whose first pass finds every vault
        current, and a key that fails to change leaves the operator command.
    """
    canonical = json.dumps(
        {"policy": policy_fingerprint, "control_image": control_image},
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def release_journal_path(directory: Path, key: str) -> Path:
    """Return the journal file of the release *key* under *directory*.

    Args:
        directory: The owner-only journal directory on the data volume.
        key: :func:`release_key`.

    Returns:
        ``<directory>/release-<first 16 hex digits>.json``.
    """
    return directory / f"{_JOURNAL_PREFIX}{key[:_JOURNAL_KEY_CHARS]}.json"


class _Fixed:
    """An allocation set of exactly the given allocations."""

    def __init__(self, allocations: tuple[RoutableAllocation, ...]) -> None:
        self._allocations = allocations

    def list_routable_allocations(self) -> tuple[RoutableAllocation, ...]:
        """Return the fixed allocations."""
        return self._allocations


def _prioritized(
    allocations: tuple[RoutableAllocation, ...], journal: ConvergeJournal
) -> _Fixed:
    """Order a batch: untried vaults first, earlier failures last, done ones out.

    A vault whose converge failed is retried only behind every vault not yet
    tried, so a few persistent failures can never hold the batch slots the
    rest of the fleet is waiting for.  A vault the journal already verified
    is left out: the pass spends no provider read on it.
    """
    untried: list[RoutableAllocation] = []
    retried: list[RoutableAllocation] = []
    for allocation in allocations:
        entry = journal.entry(allocation.provider_allocation_id)
        if entry is None:
            untried.append(allocation)
        elif not entry.verified:
            retried.append(allocation)
    return _Fixed((*untried, *retried))


def _failed(report: FleetReport) -> tuple[AllocationReport, ...]:
    """Return the report's failed or refused allocations."""
    return tuple(e for e in report.allocations if e.outcome in _FAILED_OUTCOMES)


def _settles(report: FleetReport) -> bool:
    """Return whether nothing in *report* is left for a later pass to finish."""
    outcomes = {entry.outcome for entry in report.allocations}
    return not report.limit_reached and not outcomes & _UNFINISHED_OUTCOMES


class ReleaseConverger:
    """Converge one release across the fleet, one bounded pass at a time."""

    def __init__(
        self,
        allocations: RoutableAllocationSet,
        driver: FlyProviderDriver,
        journal_path: Path,
        *,
        batch_size: int = RELEASE_BATCH_SIZE,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Bind the fleet, a driver over read-only records and the journal.

        Args:
            allocations: The store's ownership-bound allocation set.
            driver: A Fly driver whose secret manager is read-only, so a pass
                can never issue, rotate or revoke a credential.
            journal_path: This release's journal (:func:`release_journal_path`).
            batch_size: The most Machines a pass updates after the canary.
            clock: Returns the current time, for the pass record.

        Raises:
            ValueError: When *batch_size* is not positive.
        """
        if batch_size <= 0:
            raise ValueError("release batch size must be positive")
        self._allocations = allocations
        self._driver = driver
        self._journal_path = journal_path
        self._batch_size = batch_size
        self._clock = clock or _utc_now

    @property
    def journal_path(self) -> Path:
        """Return this release's journal file."""
        return self._journal_path

    def __call__(self) -> None:
        """Run one pass for the scheduler, logging instead of raising.

        A pass that cannot run — the journal is held by an operator's run,
        unusable, or the provider failed outside one Machine's step — is
        logged and left for the next scheduled pass: the scheduler, and with
        it every vault's route, must outlive it.
        """
        try:
            result = self.run_pass()
        except ConvergeJournalBusyError:
            _LOGGER.info("release converge: journal in use; retrying next pass")
            return
        except (ValueError, OSError, ProviderError) as exc:
            _LOGGER.warning("release converge: pass failed (%s)", type(exc).__name__)
            return
        self._log(result)

    def run_pass(self) -> ReleasePass:
        """Advance the release by one pass under the journal's lock.

        Returns:
            The pass's result; a settled or rolled-back release makes no
            provider request.

        Raises:
            ConvergeJournalBusyError: When another run holds the journal.
            ValueError: When the journal is unusable.
        """
        self._journal_path.parent.mkdir(
            mode=_JOURNAL_DIRECTORY_MODE, parents=True, exist_ok=True
        )
        with journal_lock(self._journal_path):
            journal = ConvergeJournal(self._journal_path)
            if journal.rolled_back:
                return ReleasePass(ReleasePhase.ROLLED_BACK)
            if journal.settled:
                return ReleasePass(ReleasePhase.SETTLED, settled=True)
            result = self._advance(journal)
            journal.record_pass(result.document(self._clock()), settled=result.settled)
            return result

    def _advance(self, journal: ConvergeJournal) -> ReleasePass:
        """Run the step the release's canary state calls for."""
        allocations = self._allocations.list_routable_allocations()
        by_id = {a.provider_allocation_id: a for a in allocations}
        canary = journal.canary
        if canary is not None and canary.allocation_id not in by_id:
            journal.record_canary(None)
            canary = None
        if canary is None:
            return self._choose_canary(journal, allocations)
        if canary.confirmations >= CANARY_CONFIRMATIONS:
            return self._batch(journal, allocations, canary.allocation_id)
        return self._confirm_canary(
            journal, allocations, canary, by_id[canary.allocation_id]
        )

    def _choose_canary(
        self, journal: ConvergeJournal, allocations: tuple[RoutableAllocation, ...]
    ) -> ReleasePass:
        """Converge the first vault that needs it, alone, and name it the canary."""
        before = journal.allocation_ids()
        report = converge_fleet(
            _prioritized(allocations, journal),
            self._driver,
            journal,
            apply=True,
            limit=CANARY_SIZE,
        )
        chosen = sorted(journal.allocation_ids() - before)
        if not chosen:
            return ReleasePass(
                ReleasePhase.CANARY,
                report,
                failed=_failed(report),
                settled=_settles(report),
            )
        canary = chosen[0]
        journal.record_canary(CanaryState(canary))
        return ReleasePass(ReleasePhase.CANARY, report, canary, _failed(report))

    def _confirm_canary(
        self,
        journal: ConvergeJournal,
        allocations: tuple[RoutableAllocation, ...],
        canary: CanaryState,
        allocation: RoutableAllocation,
    ) -> ReleasePass:
        """Finish the canary's converge, or re-prove it healthy and go on."""
        canary_id = canary.allocation_id
        entry = journal.entry(canary_id)
        if entry is None or not entry.verified:
            report = converge_fleet(
                _Fixed((allocation,)),
                self._driver,
                journal,
                apply=True,
                limit=CANARY_SIZE,
            )
            return ReleasePass(ReleasePhase.CANARY, report, canary_id, _failed(report))
        unhealthy = self._canary_health(allocation)
        if unhealthy is not None:
            return ReleasePass(
                ReleasePhase.CANARY_UNHEALTHY, canary=canary_id, failed=(unhealthy,)
            )
        confirmed = CanaryState(canary_id, canary.confirmations + 1)
        journal.record_canary(confirmed)
        if confirmed.confirmations < CANARY_CONFIRMATIONS:
            return ReleasePass(ReleasePhase.CANARY, canary=canary_id)
        return self._batch(journal, allocations, canary_id)

    def _canary_health(self, allocation: RoutableAllocation) -> AllocationReport | None:
        """Return why the converged canary is not healthy, or ``None`` if it is.

        Healthy is exactly what a route admits: identity-exact, no policy
        drift, and started and ``started`` within the readiness timeout.
        """
        allocation_id = allocation.provider_allocation_id
        try:
            plan = self._driver.plan_vault_machine(allocation)
            if not plan.identity_exact:
                return AllocationReport(allocation_id, ConvergeOutcome.REFUSED_IDENTITY)
            if plan.drift:
                return AllocationReport(
                    allocation_id, ConvergeOutcome.FAILED, _DRIFT_REASON, plan.drift
                )
            self._driver.verify_vault_machine_ready(allocation)
        except ProviderError as exc:
            outcome = (
                ConvergeOutcome.FAILED_RETRYABLE
                if exc.retryable
                else ConvergeOutcome.FAILED
            )
            return AllocationReport(allocation_id, outcome, exc.reason.value)
        return None

    def _batch(
        self,
        journal: ConvergeJournal,
        allocations: tuple[RoutableAllocation, ...],
        canary_id: str,
    ) -> ReleasePass:
        """Converge at most one batch of the rest, carrying on past failures."""
        report = converge_fleet(
            _prioritized(allocations, journal),
            self._driver,
            journal,
            apply=True,
            limit=self._batch_size,
        )
        return ReleasePass(
            ReleasePhase.BATCH,
            report,
            canary_id,
            _failed(report),
            settled=_settles(report),
        )

    def _log(self, result: ReleasePass) -> None:
        """Log one pass so an operator can follow the release without a shell."""
        if result.phase is ReleasePhase.SETTLED:
            return
        if result.phase is ReleasePhase.ROLLED_BACK:
            _LOGGER.info("release converge: held, the release was rolled back")
            return
        counts = None if result.report is None else result.report.document()["counts"]
        _LOGGER.info(
            "release converge: phase=%s canary=%s counts=%s journal=%s",
            result.phase.value,
            result.canary,
            counts,
            self._journal_path,
        )
        if result.phase is ReleasePhase.CANARY_UNHEALTHY:
            _LOGGER.warning(
                "release converge: canary %s is not healthy (%s); "
                "the rest of the fleet waits",
                result.canary,
                _describe(result.failed[0]),
            )
            return
        for entry in result.failed:
            _LOGGER.warning(
                "release converge: vault %s %s", entry.allocation_id, _describe(entry)
            )
        if result.settled and result.failed:
            _LOGGER.warning(
                "release converge: settled with %d failed vault(s); see %s",
                len(result.failed),
                self._journal_path,
            )
        elif result.settled:
            _LOGGER.info("release converge: settled")


def _describe(entry: AllocationReport) -> str:
    """Return one failure's outcome, reason and drift as a log fragment."""
    text = entry.outcome.value
    if entry.reason is not None:
        text += f" reason={entry.reason}"
    if entry.drift:
        text += f" drift={','.join(entry.drift)}"
    return text


def _utc_now() -> datetime:
    """Return the current UTC time."""
    return datetime.now(tz=UTC)
