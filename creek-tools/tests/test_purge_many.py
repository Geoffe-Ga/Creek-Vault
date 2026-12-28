"""Purging many notes reads the vault once and erases exactly the same (#2503).

The same vault is purged twice, once with the walk for every note that a purge
of one still makes and once with what the vault was read for, and everything
left on disk and everything reported has to agree.
"""

from __future__ import annotations

import shutil
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from creek.purge.engine import PurgeEngine
from creek.purge.references import PageReferences
from creek.scaffold import scaffold_vault

if TYPE_CHECKING:
    from pathlib import Path

    import frontmatter

    from creek.purge.engine import PurgeResult


class _Walking(PurgeEngine):
    """The engine as it was: every note looks through the vault by itself."""

    def _purge_each(
        self, matches: list[tuple[Path, frontmatter.Post]], result: PurgeResult
    ) -> None:
        for frag_file, post in matches:
            self._purge_single(frag_file, post, result)


def _write(vault: Path, relpath: str, header: str, body: str) -> Path:
    """Write one page."""
    path = vault / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{header.strip()}\n---\n{body}\n", encoding="utf-8")
    return path


def _note(
    vault: Path, stem: str, platform: str, header: str = "", body: str = ""
) -> None:
    """Write one note of a platform, called after its file but not quite."""
    _write(
        vault,
        f"01-Fragments/Messages/{stem}.md",
        f"id: frag-{stem}\ntitle: The {stem}\ncreated: '2024-01-02'\n"
        f"source:\n  platform: {platform}\n{header}",
        body or f"What {stem} says.",
    )


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    """A vault whose pages name the doomed notes every way there is."""
    root = tmp_path / "vault"
    scaffold_vault(root)
    kept_file = "  original_file: scans/tide.png\n"
    _note(root, "heron", "discord", "aliases: [Grey one]\nthreads: [thr-1]\n")
    _note(root, "otter", "discord", "threads: [thr-1, thr-2]\neddies: [ed-1]\n")
    _note(root, "kelp", "discord", body="See [[The heron]] and frag-otter.")
    _note(root, "Heron", "essay", body="A survivor, named as the heron is.")
    _write(
        root,
        "01-Fragments/Messages/odd.md",
        "id: an odd id\ntitle: Odd\ncreated: '2024-01-02'\n"
        "source:\n  platform: discord",
        "Its id is not one word.",
    )
    _write(
        root,
        "01-Fragments/Images/scan.md",
        "id: frag-scan\ntitle: Tide\ncreated: '2024-01-02'\nsource:\n"
        f"  platform: discord\n{kept_file}",
        "![[tide.png]]",
    )
    for number, folder in (
        ("thr-1", "02-Threads/Active"),
        ("thr-2", "02-Threads/Active"),
    ):
        _write(
            root,
            f"{folder}/{number}.md",
            f"id: {number}\nfragment_count: 3",
            "- [[heron]]\n- [[the OTTER|a friend]]\n- [[Heron]]",
        )
    _write(root, "03-Eddies/ed-1.md", "id: ed-1\nfragment_count: 1", "[[otter]]")
    _write(
        root,
        "04-Praxis/alone.md",
        "type: praxis\ntitle: Alone\nderived_from: [frag-heron]",
        "From one.",
    )
    _write(
        root,
        "04-Praxis/shared.md",
        "type: praxis\ntitle: Shared\nderived_from: [frag-heron, frag-otter, frag-x]",
        "From several.",
    )
    _write(
        root,
        "08-Decisions/crossing.md",
        "title: Crossing",
        "[a bird](../01-Fragments/Messages/heron.md) and [[Grey One#Wing]], "
        "[both](The%20otter.md 'swims'), an odd id, frag-heron-2, frag-kelp.\n"
        "Split: [[The [[heron]]kelp]].\n[Alpha](Alpha Notes.md) ![[tide.png]]",
    )
    return root


def _left(vault: Path) -> dict[str, bytes]:
    """Return every page still in the vault, but for the audit's own times."""
    return {
        str(path.relative_to(vault)): path.read_bytes()
        for path in sorted(vault.rglob("*.md"))
    }


def _said(result: PurgeResult, vault: Path) -> dict[str, Any]:
    """Return what a purge reported, without where the vault stood."""
    said = result.model_dump()
    said["deleted_files"] = [
        path.removeprefix(str(vault)) for path in said["deleted_files"]
    ]
    return {key: value for key, value in said.items() if "time" not in key}


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("operation", ["source", "dates"])
def test_one_reading_erases_what_a_walk_for_each_note_did(
    vault: Path, tmp_path: Path, operation: str, dry_run: bool
) -> None:
    """The same pages, the same bytes, the same counts."""
    twin = tmp_path / "twin"
    shutil.copytree(vault, twin)

    def purge(engine: PurgeEngine) -> PurgeResult:
        if operation == "source":
            return engine.purge_source("discord")
        return engine.purge_daterange(date(2024, 1, 1), date(2024, 1, 3))

    walked = purge(_Walking(twin, dry_run=dry_run))
    read_once = purge(PurgeEngine(vault, dry_run=dry_run))

    assert _said(read_once, vault) == _said(walked, twin)
    assert _left(vault) == _left(twin)
    # And there was something to agree about.
    assert read_once.fragments_affected >= 5
    assert read_once.wikilinks_removed >= 5
    assert read_once.markdown_links_removed == 2
    assert read_once.praxis_pages_removed == 1
    assert read_once.threads_updated == 3


@pytest.mark.parametrize("listed", ["thr-1", "'[[Tide marks]]'", "'[[THR-1|tides]]'"])
@pytest.mark.parametrize("notes", [1, 2])
def test_a_thread_stops_counting_erased_notes(
    vault: Path, listed: str, notes: int
) -> None:
    """The linker lists a thread by link, and only an id was looked for (#2504)."""
    page = vault / "02-Threads" / "Active" / "thr-1.md"
    page.write_text(
        "---\nid: thr-1\ntitle: Tide marks\nfragment_count: 5\n---\nTides.\n",
        encoding="utf-8",
    )
    for number in range(notes):
        _note(vault, f"n{number}", "chatgpt", f"threads: [{listed}]\n")

    result = PurgeEngine(vault).purge_source("chatgpt")

    assert result.threads_updated == notes
    assert f"fragment_count: {5 - notes}\n" in page.read_text(encoding="utf-8")


def test_a_note_named_alike_keeps_its_own_links(vault: Path) -> None:
    """``[[Heron]]`` is the survivor's, and only its case tells."""
    PurgeEngine(vault).purge_source("discord")

    thread = (vault / "02-Threads" / "Active" / "thr-1.md").read_text(encoding="utf-8")
    assert "[[Heron]]" in thread
    assert "[[heron]]" not in thread


@pytest.mark.parametrize("notes", [3, 12])
def test_the_vault_is_walked_as_often_for_three_notes_as_for_twelve(
    vault: Path, monkeypatch: pytest.MonkeyPatch, notes: int
) -> None:
    """The cost that made a purge of thirty thousand take weeks."""
    for number in range(notes):
        _note(vault, f"n{number}", "chatgpt")
    walks: list[int] = []
    walk = PurgeEngine._list_vault_md_files

    def counted(self: PurgeEngine) -> list[Path]:
        walks.append(1)
        return walk(self)

    monkeypatch.setattr(PurgeEngine, "_list_vault_md_files", counted)

    result = PurgeEngine(vault).purge_source("chatgpt")

    assert result.fragments_affected == notes
    assert len(walks) == 1


def test_an_id_that_was_not_looked_for_is_not_answered(tmp_path: Path) -> None:
    """``None`` means that only a walk can say, unlike a page list of none."""
    page = tmp_path / "a.md"
    references = PageReferences(
        [page],
        ids=["frag-1", "two words"],
        read=lambda _page: b"frag-1 two words frag-10",
        links_in=lambda _data: [],
        names_of=lambda one: [one.stem],
    )

    assert references.mentioning("frag-1") == [page]
    assert references.mentioning("two words") is None
    assert references.mentioning("frag-10") is None


def test_a_page_that_cannot_be_read_still_has_its_name(tmp_path: Path) -> None:
    """Its name shelters a link even when its words are out of reach."""
    page = tmp_path / "Alpha.md"
    references = PageReferences(
        [page],
        ids=["frag-1"],
        read=lambda _page: None,
        links_in=lambda _data: ["never asked"],
        names_of=lambda one: [one.stem],
    )

    assert references.claimants(["alpha"]) == {(page, "Alpha")}
    assert not references.linking(["never asked"])
    assert references.mentioning("frag-1") == []
