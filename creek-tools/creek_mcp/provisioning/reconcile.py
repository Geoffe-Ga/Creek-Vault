"""Fleet reconciler and telemetry for the provisioning control plane (#1769).

One pass compares the store's desired state - live jobs plus deletions the
provider has not confirmed - with the provider inventory of that bounded set,
and returns a deterministic, content-free ``FleetReport``.  Repairs are
stopping an overrunning Machine, requeueing a retryable failed delete, and
resuming one first-attempt rejected create only when inventory proves that its
deterministic app has no Machine or volume; the reconciler is typed against
``FleetInventorySource`` and ``FleetStopper`` and can call no delete.

A failed create holds no admission slot (#2019), so every one that still owns
provider resources is reported as ``incomplete_create``, and the resume above
re-admits through the caller's ``ActivationAdmissionPolicy``; with no policy it
is reported but never resumed.

A rolled-away pool credential the vendor has not yet confirmed revoked (#1918)
is read from an optional ``PendingRevocationSource`` and reported as
``pending_revocation`` from the first pass; it alerts once it outlives the
policy's deletion bound.  The source is listing-only: retrying belongs to the
process holding the pool issuer, so this pass still calls no delete.

A failed deletion whose runtime-secret record cannot be decrypted (#1919) is
reported as ``unreadable_bundle`` and alerts from the first pass, read from an
optional ``RuntimeSecretHealth``: the credential inside the record cannot be
revoked, so requeueing that deletion can never finish it.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Final, Protocol

from creek_mcp.provisioning.budget import (
    estimate_monthly_cost,
    evaluate_alerts,
    evaluate_review_checkpoint,
)
from creek_mcp.provisioning.driver import ProviderError
from creek_mcp.provisioning.fleet_schema import month_key
from creek_mcp.provisioning.models import (
    Disposition,
    Divergence,
    DivergenceKind,
    FailureReason,
    FleetTelemetry,
    JobOperation,
    JobState,
    ResourceClass,
    ResourceState,
)
from creek_mcp.provisioning.store import (
    LIVE_JOB_STATES,
    ActivationAdmissionError,
    InvalidJobTransitionError,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from creek_mcp.provisioning.budget import (
        Alert,
        CostEstimate,
        FleetPolicy,
        InjectedUsage,
        ReviewTrigger,
    )
    from creek_mcp.provisioning.inventory import (
        FleetInventorySource,
        FleetStopper,
        ProviderResource,
    )
    from creek_mcp.provisioning.models import FleetJob
    from creek_mcp.provisioning.pool_bundle import (
        PendingPoolRevocation,
        PendingRevocationSource,
    )
    from creek_mcp.provisioning.store import (
        ActivationAdmissionPolicy,
        ProvisioningStore,
    )

_LOGGER = logging.getLogger(__name__)
_BYTES_PER_GB: Final[int] = 1024**3
_LIVE_STATES: Final[frozenset[JobState]] = frozenset(LIVE_JOB_STATES)
_INSPECTED_STATES: Final[frozenset[JobState]] = frozenset(
    {JobState.AWAITING_KEY_CEREMONY, JobState.READY}
)
"""Live states whose provider resources must exist exactly once per class."""
_DELETION_KINDS: Final[frozenset[DivergenceKind]] = frozenset(
    {DivergenceKind.UNCONFIRMED_DELETION, DivergenceKind.STUCK_DELETION}
)
_SOURCE_STORE: Final[str] = "store"
_SOURCE_PROVIDER: Final[str] = "provider"
_SOURCE_INJECTED: Final[str] = "injected"
_SOURCE_UNAVAILABLE: Final[str] = "unavailable"
_STORE_FIELDS: Final[tuple[str, ...]] = (
    "activated_allocations",
    "allocations_by_state",
    "running_machine_seconds_by_allocation",
    "running_machine_seconds_fleet",
    "duplicate_allocation_attempts",
    "unconfirmed_deletions",
    "oldest_unconfirmed_deletion_seconds",
)
_PROVIDER_FIELDS: Final[tuple[str, ...]] = (
    "provisioned_volumes",
    "volume_bytes",
    "stopped_rootfs_gb",
    "machines_without_rootfs_size",
    "orphan_resources",
)
_INJECTED_FIELDS: Final[dict[str, str]] = {
    "running_seconds_injected": "running_seconds",
    "snapshot_bytes": "snapshot_bytes",
    "egress_bytes": "egress_bytes",
    "pool_input_tokens": "pool_input_tokens",
    "pool_output_tokens": "pool_output_tokens",
    "pool_min_residency": "pool_min_residency",
}
"""Telemetry field -> ``InjectedUsage`` attribute it is copied from."""


class RuntimeSecretHealth(Protocol):
    """Whether a stored runtime-secret record can be read; nothing about it.

    Deliberately one yes-or-no question: the reconciler learns that a record
    is unreadable and never sees what any record holds.
    """

    def runtime_secret_is_unreadable(self, activation_id: str) -> bool:
        """Return whether *activation_id* has a record that cannot be read."""


class ReconcileUnavailableError(RuntimeError):
    """The provider inventory could not be read: no observation was recorded and
    no repair ran (the idempotent key-ceremony expiry sweep has already run)."""


class ProviderAuthenticationError(ReconcileUnavailableError):
    """The provider refused the inventory credential itself (a ``401``/``403``).

    A subclass, so every existing unavailability handler still applies; the
    fleet CLI names it with its own exit code so the pilot can degrade (#1866).
    """


@dataclass(frozen=True, slots=True)
class FleetReport:
    """The content-free result of one reconciliation pass."""

    observed_at: datetime
    telemetry: FleetTelemetry
    divergences: tuple[Divergence, ...]
    alerts: tuple[Alert, ...]
    estimate: CostEstimate
    review_triggers: tuple[ReviewTrigger, ...]
    inventory_mode: str

    def to_dict(self) -> dict[str, object]:
        """Return a JSON document: Decimal -> str, datetime -> ISO, None -> null."""
        document = _jsonable(asdict(self))
        assert isinstance(document, dict)
        return document


def _jsonable(value: object) -> object:
    """Convert report values to JSON primitives without changing their meaning."""
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _is_live(job: FleetJob) -> bool:
    """Return whether *job* still owns (or is acquiring) provider resources.

    A failed create is included although it holds no admission slot (#2019):
    it may own a leftover Machine, which must be inventoried and reported.
    """
    return job.job.state in _LIVE_STATES or (
        job.job.state is JobState.FAILED and job.job.operation is JobOperation.CREATE
    )


def _is_pending_delete(job: FleetJob) -> bool:
    """Return whether *job* is a deletion the provider has not confirmed."""
    return job.job.state is JobState.DELETING or (
        job.job.state is JobState.FAILED and job.job.operation is JobOperation.DELETE
    )


def _deletion_age(job: FleetJob, now: datetime) -> int:
    """Return the whole seconds since *job*'s deletion was requested."""
    requested = job.delete_requested_at or job.job.updated_at
    return max(0, int((now - requested).total_seconds()))


def _divergence_key(divergence: Divergence) -> tuple[str, str, str, str]:
    """Order divergences deterministically."""
    return (
        divergence.kind.value,
        divergence.provider_allocation_id or "",
        "" if divergence.resource_class is None else divergence.resource_class.value,
        divergence.job_id or "",
    )


def _classify_group(
    provider_allocation_id: str,
    resources: Sequence[ProviderResource],
    desired: FleetJob | None,
    owed_revocations: int = 0,
) -> Iterator[Divergence]:
    """Compare one allocation's resources with the store's expectation.

    No desired row means every resource is an orphan.  A live row whose
    create is still in flight (or failed) and a pending deletion expect
    nothing in particular.  An inspected row must own exactly one Machine and
    one live volume: more is a duplicate per class, none is missing per class.
    It may also own at most one live pool credential plus the
    *owed_revocations* a roll left pending; any more is a duplicate credential
    the store holds no record of (#1918).  None is not missing: a pool-free
    activation owns no credential at all.
    """
    if desired is None:
        yield from _orphans_for(provider_allocation_id, resources)
        return
    if desired.job.state not in _INSPECTED_STATES:
        return
    credentials = sum(1 for r in resources if _is_credential(r))
    if credentials > 1 + owed_revocations:
        yield Divergence(
            DivergenceKind.DUPLICATE_RESOURCE,
            Disposition.REPORTED,
            provider_allocation_id,
            ResourceClass.CREDENTIAL,
            desired.job.job_id,
            None,
        )
    for resource_class, count in _class_counts(resources):
        if count == 1:
            continue
        kind = (
            DivergenceKind.DUPLICATE_RESOURCE
            if count
            else DivergenceKind.MISSING_RESOURCE
        )
        yield Divergence(
            kind,
            Disposition.REPORTED,
            provider_allocation_id,
            resource_class,
            desired.job.job_id,
            None,
        )


def _classify_pending_revocations(
    owed: Sequence[tuple[str, datetime]],
    desired: Mapping[str, FleetJob],
    now: datetime,
) -> Iterator[Divergence]:
    """Report each owed pool revocation with its age (#1918).

    Always reported, never repaired here: the alert decision against the
    policy bound is ``evaluate_alerts``'s, as for a deletion.
    """
    for provider_allocation_id, superseded_at in owed:
        entry = desired.get(provider_allocation_id)
        yield Divergence(
            DivergenceKind.PENDING_REVOCATION,
            Disposition.REPORTED,
            provider_allocation_id,
            ResourceClass.CREDENTIAL,
            None if entry is None else entry.job.job_id,
            max(0, int((now - superseded_at).total_seconds())),
        )


def _orphans_for(
    provider_allocation_id: str,
    resources: Sequence[ProviderResource],
) -> Iterator[Divergence]:
    """Report every resource under an allocation the store does not want."""
    for resource in resources:
        yield Divergence(
            DivergenceKind.ORPHAN_RESOURCE,
            Disposition.REPORTED,
            provider_allocation_id,
            resource.resource_class,
            None,
            None,
        )


def _class_counts(
    resources: Sequence[ProviderResource],
) -> tuple[tuple[ResourceClass, int], ...]:
    """Count the Machines and live volumes in one allocation group."""
    return (
        (ResourceClass.MACHINE, sum(1 for r in resources if _is_machine(r))),
        (ResourceClass.VOLUME, sum(1 for r in resources if _is_live_volume(r))),
    )


def _is_credential(resource: ProviderResource) -> bool:
    """Return whether *resource* is a vendor-listed pool credential."""
    return resource.resource_class is ResourceClass.CREDENTIAL


def _is_machine(resource: ProviderResource) -> bool:
    """Return whether *resource* is a Machine."""
    return resource.resource_class is ResourceClass.MACHINE


def _is_live_volume(resource: ProviderResource) -> bool:
    """Return whether *resource* is a volume that still exists."""
    return (
        resource.resource_class is ResourceClass.VOLUME
        and resource.state is not ResourceState.DESTROYED
    )


class FleetReconciler:
    """Compare store and provider, report every divergence, repair two of them."""

    def __init__(
        self,
        store: ProvisioningStore,
        inventory: FleetInventorySource,
        stopper: FleetStopper,
        policy: FleetPolicy,
        *,
        extra_app_names: Sequence[str] = (),
        usage: InjectedUsage | None = None,
        admission: ActivationAdmissionPolicy | None = None,
        pending_revocations: PendingRevocationSource | None = None,
        secret_health: RuntimeSecretHealth | None = None,
    ) -> None:
        """Bind the durable store, narrow provider seams, and operator policy.

        *admission* is the control plane's create fence; a failed create is
        resumed only through it, so ``None`` leaves every one reported.
        *pending_revocations* lists the pool credentials a roll left owed
        (#1918); ``None`` reports none.  *secret_health* says which failed
        deletions hold a record that cannot be read (#1919); ``None``, a
        process without the secret mount, reports none.
        """
        self._store = store
        self._inventory = inventory
        self._stopper = stopper
        self._policy = policy
        self._extra_app_names = tuple(extra_app_names)
        self._usage = usage
        self._admission = admission
        self._pending_revocations = pending_revocations
        self._secret_health = secret_health

    def run_once(
        self,
        *,
        now: datetime,
        repair: bool,
        confidential_compute_changed: bool = False,
    ) -> FleetReport:
        """Run one pass at *now*; repair only when *repair* is set."""
        self._store.expire_key_ceremonies(now=now)
        fleet = self._store.list_fleet_jobs()
        pending_deletes = [job for job in fleet if _is_pending_delete(job)]
        desired = self._desired(
            [job for job in fleet if _is_live(job)] + pending_deletes
        )
        resources = self._list_resources(desired)
        owed = self._list_pending_revocations()
        groups: defaultdict[str, list[ProviderResource]] = defaultdict(list)
        for resource in resources:
            groups[resource.provider_allocation_id].append(resource)
        divergences: list[Divergence] = []
        for provider_allocation_id in sorted(set(groups) | set(desired)):
            divergences.extend(
                _classify_group(
                    provider_allocation_id,
                    groups.get(provider_allocation_id, ()),
                    desired.get(provider_allocation_id),
                    sum(1 for record in owed if record[0] == provider_allocation_id),
                )
            )
        divergences.extend(_classify_pending_revocations(owed, desired, now))
        divergences.extend(
            self._classify_failed_creates(desired, groups, now, repair=repair)
        )
        divergences.extend(self._classify_unreadable_secrets(pending_deletes, now))
        divergences.extend(
            self._classify_deletions(pending_deletes, now, repair=repair)
        )
        divergences.extend(
            self._observe_machines(resources, desired, now, repair=repair)
        )
        divergences.sort(key=_divergence_key)
        telemetry = self._telemetry(fleet, resources, pending_deletes, divergences, now)
        estimate = estimate_monthly_cost(telemetry, self._policy, now=now)
        return FleetReport(
            observed_at=now,
            telemetry=telemetry,
            divergences=tuple(divergences),
            alerts=evaluate_alerts(
                divergences,
                estimate,
                self._policy,
                pool_min_residency=telemetry.pool_min_residency,
            ),
            estimate=estimate,
            review_triggers=evaluate_review_checkpoint(
                telemetry,
                self._store.months_over_budget(self._policy.review_months_over_budget),
                confidential_compute_changed=confidential_compute_changed,
                policy=self._policy,
            ),
            inventory_mode="derived+injected" if self._extra_app_names else "derived",
        )

    def _desired(self, jobs: Sequence[FleetJob]) -> dict[str, FleetJob]:
        """Index the bounded known set by provider allocation id."""
        return {
            job.provider_allocation_id
            or self._inventory.expected_allocation_id(job.job.activation_id): job
            for job in jobs
        }

    def _list_resources(
        self, desired: Mapping[str, FleetJob]
    ) -> tuple[ProviderResource, ...]:
        """Read the provider inventory or abort the pass with no writes."""
        known_ids = sorted(job.job.activation_id for job in desired.values())
        try:
            return self._inventory.list_resources(
                known_ids,
                app_names=self._extra_app_names,
            )
        except ProviderError as exc:
            if exc.authentication_failed:
                raise ProviderAuthenticationError(
                    "provider refused the inventory credential"
                ) from exc
            raise ReconcileUnavailableError(
                "provider inventory is unavailable"
            ) from exc

    def _list_pending_revocations(self) -> tuple[tuple[str, datetime], ...]:
        """Read every owed revocation, keyed by provider allocation id.

        Read before any repair, so an unreadable record aborts the pass with
        nothing changed rather than reporting that nothing is owed.

        Returns:
            ``(provider_allocation_id, superseded_at)`` per owed credential.

        Raises:
            ReconcileUnavailableError: When the source cannot be read.
        """
        if self._pending_revocations is None:
            return ()
        try:
            records = self._pending_revocations.pending_pool_revocations()
        except ValueError as exc:
            raise ReconcileUnavailableError(
                "pending revocation state is unreadable"
            ) from exc
        return tuple(self._owed_by_allocation(record) for record in records)

    def _owed_by_allocation(
        self, record: PendingPoolRevocation
    ) -> tuple[str, datetime]:
        """Key one owed revocation by the allocation its activation carries."""
        return (
            self._inventory.expected_allocation_id(record.activation_id),
            record.superseded_at,
        )

    def _classify_unreadable_secrets(
        self,
        pending_deletes: Sequence[FleetJob],
        now: datetime,
    ) -> list[Divergence]:
        """Report each failed deletion whose secret record cannot be read (#1919).

        Only a *failed* one: until the worker has tried and failed, nothing
        shows that the record is what stops the deletion.

        Args:
            pending_deletes: The deletions the provider has not confirmed.
            now: When the pass observed them.

        Returns:
            One reported divergence per wedged deletion, keyed by its job.
        """
        health = self._secret_health
        if health is None:
            return []
        return [
            Divergence(
                DivergenceKind.UNREADABLE_BUNDLE,
                Disposition.REPORTED,
                entry.provider_allocation_id,
                ResourceClass.CREDENTIAL,
                entry.job.job_id,
                _deletion_age(entry, now),
            )
            for entry in pending_deletes
            if entry.job.state is JobState.FAILED
            and health.runtime_secret_is_unreadable(entry.job.activation_id)
        ]

    def _classify_deletions(
        self,
        pending_deletes: Sequence[FleetJob],
        now: datetime,
        *,
        repair: bool,
    ) -> list[Divergence]:
        """Age every unconfirmed deletion; requeue retryable failures under repair."""
        stuck_after = self._policy.stuck_deletion_after.total_seconds()
        divergences: list[Divergence] = []
        for entry in pending_deletes:
            age = _deletion_age(entry, now)
            kind = (
                DivergenceKind.STUCK_DELETION
                if age >= stuck_after
                else DivergenceKind.UNCONFIRMED_DELETION
            )
            disposition = Disposition.REPORTED
            if repair and entry.job.state is JobState.FAILED and entry.job.retryable:
                disposition = self._requeue(entry.job.job_id, now)
            divergences.append(
                Divergence(
                    kind,
                    disposition,
                    entry.provider_allocation_id,
                    None,
                    entry.job.job_id,
                    age,
                )
            )
        return divergences

    def _classify_failed_creates(
        self,
        desired: Mapping[str, FleetJob],
        groups: Mapping[str, Sequence[ProviderResource]],
        now: datetime,
        *,
        repair: bool,
    ) -> list[Divergence]:
        """Report failed creates and recover only first-attempt empty residue.

        A provider rejection is always reported.  Any other failed create is
        reported only while provider resources survive it - a handoff failure
        after ``provision()`` leaves a running Machine (#2019).
        """
        divergences: list[Divergence] = []
        for provider_allocation_id, entry in sorted(desired.items()):
            job = entry.job
            if not (
                job.state is JobState.FAILED and job.operation is JobOperation.CREATE
            ):
                continue
            rejected = job.failure_reason is FailureReason.PROVIDER_REJECTED
            resources = tuple(groups.get(provider_allocation_id, ()))
            if not (rejected or resources):
                continue
            empty_app = len(resources) == 1 and (
                resources[0].resource_class is ResourceClass.APP
            )
            disposition = Disposition.REPORTED
            if repair and rejected and (empty_app or not resources):
                disposition = self._resume_create(job.job_id, now)
            divergences.append(
                Divergence(
                    DivergenceKind.INCOMPLETE_CREATE,
                    disposition,
                    provider_allocation_id,
                    ResourceClass.APP if empty_app else None,
                    job.job_id,
                    None,
                )
            )
        return divergences

    def _resume_create(self, job_id: str, now: datetime) -> Disposition:
        """Re-admit one failed create; no policy or any refusal leaves it reported."""
        admitted = self._admission is not None
        if self._admission is not None:
            try:
                self._store.requeue_failed_create(
                    job_id, admission=self._admission, now=now
                )
            except (ActivationAdmissionError, InvalidJobTransitionError):
                admitted = False
        if not admitted:
            _LOGGER.info(
                "fleet repair skipped kind=incomplete_create subject=%s", job_id
            )
            return Disposition.REPORTED
        return Disposition.REPAIRED

    def _requeue(self, job_id: str, now: datetime) -> Disposition:
        """Requeue one failed delete; a concurrent transition leaves it reported."""
        try:
            self._store.requeue_failed_delete(job_id, now=now)
        except InvalidJobTransitionError:
            _LOGGER.info("fleet repair skipped kind=stuck_deletion subject=%s", job_id)
            return Disposition.REPORTED
        return Disposition.REPAIRED

    def _observe_machines(
        self,
        resources: Sequence[ProviderResource],
        desired: Mapping[str, FleetJob],
        now: datetime,
        *,
        repair: bool,
    ) -> list[Divergence]:
        """Sample each allocation once; stop an overrunning live one only under repair.

        An allocation counts as running when any of its Machines is running, so
        a stopped duplicate can never mask its running twin.
        """
        limit = self._policy.max_continuous_running.total_seconds()
        running_by_allocation: dict[str, bool] = {}
        for resource in filter(_is_machine, resources):
            key = resource.provider_allocation_id
            running_by_allocation[key] = running_by_allocation.get(key, False) or (
                resource.state is ResourceState.RUNNING
            )
        divergences: list[Divergence] = []
        for provider_allocation_id, running in sorted(running_by_allocation.items()):
            continuous, _ = self._store.record_machine_state(
                provider_allocation_id,
                running=running,
                now=now,
            )
            if continuous < limit:
                continue
            entry = desired.get(provider_allocation_id)
            disposition = Disposition.REPORTED
            if repair and entry is not None and _is_live(entry):
                disposition = self._stop(
                    entry.job.activation_id, provider_allocation_id
                )
            divergences.append(
                Divergence(
                    DivergenceKind.CONTINUOUS_RUNNING,
                    disposition,
                    provider_allocation_id,
                    ResourceClass.MACHINE,
                    None if entry is None else entry.job.job_id,
                    continuous,
                )
            )
        return divergences

    def _stop(self, activation_id: str, provider_allocation_id: str) -> Disposition:
        """Stop one Machine; a provider refusal leaves the divergence reported."""
        try:
            self._stopper.stop(activation_id)
        except ProviderError as exc:
            _LOGGER.info(
                "fleet repair refused kind=continuous_running subject=%s reason=%s",
                provider_allocation_id,
                exc.reason.value,
            )
            return Disposition.REPORTED
        return Disposition.REPAIRED

    def _telemetry(
        self,
        fleet: Sequence[FleetJob],
        resources: Sequence[ProviderResource],
        pending_deletes: Sequence[FleetJob],
        divergences: Sequence[Divergence],
        now: datetime,
    ) -> FleetTelemetry:
        """Assemble the seven ADR-0013 D4 measurements with their provenance."""
        measures = _ProviderMeasures.of(resources)
        running = self._store.running_seconds_by_allocation(month_key(now))
        usage = self._usage
        return FleetTelemetry(
            activated_allocations=self._store.count_allocations(active_only=True),
            allocations_by_state=dict(
                sorted(Counter(job.job.state.value for job in fleet).items())
            ),
            provisioned_volumes=measures.provisioned_volumes,
            volume_bytes=measures.volume_gb * _BYTES_PER_GB,
            stopped_rootfs_gb=measures.stopped_rootfs_gb,
            machines_without_rootfs_size=measures.machines_without_rootfs_size,
            running_machine_seconds_by_allocation=running,
            running_machine_seconds_fleet=sum(running.values()),
            running_seconds_injected=_injected(usage, "running_seconds"),
            snapshot_bytes=_injected(usage, "snapshot_bytes"),
            egress_bytes=_injected(usage, "egress_bytes"),
            pool_input_tokens=_injected(usage, "pool_input_tokens"),
            pool_output_tokens=_injected(usage, "pool_output_tokens"),
            pool_min_residency=_injected(usage, "pool_min_residency"),
            duplicate_allocation_attempts=self._store.duplicate_allocation_attempts(),
            orphan_resources=_count_kind(divergences, DivergenceKind.ORPHAN_RESOURCE),
            unconfirmed_deletions=len(pending_deletes),
            oldest_unconfirmed_deletion_seconds=_oldest_deletion_age(divergences),
            sources=_sources(usage),
        )


@dataclass(frozen=True, slots=True)
class _ProviderMeasures:
    """Provider-side telemetry summed from one inventory listing."""

    provisioned_volumes: int
    volume_gb: int
    stopped_rootfs_gb: int
    machines_without_rootfs_size: int

    @classmethod
    def of(cls, resources: Sequence[ProviderResource]) -> _ProviderMeasures:
        """Sum live volumes and Machine root filesystems from *resources*."""
        volumes = list(filter(_is_live_volume, resources))
        machines = list(filter(_is_machine, resources))
        return cls(
            provisioned_volumes=len(volumes),
            volume_gb=_gb_total(volumes),
            stopped_rootfs_gb=_gb_total(list(filter(_is_stopped, machines))),
            machines_without_rootfs_size=len(machines)
            - len(list(filter(_has_size, machines))),
        )


def _is_stopped(resource: ProviderResource) -> bool:
    """Return whether a Machine is stopped (its root filesystem is billed idle)."""
    return resource.state is ResourceState.STOPPED


def _has_size(resource: ProviderResource) -> bool:
    """Return whether the provider reported a size for *resource*."""
    return resource.size_gb is not None


def _gb_total(resources: Sequence[ProviderResource]) -> int:
    """Sum the known sizes of *resources* in GB."""
    return sum(r.size_gb or 0 for r in resources)


def _injected(usage: InjectedUsage | None, attribute: str) -> int | None:
    """Return one injected usage figure, or None when nothing was injected."""
    if usage is None:
        return None
    value: int | None = getattr(usage, attribute)
    return value


def _count_kind(divergences: Sequence[Divergence], kind: DivergenceKind) -> int:
    """Count divergences of one kind."""
    return sum(1 for d in divergences if d.kind is kind)


def _oldest_deletion_age(divergences: Sequence[Divergence]) -> int | None:
    """Return the oldest unconfirmed-deletion age, or None when there is none."""
    ages = [
        d.age_seconds
        for d in divergences
        if d.kind in _DELETION_KINDS and d.age_seconds is not None
    ]
    return max(ages) if ages else None


def _sources(usage: InjectedUsage | None) -> dict[str, str]:
    """Label every telemetry field with where its value came from."""
    sources = dict.fromkeys(_STORE_FIELDS, _SOURCE_STORE)
    sources.update(dict.fromkeys(_PROVIDER_FIELDS, _SOURCE_PROVIDER))
    for name, attribute in _INJECTED_FIELDS.items():
        injected = usage is not None and getattr(usage, attribute) is not None
        sources[name] = _SOURCE_INJECTED if injected else _SOURCE_UNAVAILABLE
    return sources
