"""The journal revision record: admission, durability, and fail-closed reads (#2233).

The HTTP vertical in ``tests/test_v1_api_journal_revisions.py`` proves the
ordering end to end; this module pins the record itself and the tool seam a
local caller reaches without the adapter.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from creek_mcp.api.models import ErrorCode
from creek_mcp.httpapi.journal import journal_refusal_code
from creek_mcp.journal_revisions import (
    JOURNAL_REVISIONS_RELDIR,
    RevisionRecordError,
    RevisionState,
    read_revision_state,
    record_applied,
    record_tombstone,
    revision_record_path,
)
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.journal import (
    REVISION_STATE_UNREADABLE_REASON,
    STALE_REVISION_REASON,
    journal_ingest_tool,
)
from tests.v1_api_support import seed_vault

if TYPE_CHECKING:
    from pathlib import Path


def test_the_empty_state_admits_every_revision() -> None:
    """No mark yet: any revision is newer than nothing."""
    assert RevisionState().admits(1)


@pytest.mark.parametrize(
    ("state", "revision", "admitted"),
    [
        (RevisionState(applied=3), 3, False),
        (RevisionState(applied=3), 4, True),
        (RevisionState(tombstone=5), 5, False),
        (RevisionState(tombstone=5), 6, True),
        (RevisionState(applied=7, tombstone=5), 6, False),
        (RevisionState(applied=4, tombstone=9), 8, False),
        (RevisionState(applied=4, tombstone=9), 10, True),
    ],
)
def test_admission_is_strictly_above_both_marks(
    state: RevisionState, revision: int, admitted: bool
) -> None:
    """A write must be strictly newer than the last write and the tombstone."""
    assert state.admits(revision) is admitted


def test_the_record_path_is_a_digest_scoped_by_consumer(tmp_path: Path) -> None:
    """Neither input appears in the path; scope and local never collide."""
    scoped = revision_record_path(tmp_path, "adepthood", "entry-1")
    other = revision_record_path(tmp_path, "someone-else", "entry-1")
    local = revision_record_path(tmp_path, None, "entry-1")

    assert scoped.parent == tmp_path / JOURNAL_REVISIONS_RELDIR
    assert len({scoped, other, local}) == 3
    assert "entry-1" not in scoped.name
    assert "adepthood" not in scoped.name


def test_a_missing_record_is_the_empty_state(tmp_path: Path) -> None:
    """Absence is not corruption."""
    path = revision_record_path(tmp_path, "c", "e")
    assert read_revision_state(path) == RevisionState()


def test_marks_round_trip_and_the_tombstone_only_rises(tmp_path: Path) -> None:
    """Applied and tombstone are kept independently; a lower tombstone is ignored."""
    path = revision_record_path(tmp_path, "c", "e")
    record_applied(path, 2)
    record_tombstone(path, 4)
    record_tombstone(path, 3)

    assert read_revision_state(path) == RevisionState(applied=2, tombstone=4)
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "applied": 2,
        "tombstone": 4,
        "version": 1,
    }


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '{"applied": 1, "tombstone": null}',
        '{"applied": 1, "tombstone": null, "version": 2}',
        '{"applied": true, "tombstone": null, "version": 1}',
        '{"applied": -1, "tombstone": null, "version": 1}',
        '{"applied": null, "tombstone": "3", "version": 1}',
    ],
)
def test_an_untrustworthy_record_is_refused_not_read_as_empty(
    tmp_path: Path, text: str
) -> None:
    """Reading a damaged record as absent would drop its tombstone."""
    path = revision_record_path(tmp_path, "c", "e")
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")

    with pytest.raises(RevisionRecordError):
        read_revision_state(path)
    with pytest.raises(RevisionRecordError):
        record_applied(path, 1)


def test_an_unreadable_record_is_refused(tmp_path: Path) -> None:
    """A record that cannot be read at all fails closed too."""
    path = revision_record_path(tmp_path, "c", "e")
    path.mkdir(parents=True)

    with pytest.raises(RevisionRecordError):
        read_revision_state(path)


def test_a_withdrawal_replaces_an_untrustworthy_record(tmp_path: Path) -> None:
    """An erasure is never blocked by a damaged record."""
    path = revision_record_path(tmp_path, "c", "e")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe")

    record_tombstone(path, 6)

    assert read_revision_state(path) == RevisionState(tombstone=6)


def test_the_stale_reason_maps_to_its_own_wire_code() -> None:
    """The tool's stale refusal is published as ``stale_revision``."""
    assert journal_refusal_code(STALE_REVISION_REASON) is ErrorCode.STALE_REVISION


def test_an_unreadable_record_reason_is_a_server_fault() -> None:
    """A damaged record is not a caller error and asserts nothing about the vault."""
    assert (
        journal_refusal_code(REVISION_STATE_UNREADABLE_REASON)
        is ErrorCode.INTERNAL_ERROR
    )


def _ingest(vault: Path, revision: int | None) -> dict[str, object]:
    """Run the tool as a local caller with no storage scope."""
    return journal_ingest_tool(
        vault_path=vault,
        content="a local entry body",
        external_id="local-entry",
        tier="open",
        privacy_tier_ceiling=TierCeiling.OPEN,
        revision=revision,
    )


def test_a_local_caller_is_ordered_in_its_own_scope(tmp_path: Path) -> None:
    """The tool orders a revisioned local caller exactly as a remote one."""
    seed_vault(tmp_path)
    first = _ingest(tmp_path, 2)
    stale = _ingest(tmp_path, 2)
    legacy = _ingest(tmp_path, None)

    assert first["status"] == "ok"
    assert stale["status"] == "refused"
    assert stale["reason"] == STALE_REVISION_REASON
    assert legacy["status"] == "ok"
    path = revision_record_path(tmp_path, None, "local-entry")
    assert read_revision_state(path) == RevisionState(applied=2)


def test_an_unreadable_record_refuses_the_write_with_its_own_reason(
    tmp_path: Path,
) -> None:
    """The tool fails closed, naming the record rather than staleness."""
    seed_vault(tmp_path)
    path = revision_record_path(tmp_path, None, "local-entry")
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="utf-8")

    refused = _ingest(tmp_path, 1)

    assert refused["status"] == "refused"
    assert refused["reason"] == REVISION_STATE_UNREADABLE_REASON
    assert not any((tmp_path / "01-Fragments").rglob("*.md"))
