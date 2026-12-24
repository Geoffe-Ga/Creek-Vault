"""``creek ingest --rewrite-source-paths`` (#1596).

Fragments written before #1575 record the operator's absolute path. These seed
a vault the way such a build left it, run the command, and then do the thing
the rewrite could break: ingest the same source again and see whether the vault
recognises its own fragments.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import frontmatter
import pytest
from click import unstyle
from typer.testing import CliRunner

from creek.cli import app
from creek.ingest.ledger import SourceLedger
from creek.ingest.pipeline import derive_source_key
from creek.models import Authorship, Fragment, FragmentSource, SourcePlatform
from creek.purge.engine import PurgeEngine
from tests.helpers import write_fragment_file
from tests.test_pin_source_ids import (
    _fragment_files,
    _make_source,
    _make_vault,
    _reingest,
    _seed_pre_fix_fragment,
)

if TYPE_CHECKING:
    from pathlib import Path

    from typer.testing import Result

runner = CliRunner()

MERGED_CHAT = "> What should I do?\n\nThe model's long answer, in its own words.\n"


def _ingest(vault: Path, *flags: str) -> Result:
    """Run one ``creek ingest`` migration over *vault*."""
    return runner.invoke(app, ["ingest", *flags, "--vault", str(vault)])


def _rewrite(vault: Path, *flags: str) -> Result:
    return _ingest(vault, "--rewrite-source-paths", *flags)


def _flat(result: Result) -> str:
    """Return the output on one line, without the colour codes CI adds."""
    return " ".join(unstyle(result.output).split())


def _recorded(md_file: Path) -> str:
    """Return ``source.original_file`` as the file holds it."""
    return str(frontmatter.load(str(md_file)).metadata["source"]["original_file"])


def _snapshot(vault: Path) -> dict[Path, bytes]:
    """Return every file's bytes, leaving out the lock files a run touches."""
    return {
        path: path.read_bytes()
        for path in sorted(vault.rglob("*"))
        if path.is_file() and "locks" not in path.parts and path.suffix != ".lock"
    }


def _seed(vault: Path, fragment_id: str, original_file: Path, **extras: object) -> Path:
    """Write one fragment recording *original_file* in full."""
    source: dict[str, object] = {"platform": SourcePlatform.OTHER, **extras}
    body = str(source.pop("body", "A body.\n"))
    parent_id = source.pop("parent_id", None)
    return write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=fragment_id,
            title=fragment_id,
            created=datetime(2024, 3, 14, tzinfo=UTC),
            source=FragmentSource(original_file=str(original_file), **source),
            parent_id=parent_id,
        ),
        body=body,
    )


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """Return a markdown source outside the vault."""
    return _make_source(tmp_path)


@pytest.fixture
def vault(tmp_path: Path, source: Path) -> Path:
    """Return a vault holding one fragment of *source*, not yet pinned."""
    root = _make_vault(tmp_path)
    _seed_pre_fix_fragment(root, source)
    return root


def test_the_path_goes_and_the_id_stays(vault: Path, source: Path) -> None:
    """Only the one field changes, and re-ingesting finds the same fragment."""
    _ingest(vault, "--pin-source-ids")
    (fragment,) = _fragment_files(vault)
    before = frontmatter.load(str(fragment))
    index = fragment.with_name(".id-index.jsonl")
    index_before = index.read_bytes()

    result = _rewrite(vault)

    assert result.exit_code == 0, result.output
    assert "Rewrote the source path of 1 fragment(s)" in _flat(result)
    after = frontmatter.load(str(fragment))
    key = derive_source_key(str(source), vault)
    assert after.metadata["source"] == {
        **before.metadata["source"],
        "original_file": key,
    }
    assert str(source.parent) not in fragment.read_text(encoding="utf-8")
    for part in before.metadata.keys() - {"source"}:
        assert after.metadata[part] == before.metadata[part]
    assert after.content == before.content
    assert index.read_bytes() == index_before

    source.write_text("An edited note.\n", encoding="utf-8")
    again = _reingest(vault, source.parent)
    assert (again.created, again.updated) == (0, 1)
    assert _fragment_files(vault) == [fragment]


def test_both_migrations_can_be_asked_for_at_once(vault: Path, source: Path) -> None:
    """The pin runs first, so one command does the whole job."""
    result = _ingest(vault, "--rewrite-source-paths", "--pin-source-ids")

    assert result.exit_code == 0, result.output
    (fragment,) = _fragment_files(vault)
    assert _recorded(fragment) == derive_source_key(str(source), vault)


def test_an_unpinned_vault_is_refused_and_untouched(vault: Path) -> None:
    """Pinning reads the old path, so it has to come first."""
    before = _snapshot(vault)

    result = _rewrite(vault)

    assert result.exit_code == 1
    assert "creek ingest --pin-source-ids" in _flat(result)
    assert _snapshot(vault) == before


def test_a_vault_with_no_markdown_sources_needs_no_pin(tmp_path: Path) -> None:
    """Pinning records markdown ids only, so it could never clear this vault."""
    vault = _make_vault(tmp_path)
    fragment = _seed(vault, "frag-doc", tmp_path / "taxes" / "2024.pdf")

    result = _rewrite(vault)

    assert result.exit_code == 0, result.output
    assert str(tmp_path) not in _recorded(fragment)


def test_a_second_run_finds_nothing(vault: Path) -> None:
    """The key is its own key."""
    _ingest(vault, "--pin-source-ids")
    _rewrite(vault)
    before = _snapshot(vault)

    result = _rewrite(vault)

    assert result.exit_code == 0
    assert "No fragment records a full source path" in _flat(result)
    assert _snapshot(vault) == before


def test_a_dry_run_counts_and_writes_nothing(vault: Path) -> None:
    """``--dry-run`` reports what a run would do."""
    _ingest(vault, "--pin-source-ids")
    before = _snapshot(vault)

    result = _rewrite(vault, "--dry-run")

    assert "Would rewrite the source path of 1 fragment(s)" in _flat(result)
    assert "nothing was written" in _flat(result)
    assert _snapshot(vault) == before


def test_purging_by_the_real_path_still_finds_it(vault: Path, source: Path) -> None:
    """The operator names the path they know, whatever the vault records."""
    _ingest(vault, "--pin-source-ids")
    _rewrite(vault)

    PurgeEngine(vault).purge_source_path(str(source))

    assert _fragment_files(vault) == []


def test_a_fragment_whose_source_was_unreadable_keeps_its_path(
    vault: Path, tmp_path: Path
) -> None:
    """A drive that was away when the vault was pinned can still be pinned."""
    away = tmp_path / "drive" / "away.md"
    fragment = _seed(vault, "frag-away", away)
    _ingest(vault, "--pin-source-ids")

    result = _rewrite(vault)

    assert "Rewrote the source path of 1 fragment(s)" in _flat(result)
    assert "Left with their full path: 1" in _flat(result)
    assert _recorded(fragment) == str(away)

    away.parent.mkdir()
    away.write_text("A body.\n", encoding="utf-8")
    _ingest(vault, "--pin-source-ids", "--rewrite-source-paths")
    assert _recorded(fragment) == derive_source_key(str(away), vault)
    assert _reingest(vault, away.parent).created == 0


def test_a_ledger_entry_under_the_old_key_is_not_enough(
    vault: Path, source: Path
) -> None:
    """Adopting a pre-#953 entry compares the recorded path, so it must stay.

    The ledger knows the id, under the bare filename. Rewriting the fragment
    here would make the next ingest mint a second id for it.
    """
    (fragment,) = _fragment_files(vault)
    fragment_id = str(frontmatter.load(str(fragment)).metadata["id"])
    ledger = SourceLedger.load(vault, source="markdown")
    ledger.record(source.name, fragment_id, SourceLedger.content_hash("old"))

    result = _rewrite(vault)

    assert "Left with their full path: 1" in _flat(result)
    assert _recorded(fragment) == str(source)
    assert _reingest(vault, source.parent).created == 0


def test_a_merged_conversation_waits_for_its_split(vault: Path, tmp_path: Path) -> None:
    """``--refresh-ai-chat`` mints two ids from the recorded path."""
    export = tmp_path / "exports" / "conversations.json"
    merged = _seed(
        vault, "frag-chat", export, platform=SourcePlatform.CLAUDE, body=MERGED_CHAT
    )
    _ingest(vault, "--pin-source-ids")

    result = _rewrite(vault)
    assert "--refresh-ai-chat" in _flat(result)
    assert _recorded(merged) == str(export)

    _ingest(vault, "--refresh-ai-chat")
    assert "Rewrote the source path of 2 fragment(s)" in _flat(_rewrite(vault))
    assert str(export) not in "".join(
        path.read_text(encoding="utf-8") for path in _fragment_files(vault)
    )


def test_fragments_whose_ids_come_from_elsewhere_are_rewritten(
    vault: Path, source: Path, tmp_path: Path
) -> None:
    """A document, a split turn and a fragment cut from another need no ledger."""
    _ingest(vault, "--pin-source-ids")
    export = tmp_path / "exports" / "conversations.json"
    written = [
        _seed(vault, "frag-doc", tmp_path / "taxes" / "2024.pdf"),
        _seed(vault, "frag-cut", source, parent_id="frag-0ldc0ffee123"),
        _seed(
            vault,
            "frag-turn",
            export,
            platform=SourcePlatform.CLAUDE,
            author=Authorship.AI,
            body=MERGED_CHAT,
        ),
    ]

    result = _rewrite(vault)

    assert "Rewrote the source path of 4 fragment(s)" in _flat(result)
    assert "Left with their full path" not in _flat(result)
    assert not any(str(tmp_path) in _recorded(path) for path in written)


def test_an_uploaded_markdown_file_is_pinned_by_its_own_ledger(
    vault: Path,
) -> None:
    """A staged upload's absolute path becomes its path inside the vault."""
    _ingest(vault, "--pin-source-ids")
    staged = vault / "00-Creek-Meta" / "adepthood" / "uploads" / "note.md"
    fragment = _seed(vault, "frag-upload", staged)
    key = "00-Creek-Meta/adepthood/uploads/note.md"
    SourceLedger.load(vault, source="upload").record(
        key, "frag-upload", SourceLedger.content_hash("A body.\n")
    )

    _rewrite(vault)

    assert _recorded(fragment) == key


def test_a_dry_run_of_another_migration_is_still_refused(vault: Path) -> None:
    """``--dry-run`` names both migrations that can plan."""
    result = _ingest(vault, "--refresh-dates", "--dry-run")

    assert result.exit_code == 2
    assert "--rewrite-source-paths" in _flat(result)


def test_the_ledger_is_not_written(vault: Path) -> None:
    """The rewrite reads the pins and adds none of its own."""
    _ingest(vault, "--pin-source-ids")
    ledger = SourceLedger.path_for(vault, "markdown")
    before = ledger.read_text(encoding="utf-8")
    assert [json.loads(line)["fragment_id"] for line in before.splitlines()]

    _rewrite(vault)

    assert ledger.read_text(encoding="utf-8") == before
