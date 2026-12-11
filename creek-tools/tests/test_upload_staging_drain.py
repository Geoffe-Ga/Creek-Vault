"""The staged-upload drain, one item at a time (#2129).

The route-level tests in ``test_v1_api_upload_staged`` cover the paths a
held-then-released lock reaches. These drive
:func:`~creek_mcp.httpapi.upload_staging.run_staged_upload` and
:func:`~creek_mcp.httpapi.upload_staging.drain_staged_uploads` directly, for
the paths a test cannot reach through the route without waiting out the
lock's 10 s bound: a lock still busy when the attempt gives up, a job no
longer this worker's, bytes gone from disk, a fault inside the tool, and an
upload staged while the drain was deciding to stop.
"""

from __future__ import annotations

import asyncio
import json
from functools import partial
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

import pytest

from creek._fslock import vault_lock
from creek.ingest.staged_uploads import (
    STAGED_UPLOADS_RELDIR,
    StagedUpload,
    StagedUploadFields,
    staged_uploads,
)
from creek.vault.mutations import hold_content_mutation
from creek_mcp.api.models import ErrorCode, JobFailureCode, JobState
from creek_mcp.httpapi import upload_staging as staging_module
from creek_mcp.httpapi.job_runtime import JobRuntime
from creek_mcp.httpapi.jobs import runs_here
from creek_mcp.httpapi.upload import projected_upload
from creek_mcp.httpapi.upload_staging import (
    drain_staged_uploads,
    run_staged_upload,
    stage,
)
from creek_mcp.staged_names import safe_stem

if TYPE_CHECKING:
    from pathlib import Path

_WORKER: Final[str] = "this-worker"
_BODY: Final[bytes] = b"# Ridge\n\nsynthetic-drain-body-2129\n"
_SHORT_LOCK_WAIT_SECONDS: Final[float] = 0.05


def _vault(tmp_path: Path) -> Path:
    """Create the minimum vault layout the writer, ledger and audit need."""
    for sub in ("00-Creek-Meta/State", "00-Creek-Meta/audit", "01-Fragments"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _stage(vault: Path, worker_id: str = _WORKER) -> StagedUpload:
    """Stage one upload with a queued job stamped *worker_id*."""
    staged = stage(
        vault,
        StagedUploadFields(
            consumer="adepthood",
            ceiling="open",
            external_id="adepthood:doc:drain",
            filename="ridge.md",
            tier="open",
            timestamp=None,
            if_exists="replace",
            source_stem=safe_stem("adepthood:doc:drain"),
        ),
        _BODY,
        job_id=str(uuid4()),
        worker_id=worker_id,
    )
    assert staged is not None
    return staged


def _record(vault: Path, job_id: str) -> dict[str, Any]:
    """Return the job's private record as stored."""
    path = vault / "00-Creek-Meta" / "State" / "jobs" / f"{job_id}.json"
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _run(vault: Path, item: StagedUpload, **kwargs: Any) -> bool:
    """Run *item* once as this worker, projecting as the route does."""
    arguments: dict[str, Any] = {"claimed": False, "project": projected_upload}
    arguments.update(kwargs)
    return run_staged_upload(vault, item, _WORKER, **arguments)


def test_a_busy_attempt_keeps_the_item_for_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``False``, the job left running and the item still staged."""
    vault = _vault(tmp_path)
    item = _stage(vault)
    monkeypatch.setattr(
        "creek_mcp.tools.upload.vault_lock",
        partial(vault_lock, timeout=_SHORT_LOCK_WAIT_SECONDS),
    )

    with hold_content_mutation(vault):
        assert not _run(vault, item)

    assert staged_uploads(vault) == [item]
    assert _record(vault, item.job_id)["state"] == JobState.RUNNING.value
    assert _run(vault, item, claimed=True)
    assert _record(vault, item.job_id)["state"] == JobState.SUCCEEDED.value
    assert staged_uploads(vault) == []


def test_an_item_whose_job_is_not_this_workers_is_dropped(tmp_path: Path) -> None:
    """Nothing will report it, so its bytes are removed and the job is untouched."""
    vault = _vault(tmp_path)
    item = _stage(vault, worker_id="another-worker")

    assert _run(vault, item)

    assert staged_uploads(vault) == []
    assert not any((vault / STAGED_UPLOADS_RELDIR).iterdir())
    assert _record(vault, item.job_id)["state"] == JobState.QUEUED.value


def test_missing_bytes_fail_the_job_without_a_code(tmp_path: Path) -> None:
    """A server fault: ``failed``, ``failure_code`` null, the item removed."""
    vault = _vault(tmp_path)
    item = _stage(vault)
    (vault / STAGED_UPLOADS_RELDIR / f"{item.job_id}.bin").unlink()

    assert _run(vault, item)

    record = _record(vault, item.job_id)
    assert record["state"] == JobState.FAILED.value
    assert record["failure_code"] is None
    assert staged_uploads(vault) == []


def test_a_fault_in_the_tool_fails_the_job_by_type_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record keeps the exception's type, never its message."""
    vault = _vault(tmp_path)
    item = _stage(vault)

    def _explodes(**_kwargs: object) -> dict[str, Any]:
        msg = "synthetic-fault-detail-2129"
        raise RuntimeError(msg)

    monkeypatch.setattr(staging_module, "upload_tool", _explodes)

    assert _run(vault, item)

    record = _record(vault, item.job_id)
    assert record["state"] == JobState.FAILED.value
    assert record["failure_reason"] == "exception: RuntimeError"
    assert "synthetic-fault-detail-2129" not in json.dumps(record)
    assert staged_uploads(vault) == []


def test_a_server_fault_refusal_publishes_no_code(tmp_path: Path) -> None:
    """Only the four caller-actionable refusals become a ``failure_code``."""
    vault = _vault(tmp_path)
    item = _stage(vault)

    assert _run(vault, item, project=lambda _result: ErrorCode.INTERNAL_ERROR)

    record = _record(vault, item.job_id)
    assert record["state"] == JobState.FAILED.value
    assert record["failure_code"] is None
    assert record["failure_reason"] == f"refused: {ErrorCode.INTERNAL_ERROR.value}"


def test_a_refusal_the_caller_can_act_on_publishes_its_code(tmp_path: Path) -> None:
    """The refusal's error code is the job's failure code, by the same name."""
    vault = _vault(tmp_path)
    item = _stage(vault)

    assert _run(vault, item, project=lambda _result: ErrorCode.INVALID_REQUEST)

    assert (
        _record(vault, item.job_id)["failure_code"]
        == JobFailureCode.INVALID_REQUEST.value
    )


def test_the_drain_looks_again_when_an_upload_arrived_while_it_looked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty scan stops the drain only if nothing was staged meanwhile."""
    vault = _vault(tmp_path)
    runtime = JobRuntime()
    scans: list[int] = []

    def _empty_scan(_vault: Path) -> None:
        scans.append(runtime.upload_generation)
        if len(scans) == 1:
            runtime.upload_generation += 1

    monkeypatch.setattr(staging_module, "_oldest", _empty_scan)

    asyncio.run(drain_staged_uploads(runtime, vault, projected_upload))

    assert len(scans) == 2


def test_the_drain_runs_every_item_and_releases_each_job(tmp_path: Path) -> None:
    """Each finished item's id leaves the runtime's active set."""
    vault = _vault(tmp_path)
    runtime = JobRuntime()
    item = _stage(vault, worker_id=runtime.worker_id)
    runtime.hold_staged_upload(item.job_id)

    asyncio.run(drain_staged_uploads(runtime, vault, projected_upload))

    assert runtime.active_job_ids == set()
    assert _record(vault, item.job_id)["state"] == JobState.SUCCEEDED.value


def test_the_runtime_starts_one_drain_and_forgets_it_when_done() -> None:
    """A second request while the drain runs starts nothing; a done one is replaced."""
    runtime = JobRuntime()
    started: list[int] = []

    async def _drain() -> None:
        started.append(len(started))
        await asyncio.sleep(0)

    async def _scenario() -> None:
        runtime.ensure_upload_drain(_drain)
        runtime.ensure_upload_drain(_drain)
        assert runtime.upload_generation == 2
        first = runtime.upload_drain
        assert first is not None
        await first
        await asyncio.sleep(0)
        assert runtime.upload_drain is None
        assert runtime.quiescent
        runtime.ensure_upload_drain(_drain)
        second = runtime.upload_drain
        assert second is not None
        await second

    asyncio.run(_scenario())

    assert started == [0, 1]
    assert runtime.finished >= 1


def test_the_start_sweep_keeps_what_this_worker_staged(tmp_path: Path) -> None:
    """An upload this process staged before the start-up sweep ran is kept.

    The requeue skips it as already this worker's, so the sweep cannot decide
    by "was re-queued" alone: it keeps any item whose job is unfinished here.
    """
    vault = _vault(tmp_path)
    mine = _stage(vault, worker_id=_WORKER)
    finished = _stage(vault, worker_id=_WORKER)
    finished_record = _record(vault, finished.job_id)
    finished_record["state"] = JobState.SUCCEEDED.value
    (vault / "00-Creek-Meta" / "State" / "jobs" / f"{finished.job_id}.json").write_text(
        json.dumps(finished_record), encoding="utf-8"
    )

    requeued = staging_module._requeued_upload_ids(vault, _WORKER)

    assert requeued == frozenset()
    assert staged_uploads(vault) == [mine]


@pytest.mark.parametrize(
    "job_id",
    ["not-a-uuid", str(uuid4()).upper()],
    ids=["unparseable", "non-canonical"],
)
def test_runs_here_refuses_an_id_that_is_not_a_canonical_uuid(
    tmp_path: Path, job_id: str
) -> None:
    """A file name in the store never becomes a path into the job directory."""
    assert not runs_here(_vault(tmp_path), job_id, _WORKER)
