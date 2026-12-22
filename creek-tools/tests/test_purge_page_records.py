"""A scoped purge reaches the vault writer's own records of a page (#2131).

``VaultWriter`` keeps two files beside the notes: each folder's
``.id-index.jsonl`` and ``Processing-Log/provenance.jsonl``. Both spell the
page's filename, a filename is built from the title, and a ``04-Praxis`` page's
title is its source fragment's first sentence. Neither file is markdown, so the
reference scrub walked past them and the erased words stayed on disk.

The vaults here are written by the real writer, not by hand, so the rows under
test are the rows production leaves.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

from creek.audit import AuditChainBroken, AuditLog
from creek.classify.praxis_writer import write_praxis_pages
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    PraxisPotential,
    PraxisType,
    PrivacyTier,
    SourcePlatform,
)
from creek.purge.engine import PurgeEngine, PurgeResult
from creek.scaffold import scaffold_vault
from creek.vault.writer import (
    INDEX_FILENAME,
    INDEX_LOCK_FILENAME,
    LEGACY_PROVENANCE_FILENAME,
    VaultWriter,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_PURGED = "frag-purged-2131"
_KEPT = "frag-kept-2131"
_TITLE_WORD = "QZVKXTITLE"
"""Byte sentinel in the purged fragment's title and first sentence."""

_DAY = datetime(2026, 5, 1, tzinfo=UTC)

_PURGED_FILE = f"2026-05-01-{_TITLE_WORD}-Note.md"
_KEPT_FILE = "2024-01-01-Ordinary-Note.md"


def _fragment(frag_id: str, title: str, *, original: str = "/src/kept.md") -> Fragment:
    """Build an explicit-praxis fragment, so classification gives it a page."""
    return Fragment(
        id=frag_id,
        title=title,
        source=FragmentSource(
            platform=SourcePlatform.MARKDOWN,
            author=Authorship.SELF,
            original_file=original,
        ),
        created=_DAY if frag_id == _PURGED else datetime(2024, 1, 1, tzinfo=UTC),
        praxis_potential=PraxisPotential.EXPLICIT,
        praxis_type=PraxisType.HABIT,
        privacy_tier=PrivacyTier.PERSONAL,
    )


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a vault holding one fragment to purge and one to keep."""
    root = tmp_path / "vault"
    scaffold_vault(root)
    writer = VaultWriter(vault_path=root)
    writer.write_fragment(
        _fragment(_KEPT, "Ordinary Note"), "From now on, I water the plants.\n"
    )
    writer.write_fragment(
        _fragment(_PURGED, f"{_TITLE_WORD} Note", original="/src/secret.md"),
        f"From now on, I sit {_TITLE_WORD} every morning.\n",
    )
    assert write_praxis_pages(root).written == 2
    return root


def _folder(vault: Path) -> Path:
    """Return the folder markdown-platform fragments are written to."""
    return vault / "01-Fragments" / "Notes"


def _provenance(vault: Path) -> Path:
    """Return the provenance log's path."""
    return vault / "00-Creek-Meta" / "Processing-Log" / "provenance.jsonl"


def _append(path: Path, row: dict[str, str]) -> None:
    """Append one index row the way the writer frames it."""
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n{json.dumps(row, sort_keys=True)}\n")


def _non_markdown(vault: Path) -> dict[Path, bytes]:
    """Return the bytes of every file in the vault that is not markdown.

    ``00-Creek-Meta/locks`` is left out: its files are empty by contract, and
    counting the embeddings cache creates one even in a dry run.
    """
    return {
        path: path.read_bytes()
        for path in vault.rglob("*")
        if path.is_file() and path.suffix != ".md" and path.parent.name != "locks"
    }


def _naming(vault: Path, needle: str) -> list[str]:
    """Return every non-markdown vault file whose bytes contain *needle*."""
    probe = needle.encode("utf-8")
    return sorted(
        path.relative_to(vault).as_posix()
        for path, data in _non_markdown(vault).items()
        if probe in data
    )


_PURGES: dict[str, Callable[[PurgeEngine], PurgeResult]] = {
    "daterange": lambda engine: engine.purge_daterange(
        date(2026, 4, 1), date(2026, 6, 1)
    ),
    "fragment": lambda engine: engine.purge_fragment(_PURGED),
    "source_path": lambda engine: engine.purge_source_path("/src/secret.md"),
}


@pytest.mark.parametrize("purge", sorted(_PURGES))
def test_no_non_markdown_file_keeps_the_purged_title(vault: Path, purge: str) -> None:
    """Every scoped purge erases the title and ids; the kept rows stay."""
    before = _naming(vault, _TITLE_WORD)
    assert "00-Creek-Meta/Processing-Log/provenance.jsonl" in before
    assert f"01-Fragments/Notes/{INDEX_FILENAME}" in before
    assert any(path.startswith("04-Praxis/") for path in before)

    _PURGES[purge](PurgeEngine(vault))

    assert _naming(vault, _TITLE_WORD) == []
    # The compliance log names what it erased, by id, on purpose (GAP-004).
    assert _naming(vault, _PURGED) == ["00-Creek-Meta/audit/purge.jsonl"]
    assert _KEPT in _provenance(vault).read_text(encoding="utf-8")
    assert VaultWriter.read_index(_folder(vault)) == {_KEPT: _KEPT_FILE}


def test_purging_a_whole_source_erases_every_row(vault: Path) -> None:
    """``purge source`` reaches the records of each fragment it deletes."""
    PurgeEngine(vault).purge_source("markdown")

    assert _naming(vault, _TITLE_WORD) == []
    assert not (_folder(vault) / INDEX_FILENAME).exists()
    assert _provenance(vault).read_bytes() == b""


def test_a_dry_run_reports_the_rows_and_writes_nothing(vault: Path) -> None:
    """The preview's count is the apply run's count, and no byte moves."""
    for lock in vault.rglob(INDEX_LOCK_FILENAME):
        lock.unlink()
    before = _non_markdown(vault)

    preview = PurgeEngine(vault, dry_run=True).purge_fragment(_PURGED)

    after = _non_markdown(vault)
    after.pop(vault / "00-Creek-Meta" / "audit" / "purge.jsonl")
    assert after == before
    applied = PurgeEngine(vault).purge_fragment(_PURGED)
    # One index row and one provenance row each: the fragment and its page.
    assert preview.ledger_rows_removed == applied.ledger_rows_removed == 4


def test_a_row_left_in_a_folder_the_page_moved_out_of_is_erased(vault: Path) -> None:
    """The id is looked for in every folder's index, not only the page's own."""
    old_home = vault / "10-Liminal" / "Unnamed" / INDEX_FILENAME
    _append(old_home, {"id": _PURGED, "filename": f"{_TITLE_WORD} Draft.md"})
    _append(old_home, {"id": "frag-neighbour", "filename": "Neighbour.md"})

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert _naming(vault, _TITLE_WORD) == []
    assert VaultWriter.read_index(old_home.parent) == {"frag-neighbour": "Neighbour.md"}


def test_another_ids_stale_row_naming_the_purged_file_is_erased(vault: Path) -> None:
    """A superseded id still mapped to the purged filename spells the title."""
    index = _folder(vault) / INDEX_FILENAME
    _append(index, {"id": "frag-older", "filename": _PURGED_FILE})
    AuditLog(_provenance(vault)).append(
        {
            "id": "frag-older",
            "type": "fragment",
            "path": f"/moved/vault/01-Fragments/Notes/{_PURGED_FILE}",
        }
    )

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert _naming(vault, _TITLE_WORD) == []


def test_a_same_named_page_in_another_folder_keeps_its_rows(vault: Path) -> None:
    """Two fragments may share a title; purging one leaves the other's records."""
    twin = _fragment("frag-twin", f"{_TITLE_WORD} Note").model_copy(
        update={
            "source": FragmentSource(
                platform=SourcePlatform.JOURNAL, author=Authorship.SELF
            )
        }
    )
    written = VaultWriter(vault_path=vault).write_fragment(twin, "Mine.\n")

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert VaultWriter.read_index(written.parent) == {"frag-twin": written.name}
    assert "frag-twin" in _provenance(vault).read_text(encoding="utf-8")


def test_a_torn_index_row_is_erased_without_losing_its_neighbour(vault: Path) -> None:
    """The index goes whole, so the writer still finds the note and adds no twin.

    A pre-#1120 append landed straight after a torn row, so one unparseable
    line can hold a neighbour's record as well. Dropping only that line would
    leave an index that looks intact and is missing the neighbour, and the next
    write would then create it a second time.
    """
    folder = _folder(vault)
    index = folder / INDEX_FILENAME
    index.write_text(
        f'{{"filename": "{_PURGED_FILE}", "id'
        f'{{"filename": "{_KEPT_FILE}", "id": "{_KEPT}"}}\n',
        encoding="utf-8",
    )

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert not index.exists()
    writer = VaultWriter(vault_path=vault)
    rewritten = writer.write_fragment(_fragment(_KEPT, "Ordinary Note"), "Again.\n")
    assert rewritten == folder / _KEPT_FILE
    assert [path.name for path in folder.glob("*.md")] == [_KEPT_FILE]


def test_a_torn_row_in_the_json_escaped_spelling_is_erased(tmp_path: Path) -> None:
    """A non-ASCII title is on disk as ``\\uXXXX``, and is matched as that too."""
    root = tmp_path / "vault"
    scaffold_vault(root)
    title = "Café du silence"
    VaultWriter(vault_path=root).write_fragment(_fragment(_PURGED, title), "Text.\n")
    index = _folder(root) / INDEX_FILENAME
    filename = next(_folder(root).glob("*.md")).name
    assert "é" in filename
    index.write_text(f'{{"filename": {json.dumps(filename)}, "i\n', encoding="utf-8")

    PurgeEngine(root).purge_fragment(_PURGED)

    assert not index.exists()


def test_a_live_writer_notices_the_rewritten_index(vault: Path) -> None:
    """A writer that cached the index before the purge does not resurrect it."""
    writer = VaultWriter(vault_path=vault)
    assert writer.find_fragment(_PURGED) is not None

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert writer.find_fragment(_PURGED) is None
    assert writer.find_fragment(_KEPT) is not None


def test_the_provenance_chain_verifies_after_an_erasure(vault: Path) -> None:
    """Rows on both sides of the erased ones are re-linked, and appends go on."""
    writer = VaultWriter(vault_path=vault)
    writer.write_fragment(_fragment("frag-after", "Later Note"), "Later.\n")

    PurgeEngine(vault).purge_fragment(_PURGED)
    writer.write_fragment(_fragment("frag-last", "Last Note"), "Last.\n")

    log = AuditLog(_provenance(vault))
    log.verify()
    ids = [row["id"] for row in log.read() if row["type"] == "fragment"]
    assert ids == [_KEPT, "frag-after", "frag-last"]


def test_an_earlier_break_in_the_chain_is_not_repaired(vault: Path) -> None:
    """Re-linking must not launder an edit made before the purge."""
    path = _provenance(vault)
    log = AuditLog(path)
    log.append({"id": "frag-edited", "type": "fragment", "path": "a.md"})
    log.append({"id": "frag-witness", "type": "fragment", "path": "b.md"})
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("frag-edited", "frag-forged"), encoding="utf-8")

    PurgeEngine(vault).purge_fragment(_PURGED)

    with pytest.raises(AuditChainBroken):
        AuditLog(path).verify()


def test_a_torn_provenance_row_is_matched_as_text(vault: Path) -> None:
    """A torn row naming the purged id goes; an unrelated torn row stays."""
    path = _provenance(vault)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f'{{"id": "{_PURGED}", "pa\n{{"id": "frag-unrelated", "pa\n')

    PurgeEngine(vault).purge_fragment(_PURGED)

    text = path.read_text(encoding="utf-8")
    assert _PURGED not in text
    assert '{"id": "frag-unrelated", "pa\n' in text


def test_records_linked_out_of_the_vault_are_left_alone(
    vault: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A planted link cannot make a purge rewrite a file outside the vault."""
    outside = tmp_path / "outside.jsonl"
    row = json.dumps({"id": _PURGED, "filename": "x.md", "path": "x.md"}) + "\n"
    outside.write_text(row, encoding="utf-8")
    planted = vault / "10-Liminal" / "Compost" / INDEX_FILENAME
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.symlink_to(outside)
    _provenance(vault).unlink()
    _provenance(vault).symlink_to(outside)

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert outside.read_text(encoding="utf-8") == row
    assert planted.is_symlink()
    assert "leaves the vault" in caplog.text
    assert "linked out of the vault" in caplog.text
    assert str(outside) not in caplog.text


def test_a_purge_that_deletes_nothing_erases_nothing(vault: Path) -> None:
    """An unknown id is not a wildcard."""
    before = _non_markdown(vault)

    result = PurgeEngine(vault).purge_fragment("frag-absent")

    after = _non_markdown(vault)
    after.pop(vault / "00-Creek-Meta" / "audit" / "purge.jsonl")
    assert after == before
    assert result.ledger_rows_removed == 0


def test_a_vault_with_no_provenance_log_can_be_purged(vault: Path) -> None:
    """The log is optional; the index rows still go."""
    _provenance(vault).unlink()

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert _naming(vault, _TITLE_WORD) == []


def _legacy(vault: Path) -> Path:
    """Return the path of the array the provenance log used to be."""
    return _provenance(vault).with_name(LEGACY_PROVENANCE_FILENAME)


@pytest.fixture
def legacy_rows(vault: Path) -> list[dict[str, object]]:
    """Put the vault's log back in the old format and return the rows it held."""
    log = _provenance(vault)
    rows: list[dict[str, object]] = [
        {key: value for key, value in row.items() if key != "prev_hash"}
        for row in AuditLog(log).read()
    ]
    _legacy(vault).write_text(json.dumps(rows, indent=2), encoding="utf-8")
    log.unlink()
    return rows


def test_an_unmigrated_log_loses_only_the_erased_rows(
    vault: Path, legacy_rows: list[dict[str, object]]
) -> None:
    """A purge can run before any writer has migrated the old array (#2351)."""
    assert len(legacy_rows) == 4

    result = PurgeEngine(vault).purge_fragment(_PURGED)

    assert _naming(vault, _TITLE_WORD) == []
    assert result.ledger_rows_removed == 4
    kept = [row for row in legacy_rows if _TITLE_WORD not in str(row["path"])]
    assert len(kept) == 2
    assert json.loads(_legacy(vault).read_text(encoding="utf-8")) == kept


def test_a_half_migrated_vault_loses_the_rows_from_both_logs(
    vault: Path, legacy_rows: list[dict[str, object]]
) -> None:
    """The writer never touches the old array once the new log has rows."""
    log = AuditLog(_provenance(vault))
    for row in legacy_rows:
        log.append(row)

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert _naming(vault, _TITLE_WORD) == []
    assert _KEPT in _legacy(vault).read_text(encoding="utf-8")
    assert _KEPT in _provenance(vault).read_text(encoding="utf-8")


def test_what_a_purge_leaves_of_the_old_log_still_migrates(
    vault: Path, legacy_rows: list[dict[str, object]]
) -> None:
    """The next writer replays the kept rows and retires the old file."""
    PurgeEngine(vault).purge_fragment(_PURGED)

    VaultWriter(vault_path=vault)

    assert not _legacy(vault).exists()
    log = AuditLog(_provenance(vault))
    log.verify()
    migrated = [row["path"] for row in log.read() if row["id"] != "_migration_"]
    assert migrated == [
        row["path"] for row in legacy_rows if _TITLE_WORD not in str(row["path"])
    ]


@pytest.mark.usefixtures("legacy_rows")
def test_a_dry_run_counts_the_old_logs_rows_and_leaves_it(vault: Path) -> None:
    """The preview counts what the apply run removes, and no byte moves."""
    before = _legacy(vault).read_bytes()

    preview = PurgeEngine(vault, dry_run=True).purge_fragment(_PURGED)

    assert _legacy(vault).read_bytes() == before
    applied = PurgeEngine(vault).purge_fragment(_PURGED)
    assert preview.ledger_rows_removed == applied.ledger_rows_removed == 4


@pytest.mark.parametrize(
    "damaged",
    [
        f'[{{"id": "{_PURGED}", "path": "/v/01-Fragments/Notes/{_PURGED_FILE}',
        f'{{"id": "{_PURGED}", "path": "/v/01-Fragments/Notes/{_PURGED_FILE}"}}',
    ],
    ids=["cut_short", "not_an_array"],
)
def test_an_unreadable_old_log_naming_the_page_is_emptied(
    vault: Path, damaged: str
) -> None:
    """No row can be told from another, and the writer would discard it anyway."""
    _legacy(vault).write_text(damaged, encoding="utf-8")

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert _naming(vault, _TITLE_WORD) == []
    assert json.loads(_legacy(vault).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("content", ['[{"id": "frag-other", "pa', "", "[]", "[7]"])
def test_an_old_log_that_names_nothing_erased_is_untouched(
    vault: Path, content: str
) -> None:
    """A purge is not a repair: what it has no reason to change stays as it is."""
    _legacy(vault).write_text(content, encoding="utf-8")

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert _legacy(vault).read_text(encoding="utf-8") == content


def test_an_old_log_linked_out_of_the_vault_is_left_alone(
    vault: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The old array gets the same containment check as the new log."""
    outside = tmp_path / "outside.json"
    rows = json.dumps([{"id": _PURGED, "path": "x.md"}])
    outside.write_text(rows, encoding="utf-8")
    _legacy(vault).symlink_to(outside)

    PurgeEngine(vault).purge_fragment(_PURGED)

    assert outside.read_text(encoding="utf-8") == rows
    assert "linked out of the vault" in caplog.text
    assert str(outside) not in caplog.text
