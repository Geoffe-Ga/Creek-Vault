"""``POST /v1/uploads`` stages an upload that meets a busy vault (#2129).

From contract 0.59 an upload that arrives while the vault content-mutation
lock is held — a classify or link pass — is answered at once with ``202
{status: "staged", job_id}`` and ingested when the lock frees; the outcome is
read on ``GET /v1/jobs/{job_id}``. These tests hold the real lock exactly as a
pass holds it, through :func:`creek.vault.mutations.hold_content_mutation`,
and drive the real route, drain and ingest.
"""

from __future__ import annotations

import base64
from functools import partial
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

import pytest

from creek._fslock import vault_lock
from creek.ingest import staged_uploads as staged_uploads_module
from creek.ingest.staged_uploads import (
    STAGED_UPLOADS_RELDIR,
    StagedUploadFields,
    staged_uploads,
)
from creek.purge import PurgeEngine
from creek.purge.engine import VAULT_MARKER_RELPATH, VAULT_PURGE_CONFIRMATION
from creek.vault.mutations import hold_content_mutation
from creek_mcp.api.models import (
    ERROR_STATUS,
    UPLOAD_STAGING_SINCE_MINOR,
    ErrorCode,
    JobFailureCode,
    JobState,
    JobStatusResponse,
    JournalAction,
    UploadManifestResponse,
    UploadResponse,
    UploadStagedResponse,
    minor_at_least,
)
from creek_mcp.httpapi.errors import RETRY_AFTER_HEADER
from creek_mcp.httpapi.upload_staging import stage
from creek_mcp.staged_names import safe_stem
from tests.v1_api_support import (
    JOB_TEMPLATE,
    UPLOAD_PATH,
    client,
    envelope,
    headers,
    runtime_of,
    seed_vault,
    settle_jobs,
)

if TYPE_CHECKING:
    from pathlib import Path

    import httpx
    from starlette.testclient import TestClient

HTTP_OK: Final[int] = 200
HTTP_ACCEPTED: Final[int] = 202
_BUSY_STATUS: Final[int] = ERROR_STATUS[ErrorCode.TEMPORARILY_UNAVAILABLE]

_BULK_UPLOADS: Final[int] = 20
"""The #2129 acceptance: twenty sequential uploads during one held lock."""

_PRE_STAGING_MINOR: Final[str] = "0.58"
"""The last minor whose busy upload is refused rather than staged."""

_SHORT_LOCK_WAIT_SECONDS: Final[float] = 0.05
"""A pre-0.59 upload's content-lock wait here, cut from the 10 s default."""

_OLDER: Final[bytes] = b"# Ridge\n\nsynthetic-older-copy-2129\n"
_NEWER: Final[bytes] = b"# Ridge\n\nsynthetic-newer-copy-2129\n"
_ID: Final[str] = "adepthood:doc:2129"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a seeded vault with the scaffold the writer needs."""
    root = seed_vault(tmp_path / "vault")
    (root / "01-Fragments").mkdir(parents=True, exist_ok=True)
    return root


def _body(
    *,
    content: bytes = _OLDER,
    external_id: str = _ID,
    filename: str = "ridge.md",
    tier: str = "open",
    if_exists: str | None = None,
) -> dict[str, Any]:
    """Build an upload body with one field varied at a time."""
    body: dict[str, Any] = {
        "filename": filename,
        "content_base64": base64.b64encode(content).decode("ascii"),
        "external_id": external_id,
        "tier": tier,
    }
    if if_exists is not None:
        body["if_exists"] = if_exists
    return body


def _bulk_body(index: int) -> dict[str, Any]:
    """Return the *index*-th distinct document of a bulk upload."""
    return _body(
        content=f"# Seed {index}\n\nsynthetic-staged-seed-{index}\n".encode(),
        external_id=f"adepthood:doc:staged-{index}",
        filename=f"seed-{index}.md",
    )


def _fragment_bodies(vault: Path) -> list[bytes]:
    """Return every fragment file's bytes."""
    fragments = sorted((vault / "01-Fragments").rglob("*.md"))
    return [path.read_bytes() for path in fragments]


def _staged(response: httpx.Response) -> UploadStagedResponse:
    """Assert *response* is ``202 staged`` and return its body."""
    assert response.status_code == HTTP_ACCEPTED, response.text
    return UploadStagedResponse.model_validate(response.json())


def _job(api: TestClient, job_id: object, **sent: Any) -> JobStatusResponse:
    """Read one job's status over ``GET /v1/jobs/{job_id}``."""
    response = api.get(JOB_TEMPLATE.format(job_id=job_id), headers=headers(**sent))
    assert response.status_code == HTTP_OK, response.text
    return JobStatusResponse.model_validate(response.json())


def test_staging_is_published_at_0_59() -> None:
    """The bump this behaviour rides on, and the minor below it."""
    assert UPLOAD_STAGING_SINCE_MINOR == "0.59"
    assert not minor_at_least(_PRE_STAGING_MINOR, UPLOAD_STAGING_SINCE_MINOR)


def test_twenty_uploads_during_a_held_lock_are_staged_and_all_land(
    vault: Path,
) -> None:
    """Every upload is ``202 staged`` at once, and every one lands after release."""
    with client(vault_path=vault) as api:
        with hold_content_mutation(vault):
            during = [
                _staged(api.post(UPLOAD_PATH, json=_bulk_body(i), headers=headers()))
                for i in range(_BULK_UPLOADS)
            ]
            assert _fragment_bodies(vault) == []
            assert {_job(api, staged.job_id).state for staged in during} <= {
                JobState.QUEUED,
                JobState.RUNNING,
            }
        settle_jobs(api)
        jobs = [_job(api, staged.job_id) for staged in during]

    assert len({staged.job_id for staged in during}) == _BULK_UPLOADS
    assert [staged.external_id for staged in during] == [
        f"adepthood:doc:staged-{i}" for i in range(_BULK_UPLOADS)
    ]
    for job in jobs:
        assert job.state is JobState.SUCCEEDED
        assert isinstance(job.result, UploadResponse)
        assert job.result.action is JournalAction.CREATED
    assert len(_fragment_bodies(vault)) == _BULK_UPLOADS
    assert staged_uploads(vault) == []


def test_a_same_id_race_keeps_the_newest_content(vault: Path) -> None:
    """Two staged copies of one id land in the order they were sent."""
    with client(vault_path=vault) as api:
        with hold_content_mutation(vault):
            older = _staged(
                api.post(UPLOAD_PATH, json=_body(content=_OLDER), headers=headers())
            )
            newer = _staged(
                api.post(UPLOAD_PATH, json=_body(content=_NEWER), headers=headers())
            )
        settle_jobs(api)
        results = [_job(api, older.job_id).result, _job(api, newer.job_id).result]

    [body] = _fragment_bodies(vault)
    assert b"synthetic-newer-copy-2129" in body
    assert [getattr(result, "action", None) for result in results] == [
        JournalAction.CREATED,
        JournalAction.UPDATED,
    ]


def test_a_free_lock_write_waits_behind_an_earlier_staged_copy(vault: Path) -> None:
    """A write sent after a staged copy, with the lock free, is staged behind it.

    Written at once it would land first and be overwritten by the older copy
    when that ran — the race #2129's constraint 2 names. The older copy is
    staged directly in the store, so no drain is running when the newer write
    arrives with the lock free.
    """
    with client(vault_path=vault) as api:
        runtime = runtime_of(api)
        older = stage(
            vault,
            StagedUploadFields(
                consumer="adepthood",
                ceiling="open",
                external_id=_ID,
                filename="ridge.md",
                tier="open",
                timestamp=None,
                if_exists="replace",
                source_stem=safe_stem(_ID),
            ),
            _OLDER,
            job_id=str(uuid4()),
            worker_id=runtime.worker_id,
        )
        assert older is not None
        runtime.hold_staged_upload(older.job_id)

        newer = _staged(
            api.post(UPLOAD_PATH, json=_body(content=_NEWER), headers=headers())
        )
        settle_jobs(api)
        assert _job(api, newer.job_id).state is JobState.SUCCEEDED

    [body] = _fragment_bodies(vault)
    assert b"synthetic-newer-copy-2129" in body


def test_a_caller_below_0_59_is_refused_as_before(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``503`` with ``Retry-After``, nothing staged: the 0.58 answer, unchanged."""
    monkeypatch.setattr(
        "creek_mcp.tools.upload.vault_lock",
        partial(vault_lock, timeout=_SHORT_LOCK_WAIT_SECONDS),
    )
    with client(vault_path=vault) as api, hold_content_mutation(vault):
        response = api.post(
            UPLOAD_PATH, json=_body(), headers=headers(minor=_PRE_STAGING_MINOR)
        )

    assert response.status_code == _BUSY_STATUS
    assert envelope(response)["code"] == ErrorCode.TEMPORARILY_UNAVAILABLE.value
    assert RETRY_AFTER_HEADER in response.headers
    assert not (vault / STAGED_UPLOADS_RELDIR).exists()


def test_past_the_staging_cap_the_upload_is_refused_as_before(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the cap: ``503`` with ``Retry-After``, and no job is created for it."""
    monkeypatch.setattr(staged_uploads_module, "MAX_STAGED_UPLOADS", 1)
    with client(vault_path=vault) as api:
        with hold_content_mutation(vault):
            first = _staged(
                api.post(UPLOAD_PATH, json=_bulk_body(0), headers=headers())
            )
            second = api.post(UPLOAD_PATH, json=_bulk_body(1), headers=headers())
            assert runtime_of(api).active_job_ids == {str(first.job_id)}
        settle_jobs(api)

    assert second.status_code == _BUSY_STATUS
    assert RETRY_AFTER_HEADER in second.headers
    jobs = list((vault / "00-Creek-Meta" / "State" / "jobs").glob("*.json"))
    assert [path.stem for path in jobs] == [str(first.job_id)]


def test_refuse_if_exists_fails_the_job_with_document_exists(vault: Path) -> None:
    """``if_exists: refuse`` is decided when the job runs, and leaves the document."""
    with client(vault_path=vault) as api:
        created = api.post(UPLOAD_PATH, json=_body(), headers=headers())
        assert created.status_code == HTTP_OK, created.text
        with hold_content_mutation(vault):
            staged = _staged(
                api.post(
                    UPLOAD_PATH,
                    json=_body(content=_NEWER, if_exists="refuse"),
                    headers=headers(),
                )
            )
        settle_jobs(api)
        job = _job(api, staged.job_id)
        old_caller = _job(api, staged.job_id, minor=_PRE_STAGING_MINOR)

    assert job.state is JobState.FAILED
    assert job.failure_code is JobFailureCode.DOCUMENT_EXISTS
    assert job.result is None
    assert old_caller.failure_code is None
    [body] = _fragment_bodies(vault)
    assert b"synthetic-older-copy-2129" in body


def test_a_staged_copy_of_a_purged_document_ends_failed_purged(vault: Path) -> None:
    """Erasing a document while a newer copy waits erases that copy too.

    The purge runs as ``creek purge fragment`` runs it, under the same
    content-mutation lock the pass holds; the staged copy never lands, and the
    caller polling its job reads ``purged``.
    """
    with client(vault_path=vault) as api:
        created = api.post(UPLOAD_PATH, json=_body(), headers=headers())
        assert created.status_code == HTTP_OK, created.text
        fragment_id = UploadResponse.model_validate(created.json()).fragment_id
        with hold_content_mutation(vault):
            staged = _staged(
                api.post(UPLOAD_PATH, json=_body(content=_NEWER), headers=headers())
            )
            purged = PurgeEngine(vault).purge_fragment(fragment_id)
        settle_jobs(api)
        job = _job(api, staged.job_id)

    assert purged.outcome_status == "complete"
    assert job.state is JobState.FAILED
    assert job.failure_code is JobFailureCode.PURGED
    assert job.result is None
    assert _fragment_bodies(vault) == []
    assert staged_uploads(vault) == []


def test_a_whole_vault_purge_leaves_the_staged_job_unknown(vault: Path) -> None:
    """Erasing the whole vault erases the job too, so its poll reads as unknown.

    The other half of the choice #2324 records. A one-document purge keeps the
    job's content-free record and answers ``purged`` (the test above); a
    whole-vault purge is an account erasure and keeps no record that the
    upload was ever sent, so the poll is answered exactly as an id this vault
    never issued.
    """
    vault.joinpath(*VAULT_MARKER_RELPATH).write_text("{}\n", encoding="utf-8")
    with client(vault_path=vault) as api:
        with hold_content_mutation(vault):
            staged = _staged(
                api.post(UPLOAD_PATH, json=_body(content=_NEWER), headers=headers())
            )
            purged = PurgeEngine(vault).purge_vault(VAULT_PURGE_CONFIRMATION)
        settle_jobs(api)
        erased, unknown = (
            api.get(JOB_TEMPLATE.format(job_id=job_id), headers=headers())
            for job_id in (staged.job_id, uuid4())
        )

    assert purged.outcome_status == "complete"
    for response in (erased, unknown):
        assert response.status_code == ERROR_STATUS[ErrorCode.UNAVAILABLE]
        assert envelope(response)["code"] == ErrorCode.UNAVAILABLE.value
    assert staged_uploads(vault) == []
    assert _fragment_bodies(vault) == []


def test_an_overwrite_above_the_ceiling_fails_the_job_privacy_refused(
    vault: Path,
) -> None:
    """The #970 gate runs inside the job and refuses an unreadable overwrite."""
    with client(vault_path=vault) as api:
        created = api.post(
            UPLOAD_PATH,
            json=_body(tier="personal"),
            headers=headers(ceiling="personal"),
        )
        assert created.status_code == HTTP_OK, created.text
        with hold_content_mutation(vault):
            staged = _staged(
                api.post(
                    UPLOAD_PATH,
                    json=_body(content=_NEWER),
                    headers=headers(ceiling="open"),
                )
            )
        settle_jobs(api)
        job = _job(api, staged.job_id, ceiling="open")

    assert job.state is JobState.FAILED
    assert job.failure_code is JobFailureCode.PRIVACY_REFUSED
    [body] = _fragment_bodies(vault)
    assert b"synthetic-older-copy-2129" in body


def test_an_unsupported_format_fails_the_job_unsupported_source(vault: Path) -> None:
    """A format refused under the lock ends the job ``unsupported_source``."""
    with client(vault_path=vault) as api:
        with hold_content_mutation(vault):
            staged = _staged(
                api.post(
                    UPLOAD_PATH,
                    json=_body(filename="legacy.doc", content=b"\xd0\xcf\x11\xe0"),
                    headers=headers(),
                )
            )
        settle_jobs(api)
        job = _job(api, staged.job_id)

    assert job.state is JobState.FAILED
    assert job.failure_code is JobFailureCode.UNSUPPORTED_SOURCE
    assert _fragment_bodies(vault) == []


def test_a_gate_before_the_lock_is_still_answered_at_once(vault: Path) -> None:
    """A tier above the ceiling is refused synchronously and never staged."""
    with client(vault_path=vault) as api, hold_content_mutation(vault):
        response = api.post(
            UPLOAD_PATH, json=_body(tier="personal"), headers=headers(ceiling="open")
        )

    assert response.status_code == ERROR_STATUS[ErrorCode.PRIVACY_REFUSED]
    assert not (vault / STAGED_UPLOADS_RELDIR).exists()


def test_a_staged_upload_survives_a_restart(vault: Path) -> None:
    """A dead worker's staged upload is re-queued and ingested at the next start.

    Stray bytes no job owns are removed in the same pass.
    """
    fields = StagedUploadFields(
        consumer="adepthood",
        ceiling="open",
        external_id=_ID,
        filename="ridge.md",
        tier="open",
        timestamp=None,
        if_exists="replace",
        source_stem=safe_stem(_ID),
    )
    orphan = stage(vault, fields, _OLDER, job_id=str(uuid4()), worker_id="dead")
    assert orphan is not None
    stray = vault / STAGED_UPLOADS_RELDIR / f"{uuid4()}.bin"
    stray.write_bytes(_NEWER)

    with client(vault_path=vault) as api:
        settle_jobs(api)
        job = _job(api, orphan.job_id)

    assert job.state is JobState.SUCCEEDED
    assert isinstance(job.result, UploadResponse)
    assert len(_fragment_bodies(vault)) == 1
    assert not (vault / STAGED_UPLOADS_RELDIR).exists() or not any(
        (vault / STAGED_UPLOADS_RELDIR).iterdir()
    )


_SUBSTACK_MANIFEST: Final[bytes] = (
    b"post_id,post_date,is_published,title\n171234567,2024-03-15,true,On Attention\n"
)
"""A Substack ``posts.csv`` manifest naming one post (#2123)."""


def test_a_staged_manifest_reports_the_manifest_body(vault: Path) -> None:
    """The job's result is the ``202`` manifest body the route would have sent."""
    with client(vault_path=vault) as api:
        with hold_content_mutation(vault):
            staged = _staged(
                api.post(
                    UPLOAD_PATH,
                    json=_body(
                        filename="posts.csv",
                        content=_SUBSTACK_MANIFEST,
                        external_id="m:2129",
                    ),
                    headers=headers(),
                )
            )
        settle_jobs(api)
        job = _job(api, staged.job_id)

    assert job.state is JobState.SUCCEEDED
    assert isinstance(job.result, UploadManifestResponse)
    assert job.result.manifest_posts == 1
    assert _fragment_bodies(vault) == []
