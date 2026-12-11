"""Stage an upload that meets a busy vault, and ingest it when the vault frees (#2129).

From contract 0.59, ``POST /v1/uploads`` tries the vault content-mutation lock
without waiting. When another writer holds it — a classify or link pass for
hours, a journal save for a moment — the upload is not refused ``503`` as it
was: it is kept in :mod:`creek.ingest.staged_uploads` under a durable ``upload``
job and answered ``202 {status: "staged", job_id}`` at once, and this module's
drain ingests it later through the very same
:func:`creek_mcp.tools.upload.upload_tool`.

How it meets the six constraints #2129 set out:

1. **No thread per upload.** One drain task per process runs the staged items
   one at a time, each in a thread of the default executor — not the anyio
   pool every request's :func:`~creek_mcp.httpapi.deadline.write_off_loop`
   shares — and that thread waits the lock's ordinary bound, as a waiter a
   pass defers to between its batches (#2202). Twenty staged uploads hold one
   thread, not twenty.
2. **Same-id ordering.** Items run oldest first by their store sequence, and
   ``upload_tool`` refuses as busy, under the lock, any other write of an id
   whose earlier upload is still staged; a bundle answers such a member
   ``deferred``. A newer copy can therefore never land first and be
   overwritten by an older one.
3. **The privacy and overwrite gates still run, inside the job.** Everything
   ``upload_tool`` decides under the lock — the #970 overwrite gate, the
   one-id-one-extension rule, ``if_exists: refuse`` (#2308), the format gate —
   is decided when the item runs, and a refusal ends the job ``failed`` with
   the matching :class:`~creek_mcp.api.models.JobFailureCode`. Everything
   decided before the lock — the call's shape, the tier ceiling, the size caps
   — has already been answered synchronously, so nothing that fails those is
   ever staged.
4. **Admission.** An upload job is outside the one-active-job-per-consumer
   rule (:meth:`~creek_mcp.httpapi.job_runtime.JobRuntime.hold_staged_upload`):
   a folder import stages many uploads while one pass runs.
5. **Pending bytes.** The store caps them by count and by bytes; over either
   cap the upload is answered the ``503`` it was before. A restart re-queues
   every unfinished upload job under the new worker (the #2203 rule for every
   ``/v1`` job) and removes whatever no job will run.
6. **Contract.** A new ``202`` body, a job kind whose ``result`` is the
   upload's own response, and five failure codes, all from 0.59.

**Erasure.** A staged upload is the owner's document waiting to be written, so
a right-to-be-forgotten request for that document must reach it. The purge
engine erases a purged document's queued copies itself
(:func:`creek.ingest.staged_uploads.purge_staged`), and this module ends each
such job ``failed`` with :attr:`~creek_mcp.api.models.JobFailureCode.PURGED`
(:func:`settle_vanished`): the drain settles every held job whose item has
left the store, on each pass of its loop. The race — the drain read an item,
then a purge erased it before the drain took the lock — is closed under the
content-mutation lock, which every purge holds: ``upload_tool`` refuses a
staged item that is no longer in the store before writing anything.

Nothing here logs or audits content: the drain's log lines name a job id and
an exception's type, and ``upload_tool`` audits each run as it audits any
upload.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any, Final, TypeAlias

from creek.ingest.staged_uploads import (
    StagedUpload,
    StagedUploadFields,
    discard_staged,
    stage_upload,
    staged_bytes,
    staged_uploads,
    sweep_staged,
    was_purged,
)
from creek.vault.mutations import CONTENT_MUTATION_BUSY_REASON
from creek_mcp.api.models import ErrorCode, JobFailureCode
from creek_mcp.httpapi.jobs import (
    UPLOAD_JOB_KIND,
    claim_job,
    create_job,
    finish_job,
    requeue_unfinished,
    runs_here,
)
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.upload import STAGED_UPLOAD_WITHDRAWN_REASON, upload_tool

if TYPE_CHECKING:
    from pathlib import Path

    from creek_mcp.api.models import UploadManifestResponse, UploadResponse
    from creek_mcp.httpapi.job_runtime import JobRuntime

logger = logging.getLogger(__name__)

_UPLOAD_METHOD: Final[str] = "upload"
"""The ``method`` stamped on an upload job's private record."""

_BYTES_MISSING_REASON: Final[str] = "staged bytes missing"
"""The private ``failure_reason`` of an item whose bytes were gone when it ran."""

_ITEM_MISSING_REASON: Final[str] = "staged item missing"
"""The private ``failure_reason`` of a held job whose item left the store unerased."""

PURGED_FAILURE_REASON: Final[str] = "purged"
"""The private ``failure_reason`` of a job whose queued document was erased.

Names the event and nothing about the document, as every reason here does.
"""

_REFUSED_PREFIX: Final[str] = "refused: "
"""Prefixes the error code on a refused item's private ``failure_reason``.

The code, never the tool's reason: a reason such as ``ingest failed: …`` can
carry a staged file's path, and the record is kept in the vault.
"""

_JOB_FAILURE_CODES: Final[dict[ErrorCode, JobFailureCode]] = {
    ErrorCode.PRIVACY_REFUSED: JobFailureCode.PRIVACY_REFUSED,
    ErrorCode.DOCUMENT_EXISTS: JobFailureCode.DOCUMENT_EXISTS,
    ErrorCode.UNSUPPORTED_SOURCE: JobFailureCode.UNSUPPORTED_SOURCE,
    ErrorCode.INVALID_REQUEST: JobFailureCode.INVALID_REQUEST,
}
"""The refusals a caller can act on, as the job's published ``failure_code``.

Every other refusal — a server fault, a vault that went away — ends the job
with ``failure_code: null``, exactly as an operator-side fault ends any job.
"""

UploadProjection: TypeAlias = Callable[
    [dict[str, Any]], "UploadResponse | UploadManifestResponse | ErrorCode"
]
"""Projects ``upload_tool``'s return onto its wire model or refusal code.

Handed in by :mod:`creek_mcp.httpapi.upload`, which owns that projection and
imports this module, so the drain's job result is the route's own ``200`` or
``202`` body, built by the same code.
"""


def stage(
    vault: Path,
    fields: StagedUploadFields,
    raw: bytes,
    *,
    job_id: str,
    worker_id: str,
) -> StagedUpload | None:
    """Keep one upload and create its queued ``upload`` job, if the caps allow.

    Args:
        vault: The vault root.
        fields: The request's fields.
        raw: The decoded document bytes, admitted by every pre-lock gate.
        job_id: The id the route already tracks.
        worker_id: This process's worker id, stamped on the job.

    Returns:
        The staged item, or ``None`` when a cap refused it.
    """

    def _create() -> str:
        """Create the queued job under the id the route tracks; return it."""
        return create_job(
            vault,
            consumer=fields.consumer,
            kind=UPLOAD_JOB_KIND,
            method=_UPLOAD_METHOD,
            retier=False,
            ceiling=fields.ceiling,
            worker_id=worker_id,
            job_id=job_id,
        ).job_id

    return stage_upload(vault, fields, raw, _create)


def _finished(
    vault: Path,
    item: StagedUpload,
    worker_id: str,
    outcome: UploadResponse | UploadManifestResponse | ErrorCode,
) -> None:
    """Record *item*'s terminal state and remove it from the store."""
    if isinstance(outcome, ErrorCode):
        finish_job(
            vault,
            item.job_id,
            worker_id,
            None,
            failure_reason=f"{_REFUSED_PREFIX}{outcome.value}",
            failure_code=_JOB_FAILURE_CODES.get(outcome),
        )
    else:
        finish_job(vault, item.job_id, worker_id, outcome)
    discard_staged(vault, item.job_id)


def settle_vanished(
    vault: Path, job_id: str, worker_id: str, *, missing_reason: str
) -> None:
    """End a staged job whose item left the store without being written.

    ``purged`` when an erasure's mark stands, with the published
    :attr:`~creek_mcp.api.models.JobFailureCode.PURGED`; otherwise
    *missing_reason*, with no code, as any operator-side fault. The job is
    claimed first, as a queued job must be before it can end; a job already
    ended, or not this worker's, is left as it is. Then whatever is left of
    the item, its mark included, is removed.

    Args:
        vault: The vault root.
        job_id: The job whose item is gone.
        worker_id: This process's worker id.
        missing_reason: The private reason when no erasure removed it.
    """
    purged = was_purged(vault, job_id)
    claim_job(vault, job_id, worker_id)
    finish_job(
        vault,
        job_id,
        worker_id,
        None,
        failure_reason=PURGED_FAILURE_REASON if purged else missing_reason,
        failure_code=JobFailureCode.PURGED if purged else None,
    )
    discard_staged(vault, job_id)


def run_staged_upload(
    vault: Path,
    item: StagedUpload,
    worker_id: str,
    *,
    claimed: bool,
    project: UploadProjection,
) -> bool:
    """Run one staged item through ``upload_tool``; ``False`` while the lock is busy.

    Args:
        vault: The vault root.
        item: The oldest pending item.
        worker_id: This process's worker id.
        claimed: Whether an earlier attempt already moved its job to
            ``running``; a busy attempt leaves it there.
        project: Turns the tool's return into the job's result or code.

    Returns:
        ``True`` when the item is finished, one way or another, and gone from
        the store; ``False`` when it must be tried again.
    """
    if not claimed and claim_job(vault, item.job_id, worker_id) is None:
        # No job of this worker's will report it: it ended, or another worker
        # owns it. Its bytes must not outlive that.
        discard_staged(vault, item.job_id)
        return True
    raw = staged_bytes(vault, item)
    if raw is None:
        settle_vanished(
            vault, item.job_id, worker_id, missing_reason=_BYTES_MISSING_REASON
        )
        return True
    try:
        result = upload_tool(
            vault_path=vault,
            filename=item.filename,
            content_base64=base64.b64encode(raw).decode("ascii"),
            external_id=item.external_id,
            timestamp=item.timestamp,
            tier=item.tier,
            privacy_tier_ceiling=TierCeiling(item.ceiling),
            consumer=item.consumer,
            if_exists=item.if_exists,
            staged_seq=item.seq,
        )
    except Exception as exc:
        # The drain has no response boundary, and one item's fault must not
        # strand the items behind it. The record keeps the type name alone: a
        # message can carry content (#2211).
        logger.exception("staged upload %s failed", item.job_id)
        finish_job(
            vault,
            item.job_id,
            worker_id,
            None,
            failure_reason=f"exception: {type(exc).__name__}",
        )
        discard_staged(vault, item.job_id)
        return True
    reason = result.get("reason")
    if reason == CONTENT_MUTATION_BUSY_REASON:
        return False
    if reason == STAGED_UPLOAD_WITHDRAWN_REASON:
        settle_vanished(
            vault, item.job_id, worker_id, missing_reason=_ITEM_MISSING_REASON
        )
        return True
    _finished(vault, item, worker_id, project(result))
    return True


def _settle_all_vanished(
    vault: Path, worker_id: str, held: frozenset[str]
) -> list[str]:
    """Settle every *held* job whose item is no longer listed; return their ids.

    Args:
        vault: The vault root.
        worker_id: This process's worker id.
        held: The jobs whose items reached the store, from
            :attr:`~creek_mcp.httpapi.job_runtime.JobRuntime.staged_job_ids`.

    Returns:
        The settled job ids, for the caller to release on the event loop.
    """
    listed = {item.job_id for item in staged_uploads(vault)}
    gone = sorted(held - listed)
    for job_id in gone:
        settle_vanished(vault, job_id, worker_id, missing_reason=_ITEM_MISSING_REASON)
    return gone


def _oldest(vault: Path) -> StagedUpload | None:
    """Return the oldest pending item, or ``None``."""
    pending = staged_uploads(vault)
    return pending[0] if pending else None


async def _settle_vanished_jobs(runtime: JobRuntime, vault: Path) -> None:
    """Settle and release every held job whose item an erasure removed.

    Args:
        runtime: This process's job runtime.
        vault: The vault root.
    """
    vanished = await asyncio.to_thread(
        _settle_all_vanished,
        vault,
        runtime.worker_id,
        frozenset(runtime.staged_job_ids),
    )
    for job_id in vanished:
        runtime.release_staged_upload(job_id)


async def drain_staged_uploads(
    runtime: JobRuntime, vault: Path, project: UploadProjection
) -> None:
    """Run every staged item, oldest first, until the store is empty.

    Stops only when it found nothing and no upload was staged while it looked
    (:attr:`~creek_mcp.httpapi.job_runtime.JobRuntime.upload_generation`), so a
    newly staged upload is never left without a drain. Each pass first
    settles the held jobs whose item an erasure removed (:func:`settle_vanished`),
    and settles them again once it finds the store empty, before it stops: an
    erasure can land between the first settlement and that read. So no such
    job is left ``queued`` and no hold keeps the process from going idle.

    Args:
        runtime: This process's job runtime.
        vault: The vault root.
        project: Turns the tool's return into the job's result or code.
    """
    claimed: set[str] = set()
    while True:
        generation = runtime.upload_generation
        await _settle_vanished_jobs(runtime, vault)
        item = await asyncio.to_thread(_oldest, vault)
        if item is None:
            # Settled again *after* the store read empty: an erasure that
            # landed between the settlement above and that read would
            # otherwise leave its job ``queued`` and held for good.
            await _settle_vanished_jobs(runtime, vault)
            if runtime.upload_generation == generation:
                return
            continue
        done = await asyncio.to_thread(
            partial(
                run_staged_upload,
                vault,
                item,
                runtime.worker_id,
                claimed=item.job_id in claimed,
                project=project,
            )
        )
        claimed.add(item.job_id)
        if done:
            claimed.discard(item.job_id)
            runtime.release_staged_upload(item.job_id)


def _requeued_upload_ids(vault: Path, worker_id: str) -> frozenset[str]:
    """Re-queue a dead worker's upload jobs and drop every item no job here owns.

    The sweep keeps an item whose job is unfinished under *worker_id*: the
    ones just re-queued, and any this process staged since it started, which
    the requeue skips as already its own.
    """
    requeued = requeue_unfinished(vault, worker_id, kinds={UPLOAD_JOB_KIND})
    sweep_staged(vault, keep=partial(runs_here, vault, worker_id=worker_id))
    return frozenset(record.job_id for record in requeued)


async def resume_staged_uploads(
    runtime: JobRuntime, vault: Path, project: UploadProjection
) -> None:
    """Resume, as the vault starts, the uploads a dead worker left staged.

    Each unfinished ``upload`` job is re-queued under this worker, at most
    :data:`~creek_mcp.httpapi.jobs.MAX_JOB_RESUMES` times as every ``/v1`` job
    is (#2203), and the drain is started for them. Staged bytes no re-queued
    job owns — a job that finished before its bytes were removed, one given
    up, one never created — are removed.

    Args:
        runtime: This process's job runtime.
        vault: The vault root.
        project: Turns the tool's return into the job's result or code.
    """
    keep = await asyncio.to_thread(_requeued_upload_ids, vault, runtime.worker_id)
    if not keep:
        return
    for job_id in keep:
        runtime.hold_staged_upload(job_id)
        runtime.note_staged_upload(job_id)
    runtime.ensure_upload_drain(lambda: drain_staged_uploads(runtime, vault, project))
