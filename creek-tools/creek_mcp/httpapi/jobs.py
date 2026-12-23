"""Durable, consumer-bound state for long-running ``/v1`` pipeline jobs.

Job records live inside the vault so an accepted request survives the HTTP
process that accepted it.  The public projection is deliberately smaller than
the record: callers see only an opaque id, a lifecycle state, and the same
counts-only response a synchronous pipeline request returns.

**Two surfaces share this store (#1966).** ``/v1`` writes ``classification``,
``link`` and, since contract 0.45, ``voice`` jobs (#2153), and since 0.59
``upload`` jobs for an upload staged while the vault was busy (#2129); the MCP server
writes ``draft`` and ``author`` jobs when a composition outlives its
synchronous deadline. One directory, one lock, one
record type and one stale-worker recovery rule — but each reader is confined
to its own kinds (:data:`V1_JOB_KINDS`, :data:`COMPOSITION_KINDS`), and the
kind check runs *before* recovery, so neither surface can mark the other's
live job failed merely by being asked about it.

**A ``/v1`` job outlives its process (#2203).** When the app starts,
:func:`requeue_unfinished` re-queues every ``/v1`` record a dead worker left
``queued`` or ``running``, under the new worker, so it runs again instead of
being recorded lost; until that has run, a status read reports such a record
``queued``. A composition job is not resumed: its draft lived only in its
worker's memory.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Final, Literal, TypeAlias
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from creek._fsio import atomic_replace_path
from creek._fslock import vault_lock
from creek_mcp.api.models import (
    ClassificationResponse,
    JobFailureCode,
    JobState,
    JobStatusResponse,
    LinkResponse,
    PipelineJobSummary,
    UploadManifestResponse,
    UploadResponse,
    VoiceProfilesResponse,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from collections.abc import Set as AbstractSet
    from pathlib import Path

_JOB_DIRECTORY: Final[tuple[str, ...]] = ("00-Creek-Meta", "State", "jobs")
_JOB_LOCK_NAME: Final[str] = "jobs.lock"
_NS_PER_SECOND: Final[int] = 1_000_000_000

WORKER_LOST: Final[str] = "worker_lost"
"""The ``failure_reason`` of a job its worker never finished.

Written when a reader finds a queued or running record this process is not
executing and will not resume: a composition job after a restart, or a
``/v1`` job no start-up resume re-queued (#2203).
"""

MAX_JOB_RESUMES: Final[int] = 3
"""How many times one job is resumed after a restart before it is given up (#2203).

A job cut off by a restart, a deploy or a Machine stop is re-queued when the
vault next starts. One that is cut off again after this many resumes ends
``failed`` with :attr:`JobFailureCode.INTERRUPTED`, so a pass that itself
brings the process down (an out-of-memory kill, say) cannot loop forever.
"""

RESUME_LIMIT_REACHED: Final[str] = "resume_limit_reached"
"""The ``failure_reason`` of a job cut off after :data:`MAX_JOB_RESUMES` resumes."""

_UNFINISHED: Final[frozenset[JobState]] = frozenset({JobState.QUEUED, JobState.RUNNING})
"""The states a record is in while some worker still owes it a terminal one."""

JobKind: TypeAlias = Literal[
    "classification", "link", "voice", "upload", "draft", "author", "revoice"
]
"""What a job runs: a ``/v1`` pass, a staged upload or an MCP composition."""

UPLOAD_JOB_KIND: Final[Literal["upload"]] = "upload"
"""The kind of a job that ingests one staged upload (#2129)."""

PIPELINE_KINDS: Final[frozenset[str]] = frozenset({"classification", "link"})
"""The kinds ``GET /v1/pipeline/status`` lists for every caller it serves.

A ``voice`` job is listed too for a caller declaring contract 0.62 (#2359),
which asks for :data:`PASS_KINDS`. An earlier minor vendored a closed ``kind``
that cannot name it, so its caller reads the outcome on
``GET /v1/jobs/{job_id}`` alone.
"""

PASS_KINDS: Final[frozenset[str]] = PIPELINE_KINDS | {"voice"}
"""The kinds of a whole-vault ``/v1`` pass.

They are the kinds ``GET /v1/pipeline/status`` lists from contract 0.62, and
the kinds the pipeline's start-up resume re-queues (#2203): a
composition job's draft lives only in its worker's memory, so a restart still
loses it, and its record is still recovered as :data:`WORKER_LOST`. An upload
job is resumed by its own drain, never run as a pass.
"""

V1_JOB_KINDS: Final[frozenset[str]] = PASS_KINDS | {UPLOAD_JOB_KIND}
"""The kinds ``GET /v1/jobs/{job_id}`` projects through its published models."""

V1JobResult: TypeAlias = (
    ClassificationResponse
    | LinkResponse
    | VoiceProfilesResponse
    | UploadResponse
    | UploadManifestResponse
)
"""The result of one ``/v1`` job, whatever its kind."""

_RESULT_MODELS: Final[dict[str, type[V1JobResult]]] = {
    "classification": ClassificationResponse,
    "link": LinkResponse,
    "voice": VoiceProfilesResponse,
    UPLOAD_JOB_KIND: UploadResponse,
}
"""The model each :data:`V1_JOB_KINDS` member's result validates as.

An upload's result is an :class:`UploadResponse` unless it was kept as a
Substack manifest, which :func:`_result_model` reads off its ``status``.
"""

_MANIFEST_STATUS: Final[str] = "manifest"
"""The ``status`` of a stored :class:`UploadManifestResponse` result."""

COMPOSITION_KINDS: Final[frozenset[str]] = frozenset({"draft", "author", "revoice"})
"""The kinds ``creek.jobs.read`` resolves (#1966)."""


class StoredJob(BaseModel):
    """The private on-disk record used to execute and recover one job."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str
    consumer: str
    kind: JobKind
    method: str
    retier: bool = False
    ceiling: str
    state: JobState
    worker_id: str
    result: dict[str, Any] | None = None
    failure_reason: str | None = None
    """Why a ``failed`` job failed, for the operator only.

    A tool refusal's fixed text, an exception's *type name* (never its
    message, which can carry fragment text), or :data:`WORKER_LOST`. Never
    projected onto ``/v1/jobs``, whose failed body stays ``result: null``.
    Optional so records written before the field existed still load.
    """
    failure_code: JobFailureCode | None = None
    """The caller-actionable reason a ``failed`` job failed, or ``None`` (#1877).

    Unlike :attr:`failure_reason` this one *is* projected onto ``/v1/jobs``:
    it is a closed code, never text, and names only a failure the caller can
    remedy. Optional so records written before the field existed still load.
    """
    fragment_ids: list[str] | None = None
    """The fragments a scoped classification visits, or ``None`` for all (#2182).

    Resolved from the caller's own journal ids at admission and persisted, so a
    job reclaimed after a restart runs over the same scope rather than widening
    to the whole vault. Never projected onto ``/v1/jobs``. Optional so records
    written before the field existed still load, as whole-vault passes.
    """
    admitted_ns: int | None = None
    """When the job was admitted, in nanoseconds since the epoch (#2203).

    Orders the resume at start: a consumer's unfinished jobs run again in the
    order it sent them. ``None`` on a record written before the field existed,
    which is then ordered by its file's modification time.
    """
    resumes: int = 0
    """How many times a restart has re-queued this job (#2203).

    Bounded by :data:`MAX_JOB_RESUMES`. Never projected onto ``/v1/jobs``.
    """


def _directory(vault: Path) -> Path:
    """Return the private job directory beneath *vault*."""
    return vault.joinpath(*_JOB_DIRECTORY)


def _lock_path(vault: Path) -> Path:
    """Return the lock serialising every job-record transition."""
    return _directory(vault).parent / _JOB_LOCK_NAME


def _path(vault: Path, job_id: str) -> Path:
    """Return the record path for a previously validated UUID."""
    return _directory(vault) / f"{job_id}.json"


def _read(path: Path) -> StoredJob | None:
    """Read one whole record, failing closed on absence or corruption."""
    try:
        return StoredJob.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError):
        return None


def _write(vault: Path, record: StoredJob) -> None:
    """Durably and atomically replace a record while holding the job lock."""
    directory = _directory(vault)
    directory.mkdir(parents=True, exist_ok=True)
    with atomic_replace_path(_path(vault, record.job_id)) as staged:
        staged.write_text(
            json.dumps(record.model_dump(mode="json"), separators=(",", ":")),
            encoding="utf-8",
        )


def create_job(
    vault: Path,
    *,
    consumer: str,
    kind: JobKind,
    method: str,
    retier: bool,
    ceiling: str,
    worker_id: str,
    fragment_ids: list[str] | None = None,
    job_id: str | None = None,
) -> StoredJob:
    """Durably create and return one queued job, scoped by *fragment_ids* if given.

    *job_id* is minted here unless the caller already holds one: a staged
    upload's id is minted first, so it is tracked before any drain can run it
    (#2129).
    """
    record = StoredJob(
        job_id=str(uuid4()) if job_id is None else job_id,
        consumer=consumer,
        kind=kind,
        method=method,
        retier=retier,
        ceiling=ceiling,
        state=JobState.QUEUED,
        worker_id=worker_id,
        fragment_ids=fragment_ids,
        admitted_ns=time.time_ns(),
    )
    with vault_lock(_lock_path(vault)):
        _write(vault, record)
    return record


def claim_job(vault: Path, job_id: str, worker_id: str) -> StoredJob | None:
    """Atomically move this worker's queued job to ``running``."""
    with vault_lock(_lock_path(vault)):
        record = _read(_path(vault, job_id))
        if (
            record is None
            or record.worker_id != worker_id
            or record.state is not JobState.QUEUED
        ):
            return None
        running = record.model_copy(update={"state": JobState.RUNNING})
        _write(vault, running)
        return running


def finish_job(
    vault: Path,
    job_id: str,
    worker_id: str,
    result: BaseModel | Mapping[str, Any] | None,
    failure_reason: str | None = None,
    failure_code: JobFailureCode | None = None,
) -> None:
    """Atomically record a terminal state if this worker still owns the job.

    *result* is a ``/v1`` counts-only response model, or — for a composition job — the
    already content-free envelope the MCP tool projected; ``None`` records the
    failed state, with *failure_reason* kept on the private record and
    *failure_code* published by :func:`status_for`.
    """
    with vault_lock(_lock_path(vault)):
        record = _read(_path(vault, job_id))
        if (
            record is None
            or record.worker_id != worker_id
            or record.state is not JobState.RUNNING
        ):
            return
        terminal = record.model_copy(
            update={
                "state": JobState.SUCCEEDED if result is not None else JobState.FAILED,
                "result": _dumped(result),
                "failure_reason": None if result is not None else failure_reason,
                "failure_code": None if result is not None else failure_code,
            }
        )
        _write(vault, terminal)


def _dumped(
    result: BaseModel | Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return *result* as the JSON-ready dict a record stores."""
    if result is None:
        return None
    if isinstance(result, BaseModel):
        return result.model_dump(mode="json")
    return dict(result)


def _result_model(kind: str, result: Mapping[str, Any]) -> type[V1JobResult]:
    """Return the model a stored *result* of *kind* validates as."""
    if kind == UPLOAD_JOB_KIND and result.get("status") == _MANIFEST_STATUS:
        return UploadManifestResponse
    return _RESULT_MODELS[kind]


def _unfinished_records(
    vault: Path, worker_id: str, kinds: AbstractSet[str]
) -> list[StoredJob]:
    """Return every record of *kinds* another worker left unfinished, oldest first.

    Read without the job lock: :func:`requeue_unfinished` re-reads each one
    under it before writing, so this pass only narrows what it must look at.
    """
    found: list[tuple[int, str, StoredJob]] = []
    for modified_ns, path in _newest_records(vault):
        record = _read(path)
        if (
            record is None
            or record.kind not in kinds
            or record.state not in _UNFINISHED
            or record.worker_id == worker_id
        ):
            continue
        admitted = modified_ns if record.admitted_ns is None else record.admitted_ns
        found.append((admitted, record.job_id, record))
    return [
        record for _admitted, _job_id, record in sorted(found, key=itemgetter(0, 1))
    ]


def _requeued(record: StoredJob, worker_id: str) -> StoredJob:
    """Return *record* queued under *worker_id*, or given up past the bound."""
    if record.resumes >= MAX_JOB_RESUMES:
        return record.model_copy(
            update={
                "state": JobState.FAILED,
                "result": None,
                "failure_reason": RESUME_LIMIT_REACHED,
                "failure_code": JobFailureCode.INTERRUPTED,
            }
        )
    return record.model_copy(
        update={
            "state": JobState.QUEUED,
            "worker_id": worker_id,
            "resumes": record.resumes + 1,
        }
    )


def requeue_unfinished(
    vault: Path, worker_id: str, *, kinds: AbstractSet[str] = PASS_KINDS
) -> list[StoredJob]:
    """Re-queue, under *worker_id*, every job of *kinds* a dead worker left unfinished.

    Run once when the vault starts (#2203). A ``queued`` or ``running`` record
    of a :data:`V1_JOB_KINDS` kind that another worker stamped was cut off by a
    restart, a deploy or a Machine stop: it is rewritten ``queued`` under this
    worker with its resume count raised, so this process can claim it exactly
    as it claims a job it admitted itself. The work it finished is not lost,
    because both passes are resumable: classification skips the fragments it
    already stamped and the embeddings pass starts from its last checkpoint.

    A record already resumed :data:`MAX_JOB_RESUMES` times is instead written
    ``failed`` with :attr:`JobFailureCode.INTERRUPTED`. No request-scoped key
    is ever on a record (ADR-0015), so a resumed job runs keyless, and fails
    the way a keyless pass fails when the vault has no other route.

    Args:
        vault: The vault holding the job directory.
        worker_id: This process's worker id.
        kinds: The kinds to re-queue: :data:`PASS_KINDS` for the pipeline's
            resume, ``{"upload"}`` for the staged-upload drain's (#2129).

    Returns:
        The re-queued records, in the order their jobs were admitted.
    """
    candidates = _unfinished_records(vault, worker_id, kinds)
    if not candidates:
        # No lock either: taking it creates its file, and a vault with nothing
        # to resume must be left exactly as it was found.
        return []
    requeued: list[StoredJob] = []
    with vault_lock(_lock_path(vault)):
        for candidate in candidates:
            record = _read(_path(vault, candidate.job_id))
            if (
                record is None
                or record.state not in _UNFINISHED
                or record.worker_id != candidate.worker_id
            ):
                continue
            updated = _requeued(record, worker_id)
            _write(vault, updated)
            if updated.state is JobState.QUEUED:
                requeued.append(updated)
    return requeued


def runs_here(vault: Path, job_id: str, worker_id: str) -> bool:
    """Whether *job_id* names an unfinished job stamped *worker_id* (#2129).

    The staged-upload sweep keeps an item only when this is true, so an
    upload staged by this process before the start-up sweep ran is kept with
    the ones the sweep re-queued.

    Args:
        vault: The vault holding the job directory.
        job_id: A candidate id, accepted only in canonical UUID form.
        worker_id: This process's worker id.

    Returns:
        ``True`` when this process still owes the job a terminal state.
    """
    try:
        canonical_id = str(UUID(job_id))
    except ValueError:
        return False
    if canonical_id != job_id:
        return False
    record = _read(_path(vault, canonical_id))
    return (
        record is not None
        and record.worker_id == worker_id
        and record.state in _UNFINISHED
    )


def _recovered(
    vault: Path,
    job_id: str,
    *,
    consumer: str,
    kinds: AbstractSet[str],
    worker_id: str,
    active_job_ids: AbstractSet[str],
    resume_pending: bool = False,
) -> StoredJob | None:
    """Return one consumer's record of an admitted kind, recovering stale work.

    The kind and consumer checks run before the recovery write: a record this
    reader may not see is left exactly as it was found. While the start-up
    resume has yet to run (*resume_pending*), an orphaned record is one it
    will re-queue, so it is read ``queued`` and left unwritten (#2203).
    """
    try:
        canonical_id = str(UUID(job_id))
    except ValueError:
        return None
    if canonical_id != job_id:
        return None

    with vault_lock(_lock_path(vault)):
        record = _read(_path(vault, canonical_id))
        if record is None or record.consumer != consumer or record.kind not in kinds:
            return None
        if not _orphaned(record, worker_id, active_job_ids):
            return record
        if resume_pending:
            return record.model_copy(update={"state": JobState.QUEUED})
        record = record.model_copy(
            update={
                "state": JobState.FAILED,
                "result": None,
                "failure_reason": WORKER_LOST,
                "failure_code": None,
            }
        )
        _write(vault, record)
    return record


def _orphaned(
    record: StoredJob, worker_id: str, active_job_ids: AbstractSet[str]
) -> bool:
    """Whether *record* is unfinished and this worker is not executing it."""
    return record.state in _UNFINISHED and (
        record.worker_id != worker_id or record.job_id not in active_job_ids
    )


def composition_job_for(
    vault: Path,
    job_id: str,
    *,
    consumer: str,
    worker_id: str,
    active_job_ids: AbstractSet[str],
) -> StoredJob | None:
    """Return one consumer's ``draft`` / ``author`` record, recovering stale work.

    The MCP twin of :func:`status_for`, under the same recovery rule: a queued
    or running record this worker is not executing is rewritten ``failed``, so
    a server restart never leaves a job running forever. Malformed, unknown,
    another consumer's and another surface's ids are all the same ``None``.

    Args:
        vault: The vault holding the job directory.
        job_id: The caller-supplied id, accepted only in canonical UUID form.
        consumer: The caller's identity; a record is bound to the one that
            started it.
        worker_id: This process's worker id.
        active_job_ids: The ids this process is executing right now.

    Returns:
        The record, or ``None``.
    """
    return _recovered(
        vault,
        job_id,
        consumer=consumer,
        kinds=COMPOSITION_KINDS,
        worker_id=worker_id,
        active_job_ids=active_job_ids,
    )


def status_for(
    vault: Path,
    job_id: str,
    *,
    consumer: str,
    worker_id: str,
    active_job_ids: AbstractSet[str],
    resume_pending: bool = False,
) -> JobStatusResponse | None:
    """Return one consumer's public job state, recovering stale work as failed.

    While *resume_pending*, the start-up resume (#2203) has yet to re-queue
    what a dead worker left, so such a record reads ``queued``, unwritten.
    """
    record = _recovered(
        vault,
        job_id,
        consumer=consumer,
        kinds=V1_JOB_KINDS,
        worker_id=worker_id,
        active_job_ids=active_job_ids,
        resume_pending=resume_pending,
    )
    if record is None:
        return None

    result: V1JobResult | None = None
    if record.result is not None:
        try:
            result = _result_model(record.kind, record.result).model_validate(
                record.result
            )
        except ValidationError:
            return None
    return JobStatusResponse(
        status="ok",
        job_id=UUID(record.job_id),
        state=record.state,
        result=result,
        failure_code=record.failure_code if record.state is JobState.FAILED else None,
    )


def _effective_state(
    record: StoredJob,
    worker_id: str,
    active_job_ids: AbstractSet[str],
    *,
    resume_pending: bool,
) -> JobState:
    """Return the state :func:`status_for` would serve, without recording it.

    A queued or running record this worker is not executing is one
    :func:`_recovered` would rewrite ``failed`` — or, while the start-up
    resume is pending, report ``queued``; the status listing reports that
    verdict but leaves any rewrite to the job's own read.
    """
    if not _orphaned(record, worker_id, active_job_ids):
        return record.state
    return JobState.QUEUED if resume_pending else JobState.FAILED


def _summary(
    record: StoredJob,
    updated_ns: int,
    worker_id: str,
    active_job_ids: AbstractSet[str],
    *,
    resume_pending: bool,
) -> PipelineJobSummary | None:
    """Project one pipeline record onto its wire summary, or ``None``."""
    state = _effective_state(
        record, worker_id, active_job_ids, resume_pending=resume_pending
    )
    failed_in_place = state is record.state is JobState.FAILED
    try:
        return PipelineJobSummary.model_validate(
            {
                "job_id": record.job_id,
                "kind": record.kind,
                "method": record.method,
                "state": state,
                "failure_code": record.failure_code if failed_in_place else None,
                "updated_at": datetime.fromtimestamp(
                    updated_ns / _NS_PER_SECOND, tz=UTC
                ),
            }
        )
    except ValidationError:
        return None


def _newest_records(vault: Path) -> list[tuple[int, Path]]:
    """Return every job record path with its mtime, newest first."""
    directory = _directory(vault)
    if not directory.is_dir():
        return []
    stamped: list[tuple[int, Path]] = []
    for path in directory.glob("*.json"):
        try:
            stamped.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    return sorted(stamped, key=itemgetter(0), reverse=True)


def recent_pipeline_jobs(
    vault: Path,
    *,
    consumer: str,
    worker_id: str,
    active_job_ids: AbstractSet[str],
    limit: int,
    kinds: AbstractSet[str] = PIPELINE_KINDS,
    resume_pending: bool = False,
) -> list[PipelineJobSummary]:
    """Return one consumer's newest pipeline jobs, read without side effects (#2124).

    Strictly read-only: no lock is taken and no record is rewritten. A queued
    or running record no live worker owns is *reported* ``failed`` — the
    verdict ``GET /v1/jobs/{job_id}`` would record — but the rewrite is left
    to that route, so a status poll never mutates the job store. Another
    consumer's records and composition kinds are skipped unread by the caller.

    Args:
        vault: The vault holding the job directory.
        consumer: The caller; only its own records are listed.
        worker_id: This process's worker id.
        active_job_ids: The ids this process is executing right now.
        limit: The most summaries to return.
        kinds: The kinds this caller's minor can name: :data:`PIPELINE_KINDS`,
            or :data:`PASS_KINDS` from contract 0.62 (#2359).
        resume_pending: Whether the start-up resume (#2203) has yet to
            re-queue what a dead worker left; such a record then reads
            ``queued``.

    Returns:
        Summaries, newest record first.
    """
    summaries: list[PipelineJobSummary] = []
    for updated_ns, path in _newest_records(vault):
        if len(summaries) >= limit:
            break
        record = _read(path)
        if record is None or record.consumer != consumer or record.kind not in kinds:
            continue
        summary = _summary(
            record,
            updated_ns,
            worker_id,
            active_job_ids,
            resume_pending=resume_pending,
        )
        if summary is not None:
            summaries.append(summary)
    return summaries
