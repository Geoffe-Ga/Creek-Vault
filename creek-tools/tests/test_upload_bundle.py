"""Bundle upload at the tool layer — each member is a lone upload (#2309).

Driven against a real temp vault and the real ledger-backed ingest, because
the properties that matter are about the vault: a member uploaded alone and
then inside a bundle is one fragment; a refused member leaves the others
alone; a deferred or refused bundle writes nothing; the scratch directory is
gone on every outcome; and a second bundle over the same folder tombs nothing
the first one wrote.
"""

from __future__ import annotations

import base64
import io
import json
import zipfile
from functools import partial
from itertools import count
from pathlib import Path
from typing import Any, Final

import pytest

from creek._fslock import vault_lock
from creek.ingest.archive import UNREADABLE_ARCHIVE_REASON, UNSAFE_ENTRY_REASON
from creek.vault.mutations import CONTENT_MUTATION_BUSY_REASON, hold_content_mutation
from creek_mcp.audit import MCP_AUDIT_RELPATH
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.upload import (
    MAX_UPLOAD_BYTES,
    NOT_A_LOOSE_DOCUMENT_REASON,
    SUBSCRIBER_DATA_REASON,
    TOOL_NAME,
    upload_tool,
)
from creek_mcp.tools.upload_bundle import (
    BUNDLE_MEMBERS_REASON,
    BUNDLE_MISMATCH_REASON,
    BUNDLE_UNPACK_RELDIR,
    OUTCOME_DEFERRED,
    OUTCOME_REFUSED,
    upload_bundle_tool,
)
from tests.archive_export_support import chatgpt_archive, zip_slip_archive

_TS: Final[str] = "2026-12-10T10:00:00+00:00"

_NOTE_A: Final[bytes] = b"# First day\n\nsynthetic-bundle-note-aaa\n"
_NOTE_B: Final[bytes] = b"# Second day\n\nsynthetic-bundle-note-bbb\n"
_NOTE_C: Final[bytes] = b"# Index\n\nsynthetic-bundle-note-ccc\n"


def _vault(tmp_path: Path) -> Path:
    """Create the minimum vault layout the writer, ledger and audit need."""
    for sub in ("00-Creek-Meta/State", "00-Creek-Meta/audit", "01-Fragments"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _zip(entries: list[tuple[str, bytes]]) -> str:
    """Return the base64 of a ZIP holding *entries*, in order, duplicates kept."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _bundle(
    vault: Path,
    entries: list[tuple[str, bytes]],
    members: list[tuple[str, str]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Send *entries* as a bundle; by default each entry is declared as ``id-<n>``."""
    declared = (
        members
        if members is not None
        else [(name, f"id-{index}") for index, (name, _raw) in enumerate(entries)]
    )
    arguments: dict[str, Any] = {
        "vault_path": vault,
        "content_base64": _zip(entries),
        "members": declared,
        "tier": "open",
        "timestamp": _TS,
        "privacy_tier_ceiling": TierCeiling.OPEN,
        **kwargs,
    }
    return upload_bundle_tool(**arguments)


def _fragments(vault: Path) -> dict[str, bytes]:
    """Return every fragment file's bytes, vault-relative."""
    return {
        path.relative_to(vault).as_posix(): path.read_bytes()
        for path in sorted((vault / "01-Fragments").rglob("*.md"))
    }


_LOCKS_RELDIR = Path("00-Creek-Meta/locks")


def _state(vault: Path) -> dict[str, bytes]:
    """Return every file's bytes under *vault*, except the audit trail and locks.

    Taking the content-mutation lock leaves its zero-byte advisory file behind,
    exactly as a lone upload does; that file is not content.
    """
    skipped = (vault / MCP_AUDIT_RELPATH.parent, vault / _LOCKS_RELDIR)
    return {
        path.relative_to(vault).as_posix(): path.read_bytes()
        for path in sorted(vault.rglob("*"))
        if path.is_file() and not any(root in path.parents for root in skipped)
    }


def _audit(vault: Path) -> list[dict[str, Any]]:
    """Return the parsed MCP audit entries, or none."""
    log = vault / MCP_AUDIT_RELPATH
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines() if line.strip()]


def _scratch_is_empty(vault: Path) -> bool:
    """Return whether no bundle scratch directory survives."""
    root = vault / BUNDLE_UNPACK_RELDIR
    return not root.exists() or not any(root.iterdir())


def _outcomes(result: dict[str, Any]) -> list[str]:
    """Return each member row's outcome, in order."""
    return [row["outcome"] for row in result["members"]]


def test_a_fresh_bundle_creates_one_fragment_per_member(tmp_path: Path) -> None:
    """Three new notes, three ``created`` rows in declared order."""
    vault = _vault(tmp_path)

    result = _bundle(
        vault,
        [
            ("Daily/2024-01-01.md", _NOTE_A),
            ("Daily/2024-01-02.md", _NOTE_B),
            ("Index.md", _NOTE_C),
        ],
    )

    assert result["status"] == "ok", result
    assert _outcomes(result) == ["created", "created", "created"]
    assert [row["path"] for row in result["members"]] == [
        "Daily/2024-01-01.md",
        "Daily/2024-01-02.md",
        "Index.md",
    ]
    assert len(_fragments(vault)) == 3
    assert all(
        row["fragment_id"] in row["affected_fragment_ids"] for row in result["members"]
    )
    assert _scratch_is_empty(vault)


def test_a_member_has_one_identity_however_it_arrives(tmp_path: Path) -> None:
    """Uploaded alone then bundled: ``unchanged``; edited: ``updated``; one id."""
    vault = _vault(tmp_path)
    alone = upload_tool(
        vault_path=vault,
        filename="2024-01-01.md",
        content_base64=base64.b64encode(_NOTE_A).decode("ascii"),
        external_id="adepthood-upload-aaa",
        tier="open",
        timestamp=_TS,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    assert alone["action"] == "created"
    members = [("Daily/2024-01-01.md", "adepthood-upload-aaa")]

    same = _bundle(vault, [("Daily/2024-01-01.md", _NOTE_A)], members)
    edited = _bundle(vault, [("Daily/2024-01-01.md", _NOTE_A + b"edited\n")], members)

    assert same["members"][0]["outcome"] == "unchanged"
    assert same["members"][0]["fragment_id"] == alone["fragment_id"]
    assert edited["members"][0]["outcome"] == "updated"
    assert edited["members"][0]["fragment_id"] == alone["fragment_id"]
    assert len(_fragments(vault)) == 1


@pytest.mark.parametrize(
    ("name", "payload", "reason"),
    [
        (
            "export.zip",
            base64.b64decode(_zip([("a.md", b"x")])),
            NOT_A_LOOSE_DOCUMENT_REASON,
        ),
        (
            "posts.csv",
            b"post_id,post_date,is_published,email_sent_at,inbox_sent_at,type,"
            b"audience,title,subtitle,podcast_url\n"
            b"171234567,2024-03-15T08:30:00.000Z,true,,,newsletter,everyone,A,B,\n",
            NOT_A_LOOSE_DOCUMENT_REASON,
        ),
        (
            "email_list.abc.csv",
            b"email\nsomeone@example.invalid\n",
            SUBSCRIBER_DATA_REASON,
        ),
    ],
    ids=["archive", "substack-manifest", "subscriber-list"],
)
def test_a_member_off_the_document_path_is_refused_alone(
    tmp_path: Path, name: str, payload: bytes, reason: str
) -> None:
    """The refused member writes nothing; its neighbours land."""
    vault = _vault(tmp_path)

    result = _bundle(vault, [("a.md", _NOTE_A), (name, payload), ("c.md", _NOTE_C)])

    assert _outcomes(result) == ["created", OUTCOME_REFUSED, "created"]
    assert result["members"][1]["reason"] == reason
    assert "fragment_id" not in result["members"][1]
    assert len(_fragments(vault)) == 2


def test_a_loose_export_json_member_is_refused_alone(tmp_path: Path) -> None:
    """A ChatGPT ``conversations.json`` is an export, not a loose document."""
    vault = _vault(tmp_path)
    with zipfile.ZipFile(io.BytesIO(chatgpt_archive())) as archive:
        conversations = archive.read("conversations.json")

    result = _bundle(vault, [("conversations.json", conversations), ("c.md", _NOTE_C)])

    assert _outcomes(result) == [OUTCOME_REFUSED, "created"]
    assert result["members"][0]["reason"] == NOT_A_LOOSE_DOCUMENT_REASON


def test_an_unsupported_extension_member_gets_the_lone_reason(tmp_path: Path) -> None:
    """A ``.tar`` is refused with the guidance a lone upload carries."""
    vault = _vault(tmp_path)

    result = _bundle(vault, [("backup.tar", b"not a document"), ("c.md", _NOTE_C)])

    assert _outcomes(result) == [OUTCOME_REFUSED, "created"]
    assert "single document" in result["members"][0]["reason"]


def test_an_oversize_member_is_refused_alone(tmp_path: Path) -> None:
    """A member over the lone decoded cap is refused like the lone upload."""
    vault = _vault(tmp_path)

    result = _bundle(
        vault, [("huge.md", b"a" * (MAX_UPLOAD_BYTES + 1)), ("c.md", _NOTE_C)]
    )

    assert _outcomes(result) == [OUTCOME_REFUSED, "created"]
    assert result["members"][0]["reason"].endswith("-byte cap")


def test_members_past_the_budget_are_deferred_and_unwritten(tmp_path: Path) -> None:
    """The budget is read between members; the rest are ``deferred``."""
    vault = _vault(tmp_path)
    ticks = count(step=10)

    result = _bundle(
        vault,
        [("a.md", _NOTE_A), ("b.md", _NOTE_B), ("c.md", _NOTE_C)],
        budget_seconds=15.0,
        clock=lambda: float(next(ticks)),
    )

    assert _outcomes(result) == ["created", OUTCOME_DEFERRED, OUTCOME_DEFERRED]
    assert set(result["members"][1]) == {"path", "external_id", "outcome"}
    assert len(_fragments(vault)) == 1
    assert _scratch_is_empty(vault)


@pytest.mark.parametrize(
    ("entries", "members"),
    [
        ([("a.md", _NOTE_A), ("extra.md", _NOTE_B)], [("a.md", "id-a")]),
        ([("a.md", _NOTE_A)], [("a.md", "id-a"), ("missing.md", "id-m")]),
        ([("a.md", _NOTE_A)], [("../a.md", "id-a")]),
    ],
    ids=["undeclared", "missing", "escaping-declaration"],
)
def test_a_declared_set_mismatch_writes_nothing(
    tmp_path: Path,
    entries: list[tuple[str, bytes]],
    members: list[tuple[str, str]],
) -> None:
    """The entries must be exactly the declared paths, or nothing is written."""
    vault = _vault(tmp_path)
    before = _state(vault)

    result = _bundle(vault, entries, members)

    assert result["status"] == "refused"
    assert result["reason"] == BUNDLE_MISMATCH_REASON
    assert _state(vault) == before
    assert _scratch_is_empty(vault)


def test_a_duplicated_entry_name_is_a_mismatch(tmp_path: Path) -> None:
    """Two entries under one name would silently overwrite; refuse instead."""
    vault = _vault(tmp_path)
    before = _state(vault)

    with pytest.warns(UserWarning, match="Duplicate name"):
        content = _zip([("a.md", _NOTE_A), ("a.md", _NOTE_B)])
    result = _bundle(vault, [], [("a.md", "id-a")], content_base64=content)

    assert result["reason"] == BUNDLE_MISMATCH_REASON
    assert _state(vault) == before
    assert _scratch_is_empty(vault)


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (
            base64.b64encode(b"not a zip at all").decode("ascii"),
            UNREADABLE_ARCHIVE_REASON,
        ),
        (
            base64.b64encode(zip_slip_archive("../escape.md", _NOTE_A)).decode("ascii"),
            UNSAFE_ENTRY_REASON,
        ),
    ],
    ids=["unreadable", "zip-slip"],
)
def test_an_unsafe_or_unreadable_zip_writes_nothing(
    tmp_path: Path, content: str, reason: str
) -> None:
    """The archive module's own refusals, reused, with nothing left behind.

    The vault sits one level below this test's own ``tmp_path`` so an escape
    would land somewhere no other test writes: ``tmp_path.parent`` is the
    session's shared base directory.
    """
    vault = _vault(tmp_path / "vault")
    before = _state(vault)

    result = _bundle(vault, [], [("escape.md", "id-e")], content_base64=content)

    assert result["reason"] == reason
    assert _state(vault) == before
    assert _scratch_is_empty(vault)
    assert [path.name for path in tmp_path.iterdir()] == ["vault"]


@pytest.mark.parametrize(
    "members",
    [
        [],
        [("a.md", "id-a"), ("a.md", "id-b")],
        [("a.md", "id-a"), ("b.md", "id-a")],
        [("   ", "id-a")],
    ],
    ids=["empty", "repeated-path", "repeated-id", "blank-path"],
)
def test_an_inadmissible_member_list_is_refused_unaudited(
    tmp_path: Path, members: list[tuple[str, str]]
) -> None:
    """A malformed declaration refuses before anything is decoded or audited."""
    vault = _vault(tmp_path)

    result = _bundle(vault, [("a.md", _NOTE_A)], members)

    assert result["reason"] == BUNDLE_MEMBERS_REASON
    assert not _audit(vault)


def test_too_many_members_is_refused(tmp_path: Path) -> None:
    """The declared list is bounded."""
    vault = _vault(tmp_path)
    members = [(f"n{index}.md", f"id-{index}") for index in range(501)]

    result = _bundle(vault, [("a.md", _NOTE_A)], members)

    assert result["reason"] == BUNDLE_MEMBERS_REASON


def test_a_tier_above_the_ceiling_is_refused_and_audited_per_member(
    tmp_path: Path,
) -> None:
    """Refused before decoding; one audit entry per declared member."""
    vault = _vault(tmp_path)

    result = _bundle(
        vault,
        [("a.md", _NOTE_A), ("b.md", _NOTE_B)],
        tier="personal",
    )

    assert result["status"] == "refused"
    assert result["reason"] == "upload tier personal exceeds the ceiling"
    assert not _fragments(vault)
    entries = _audit(vault)
    assert [entry["args_summary"]["external_id"] for entry in entries] == [
        "id-0",
        "id-1",
    ]
    assert all(entry["tool"] == TOOL_NAME for entry in entries)


@pytest.mark.parametrize(
    ("tier", "content"),
    [(None, None), ("sideways", None), ("open", "   ")],
    ids=["missing-tier", "unknown-tier", "blank-payload"],
)
def test_a_malformed_call_is_refused_unaudited(
    tmp_path: Path, tier: str | None, content: str | None
) -> None:
    """No tier to record yet, so nothing is audited."""
    vault = _vault(tmp_path)
    extra: dict[str, Any] = {"tier": tier}
    if content is not None:
        extra["content_base64"] = content

    result = _bundle(vault, [("a.md", _NOTE_A)], **extra)

    assert result["status"] == "refused"
    assert not _audit(vault)


@pytest.mark.parametrize(
    "content",
    [
        "!!!not-base64!!!",
        "A" * (4 * ((MAX_UPLOAD_BYTES + 2) // 3) + 4),
        base64.b64encode(b"x" * (MAX_UPLOAD_BYTES + 1)).decode("ascii"),
    ],
    ids=["not-base64", "encoded-oversize", "decoded-oversize"],
)
def test_an_undecodable_or_oversize_bundle_writes_nothing(
    tmp_path: Path, content: str
) -> None:
    """The lone upload's payload refusals, on the whole bundle."""
    vault = _vault(tmp_path)

    result = _bundle(vault, [], [("a.md", "id-a")], content_base64=content)

    assert result["status"] == "refused"
    assert not _fragments(vault)


def test_an_absent_vault_is_refused_and_not_rebuilt(tmp_path: Path) -> None:
    """Nothing recreates a vault that is not there."""
    missing = tmp_path / "gone"

    result = _bundle(missing, [("a.md", _NOTE_A)])

    assert result["reason"] == "vault unavailable"
    assert not missing.exists()


def test_a_busy_lock_refuses_the_whole_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another writer holds the content lock: retryable, nothing written."""
    vault = _vault(tmp_path)
    monkeypatch.setattr(
        "creek_mcp.tools.upload_bundle.vault_lock", partial(vault_lock, timeout=0.05)
    )
    before = _state(vault)

    with hold_content_mutation(vault):
        result = _bundle(vault, [("a.md", _NOTE_A)])

    assert result["reason"] == CONTENT_MUTATION_BUSY_REASON
    assert _state(vault) == before


def test_the_scratch_directory_is_removed_when_a_member_raises(
    tmp_path: Path,
) -> None:
    """An exception mid-bundle propagates, and leaves no unpacked bytes."""
    vault = _vault(tmp_path)

    def _explode(**_kwargs: Any) -> Any:
        """Stand in for an ingest that fails unexpectedly."""
        raise RuntimeError("synthetic ingest fault")

    with pytest.raises(RuntimeError, match="synthetic ingest fault"):
        _bundle(vault, [("a.md", _NOTE_A)], run=_explode)

    assert _scratch_is_empty(vault)


def test_a_second_bundle_over_the_same_folder_tombs_nothing(tmp_path: Path) -> None:
    """Never a directory ingest: the first bundle's notes are untouched."""
    vault = _vault(tmp_path)
    first = _bundle(
        vault,
        [("Daily/a.md", _NOTE_A), ("Daily/b.md", _NOTE_B)],
        [("Daily/a.md", "note-a"), ("Daily/b.md", "note-b")],
    )
    assert _outcomes(first) == ["created", "created"]
    written = _fragments(vault)

    second = _bundle(vault, [("Daily/c.md", _NOTE_C)], [("Daily/c.md", "note-c")])

    assert _outcomes(second) == ["created"]
    after = _fragments(vault)
    assert {path: after[path] for path in written} == written
    assert len(after) == 3
    assert not (vault / "10-Liminal").exists() or not any(
        (vault / "10-Liminal").rglob("*.md")
    )


def test_each_member_is_audited_once_and_content_free(tmp_path: Path) -> None:
    """One ``creek.upload`` entry per member, as a file-by-file import leaves."""
    vault = _vault(tmp_path)

    _bundle(vault, [("a.md", _NOTE_A), ("b.md", _NOTE_B)])

    entries = _audit(vault)
    assert [entry["args_summary"]["external_id"] for entry in entries] == [
        "id-0",
        "id-1",
    ]
    assert [entry["args_summary"]["filename"] for entry in entries] == ["a.md", "b.md"]
    assert all(entry["tool"] == TOOL_NAME for entry in entries)
    rendered = json.dumps(entries)
    assert "synthetic-bundle-note" not in rendered
