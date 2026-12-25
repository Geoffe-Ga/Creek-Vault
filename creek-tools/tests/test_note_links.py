"""Links open a page: Obsidian finds one by its file's name (#2455)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.generate.note_links import bare_note_ids, open_note_links
from creek.link.cluster_names import (
    drop_placeholder_pages,
    existing_pages,
    name_clusters,
    rename_member_links,
)
from creek.models import Eddy, Thread
from creek.vault.links import link_safe_name
from creek.vault.page_digest import stamp
from creek.vault.writer import VaultWriter
from tests.helpers import write_raw_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

_NOTES = "01-Fragments/Notes"
_OLD = "2026-12-18-Shared-Connection-Gardening"
_OLD_TITLE = "Shared Connection: Gardening"
_NEW_TITLE = "Shared Connection Gardening"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Three notes, each in a file named for its title, one of them intimate."""
    (tmp_path / "00-Creek-Meta").mkdir()
    for note_id, title, tier in (
        ("frag-1", "Low water: day 2", "open"),
        ("frag-2", "The dinner", "intimate"),
        ("frag-3", "Rent", "personal"),
    ):
        write_raw_fragment_file(tmp_path, _NOTES, note_id, title, privacy_tier=tier)
        written = tmp_path / _NOTES / f"{note_id}.md"
        written.rename(written.with_name(f"{link_safe_name(title)}.md"))
    return tmp_path


@pytest.mark.parametrize(
    ("written", "saved"),
    [
        ("- [[frag-1]]", "- [[Low water day 2|Low water day 2]]"),
        ("- [[frag-3|the rent]]", "- [[Rent|the rent]]"),
        ("- [[frag-2]]", "- frag-2"),
        ("- [[frag-9]]", "- frag-9"),
        ("- [[frag-9|a lost page]]", "- a lost page"),
        ("- [[Rent]] and [[Rent|this]]", "- [[Rent]] and [[Rent|this]]"),
    ],
)
def test_a_report_links_the_file(vault: Path, written: str, saved: str) -> None:
    """Its title never names an intimate note, or one that is gone."""
    assert open_note_links(written, vault) == saved


def test_a_link_in_a_table_holds_no_bar(vault: Path) -> None:
    """``|`` would end the cell."""
    row = "| river | 1 | [[frag-1]] |"

    assert open_note_links(row, vault, in_table=True) == (
        "| river | 1 | [[Low water day 2]] |"
    )


@pytest.mark.parametrize("before", ["- [[frag-1]] says", "- [[frag-2]]", "- frag-3"])
def test_a_kept_id_gives_the_line_back(vault: Path, before: str) -> None:
    """Which is how a rebuilt page is told from an edited one."""
    after = open_note_links(before, vault, keep_ids=True)

    assert "frag-" in after
    assert bare_note_ids(after) == bare_note_ids(before)


@pytest.mark.parametrize(
    ("title", "safe"),
    [
        ("Shared Connection: Gardening", "Shared Connection Gardening"),
        ("either/or?", "either or"),
        ("...and then", "and then"),
        ("Žluťoučký kůň, 2023", "Žluťoučký kůň, 2023"),
        ("a\nb\t#c", "a b c"),
    ],
)
def test_a_title_a_file_can_have(title: str, safe: str) -> None:
    """Nothing a link or a file system gives a meaning to."""
    assert link_safe_name(title) == safe


def test_a_thread_and_an_eddy_are_saved_under_their_titles(vault: Path) -> None:
    """Every note in one links it by its title."""
    writer = VaultWriter(vault_path=vault)

    assert writer.write_thread(Thread(title="Low water")).name == "Low water.md"
    assert writer.write_eddy(Eddy(title="Quince")).name == "Quince.md"


def _old_page(vault: Path, *, edited: bool = False) -> Eddy:
    """An eddy page as Creek saved it before, and the eddy it is for."""
    eddy = Eddy(id="eddy-1", title=_OLD_TITLE)
    page = vault / "03-Eddies" / f"{_OLD}.md"
    page.parent.mkdir()
    post = frontmatter.Post(content="A summary.\n", **eddy.model_dump(mode="json"))
    page.write_bytes(stamp(frontmatter.dumps(post).encode()))
    if edited:
        page.write_text(page.read_text("utf-8") + "My own words.\n", encoding="utf-8")
    return Eddy(id="eddy-1", title="Notes, Dec 2026")


def test_a_page_no_link_opened_is_saved_again(vault: Path) -> None:
    """And the links to it move to the name it has now."""
    eddy = _old_page(vault)
    pages = existing_pages(vault, "eddy")

    outcome = name_clusters([eddy], {}, namer=None, pages=pages, kind="eddy")
    outcome = drop_placeholder_pages([eddy], outcome, pages)
    VaultWriter(vault_path=vault).write_eddy(eddy)

    saved = [page.stem for page in (vault / "03-Eddies").glob("*.md")]
    links = rename_member_links([f"[[{_OLD_TITLE}]]"], outcome.renamed)
    assert saved == [_NEW_TITLE]
    assert links == [f"[[{_NEW_TITLE}]]"]
    assert outcome.pending == 0


def test_a_page_its_owner_edited_stays_as_it_is(vault: Path) -> None:
    """Saving it again would lose what they wrote."""
    eddy = _old_page(vault, edited=True)
    pages = existing_pages(vault, "eddy")

    outcome = name_clusters([eddy], {}, namer=None, pages=pages, kind="eddy")

    assert eddy.title == _OLD_TITLE
    assert outcome.renamed == {}


def test_an_eddy_is_not_given_a_threads_title(vault: Path) -> None:
    """A link names no folder, so two pages can't share one."""
    eddy = _old_page(vault)
    pages = existing_pages(vault, "eddy")

    name_clusters(
        [eddy],
        {},
        namer=None,
        pages=pages,
        kind="eddy",
        taken=[_NEW_TITLE.upper()],
    )

    assert eddy.title == f"{_NEW_TITLE} (2)"
