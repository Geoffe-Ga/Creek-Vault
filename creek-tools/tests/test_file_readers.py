"""A file has one note, whichever types import it and in whichever order (#2474)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import CreekConfig
from creek.ingest import INGESTOR_REGISTRY
from creek.ingest.file_readers import FileReaders
from creek.ingest.pipeline import run_ingest
from creek.pipeline import Pipeline, PipelineResult
from creek.scaffold import scaffold_vault
from creek.vault.writer import VaultWriter
from tests.canned_model import CannedProvider, install_canned_provider

if TYPE_CHECKING:
    from pathlib import Path

    from creek.ingest.pipeline import IngestRunResult


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return an empty vault, and a model that answers."""
    install_canned_provider(monkeypatch, CannedProvider())
    root = tmp_path / "vault"
    scaffold_vault(root)
    return root


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """Return a folder of files that two types can read."""
    root = tmp_path / "folder"
    root.mkdir()
    (root / "lamp.txt").write_text("The lamp is lit.\n", encoding="utf-8")
    (root / "page.html").write_text("<p>The page is open.</p>\n", encoding="utf-8")
    (root / "plants.csv").write_text("plant,note\nQuince,late\n", encoding="utf-8")
    (root / "tool.py").write_text('"""A tool."""\n\nX = 1\n', encoding="utf-8")
    return root


def _ingest(source_type: str, folder: Path, vault: Path) -> IngestRunResult:
    """Import *folder* as one type."""
    return run_ingest(
        ingestor_cls=INGESTOR_REGISTRY[source_type],
        source_type=source_type,
        input_path=folder,
        vault_path=vault,
    )


def _process(folder: Path, vault: Path) -> PipelineResult:
    """Run the whole pipeline over *folder*."""
    return Pipeline(config=CreekConfig()).run(source_path=folder, vault_path=vault)


def _notes(vault: Path) -> dict[str, list[str]]:
    """Return ``{file name: the bodies of its notes}``."""
    found: dict[str, list[str]] = {}
    for path in sorted((vault / "01-Fragments").rglob("*.md")):
        post = frontmatter.load(str(path))
        source = post["source"]
        assert isinstance(source, dict)
        found.setdefault(str(source["original_file"]).rsplit("/", 1)[-1], []).append(
            post.content
        )
    return found


def test_the_generic_type_leaves_what_the_right_types_filed(
    folder: Path, vault: Path
) -> None:
    """The guide's order: each type once, and generic for what is left."""
    (folder / "odd.xyz").write_text("Nothing else reads this.\n", encoding="utf-8")
    for source_type in ("document", "spreadsheet", "code"):
        _ingest(source_type, folder, vault)
    before = _notes(vault)

    result = _ingest("generic", folder, vault)

    assert result.created == 1
    assert result.skipped == 4
    after = _notes(vault)
    assert "Nothing else reads this." in after.pop("odd.xyz")[0]
    assert after == before
    [advisory] = [text for text in result.warnings if "another import type" in text]
    assert advisory.startswith("4 file(s)")
    assert advisory in result.ceiling_safe_warnings


@pytest.mark.parametrize("source_type", ["document", "spreadsheet", "code"])
def test_the_right_type_leaves_what_generic_filed(
    folder: Path, vault: Path, source_type: str
) -> None:
    """The type that filed a file first keeps it."""
    _ingest("generic", folder, vault)
    before = _notes(vault)

    result = _ingest(source_type, folder, vault)

    assert result.created == 0
    assert _notes(vault) == before


@pytest.mark.parametrize("first", ["generic", "document", "spreadsheet", "code"])
def test_processing_a_folder_after_one_type_adds_no_second_note(
    folder: Path, vault: Path, first: str
) -> None:
    """The type that filed a file reads it again, so its edit lands there."""
    _ingest(first, folder, vault)
    _process(folder, vault)
    once = {name: len(bodies) for name, bodies in _notes(vault).items()}
    (folder / "lamp.txt").write_text("The lamp is out.\n", encoding="utf-8")

    result = _process(folder, vault)

    notes = _notes(vault)
    assert result.updated == 1
    assert {name: len(bodies) for name, bodies in notes.items()} == once
    assert once["lamp.txt"] == once["page.html"] == once["plants.csv"] == 1
    assert "The lamp is out." in notes["lamp.txt"][0]


def test_a_type_can_be_run_again(folder: Path, vault: Path) -> None:
    """Its own notes are no reason to leave a file alone."""
    for source_type in ("document", "spreadsheet", "code", "document"):
        result = _ingest(source_type, folder, vault)
        assert result.skipped == 0

    assert _ingest("spreadsheet", folder, vault).unchanged == 1


def test_a_file_whose_note_was_deleted_is_free(folder: Path, vault: Path) -> None:
    """The owner deleted it to have the file read another way."""
    _ingest("document", folder, vault)
    _ingest("spreadsheet", folder, vault)
    for path in (vault / "01-Fragments").rglob("*.md"):
        path.unlink()

    result = _ingest("generic", folder, vault)

    assert result.skipped == 0
    assert result.created == 4


def test_a_file_two_types_filed_stays_with_each_of_them(
    folder: Path, vault: Path
) -> None:
    """A vault filled before #1304 goes on as it was; nothing is dropped."""
    csv = str(folder / "plants.csv")
    _ingest("spreadsheet", folder, vault)
    [note] = (vault / "01-Fragments").rglob("*.md")
    kept = note.read_text(encoding="utf-8")
    note.unlink()
    _ingest("generic", folder, vault)
    note.write_text(kept, encoding="utf-8")

    readers = FileReaders(VaultWriter(vault_path=vault), vault)

    assert readers.of(csv) == {"generic", "spreadsheet"}
    assert not readers.another_has("spreadsheet", csv)
    assert not readers.another_has("generic", csv)
    assert readers.another_has("document", csv)


def test_a_note_nobody_can_place_leaves_the_file_free(
    folder: Path, vault: Path
) -> None:
    """A header that is not a fragment's says nothing."""
    notes = vault / "01-Fragments" / "Notes"
    (notes / "mine.md").write_text("No header.\n", encoding="utf-8")
    (notes / "odd.md").write_text(
        "---\nid: frag-1\nsource:\n  platform: spreadsheet\n---\nBody.\n",
        encoding="utf-8",
    )

    readers = FileReaders(VaultWriter(vault_path=vault), vault)

    assert readers.of(str(folder / "plants.csv")) == set()


def test_the_vault_is_asked_only_about_a_contested_file(
    folder: Path, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Most files have one reader, and asking can mean reading every note."""
    asked: list[str] = []

    def _of(_self: FileReaders, path: str) -> set[str]:
        asked.append(path)
        return set()

    monkeypatch.setattr(FileReaders, "of", _of)
    (folder / "page.md").write_text("# Page\n\nOne reader.\n", encoding="utf-8")

    _process(folder, vault)

    assert sorted(path.rsplit("/", 1)[-1] for path in asked) == [
        "lamp.txt",
        "page.html",
        "plants.csv",
        "tool.py",
    ]


def test_the_command_says_what_it_left_alone(folder: Path, vault: Path) -> None:
    """Otherwise ``0 created`` looks like a failure."""
    _ingest("document", folder, vault)

    result = CliRunner().invoke(
        app,
        [
            *("ingest", "--type", "generic", "--yes"),
            *("--input", str(folder / "lamp.txt"), "--vault", str(vault)),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "1 file(s) already have a note" in " ".join(result.output.split())
