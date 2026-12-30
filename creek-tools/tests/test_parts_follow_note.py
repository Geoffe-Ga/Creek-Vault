"""The parts of a split note go where the note goes (#2589)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.purge.engine import PurgeEngine
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from pathlib import Path

LOW = "I have nothing left this month."
UP = "A little strength comes back each week."
WHOLE = f"{LOW}\n\n{UP}"


def _fragment(name: str, **more: object) -> Fragment:
    """Return a note called *name*, or a part of one."""
    return Fragment(
        id=f"frag-{name}",
        title=name,
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        **more,  # type: ignore[arg-type]
    )


NOTE = _fragment("year", child_ids=["frag-low", "frag-up"])


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault with one note in two parts, the second in a part of its own."""
    for folder in ("00-Creek-Meta", "01-Fragments"):
        (tmp_path / folder).mkdir()
    writer = VaultWriter(vault_path=tmp_path)
    sorted_ = {"classification_method": "llm"}
    writer.write_fragment(NOTE, WHOLE, extra_frontmatter=sorted_)
    for part, body in (
        (_fragment("low", parent_id="frag-year"), LOW),
        (_fragment("up", parent_id="frag-year", child_ids=["frag-word"]), UP),
        (_fragment("word", parent_id="frag-up"), "strength"),
        (_fragment("other"), "Something else."),
    ):
        writer.write_fragment(part, body, extra_frontmatter=sorted_)
    return tmp_path


def _live(vault: Path) -> dict[str, frontmatter.Post]:
    """Return every live note by its title."""
    pages = (vault / "01-Fragments").rglob("*.md")
    posts = [frontmatter.loads(page.read_text(encoding="utf-8")) for page in pages]
    return {str(post["title"]): post for post in posts}


def _aside(vault: Path) -> list[str]:
    """Return the titles of the notes that were set aside."""
    folder = vault / "10-Liminal" / "Orphaned"
    return sorted(page.stem.split("-")[-1] for page in folder.glob("*.md"))


def test_erasing_a_note_erases_its_parts(vault: Path) -> None:
    """None of the words it was asked to erase stay behind."""
    result = PurgeEngine(vault).purge_fragment("frag-year")
    assert list(_live(vault)) == ["other"]
    assert result.fragments_affected == 4


def test_a_dry_run_counts_the_parts_and_erases_nothing(vault: Path) -> None:
    """The number shown first is the number that goes."""
    result = PurgeEngine(vault, dry_run=True).purge_fragment("frag-year")
    assert result.fragments_affected == 4
    assert len(_live(vault)) == 5


def test_erasing_a_part_leaves_its_note(vault: Path) -> None:
    """Only what stands below it goes with it."""
    PurgeEngine(vault).purge_fragment("frag-up")
    assert sorted(_live(vault)) == ["low", "other", "year"]


def test_a_note_and_its_parts_are_each_erased_once(vault: Path) -> None:
    """A purge by source finds the parts itself, and doesn't count them twice."""
    result = PurgeEngine(vault).purge_source("markdown")
    assert _live(vault) == {}
    assert result.fragments_affected == 5


def test_notes_that_name_each_other_end_the_search(vault: Path) -> None:
    """A header someone edited into a ring is no trouble."""
    for path in (vault / "01-Fragments").rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        if "id: frag-year\n" in text and "parent_id: null" in text:
            path.write_text(text.replace("parent_id: null", "parent_id: frag-word"))
    PurgeEngine(vault).purge_fragment("frag-year")
    assert list(_live(vault)) == ["other"]


def test_an_edit_removes_the_parts_and_asks_for_a_new_sort(vault: Path) -> None:
    """The old words are gone, and the note gets a phase of its own again."""
    writer = VaultWriter(vault_path=vault)
    writer.update_fragment(NOTE, f"{WHOLE} Slowly.")
    live = _live(vault)
    assert sorted(live) == ["other", "year"]
    assert live["year"]["child_ids"] == []
    assert "classification_method" not in live["year"]
    assert live["other"]["classification_method"] == "llm"
    assert _aside(vault) == []


def test_the_same_text_again_changes_nothing(vault: Path) -> None:
    """A rewrite that says the same keeps the parts and the sort."""
    VaultWriter(vault_path=vault).update_fragment(NOTE, f"{WHOLE}\n")
    live = _live(vault)
    assert len(live) == 5
    assert live["year"]["classification_method"] == "llm"


def test_a_part_the_owner_wrote_in_is_set_aside(vault: Path) -> None:
    """What they added is theirs, and Creek doesn't delete it."""
    (page,) = (
        path
        for path in (vault / "01-Fragments").rglob("*.md")
        if "id: frag-low" in path.read_text(encoding="utf-8")
    )
    page.write_text(page.read_text(encoding="utf-8") + "\n\nMy own remark.\n")
    VaultWriter(vault_path=vault).update_fragment(NOTE, "All new.")
    assert sorted(_live(vault)) == ["other", "year"]
    assert _aside(vault) == ["low"]


def test_the_parts_are_set_aside_and_come_back_with_their_note(vault: Path) -> None:
    """A source that is gone takes all of them, and one that returns brings them."""
    writer = VaultWriter(vault_path=vault)
    writer.tomb_fragment("frag-year")
    assert list(_live(vault)) == ["other"]
    assert _aside(vault) == ["low", "up", "word", "year"]
    writer.restore_fragment(NOTE)
    assert len(_live(vault)) == 5
    assert _aside(vault) == []


def test_a_part_already_gone_is_no_trouble(vault: Path) -> None:
    """A part the owner deleted is not missed."""
    writer = VaultWriter(vault_path=vault)
    for path in (vault / "01-Fragments").rglob("*.md"):
        if "id: frag-low" in path.read_text(encoding="utf-8"):
            path.unlink()
    writer.update_fragment(NOTE, "All new.")
    assert sorted(_live(vault)) == ["other", "year"]


def _edit(vault: Path, title: str, **header: object) -> Path:
    """Change the header of a note the way its owner does, and return its file."""
    for path in (vault / "01-Fragments").rglob("*.md"):
        post = frontmatter.loads(path.read_text(encoding="utf-8"))
        if post["title"] == title:
            post.metadata.update(header)
            path.write_text(frontmatter.dumps(post), encoding="utf-8")
            return path
    raise AssertionError(title)


@pytest.mark.parametrize("part", ["low", "word"])
@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("mark", ["intimate", "Intimat"])
def test_an_edited_note_takes_over_the_mark_of_a_part(
    vault: Path, part: str, mark: str, *, moved: bool
) -> None:
    """The new text can say the same words, and the marked copy is gone (#2627)."""
    page = _edit(vault, part, privacy_tier=mark)
    if moved:
        folder = vault / "01-Fragments" / "Mine"
        folder.mkdir()
        page.rename(folder / page.name)
    VaultWriter(vault_path=vault).update_fragment(NOTE, f"{WHOLE} Slowly.")
    live = _live(vault)
    assert live["year"]["privacy_tier"] == "intimate"
    assert live["year"]["voice_proxy_eligible"] is False


def test_a_looser_part_loosens_nothing(vault: Path) -> None:
    """Only the owner lowers a note's mark."""
    _edit(vault, "low", privacy_tier="open")
    _edit(vault, "year", privacy_tier="personal")
    VaultWriter(vault_path=vault).update_fragment(NOTE, "All new.")
    assert _live(vault)["year"]["privacy_tier"] == "personal"


def test_the_same_text_again_takes_over_no_mark(vault: Path) -> None:
    """The parts are still there, and each has its own."""
    _edit(vault, "low", privacy_tier="intimate")
    VaultWriter(vault_path=vault).update_fragment(NOTE, f"{WHOLE}\n")
    assert _live(vault)["year"]["privacy_tier"] != "intimate"


def test_a_part_nobody_can_read_stops_the_edit(vault: Path) -> None:
    """It may be marked, so the note stays as it was until the owner mends it."""
    page = _edit(vault, "low", privacy_tier="intimate")
    broken = page.read_text(encoding="utf-8").replace("tags:", "tags: [", 1)
    page.write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError, match=page.name):
        VaultWriter(vault_path=vault).update_fragment(NOTE, "All new.")
    (year,) = (vault / "01-Fragments").rglob("*year*.md")
    assert frontmatter.load(str(year)).content == WHOLE
    # The same text again takes no part away, so it needs none of them.
    assert VaultWriter(vault_path=vault).update_fragment(NOTE, f"{WHOLE}\n") == year


@pytest.mark.parametrize("change", ["tag", "bare tag", "comment", "folder"])
def test_a_part_the_owner_kept_something_in_is_set_aside(
    vault: Path, change: str
) -> None:
    """A tag, a line in its header, or a place of their own is theirs."""
    if change == "folder":
        page = _edit(vault, "low")
        folder = vault / "01-Fragments" / "Mine"
        folder.mkdir()
        page.rename(folder / page.name)
    else:
        mine = {"tag": {"tags": ["keep"]}, "bare tag": {"tags": 2026}}
        _edit(vault, "low", **mine.get(change, {"mine": 1}))
    VaultWriter(vault_path=vault).update_fragment(NOTE, "All new.")
    assert sorted(_live(vault)) == ["other", "year"]
    assert _aside(vault) == ["low"]


def test_parts_that_name_each_other_end_an_edit(vault: Path) -> None:
    """A header someone edited into a ring is no trouble here either."""
    _edit(vault, "word", child_ids=["frag-up", "frag-year"], privacy_tier="intimate")
    VaultWriter(vault_path=vault).update_fragment(NOTE, "All new.")
    assert _live(vault)["year"]["privacy_tier"] == "intimate"
