"""A pass over one folder says nothing about the others (#2449).

One ledger holds every Markdown file from everywhere, and a file that is in it
and not in the folder being read was taken for deleted.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from creek.main import app

if TYPE_CHECKING:
    from pathlib import Path


_PAGES = ("letters/ines", "letters/2019/tomas", "journal/monday", "journal/may/1")
_ALL = {"ines", "tomas", "monday", "1"}


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A new vault, and two folders of pages beside it."""
    root = tmp_path / "vault"
    result = CliRunner().invoke(app, ["init", "--vault", str(root)])
    assert result.exit_code == 0, result.output
    for page in _PAGES:
        file = tmp_path / f"{page}.md"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"# {file.stem}\n\nPage {page}.\n", encoding="utf-8")
    return root


def _import(vault: Path, source: Path) -> str:
    """Import a folder or a file as its owner would."""
    argv = ["ingest", "--type", "markdown", "--input", str(source), "--yes"]
    result = CliRunner().invoke(app, [*argv, "--vault", str(vault)])
    assert result.exit_code == 0, result.output
    return result.output


def _notes(vault: Path, folder: str = "01-Fragments") -> set[str]:
    """The title of every note under *folder*."""
    texts = [note.read_text("utf-8") for note in (vault / folder).rglob("*.md")]
    return {text.split("title: ")[1].split("\n")[0].strip("'") for text in texts}


def test_importing_a_second_folder_leaves_the_first_alone(
    vault: Path, tmp_path: Path
) -> None:
    """And so does importing the first one again."""
    for folder in ("letters", "journal", "letters"):
        _import(vault, tmp_path / folder)

    assert _notes(vault) == _ALL
    assert _notes(vault, "10-Liminal/Orphaned") == set()


def test_importing_one_part_of_a_folder_leaves_the_rest_alone(
    vault: Path, tmp_path: Path
) -> None:
    """``letters/2019`` is where one of the letters is."""
    _import(vault, tmp_path / "letters")

    _import(vault, tmp_path / "letters" / "2019")

    assert _notes(vault) == {"ines", "tomas"}


@pytest.mark.parametrize("gone", ["letters/ines.md", "letters/2019"])
def test_what_is_deleted_from_a_folder_is_still_set_aside(
    vault: Path, tmp_path: Path, gone: str
) -> None:
    """A page, or a whole folder of them, that its owner threw away."""
    for folder in ("letters", "journal"):
        _import(vault, tmp_path / folder)
    thrown_away = tmp_path / gone
    if thrown_away.is_dir():
        shutil.rmtree(thrown_away)
    else:
        thrown_away.unlink()

    said = _import(vault, tmp_path / "letters")

    orphan = "ines" if gone.endswith(".md") else "tomas"
    assert "1 tombed" in said
    assert _notes(vault, "10-Liminal/Orphaned") == {orphan}
    assert _notes(vault) == _ALL - {orphan}


def test_one_page_imported_by_itself_still_belongs_to_its_folder(
    vault: Path, tmp_path: Path
) -> None:
    """A single file doesn't change which folder its page came with."""
    _import(vault, tmp_path / "letters")
    _import(vault, tmp_path / "letters" / "2019" / "tomas.md")
    shutil.rmtree(tmp_path / "letters" / "2019")

    _import(vault, tmp_path / "letters")

    assert _notes(vault, "10-Liminal/Orphaned") == {"tomas"}


def test_a_folder_inside_the_vault_is_one_folder_too(
    vault: Path, tmp_path: Path
) -> None:
    """Its files are known by their path in the vault, not by a digest."""
    inbox = vault / "00-Creek-Meta" / "Inbound"
    for folder in ("letters", "journal"):
        shutil.copytree(tmp_path / folder, inbox / folder)
        _import(vault, inbox / folder)
    shutil.rmtree(inbox / "letters" / "2019")

    _import(vault, inbox / "letters")

    assert _notes(vault) == _ALL - {"tomas"}


def test_notes_set_aside_by_mistake_come_back(vault: Path, tmp_path: Path) -> None:
    """What an earlier Creek did to a first folder, importing it again undoes."""
    _import(vault, tmp_path / "letters")
    parked = tmp_path / "parked"
    (tmp_path / "letters").rename(parked)
    (tmp_path / "letters").mkdir()
    _import(vault, tmp_path / "letters")
    assert _notes(vault) == set()
    (tmp_path / "letters").rmdir()
    parked.rename(tmp_path / "letters")
    _import(vault, tmp_path / "journal")

    _import(vault, tmp_path / "letters")

    assert _notes(vault) == _ALL
