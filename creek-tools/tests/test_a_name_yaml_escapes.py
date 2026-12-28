"""A link in a note's header names the page YAML says it does (#2564)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.clean.hygiene import BrokenLinkScanner
from creek.purge.engine import PurgeEngine
from creek.vault.links import extract_wikilinks

if TYPE_CHECKING:
    from pathlib import Path

_NAMES = (
    "Neighbors' garden",
    "The tomatoes, the neighbours and everything that grew in the long bed "
    "behind the house that summer",
)


def _note(path: Path, **header: object) -> None:
    """Write a note the way Creek does, with *header* as YAML."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.dumps(frontmatter.Post("Dug.", **header)))


@pytest.mark.parametrize("name", _NAMES)
def test_a_thread_with_such_a_name_is_no_broken_link(tmp_path: Path, name: str) -> None:
    """YAML doubles an apostrophe and folds a long name; neither breaks a link."""
    _note(tmp_path / f"02-Threads/Active/{name}.md", type="thread", title=name)
    note = tmp_path / "01-Fragments/Journal/dug.md"
    _note(note, type="fragment", threads=[f"[[{name}]]"])

    assert f"[[{name}]]" not in note.read_text()
    assert extract_wikilinks(note.read_text()) == [name]
    assert BrokenLinkScanner().scan(tmp_path).total_broken == 0


@pytest.mark.parametrize("name", _NAMES)
def test_an_erased_note_leaves_no_such_link(tmp_path: Path, name: str) -> None:
    """The link to an erased note stayed, with its title, when YAML escaped it."""
    erased = tmp_path / "01-Fragments/Journal/erased.md"
    _note(erased, type="fragment", id="frag-0123456789ab", title=name)
    other = tmp_path / "01-Fragments/Journal/other.md"
    _note(other, type="fragment", id="frag-ba9876543210", related=[f"[[{name}]]"])

    PurgeEngine(tmp_path).purge_fragment("frag-0123456789ab")

    assert not erased.exists()
    assert "[[" not in other.read_text()
