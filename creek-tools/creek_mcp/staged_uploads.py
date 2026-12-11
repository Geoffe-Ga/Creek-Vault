"""Uploads admitted while the vault was busy, kept until they can be ingested (#2129).

``POST /v1/uploads`` from contract 0.59 answers an upload that meets a held
content-mutation lock with ``202 {status: "staged", job_id}`` rather than
``503``. What it accepted lives here until the drain
(:mod:`creek_mcp.httpapi.upload_staging`) ingests it through the ordinary
:func:`creek_mcp.tools.upload.upload_tool`, once the lock frees.

Each item is two files under :data:`STAGED_UPLOADS_RELDIR`, named by its job
id: ``<job_id>.bin``, the decoded document bytes, and ``<job_id>.json``, the
request's fields. The bytes are written first, so a record always has its
bytes; bytes without a record are debris that :func:`sweep_staged` removes.

Three rules live here and nowhere else:

* **Caps.** At most :data:`MAX_STAGED_UPLOADS` items and
  :data:`MAX_STAGED_UPLOAD_BYTES` pending bytes, decided under one lock, so
  staging cannot become a way to fill the vault's disk. Over either cap the
  upload is not staged, and the route answers the ``503`` it answered before.
* **Order.** Each item's :attr:`StagedUpload.seq` is one past the highest
  pending item's, decided under the same lock. A sequence and not a clock: a
  wall clock that steps back would order a newer upload of an id before an
  older one, and the newer content would lose.
* **Same-id ordering.** :func:`pending_before` says whether an earlier upload
  of an ``external_id`` is still waiting. A write that would overtake it is
  refused as busy, so a staged copy can never land after, and overwrite, a
  newer one.

The bytes are the owner's document in plaintext, held exactly as the upload
staging directory already holds them (see :mod:`creek_mcp.tools.upload`,
limit 1); nothing here is logged or audited.
"""

from __future__ import annotations

import contextlib
from operator import attrgetter
from pathlib import Path
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict, ValidationError

from creek._fsio import atomic_write_text, create_exclusive
from creek._fslock import vault_lock

if TYPE_CHECKING:
    from collections.abc import Callable

STAGED_UPLOADS_RELDIR: Final[Path] = Path("00-Creek-Meta", "State", "staged-uploads")
"""Where staged uploads wait, relative to the vault root."""

_STAGING_LOCK_RELPATH: Final[Path] = Path(
    "00-Creek-Meta", "State", "staged-uploads.lock"
)
"""Serialises admission, so the caps and the sequence are decided once each.

Its own file, disjoint from the content-mutation lock: an upload checks the
store while holding that lock, and :func:`creek._fslock.vault_lock` is not
reentrant.
"""

_MEBIBYTE: Final[int] = 1024 * 1024

MAX_STAGED_UPLOADS: Final[int] = 100
"""The most uploads that may wait at once, across every consumer of the vault."""

MAX_STAGED_UPLOAD_BYTES: Final[int] = 100 * _MEBIBYTE
"""The most decoded bytes that may wait at once: ten uploads at their own cap."""

_BYTES_SUFFIX: Final[str] = ".bin"
_RECORD_SUFFIX: Final[str] = ".json"


class StagedUploadFields(BaseModel):
    """The request fields a staged upload is later run with.

    Attributes:
        consumer: The authenticated caller, for the job and the audit entry.
        ceiling: The ceiling the upload was admitted at, re-applied when it runs.
        external_id: The caller's idempotency key.
        filename: The caller's filename; its extension picks the ingestor.
        tier: The declared tier.
        timestamp: The caller's upload time, echoed only.
        if_exists: ``replace`` or ``refuse`` (#2308), honoured when it runs.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    consumer: str
    ceiling: str
    external_id: str
    filename: str
    tier: str
    timestamp: str | None
    if_exists: str


class StagedUpload(StagedUploadFields):
    """One staged upload: its fields, its job and its place in the order.

    Attributes:
        job_id: The durable job that reports its outcome.
        seq: Its place in the order; one past the highest pending item's.
        size: Its decoded size, counted against the byte cap.
    """

    job_id: str
    seq: int
    size: int


def _directory(vault: Path) -> Path:
    """Return the staging directory beneath *vault*."""
    return vault / STAGED_UPLOADS_RELDIR


def _bytes_path(vault: Path, job_id: str) -> Path:
    """Return the bytes file of *job_id*."""
    return _directory(vault) / f"{job_id}{_BYTES_SUFFIX}"


def _record_path(vault: Path, job_id: str) -> Path:
    """Return the record file of *job_id*."""
    return _directory(vault) / f"{job_id}{_RECORD_SUFFIX}"


def _read_record(path: Path) -> StagedUpload | None:
    """Read one record, or ``None`` when it is gone or unreadable."""
    try:
        return StagedUpload.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError):
        return None


def staged_uploads(vault: Path) -> list[StagedUpload]:
    """Return every pending item, oldest first.

    Read without the staging lock: a record is replaced atomically, so it is
    read whole or not at all, and one removed mid-read is simply absent.

    Args:
        vault: The vault root.

    Returns:
        The items, in :attr:`StagedUpload.seq` order.
    """
    directory = _directory(vault)
    if not directory.is_dir():
        return []
    items = (_read_record(path) for path in directory.glob(f"*{_RECORD_SUFFIX}"))
    return sorted((item for item in items if item is not None), key=attrgetter("seq"))


def _admissible(pending: list[StagedUpload], size: int) -> bool:
    """Whether one more item of *size* bytes fits under both caps."""
    if len(pending) >= MAX_STAGED_UPLOADS:
        return False
    return sum(item.size for item in pending) + size <= MAX_STAGED_UPLOAD_BYTES


def stage_upload(
    vault: Path,
    fields: StagedUploadFields,
    raw: bytes,
    create_job: Callable[[], str],
) -> StagedUpload | None:
    """Keep *raw* for a later ingest, if it fits under both caps.

    Args:
        vault: The vault root.
        fields: The request's fields.
        raw: The decoded document bytes.
        create_job: Called once, under the staging lock and only when the
            item fits, to create the durable job and return its id; so a
            refused item leaves no job behind.

    Returns:
        The staged item, or ``None`` when a cap refused it.
    """
    with vault_lock(vault / _STAGING_LOCK_RELPATH):
        pending = staged_uploads(vault)
        if not _admissible(pending, len(raw)):
            return None
        seq = max((item.seq for item in pending), default=0) + 1
        staged = StagedUpload(
            **fields.model_dump(), job_id=create_job(), seq=seq, size=len(raw)
        )
        _directory(vault).mkdir(parents=True, exist_ok=True)
        create_exclusive(_bytes_path(vault, staged.job_id), raw)
        atomic_write_text(_record_path(vault, staged.job_id), staged.model_dump_json())
    return staged


def staged_bytes(vault: Path, item: StagedUpload) -> bytes | None:
    """Return *item*'s bytes, or ``None`` when they are gone.

    Args:
        vault: The vault root.
        item: The staged item.

    Returns:
        The decoded document bytes, or ``None``.
    """
    try:
        return _bytes_path(vault, item.job_id).read_bytes()
    except OSError:
        return None


def pending_before(vault: Path, external_id: str, seq: int | None) -> bool:
    """Whether an upload of *external_id* older than *seq* is still waiting.

    Args:
        vault: The vault root.
        external_id: The id about to be written.
        seq: The writer's own place in the order, when it is a staged item
            being run; ``None`` for any other writer, which is newer than
            every pending item.

    Returns:
        ``True`` when the write must wait, because it would land before an
        earlier upload of the same id and be overwritten by it.
    """
    return any(
        item.external_id == external_id and (seq is None or item.seq < seq)
        for item in staged_uploads(vault)
    )


def discard_staged(vault: Path, job_id: str) -> None:
    """Remove one item's record and bytes; removing a missing item is a no-op.

    The record goes first, so an item is never listed without its bytes.

    Args:
        vault: The vault root.
        job_id: The item's job id.
    """
    for path in (_record_path(vault, job_id), _bytes_path(vault, job_id)):
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def sweep_staged(vault: Path, *, keep: Callable[[str], bool]) -> None:
    """Remove every item whose job id *keep* rejects, and every stray file.

    Run once when the vault starts, after the jobs it will run have been
    re-queued: anything else in the store belongs to a job that ended, was
    given up, or was never created, and its bytes must not stay on disk.
    Held under the staging lock, so an upload staged meanwhile is either
    complete, with its job, when *keep* is asked about it, or not yet there.

    Args:
        vault: The vault root.
        keep: Whether a job id is still to be run; asked once per file.
    """
    directory = _directory(vault)
    if not directory.is_dir():
        return
    with vault_lock(vault / _STAGING_LOCK_RELPATH):
        for path in directory.iterdir():
            if not keep(path.stem):
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
