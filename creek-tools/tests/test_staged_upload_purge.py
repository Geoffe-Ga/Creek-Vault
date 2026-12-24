"""An erased document never comes back from the staged-upload queue (#2129).

An upload staged while the vault was busy is the owner's document waiting to
be written. A right-to-be-forgotten request for that document — ``creek
purge fragment``, the ``creek.purge`` MCP tools, a journal withdrawal, the
whole-vault purge — must therefore reach the queue too: the item and its
bytes are removed, its job ends ``failed`` with the content-free code
``purged``, and a drain that had already read the item before the purge ran
never writes it.

Every test here runs the real purge engine against a real vault, with the
queued copy staged through the same :func:`~creek_mcp.httpapi.upload_staging.stage`
the route uses.
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

import pytest

from creek._fslock import VaultLockTimeoutError, vault_lock
from creek.ingest.staged_uploads import (
    STAGED_UPLOADS_RELDIR,
    STAGING_LOCK_RELPATH,
    StagedUpload,
    StagedUploadFields,
    is_staged,
    pending_before,
    purge_staged,
    staged_uploads,
    was_purged,
)
from creek.purge import PurgeEngine
from creek.purge import engine as engine_module
from creek.purge.engine import VAULT_MARKER_RELPATH, VAULT_PURGE_CONFIRMATION
from creek.purge.meta import JOB_LOCK_RELPATH, sweep_unkept_meta
from creek.vault.mutations import hold_content_mutation
from creek_mcp.api.models import JobFailureCode, JobState
from creek_mcp.httpapi import upload_staging as staging_module
from creek_mcp.httpapi.job_runtime import JobRuntime
from creek_mcp.httpapi.upload import projected_upload
from creek_mcp.httpapi.upload_staging import (
    PURGED_FAILURE_REASON,
    drain_staged_uploads,
    run_staged_upload,
    stage,
)
from creek_mcp.staged_names import safe_stem
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.upload import upload_tool
from tests.v1_api_support import seed_vault

if TYPE_CHECKING:
    from pathlib import Path

_ID: Final[str] = "adepthood:doc:erased-2129"
_OTHER_ID: Final[str] = "adepthood:doc:kept-2129"
_LANDED: Final[bytes] = b"# Ridge\n\nsynthetic-landed-copy-2129\n"
_QUEUED: Final[bytes] = b"# Ridge\n\nsynthetic-queued-copy-2129\n"
_QUEUED_MARK: Final[bytes] = b"synthetic-queued-copy-2129"
_THREAD_WAIT_SECONDS: Final[float] = 30.0


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a seeded vault, marked so the purge engine accepts it."""
    root = seed_vault(tmp_path / "vault")
    (root / "01-Fragments").mkdir(parents=True, exist_ok=True)
    root.joinpath(*VAULT_MARKER_RELPATH).write_text("{}\n", encoding="utf-8")
    return root


def _fields(external_id: str) -> StagedUploadFields:
    """Return the request fields of one queued upload of *external_id*."""
    return StagedUploadFields(
        consumer="adepthood",
        ceiling="open",
        external_id=external_id,
        filename="ridge.md",
        tier="open",
        timestamp=None,
        if_exists="replace",
        source_stem=safe_stem(external_id),
    )


def _land(vault: Path, external_id: str = _ID) -> str:
    """Upload *external_id* with the lock free; return the fragment it landed as."""
    result = upload_tool(
        vault_path=vault,
        filename="ridge.md",
        content_base64=base64.b64encode(_LANDED).decode("ascii"),
        external_id=external_id,
        tier="open",
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    assert result["status"] == "ok", result
    fragment_id: str = result["fragment_id"]
    return fragment_id


def _queue(vault: Path, worker_id: str, external_id: str = _ID) -> StagedUpload:
    """Stage a newer copy of *external_id*, as the route does on a busy vault."""
    staged = stage(
        vault,
        _fields(external_id),
        _QUEUED,
        job_id=str(uuid4()),
        worker_id=worker_id,
    )
    assert staged is not None
    return staged


def _record(vault: Path, job_id: str) -> dict[str, Any]:
    """Return the job's private record as stored."""
    path = vault / "00-Creek-Meta" / "State" / "jobs" / f"{job_id}.json"
    record: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return record


def _queue_files(vault: Path) -> list[Path]:
    """Return every file in the staged-upload queue."""
    directory = vault / STAGED_UPLOADS_RELDIR
    return sorted(directory.iterdir()) if directory.is_dir() else []


def _queued_bytes_on_disk(vault: Path) -> bool:
    """Whether the queued copy's content survives anywhere under the vault."""
    return any(
        _QUEUED_MARK in path.read_bytes() for path in vault.rglob("*") if path.is_file()
    )


def _fragment_bodies(vault: Path) -> list[bytes]:
    """Return every fragment file's bytes."""
    return [
        path.read_bytes() for path in sorted((vault / "01-Fragments").rglob("*.md"))
    ]


# -- The store ---------------------------------------------------------------


def test_a_purged_item_is_gone_and_leaves_only_a_content_free_mark(
    vault: Path,
) -> None:
    """The record and bytes go; what stays names the job and nothing else."""
    queued = _queue(vault, "w")
    kept = _queue(vault, "w", _OTHER_ID)

    removed = purge_staged(vault, matches=lambda item: item.external_id == _ID)

    assert removed == [queued.job_id]
    assert staged_uploads(vault) == [kept]
    assert was_purged(vault, queued.job_id)
    assert not was_purged(vault, kept.job_id)
    marks = [path for path in _queue_files(vault) if queued.job_id in path.name]
    assert [path.read_bytes() for path in marks] == [b""]
    assert not is_staged(vault, _ID, queued.seq)
    assert is_staged(vault, _OTHER_ID, kept.seq)
    assert not pending_before(vault, _ID, None)


def test_a_dry_run_names_the_items_and_removes_nothing(vault: Path) -> None:
    """A preview reports exactly what the apply would remove."""
    queued = _queue(vault, "w")
    before = _queue_files(vault)

    previewed = purge_staged(vault, matches=lambda _item: True, dry_run=True)

    assert previewed == [queued.job_id]
    assert _queue_files(vault) == before
    assert not was_purged(vault, queued.job_id)


# -- The purge engine --------------------------------------------------------


def test_purging_a_landed_upload_removes_its_queued_copies(vault: Path) -> None:
    """Erasing a document erases the newer copy still waiting to be written."""
    fragment_id = _land(vault)
    queued = _queue(vault, "w")
    kept = _queue(vault, "w", _OTHER_ID)

    result = PurgeEngine(vault).purge_fragment(fragment_id)

    assert result.outcome_status == "complete"
    assert staged_uploads(vault) == [kept]
    assert was_purged(vault, queued.job_id)
    # The landed copy's staged source and the queued copy.
    assert result.journal_staged_removed == 2
    assert not any(
        _QUEUED_MARK in path.read_bytes()
        for path in _queue_files(vault)
        if kept.job_id not in path.name
    )


def test_a_purge_preview_counts_the_queued_copy_its_apply_removes(
    vault: Path,
) -> None:
    """The dry run's count equals the apply's, and the dry run removes nothing."""
    fragment_id = _land(vault)
    queued = _queue(vault, "w")

    preview = PurgeEngine(vault, dry_run=True).purge_fragment(fragment_id)
    assert staged_uploads(vault) == [queued]
    applied = PurgeEngine(vault).purge_fragment(fragment_id)

    assert preview.journal_staged_removed == applied.journal_staged_removed == 2


def test_a_purge_of_another_document_leaves_the_queue_alone(vault: Path) -> None:
    """Only the erased document's queued copies are touched."""
    fragment_id = _land(vault, _OTHER_ID)
    queued = _queue(vault, "w")

    PurgeEngine(vault).purge_fragment(fragment_id)

    assert staged_uploads(vault) == [queued]


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_vault_purge_sweeps_the_job_records_under_their_own_lock(
    vault: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """No worker can be half-way through a record while the erase removes it.

    A worker ends a job by reading its record and writing it back under the
    job lock. An erase that did not hold that lock could delete the record in
    between, and the write then put it back in a vault erased whole. A dry run
    removes nothing, so it must not make a worker wait either.
    """
    _queue(vault, "worker")
    held: list[bool] = []

    def _sweep(meta_root: Path, **kwargs: Any) -> int:
        """Note whether the job lock is free as the sweep starts, then sweep."""
        try:
            with vault_lock(vault / JOB_LOCK_RELPATH, timeout=0):
                held.append(False)
        except VaultLockTimeoutError:
            held.append(True)
        return sweep_unkept_meta(meta_root, **kwargs)

    monkeypatch.setattr(engine_module, "sweep_unkept_meta", _sweep)
    PurgeEngine(vault, dry_run=dry_run).purge_vault(VAULT_PURGE_CONFIRMATION)

    assert held == [not dry_run]


def test_a_vault_purge_leaves_no_queued_upload_and_keeps_the_staging_lock(
    vault: Path,
) -> None:
    """Account erasure destroys the queue but not the lock file staging holds.

    Deleting a lock path another process may hold lets the next stager lock a
    fresh inode, so two stagers would decide the caps and the order at once.
    """
    _land(vault)
    _queue(vault, "w")
    assert (vault / STAGING_LOCK_RELPATH).exists()

    PurgeEngine(vault).purge_vault(VAULT_PURGE_CONFIRMATION)

    assert staged_uploads(vault) == []
    assert not _queued_bytes_on_disk(vault)
    assert (vault / STAGING_LOCK_RELPATH).exists()


# -- The drain ---------------------------------------------------------------


def test_a_purged_queued_upload_ends_failed_purged_and_never_lands(
    vault: Path,
) -> None:
    """The drain settles the job the purge emptied, and writes nothing."""
    runtime = JobRuntime()
    fragment_id = _land(vault)
    queued = _queue(vault, runtime.worker_id)
    runtime.hold_staged_upload(queued.job_id)
    runtime.note_staged_upload(queued.job_id)

    PurgeEngine(vault).purge_fragment(fragment_id)
    asyncio.run(drain_staged_uploads(runtime, vault, projected_upload))

    record = _record(vault, queued.job_id)
    assert record["state"] == JobState.FAILED.value
    assert record["failure_reason"] == PURGED_FAILURE_REASON
    assert record["failure_code"] == JobFailureCode.PURGED.value
    assert _fragment_bodies(vault) == []
    assert runtime.active_job_ids == set()
    assert _queue_files(vault) == []


def test_a_purge_between_the_settle_and_the_read_still_settles_the_job(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge that lands after the drain looked for vanished items is not missed.

    The drain settles vanished jobs, then reads the oldest item. A purge in
    between empties the store, so the read finds nothing. Before the fix, the
    drain then returned with the job never settled: ``queued`` forever, its
    hold keeping the process from ever going idle. Seen as a flaky
    ``test_a_staged_copy_of_a_purged_document_ends_failed_purged`` under load.
    """
    runtime = JobRuntime()
    fragment_id = _land(vault)
    queued = _queue(vault, runtime.worker_id)
    runtime.hold_staged_upload(queued.job_id)
    runtime.note_staged_upload(queued.job_id)
    real_settle = staging_module._settle_all_vanished
    purged: list[bool] = []

    def _settle_then_purge(
        vault_path: Path, worker_id: str, held: frozenset[str]
    ) -> list[str]:
        """Settle as the drain does, then let the purge land, once.

        Args:
            vault_path: The vault root.
            worker_id: This process's worker id.
            held: The held staged jobs.

        Returns:
            What the real settlement returned.
        """
        settled = real_settle(vault_path, worker_id, held)
        if not purged:
            PurgeEngine(vault_path).purge_fragment(fragment_id)
            purged.append(True)
        return settled

    monkeypatch.setattr(staging_module, "_settle_all_vanished", _settle_then_purge)
    asyncio.run(drain_staged_uploads(runtime, vault, projected_upload))

    record = _record(vault, queued.job_id)
    assert purged == [True]
    assert record["state"] == JobState.FAILED.value
    assert record["failure_code"] == JobFailureCode.PURGED.value
    assert runtime.active_job_ids == set()
    assert _fragment_bodies(vault) == []


def test_a_queued_upload_gone_after_a_vault_purge_frees_its_hold(
    vault: Path,
) -> None:
    """With the job record erased too, the drain still lets go of the job."""
    runtime = JobRuntime()
    _land(vault)
    queued = _queue(vault, runtime.worker_id)
    runtime.hold_staged_upload(queued.job_id)
    runtime.note_staged_upload(queued.job_id)

    PurgeEngine(vault).purge_vault(VAULT_PURGE_CONFIRMATION)
    asyncio.run(drain_staged_uploads(runtime, vault, projected_upload))

    assert runtime.active_job_ids == set()
    assert runtime.quiescent
    assert _fragment_bodies(vault) == []


def test_a_vanished_item_without_a_purge_mark_fails_without_a_code(
    vault: Path,
) -> None:
    """Only an erasure is reported ``purged``; any other loss publishes no code."""
    runtime = JobRuntime()
    queued = _queue(vault, runtime.worker_id)
    runtime.hold_staged_upload(queued.job_id)
    runtime.note_staged_upload(queued.job_id)
    for path in _queue_files(vault):
        path.unlink()

    asyncio.run(drain_staged_uploads(runtime, vault, projected_upload))

    record = _record(vault, queued.job_id)
    assert record["state"] == JobState.FAILED.value
    assert record["failure_code"] is None
    assert runtime.active_job_ids == set()


def test_a_purge_after_the_drain_read_the_item_never_writes_it(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The race: bytes already in memory, purge runs, then the lock frees.

    The purge runs exactly as the CLI and the MCP tools run it, under the
    content-mutation lock. The drain's thread read the item before the purge,
    then waits on that lock; when it gets the lock the item is gone, and the
    write is refused rather than made from the bytes it still holds.
    """
    fragment_id = _land(vault)
    queued = _queue(vault, "w")
    read = threading.Event()
    real_bytes = staging_module.staged_bytes

    def _bytes_then_signal(vault_path: Path, item: StagedUpload) -> bytes | None:
        """Read the item's bytes, then let the test run the purge."""
        raw = real_bytes(vault_path, item)
        read.set()
        return raw

    monkeypatch.setattr(staging_module, "staged_bytes", _bytes_then_signal)
    outcome: list[bool] = []

    def _drain_one() -> None:
        """Run the item as the drain would, recording whether it finished."""
        outcome.append(
            run_staged_upload(
                vault, queued, "w", claimed=False, project=projected_upload
            )
        )

    with hold_content_mutation(vault):
        worker = threading.Thread(target=_drain_one)
        worker.start()
        assert read.wait(timeout=_THREAD_WAIT_SECONDS)
        PurgeEngine(vault).purge_fragment(fragment_id)
    worker.join(timeout=_THREAD_WAIT_SECONDS)

    assert outcome == [True]
    assert _fragment_bodies(vault) == []
    record = _record(vault, queued.job_id)
    assert record["state"] == JobState.FAILED.value
    assert record["failure_code"] == JobFailureCode.PURGED.value
    assert _queue_files(vault) == []
