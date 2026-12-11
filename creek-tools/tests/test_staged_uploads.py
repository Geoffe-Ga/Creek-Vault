"""The staged-upload store: what a busy vault holds for later (#2129).

An upload that arrives while the content-mutation lock is held is kept here,
bytes and all, until the drain ingests it. These tests pin the store's own
rules: admission is capped by count and by bytes, items are ordered by a
sequence that never repeats while an item is pending, a pending upload of one
``external_id`` blocks only writes that are newer than it, and the sweep
removes whatever no live job owns.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from uuid import uuid4

import pytest

from creek.ingest.staged_uploads import (
    MAX_STAGED_UPLOAD_BYTES,
    MAX_STAGED_UPLOADS,
    STAGED_UPLOADS_RELDIR,
    StagedUploadFields,
    discard_staged,
    pending_before,
    stage_upload,
    staged_bytes,
    staged_uploads,
    sweep_staged,
)
from creek_mcp.staged_names import safe_stem

if TYPE_CHECKING:
    from pathlib import Path

_SMALL: Final[bytes] = b"# Synthetic\n\nsynthetic-staged-body\n"
"""A document small enough that the byte cap never decides a test it is in."""


def _fields(external_id: str = "adepthood:doc:2129") -> StagedUploadFields:
    """Return the request fields of one staged upload.

    Args:
        external_id: The idempotency key.

    Returns:
        Fields with the other values fixed.
    """
    return StagedUploadFields(
        consumer="adepthood",
        ceiling="open",
        external_id=external_id,
        filename="ridge-notes.md",
        tier="open",
        timestamp=None,
        if_exists="replace",
        source_stem=safe_stem(external_id),
    )


def _new_id() -> str:
    """Return a fresh job id, as ``create_job`` would."""
    return str(uuid4())


def test_a_staged_upload_keeps_its_bytes_and_fields(tmp_path: Path) -> None:
    """What was staged is what the drain reads back, byte for byte."""
    staged = stage_upload(tmp_path, _fields(), _SMALL, _new_id)

    assert staged is not None
    assert staged_uploads(tmp_path) == [staged]
    assert staged_bytes(tmp_path, staged) == _SMALL
    assert staged.external_id == "adepthood:doc:2129"
    assert staged.if_exists == "replace"


def test_items_are_ordered_by_sequence(tmp_path: Path) -> None:
    """Each item is numbered one past the newest pending one, oldest first."""
    first = stage_upload(tmp_path, _fields("a"), _SMALL, _new_id)
    second = stage_upload(tmp_path, _fields("b"), _SMALL, _new_id)

    assert first is not None
    assert second is not None
    assert second.seq == first.seq + 1
    assert [item.job_id for item in staged_uploads(tmp_path)] == [
        first.job_id,
        second.job_id,
    ]


def test_the_count_cap_refuses_without_creating_a_job(tmp_path: Path) -> None:
    """Past :data:`MAX_STAGED_UPLOADS` nothing is staged and no job id is minted."""
    minted: list[str] = []

    def _mint() -> str:
        minted.append(_new_id())
        return minted[-1]

    for index in range(MAX_STAGED_UPLOADS):
        assert stage_upload(tmp_path, _fields(f"id-{index}"), b"x", _mint) is not None

    assert stage_upload(tmp_path, _fields("one-too-many"), b"x", _mint) is None
    assert len(minted) == MAX_STAGED_UPLOADS
    assert len(staged_uploads(tmp_path)) == MAX_STAGED_UPLOADS


def test_the_byte_cap_refuses_an_upload_that_would_cross_it(tmp_path: Path) -> None:
    """The pending bytes never exceed :data:`MAX_STAGED_UPLOAD_BYTES`."""
    almost = b"x" * (MAX_STAGED_UPLOAD_BYTES - 1)
    assert stage_upload(tmp_path, _fields("big"), almost, _new_id) is not None

    assert stage_upload(tmp_path, _fields("small"), b"xy", _new_id) is None
    assert stage_upload(tmp_path, _fields("tiny"), b"x", _new_id) is not None


def test_a_pending_upload_blocks_only_newer_writes_of_its_id(tmp_path: Path) -> None:
    """A write with no sequence is newer than every pending item; the drain is not."""
    staged = stage_upload(tmp_path, _fields("same"), _SMALL, _new_id)
    assert staged is not None

    assert pending_before(tmp_path, "same", None)
    assert not pending_before(tmp_path, "other", None)
    assert not pending_before(tmp_path, "same", staged.seq)

    later = stage_upload(tmp_path, _fields("same"), _SMALL, _new_id)
    assert later is not None
    assert pending_before(tmp_path, "same", later.seq)


def test_discarding_removes_the_bytes_and_the_record(tmp_path: Path) -> None:
    """A finished item leaves nothing of itself in the store."""
    staged = stage_upload(tmp_path, _fields(), _SMALL, _new_id)
    assert staged is not None

    discard_staged(tmp_path, staged.job_id)

    assert staged_uploads(tmp_path) == []
    assert not any((tmp_path / STAGED_UPLOADS_RELDIR).iterdir())
    discard_staged(tmp_path, staged.job_id)


def test_the_sweep_keeps_only_what_a_live_job_owns(tmp_path: Path) -> None:
    """Items no job will run, and stray bytes with no record, are removed."""
    kept = stage_upload(tmp_path, _fields("kept"), _SMALL, _new_id)
    dropped = stage_upload(tmp_path, _fields("dropped"), _SMALL, _new_id)
    assert kept is not None
    assert dropped is not None
    stray = tmp_path / STAGED_UPLOADS_RELDIR / f"{_new_id()}.bin"
    stray.write_bytes(_SMALL)

    sweep_staged(tmp_path, keep=lambda job_id: job_id == kept.job_id)

    assert staged_uploads(tmp_path) == [kept]
    assert not stray.exists()
    assert sorted(
        path.name for path in (tmp_path / STAGED_UPLOADS_RELDIR).iterdir()
    ) == (sorted([f"{kept.job_id}.bin", f"{kept.job_id}.json"]))


def test_an_unreadable_record_is_not_an_item(tmp_path: Path) -> None:
    """A corrupt record is skipped rather than crashing every upload's check."""
    directory = tmp_path / STAGED_UPLOADS_RELDIR
    directory.mkdir(parents=True)
    (directory / f"{_new_id()}.json").write_text("{not json", encoding="utf-8")

    assert staged_uploads(tmp_path) == []
    assert not pending_before(tmp_path, "anything", None)


def test_an_empty_vault_has_nothing_staged(tmp_path: Path) -> None:
    """Reading the store creates nothing."""
    assert staged_uploads(tmp_path) == []
    sweep_staged(tmp_path, keep=lambda _job_id: False)
    assert not (tmp_path / STAGED_UPLOADS_RELDIR).exists()


def test_missing_bytes_read_as_none(tmp_path: Path) -> None:
    """An item whose bytes are gone is reported, never invented."""
    staged = stage_upload(tmp_path, _fields(), _SMALL, _new_id)
    assert staged is not None
    (tmp_path / STAGED_UPLOADS_RELDIR / f"{staged.job_id}.bin").unlink()

    assert staged_bytes(tmp_path, staged) is None


@pytest.mark.parametrize("cap", [MAX_STAGED_UPLOADS, MAX_STAGED_UPLOAD_BYTES])
def test_the_caps_are_positive(cap: int) -> None:
    """A zero cap would turn staging into a refusal for everyone."""
    assert cap > 0
