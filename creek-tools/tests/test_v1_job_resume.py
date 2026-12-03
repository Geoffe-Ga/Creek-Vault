"""A ``/v1`` job cut off by a restart resumes when the vault next starts (#2203).

Before #2203 the record of a job whose process died stayed ``running`` on
disk, and the first poll after the restart rewrote it ``failed`` with a
code-less ``worker_lost``. The caller read that as a lost job and submitted a
whole-corpus pass from zero. The work itself was already resumable —
classification skips what it stamped, the embeddings pass restarts from its
checkpoint — only the job record was not.

A process that died leaves exactly what these tests write by hand: a record
``running`` (or ``queued``) under a worker id no live process holds, and the
fragments it had already stamped. ``tests/test_v1_job_resume_kill.py`` does
the same with a real ``SIGKILL``.

Every wait synchronises on the app's own tasks, reached through the test
client's portal: the start-up resume, then the job tasks it registered. No
test sleeps to let work happen.
"""

from __future__ import annotations

import json
import logging
from threading import Event
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import PropertyMock, patch

import frontmatter
import pytest

from creek.classify.classify_engine import LLMClassifier
from creek.classify.llm import LLMClassificationResult
from creek.classify.llm.consent import MANAGED_VAULT_ENV
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek_mcp.api.models import JobFailureCode, JobState
from creek_mcp.httpapi import jobs as jobs_module
from creek_mcp.httpapi import pipeline as pipeline_module
from creek_mcp.httpapi.jobs import (
    MAX_JOB_RESUMES,
    RESUME_LIMIT_REACHED,
    WORKER_LOST,
    JobKind,
    StoredJob,
    create_job,
    recent_pipeline_jobs,
    requeue_unfinished,
    status_for,
)
from creek_mcp.tier_ceiling import TierCeiling
from tests.helpers import write_fragment_file
from tests.v1_api_support import (
    CONSUMER,
    JOB_TEMPLATE,
    OTHER_CONSUMER,
    PIPELINE_STATUS_PATH,
    client,
    headers,
    runtime_of,
    seed_vault,
    settle_jobs,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from starlette.testclient import TestClient


_DEAD_WORKER: Final[str] = "a-worker-that-died-with-its-process"
"""The worker id a killed process left on its records."""

_INTERRUPTED_MINOR: Final[str] = "0.56"
"""The first minor that publishes ``failure_code: "interrupted"``."""

_PRE_INTERRUPTED_MINOR: Final[str] = "0.55"
"""The last minor whose closed vocabulary has no ``interrupted``."""

_FRAGMENTS: Final[int] = 5
"""Fragments in the classification corpus."""

_STAMPED_BEFORE_THE_KILL: Final[int] = 2
"""How many of them the killed job had already classified."""


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded, empty vault.

    Args:
        tmp_path: pytest's per-test directory.

    Returns:
        The vault root.
    """
    return seed_vault(tmp_path / "vault")


@pytest.fixture(name="model_calls")
def _model_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Stand in for a reachable model and record which fragments it judged.

    Args:
        monkeypatch: Installs the stand-in classify call.

    Yields:
        The judged fragment ids, in call order.
    """
    judged: list[str] = []

    def _judge(
        _self: LLMClassifier, fragment: Fragment, content: str = ""
    ) -> LLMClassificationResult:
        del content
        judged.append(fragment.id)
        return LLMClassificationResult(fragment=fragment, reasoning="")

    monkeypatch.setattr(LLMClassifier, "classify_with_reasoning", _judge)
    with patch.object(
        LLMClassifier, "available", new_callable=PropertyMock, return_value=True
    ):
        yield judged


def _fragment(vault: Path, index: int, *, stamped: bool) -> str:
    """Write one fragment, stamped ``llm`` when a killed job had reached it.

    Args:
        vault: The vault root.
        index: Distinguishes the fragment.
        stamped: Whether to stamp ``classification_method: llm``.

    Returns:
        The fragment id.
    """
    fragment = Fragment(
        id=f"frag-resume{index:04d}",
        title=f"note {index}",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    write_fragment_file(
        vault=vault,
        fragment=fragment,
        body="an ordinary afternoon",
        method="llm" if stamped else None,
    )
    return fragment.id


def _orphan(
    vault: Path,
    *,
    kind: JobKind = "classification",
    method: str = "llm",
    consumer: str = CONSUMER,
    state: JobState = JobState.RUNNING,
    resumes: int = 0,
) -> StoredJob:
    """Leave one job record exactly as a killed process leaves it.

    Args:
        vault: The vault root.
        kind: The job kind.
        method: The job method.
        consumer: Who admitted it.
        state: ``running`` (it was claimed) or ``queued`` (it was not).
        resumes: How many restarts had already re-queued it.

    Returns:
        The record as written.
    """
    created = create_job(
        vault,
        consumer=consumer,
        kind=kind,
        method=method,
        retier=False,
        ceiling=TierCeiling.PERSONAL.value,
        worker_id=_DEAD_WORKER,
    )
    record = created.model_copy(update={"state": state, "resumes": resumes})
    _record_path(vault, record.job_id).write_text(
        record.model_dump_json(), encoding="utf-8"
    )
    return record


def _record_path(vault: Path, job_id: str) -> Path:
    """Return the on-disk path of *job_id*'s record."""
    return vault / "00-Creek-Meta" / "State" / "jobs" / f"{job_id}.json"


def _stored(vault: Path, job_id: str) -> dict[str, Any]:
    """Return *job_id*'s raw record, read as bytes rather than through the store."""
    loaded: dict[str, Any] = json.loads(
        _record_path(vault, job_id).read_text(encoding="utf-8")
    )
    return loaded


def _poll(api: TestClient, job_id: str, minor: str | None = None) -> dict[str, Any]:
    """Return the ``/v1/jobs`` body of *job_id*."""
    kwargs = {} if minor is None else {"minor": minor}
    response = api.get(JOB_TEMPLATE.format(job_id=job_id), headers=headers(**kwargs))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# --------------------------------------------------------------------------- #
# The store: what a start re-queues
# --------------------------------------------------------------------------- #


def test_requeue_restamps_unfinished_v1_jobs_in_admission_order(vault: Path) -> None:
    """A dead worker's unfinished ``/v1`` records are queued again, oldest first."""
    first = _orphan(vault, state=JobState.RUNNING)
    second = _orphan(vault, kind="link", method="eddies", state=JobState.QUEUED)
    third = _orphan(vault, kind="voice", method="voice", consumer=OTHER_CONSUMER)

    requeued = requeue_unfinished(vault, "the-new-worker")

    assert [r.job_id for r in requeued] == [
        first.job_id,
        second.job_id,
        third.job_id,
    ]
    for record in requeued:
        stored = _stored(vault, record.job_id)
        assert stored["state"] == JobState.QUEUED.value
        assert stored["worker_id"] == "the-new-worker"
        assert stored["resumes"] == 1


def test_requeue_leaves_finished_composition_and_own_records_alone(
    vault: Path,
) -> None:
    """Only a dead worker's unfinished ``/v1`` record is touched."""
    done = _orphan(vault, state=JobState.SUCCEEDED)
    draft = _orphan(vault, kind="draft", method="draft")
    mine = create_job(
        vault,
        consumer=CONSUMER,
        kind="classification",
        method="llm",
        retier=False,
        ceiling=TierCeiling.PERSONAL.value,
        worker_id="the-new-worker",
    )
    before = {
        r.job_id: _record_path(vault, r.job_id).read_bytes()
        for r in (done, draft, mine)
    }

    assert requeue_unfinished(vault, "the-new-worker") == []

    after = {
        r.job_id: _record_path(vault, r.job_id).read_bytes()
        for r in (done, draft, mine)
    }
    assert after == before


def test_a_record_written_before_admission_times_orders_by_its_file(
    vault: Path,
) -> None:
    """A legacy record has no ``admitted_ns``; its file's mtime orders it."""
    legacy = _orphan(vault)
    raw = _stored(vault, legacy.job_id)
    del raw["admitted_ns"]
    del raw["resumes"]
    _record_path(vault, legacy.job_id).write_text(json.dumps(raw), encoding="utf-8")

    [requeued] = requeue_unfinished(vault, "the-new-worker")

    assert requeued.job_id == legacy.job_id
    assert requeued.resumes == 1


def test_a_job_resumed_past_the_bound_fails_interrupted(vault: Path) -> None:
    """The resume after the last allowed one gives the job up, with a code."""
    exhausted = _orphan(vault, resumes=MAX_JOB_RESUMES)
    last_allowed = _orphan(vault, resumes=MAX_JOB_RESUMES - 1)

    requeued = requeue_unfinished(vault, "the-new-worker")

    assert [r.job_id for r in requeued] == [last_allowed.job_id]
    assert requeued[0].resumes == MAX_JOB_RESUMES
    stored = _stored(vault, exhausted.job_id)
    assert stored["state"] == JobState.FAILED.value
    assert stored["failure_code"] == JobFailureCode.INTERRUPTED.value
    assert stored["failure_reason"] == RESUME_LIMIT_REACHED
    assert stored["worker_id"] == _DEAD_WORKER


def test_a_record_that_finished_after_the_scan_is_not_requeued(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write decision is re-read under the job lock, not taken from the scan."""
    record = _orphan(vault)
    stale = [record]
    finished = record.model_copy(update={"state": JobState.SUCCEEDED})
    _record_path(vault, record.job_id).write_text(
        finished.model_dump_json(), encoding="utf-8"
    )
    monkeypatch.setattr(jobs_module, "_unfinished_v1_records", lambda *_a: stale)

    assert requeue_unfinished(vault, "the-new-worker") == []
    assert _stored(vault, record.job_id)["state"] == JobState.SUCCEEDED.value


def test_a_poll_while_the_resume_is_pending_reads_queued_and_writes_nothing(
    vault: Path,
) -> None:
    """Before the resume claims the record, it is waiting, not lost."""
    record = _orphan(vault, state=JobState.RUNNING)
    before = _record_path(vault, record.job_id).read_bytes()

    status = status_for(
        vault,
        record.job_id,
        consumer=CONSUMER,
        worker_id="the-new-worker",
        active_job_ids=frozenset(),
        resume_pending=True,
    )
    [summary] = recent_pipeline_jobs(
        vault,
        consumer=CONSUMER,
        worker_id="the-new-worker",
        active_job_ids=frozenset(),
        limit=5,
        resume_pending=True,
    )

    assert status is not None
    assert status.state is JobState.QUEUED
    assert status.failure_code is None
    assert summary.state is JobState.QUEUED
    assert _record_path(vault, record.job_id).read_bytes() == before


def test_a_finished_record_reads_as_itself_while_the_resume_is_pending(
    vault: Path,
) -> None:
    """Pending resume changes only what is unfinished."""
    record = _orphan(vault, state=JobState.SUCCEEDED)

    status = status_for(
        vault,
        record.job_id,
        consumer=CONSUMER,
        worker_id="the-new-worker",
        active_job_ids=frozenset(),
        resume_pending=True,
    )

    assert status is not None
    assert status.state is JobState.SUCCEEDED


# --------------------------------------------------------------------------- #
# The app: what a start does with them
# --------------------------------------------------------------------------- #


def test_a_restarted_vault_finishes_a_classification_from_where_it_stopped(
    vault: Path, model_calls: list[str]
) -> None:
    """The issue's example: the new process continues at the next fragment."""
    stamped = {
        _fragment(vault, i, stamped=True) for i in range(_STAMPED_BEFORE_THE_KILL)
    }
    rest = {
        _fragment(vault, i, stamped=False)
        for i in range(_STAMPED_BEFORE_THE_KILL, _FRAGMENTS)
    }
    record = _orphan(vault)

    with client(vault_path=vault) as api:
        settle_jobs(api)
        body = _poll(api, record.job_id)

    assert body["state"] == JobState.SUCCEEDED.value, body
    assert set(model_calls) == rest
    assert not stamped & set(model_calls)
    assert body["result"]["classified"] == len(rest)
    assert body["result"]["preserved_llm"] == len(stamped)
    assert _stored(vault, record.job_id)["resumes"] == 1


def test_a_poll_before_the_resume_claims_the_record_reports_queued(
    vault: Path, model_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held at the start of the resume, a poll says ``queued``, never ``failed``."""
    _fragment(vault, 0, stamped=False)
    record = _orphan(vault)
    before = _record_path(vault, record.job_id).read_bytes()
    release = Event()
    requeue = pipeline_module.requeue_unfinished

    def _held(vault_path: Path, worker_id: str) -> list[StoredJob]:
        assert release.wait(timeout=10.0)
        return requeue(vault_path, worker_id)

    monkeypatch.setattr(pipeline_module, "requeue_unfinished", _held)
    with client(vault_path=vault) as api:
        waiting = _poll(api, record.job_id)
        listed = api.get(PIPELINE_STATUS_PATH, headers=headers(ceiling="personal"))
        unwritten = _record_path(vault, record.job_id).read_bytes()
        release.set()
        settle_jobs(api)
        finished = _poll(api, record.job_id)

    assert waiting["state"] == JobState.QUEUED.value
    assert waiting["failure_code"] is None
    assert [(j["job_id"], j["state"]) for j in listed.json()["jobs"]] == [
        (record.job_id, JobState.QUEUED.value)
    ]
    assert unwritten == before
    assert finished["state"] == JobState.SUCCEEDED.value
    assert model_calls == ["frag-resume0000"]


def test_one_consumers_jobs_resume_one_at_a_time_in_admission_order(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most one active pass per consumer, the oldest first."""
    older = _orphan(vault, kind="link", method="embeddings")
    newer = _orphan(vault, kind="link", method="eddies", state=JobState.QUEUED)
    ran: list[str] = []
    first_running, release = Event(), Event()

    def _link(**kwargs: Any) -> dict[str, Any]:
        ran.append(kwargs["method"])
        if kwargs["method"] == "embeddings":
            first_running.set()
            assert release.wait(timeout=10.0)
        return {
            "status": "ok",
            "tier_ceiling": kwargs["privacy_tier_ceiling"].value,
            "method": kwargs["method"],
            "fragment_count": 0,
            "link_count": 0,
            "largest_cluster_fragments": 0,
            "clusters_split": 0,
            "oversized_discarded": 0,
        }

    monkeypatch.setattr(pipeline_module, "link_tool", _link)
    with client(vault_path=vault) as api:
        assert first_running.wait(timeout=10.0)
        second_while_first_runs = _poll(api, newer.job_id)
        runtime = runtime_of(api)
        one_slot = (runtime.busy(CONSUMER), dict(runtime.active_job_by_consumer))
        release.set()
        settle_jobs(api)
        older_body = _poll(api, older.job_id)
        newer_body = _poll(api, newer.job_id)

    assert ran == ["embeddings", "eddies"]
    assert second_while_first_runs["state"] == JobState.QUEUED.value
    assert one_slot == (True, {CONSUMER: older.job_id})
    assert older_body["state"] == JobState.SUCCEEDED.value, older_body
    assert newer_body["state"] == JobState.SUCCEEDED.value, newer_body


def test_a_keyed_job_resumed_without_its_key_fails_with_a_named_code(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key was never persisted (ADR-0015); keyless, the pass has no route."""
    monkeypatch.setenv(MANAGED_VAULT_ENV, "1")
    _fragment(vault, 0, stamped=False)
    record = _orphan(vault)

    with client(vault_path=vault) as api:
        settle_jobs(api)
        body = _poll(api, record.job_id)

    assert body["state"] == JobState.FAILED.value
    assert body["failure_code"] == JobFailureCode.INFERENCE_UNAVAILABLE.value
    assert _stored(vault, record.job_id)["failure_reason"] != WORKER_LOST


def test_a_job_past_the_resume_bound_reads_interrupted_from_its_minor(
    vault: Path,
) -> None:
    """``interrupted`` is served from 0.56; an earlier caller is served ``null``."""
    record = _orphan(vault, resumes=MAX_JOB_RESUMES)

    with client(vault_path=vault) as api:
        settle_jobs(api)
        current = _poll(api, record.job_id, minor=_INTERRUPTED_MINOR)
        earlier = _poll(api, record.job_id, minor=_PRE_INTERRUPTED_MINOR)

    assert current["state"] == JobState.FAILED.value
    assert current["failure_code"] == JobFailureCode.INTERRUPTED.value
    assert earlier["state"] == JobState.FAILED.value
    assert earlier["failure_code"] is None


def test_an_unresolvable_vault_resumes_nothing_and_stops_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no vault to read, the start leaves nothing pending behind it."""
    monkeypatch.setattr(pipeline_module, "resolve_vault", lambda _configured: None)
    with client(vault_path=tmp_path / "absent") as api:
        settle_jobs(api)
        runtime = runtime_of(api)
        assert runtime.resume_pending is False
        assert runtime.tasks == set()


def test_a_failed_resume_is_logged_and_its_orphans_are_lost_as_before(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A scan that cannot run is the old rule again, not a stuck ``queued``."""
    record = _orphan(vault)

    def _unreadable(*_args: object) -> list[StoredJob]:
        raise PermissionError

    monkeypatch.setattr(pipeline_module, "requeue_unfinished", _unreadable)
    with caplog.at_level(logging.ERROR), client(vault_path=vault) as api:
        settle_jobs(api)
        body = _poll(api, record.job_id)

    assert body["state"] == JobState.FAILED.value
    assert _stored(vault, record.job_id)["failure_reason"] == WORKER_LOST
    assert any("resume" in r.getMessage() for r in caplog.records)


def test_a_stamped_fragment_keeps_its_stamp_across_the_resume(
    vault: Path, model_calls: list[str]
) -> None:
    """The fragments the killed job reached are read, never rewritten by the model."""
    stamped_id = _fragment(vault, 0, stamped=True)
    path = vault / "01-Fragments" / "Notes" / f"{stamped_id}.md"
    record = _orphan(vault)

    with client(vault_path=vault) as api:
        settle_jobs(api)
        _poll(api, record.job_id)

    assert model_calls == []
    assert frontmatter.load(str(path)).metadata["classification_method"] == "llm"
