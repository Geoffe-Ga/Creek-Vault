"""A staged upload is never overtaken by a newer write of its id (#2129).

Constraint 2 of #2129: a synchronous upload of an ``external_id`` could land
before an earlier staged copy of the same id, and the staged copy would then
overwrite the newer content when it ran. The upload and bundle tools close
that by refusing, as busy and with nothing written, any write that would
overtake an earlier pending copy of its id. These tests drive both tools
against a real vault with items staged directly in the store, so the rule is
tested without a drain running.
"""

from __future__ import annotations

import base64
import io
import time
import zipfile
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

from creek._fslock import DEFAULT_LOCK_TIMEOUT_SECONDS
from creek.ingest.staged_uploads import StagedUpload, StagedUploadFields, stage_upload
from creek.vault.mutations import CONTENT_MUTATION_BUSY_REASON, hold_content_mutation
from creek_mcp.audit import MCP_AUDIT_RELPATH
from creek_mcp.staged_names import safe_stem
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.upload import upload_tool
from creek_mcp.tools.upload_bundle import OUTCOME_DEFERRED, upload_bundle_tool

if TYPE_CHECKING:
    from pathlib import Path

_OLDER: Final[bytes] = b"# Ridge\n\nsynthetic-older-copy\n"
_NEWER: Final[bytes] = b"# Ridge\n\nsynthetic-newer-copy\n"
_ID: Final[str] = "adepthood:doc:2129"


def _vault(tmp_path: Path) -> Path:
    """Create the minimum vault layout the writer, ledger and audit need."""
    for sub in ("00-Creek-Meta/State", "00-Creek-Meta/audit", "01-Fragments"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _stage(vault: Path, external_id: str = _ID, raw: bytes = _OLDER) -> StagedUpload:
    """Stage one upload directly in the store, as the route would."""
    staged = stage_upload(
        vault,
        StagedUploadFields(
            consumer="adepthood",
            ceiling="open",
            external_id=external_id,
            filename="ridge.md",
            tier="open",
            timestamp=None,
            if_exists="replace",
            source_stem=safe_stem(external_id),
        ),
        raw,
        lambda: str(uuid4()),
    )
    assert staged is not None
    return staged


def _upload(vault: Path, raw: bytes, **kwargs: Any) -> dict[str, Any]:
    """Upload *raw* as ``ridge.md`` under :data:`_ID` unless overridden."""
    arguments: dict[str, Any] = {
        "vault_path": vault,
        "filename": "ridge.md",
        "content_base64": base64.b64encode(raw).decode("ascii"),
        "external_id": _ID,
        "tier": "open",
        "privacy_tier_ceiling": TierCeiling.OPEN,
        **kwargs,
    }
    return upload_tool(**arguments)


def _fragment_bodies(vault: Path) -> list[bytes]:
    """Return every fragment file's bytes."""
    return [
        path.read_bytes() for path in sorted((vault / "01-Fragments").rglob("*.md"))
    ]


def test_a_write_waits_behind_an_earlier_staged_copy_of_its_id(tmp_path: Path) -> None:
    """Busy, unaudited and with nothing written: the staged copy goes first."""
    vault = _vault(tmp_path)
    _stage(vault)

    result = _upload(vault, _NEWER)

    assert result["status"] != "ok"
    assert result["reason"] == CONTENT_MUTATION_BUSY_REASON
    assert _fragment_bodies(vault) == []
    assert not (vault / MCP_AUDIT_RELPATH).exists()


def test_the_staged_copy_itself_runs(tmp_path: Path) -> None:
    """The drain, running the oldest item of the id, is not held back by it."""
    vault = _vault(tmp_path)
    staged = _stage(vault)

    result = _upload(vault, _OLDER, staged_seq=staged.seq)

    assert result["status"] == "ok", result
    assert result["action"] == "created"


def test_a_newer_staged_copy_waits_for_the_older_one(tmp_path: Path) -> None:
    """Two staged copies of one id run in the order they were staged."""
    vault = _vault(tmp_path)
    _stage(vault, raw=_OLDER)
    newer = _stage(vault, raw=_NEWER)

    result = _upload(vault, _NEWER, staged_seq=newer.seq)

    assert result["reason"] == CONTENT_MUTATION_BUSY_REASON
    assert _fragment_bodies(vault) == []


def test_another_id_is_not_held_back(tmp_path: Path) -> None:
    """Only writes of the staged id wait; every other id is written at once."""
    vault = _vault(tmp_path)
    _stage(vault)

    result = _upload(vault, _NEWER, external_id="adepthood:doc:other")

    assert result["status"] == "ok", result


def test_a_no_wait_attempt_refuses_at_once_on_a_held_lock(tmp_path: Path) -> None:
    """With no lock wait the busy refusal comes back without the 10 s bound."""
    vault = _vault(tmp_path)
    started = time.monotonic()

    with hold_content_mutation(vault):
        result = _upload(vault, _NEWER, wait_for_lock=False)

    assert result["reason"] == CONTENT_MUTATION_BUSY_REASON
    assert time.monotonic() - started < DEFAULT_LOCK_TIMEOUT_SECONDS
    assert _fragment_bodies(vault) == []


def _zip(entries: list[tuple[str, bytes]]) -> str:
    """Return the base64 of a ZIP holding *entries*."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def test_a_bundle_member_behind_a_staged_copy_is_deferred(tmp_path: Path) -> None:
    """The member is ``deferred``, nothing of it written; the others run."""
    vault = _vault(tmp_path)
    _stage(vault)

    result = upload_bundle_tool(
        vault_path=vault,
        content_base64=_zip([("ridge.md", _NEWER), ("other.md", _OLDER)]),
        members=[("ridge.md", _ID), ("other.md", "adepthood:doc:other")],
        tier="open",
        privacy_tier_ceiling=TierCeiling.OPEN,
    )

    assert [row["outcome"] for row in result["members"]] == [
        OUTCOME_DEFERRED,
        "created",
    ]
    assert set(result["members"][0]) == {"path", "external_id", "outcome"}
    assert _fragment_bodies(vault) != []
    assert all(b"synthetic-newer-copy" not in body for body in _fragment_bodies(vault))
