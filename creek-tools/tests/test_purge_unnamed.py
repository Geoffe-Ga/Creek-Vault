"""An erasure must reach ``10-Liminal/Unnamed`` and the digest that quotes it (#2369).

A fragment note moved or copied into ``10-Liminal/Unnamed`` by hand is read by
``creek report --type unnamed``, whose weekly digest holds its title and up to
200 characters of its body. A scoped purge looked under ``01-Fragments`` only.
Every digest here is written by its own generator, and the assertions are on
the bytes left on disk.
"""

from __future__ import annotations

import re
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import EmbeddingsConfig
from creek.generate.unnamed import UnnamedDigestGenerator
from creek.link.embeddings import EmbeddingLinker
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek.purge import unnamed_notes
from creek.purge.engine import PURGED_MARKER, PurgeEngine
from creek.scaffold import scaffold_vault
from creek_mcp.tools.purge import purge_daterange_tool, purge_source_tool
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from collections.abc import Callable

    from creek.purge.engine import PurgeResult

ERASED = "frag-2369e0"
OTHER = "frag-2369f1"
TITLE = "QZVKX-TITLE-2369"
"""The erased fragment's title."""
BODY = "QZVKX-BODY-2369 and the rest of the thought."
"""The erased fragment's body, short enough for the digest to quote whole."""
WEEK = date(2026, 2, 9)
"""The Monday of the week both notes were written in."""
NEXT_WEEK = WEEK + timedelta(days=7)
LATER = WEEK + timedelta(days=70)
"""A week outside every scope below."""
ORIGINAL = "/exports/2369.md"
ELEVATED = "test-elevated-secret-" + "b" * 20


def _write(
    vault: Path,
    fragment_id: str,
    title: str,
    body: str,
    *,
    platform: SourcePlatform = SourcePlatform.JOURNAL,
    tier: PrivacyTier = PrivacyTier.PERSONAL,
    week: date = WEEK,
) -> Path:
    """Write one fragment note under ``01-Fragments``, named after its title."""
    when = datetime.combine(week, datetime.min.time(), tzinfo=UTC)
    original = ORIGINAL if fragment_id == ERASED else None
    path = write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=fragment_id,
            title=title,
            source=FragmentSource(platform=platform, original_file=original),
            created=when,
            ingested=when,
            privacy_tier=tier,
        ),
        body=body,
    )
    return path.rename(path.with_name(f"2026-02-09-{title}.md"))


def _unnamed(vault: Path) -> Path:
    """Return the folder the digest reads."""
    return vault / "10-Liminal" / "Unnamed"


def _digest(vault: Path, week: date = WEEK) -> Path:
    """Have the generator write one week's digest."""
    linker = EmbeddingLinker(config=EmbeddingsConfig())
    return UnnamedDigestGenerator(embedding_linker=linker).generate_weekly_digest(
        vault, week
    )


def _without_ids(digest: Path) -> None:
    """Turn *digest* into one written before digests kept their notes' ids."""
    text = digest.read_text(encoding="utf-8")
    digest.write_text(re.sub(r" %%[^%]*%%", "", text), encoding="utf-8")


def _holding(vault: Path, *needles: str) -> list[str]:
    """Return every file of the vault, of any kind, that holds a needle."""
    probes = [needle.encode() for needle in needles]
    return [
        str(path.relative_to(vault))
        for path in sorted(vault.rglob("*"))
        if path.is_file() and any(probe in path.read_bytes() for probe in probes)
    ]


def _bytes(vault: Path) -> dict[Path, bytes]:
    """Return every note of the vault with its bytes."""
    return {path: path.read_bytes() for path in vault.rglob("*.md")}


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault with the note to erase, and one of another platform and month."""
    root = tmp_path / "vault"
    scaffold_vault(root)
    _write(root, ERASED, TITLE, BODY)
    return root


@pytest.fixture
def copied(vault: Path) -> Path:
    """The vault, with the note copied where the digest reads it."""
    note = next((vault / "01-Fragments").rglob(f"*{TITLE}.md"))
    shutil.copy(note, _unnamed(vault) / "copy.md")
    return vault


SCOPES: dict[str, Callable[[PurgeEngine], PurgeResult]] = {
    "fragment": lambda engine: engine.purge_fragment(ERASED),
    "source": lambda engine: engine.purge_source("journal"),
    "source-path": lambda engine: engine.purge_source_path(ORIGINAL),
    "daterange": lambda engine: engine.purge_daterange(WEEK, WEEK),
}
"""Every purge of less than the whole vault."""

every_scope = pytest.mark.parametrize("scope", SCOPES)


@every_scope
@pytest.mark.parametrize("moved", [False, True], ids=["copied", "moved"])
@pytest.mark.parametrize("ids_kept", [True, False], ids=["ids", "no-ids"])
def test_a_purge_erases_the_note_and_the_digest(
    copied: Path, scope: str, moved: bool, ids_kept: bool
) -> None:
    """Neither the title nor the body is left in any file."""
    note = next((copied / "01-Fragments").rglob(f"*{TITLE}.md"))
    if moved:
        note.unlink()
    digest = _digest(copied)
    if not ids_kept:
        _without_ids(digest)
    assert len(_holding(copied, TITLE, BODY)) >= (2 if moved else 3)

    result = SCOPES[scope](PurgeEngine(copied))

    assert _holding(copied, TITLE, BODY) == []
    assert not digest.exists()
    assert result.affected_fragment_ids == [ERASED]
    assert result.fragments_affected == (1 if moved else 2)
    assert str(digest) in result.deleted_files
    assert result.outcome_status == "complete"


@every_scope
@pytest.mark.parametrize("notes", [1, 3])
def test_a_dry_run_counts_the_same_and_changes_nothing(
    copied: Path, scope: str, notes: int
) -> None:
    """Three notes share the digest, and each of them meets it."""
    for number in range(1, notes):
        sibling = _write(copied, f"frag-2369a{number}", f"Sibling {number}", "x")
        shutil.copy(sibling, _unnamed(copied) / f"sibling-{number}.md")
    digest = _digest(copied)
    before = _bytes(copied)

    preview = SCOPES[scope](PurgeEngine(copied, dry_run=True))

    assert _bytes(copied) == before
    applied = SCOPES[scope](PurgeEngine(copied))
    assert preview.model_dump(exclude={"dry_run"}) == applied.model_dump(
        exclude={"dry_run"}
    )
    assert applied.deleted_files.count(str(digest)) == 1


@every_scope
def test_a_copy_goes_with_its_fragment_even_where_the_scope_misses_it(
    copied: Path, scope: str
) -> None:
    """An edited copy is still the fragment that is being erased."""
    copy = _unnamed(copied) / "copy.md"
    post = frontmatter.load(str(copy))
    post["source"] = {"platform": "essay"}
    post["created"] = "2020-01-01"
    copy.write_text(frontmatter.dumps(post), encoding="utf-8")

    SCOPES[scope](PurgeEngine(copied))

    assert _holding(copied, TITLE, BODY) == []


@every_scope
def test_a_part_kept_there_goes_with_its_note(copied: Path, scope: str) -> None:
    """A part of the note, moved beside the digest, holds the note's own words."""
    part = _write(
        copied,
        "frag-2369a2",
        "a part",
        BODY,
        platform=SourcePlatform.MARKDOWN,
        week=LATER,
    )
    post = frontmatter.loads(part.read_text(encoding="utf-8"))
    post["parent_id"] = ERASED
    moved = _unnamed(copied) / part.name
    moved.write_text(frontmatter.dumps(post), encoding="utf-8")
    part.unlink()
    _digest(copied)
    _digest(copied, LATER)

    SCOPES[scope](PurgeEngine(copied))

    assert _holding(copied, TITLE, BODY) == []


@every_scope
def test_a_note_set_aside_goes_with_its_copy(copied: Path, scope: str) -> None:
    """The note whose source went is erased with the copy the digest read."""
    note = next((copied / "01-Fragments").rglob(f"*{TITLE}.md"))
    aside = copied / "10-Liminal" / "Orphaned"
    aside.mkdir(parents=True, exist_ok=True)
    note.rename(aside / note.name)
    _digest(copied)

    SCOPES[scope](PurgeEngine(copied))

    assert _holding(copied, TITLE, BODY) == []


def test_every_digest_that_names_the_note_goes_and_no_other(copied: Path) -> None:
    """A week's digest that never saw the note keeps every byte."""
    kept = _write(copied, OTHER, "Harbour", "Boats.", week=NEXT_WEEK)
    shutil.copy(kept, _unnamed(copied) / "harbour.md")
    named = _digest(copied)
    unnamed = _digest(copied, NEXT_WEEK)
    before = unnamed.read_bytes()

    PurgeEngine(copied).purge_fragment(ERASED)

    assert not named.exists()
    assert unnamed.read_bytes() == before
    assert kept.exists()
    assert (_unnamed(copied) / "harbour.md").exists()


def test_a_note_called_the_same_keeps_its_digest(copied: Path) -> None:
    """The ids tell two notes with one title apart."""
    twin = _write(copied, OTHER, TITLE, "Other words.", week=NEXT_WEEK)
    shutil.move(twin, _unnamed(copied) / "twin.md")
    digest = _digest(copied, NEXT_WEEK)

    PurgeEngine(copied).purge_fragment(ERASED)

    assert digest.exists()


def test_the_digest_goes_after_the_note_was_moved_back_and_renamed(
    copied: Path,
) -> None:
    """What it quotes no longer looks like the note, and its id still does."""
    digest = _digest(copied)
    (_unnamed(copied) / "copy.md").unlink()
    note = next((copied / "01-Fragments").rglob(f"*{TITLE}.md"))
    post = frontmatter.load(str(note))
    post["title"], post.content = "Renamed", "Rewritten."
    note.unlink()
    note.with_name("renamed.md").write_text(frontmatter.dumps(post), encoding="utf-8")

    PurgeEngine(copied).purge_fragment(ERASED)

    assert not digest.exists()
    assert _holding(copied, TITLE, BODY) == []


@pytest.mark.parametrize("kept", ["title", "body"])
def test_an_older_digest_goes_by_the_title_or_the_words_it_quotes(
    copied: Path, kept: str
) -> None:
    """Before it kept ids, a digest named a note by its file and its title."""
    digest = _digest(copied)
    _without_ids(digest)
    (_unnamed(copied) / "copy.md").unlink()
    note = next((copied / "01-Fragments").rglob(f"*{TITLE}.md"))
    post = frontmatter.load(str(note))
    if kept == "title":
        post.content = "Rewritten."
    else:
        post["title"] = "Renamed"
    note.unlink()
    note.with_name("renamed.md").write_text(frontmatter.dumps(post), encoding="utf-8")

    PurgeEngine(copied).purge_fragment(ERASED)

    assert not digest.exists()


def test_an_intimate_note_is_found_by_its_bare_id(copied: Path) -> None:
    """The digest links no intimate note, and still quotes it."""
    copy = _unnamed(copied) / "copy.md"
    for note in (copy, next((copied / "01-Fragments").rglob(f"*{TITLE}.md"))):
        post = frontmatter.load(str(note))
        post["privacy_tier"] = "intimate"
        note.write_text(frontmatter.dumps(post), encoding="utf-8")
    digest = _digest(copied)
    assert f"- Link: {ERASED}\n" in digest.read_text(encoding="utf-8")

    PurgeEngine(copied).purge_fragment(ERASED)

    assert _holding(copied, TITLE, BODY) == []


@pytest.mark.parametrize("scrubbed", ["", f" {PURGED_MARKER}", f" [[{PURGED_MARKER}]]"])
def test_a_digest_an_earlier_purge_left_behind_is_cleared(
    copied: Path, scrubbed: str
) -> None:
    """Its link was taken out and the words it quoted were not."""
    digest = _digest(copied)
    text = digest.read_text(encoding="utf-8")
    digest.write_text(
        re.sub(r"(?m)^- Link:.*$", f"- Link:{scrubbed}", text), encoding="utf-8"
    )
    for note in _holding(copied, ERASED):
        (copied / note).unlink()
    _write(copied, OTHER, "Harbour", "Boats.")

    PurgeEngine(copied).purge_fragment(OTHER)

    assert _holding(copied, TITLE, BODY) == []


def test_the_owners_own_notes_there_are_left_alone(copied: Path) -> None:
    """A saved page, and a note kept beside the digests, name it and stay."""
    folder = _unnamed(copied)
    saved = folder / "saved.md"
    saved.write_text(
        f"---\ntype: unnamed\nid: {ERASED}\n---\n\nOwner prose.\n", encoding="utf-8"
    )
    beside = folder / "Digests" / "mine.md"
    beside.parent.mkdir(exist_ok=True)
    beside.write_text(
        f"---\ntype: note\n---\n\n- Link: {ERASED}\n\nOwner prose.\n", encoding="utf-8"
    )

    PurgeEngine(copied).purge_fragment(ERASED)

    assert "Owner prose." in saved.read_text(encoding="utf-8")
    assert "Owner prose." in beside.read_text(encoding="utf-8")


def test_a_copy_does_not_lower_its_threads_count_twice(copied: Path) -> None:
    """The thread counted one fragment, however many files hold it."""
    thread = copied / "02-Threads" / "Active" / "tides.md"
    thread.parent.mkdir(parents=True, exist_ok=True)
    thread.write_text(
        "---\nid: thread-1\nfragment_count: 5\n---\nTides.\n", encoding="utf-8"
    )
    for note in _holding(copied, ERASED):
        post = frontmatter.load(str(copied / note))
        post["threads"] = ["thread-1"]
        (copied / note).write_text(frontmatter.dumps(post), encoding="utf-8")

    result = PurgeEngine(copied).purge_fragment(ERASED)

    assert "fragment_count: 4\n" in thread.read_text(encoding="utf-8")
    assert result.threads_updated == 1


def test_an_interrupted_purge_leaves_a_copy_that_can_be_found_again(
    copied: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scrub must not take the id out of a copy it is about to delete."""
    unlink = Path.unlink
    copy = _unnamed(copied) / "copy.md"

    def _refused(self: Path, missing_ok: bool = False) -> None:
        if self == copy:
            raise PermissionError
        unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", _refused)
        with pytest.raises(PermissionError):
            PurgeEngine(copied).purge_fragment(ERASED)
    assert copy.exists()

    PurgeEngine(copied).purge_fragment(ERASED)

    assert _holding(copied, TITLE, BODY) == []


@every_scope
def test_a_link_to_the_note_goes_with_it(vault: Path, scope: str) -> None:
    """An alias in the folder is erased with what it points at."""
    note = next((vault / "01-Fragments").rglob(f"*{TITLE}.md"))
    home = _unnamed(vault) / "home.md"
    shutil.move(note, home)
    note.symlink_to(home)
    (_unnamed(vault) / "alias.md").symlink_to(home)
    _digest(vault)

    preview = SCOPES[scope](PurgeEngine(vault, dry_run=True))
    applied = SCOPES[scope](PurgeEngine(vault))

    assert preview.deleted_files == applied.deleted_files
    assert preview.fragments_affected == applied.fragments_affected == 3
    assert _holding(vault, TITLE, BODY) == []
    assert not note.is_symlink()
    assert not (_unnamed(vault) / "alias.md").is_symlink()


def test_a_folder_that_links_to_the_fragments_is_not_met_twice(vault: Path) -> None:
    """One file under two names is one note to erase."""
    shutil.rmtree(_unnamed(vault))
    _unnamed(vault).symlink_to(vault / "01-Fragments" / "Notes")

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert result.fragments_affected == 1
    assert _holding(vault, TITLE, BODY) == []


def test_two_notes_with_a_blank_id_are_not_one_fragment(vault: Path) -> None:
    """Nothing says that they are copies of each other."""
    for name, platform in (("doomed", "discord"), ("kept", "essay")):
        (vault / "01-Fragments" / f"{name}.md").write_text(
            f"---\nid: ' '\ntitle: {name}\nsource:\n  platform: {platform}\n---\nx\n",
            encoding="utf-8",
        )

    PurgeEngine(vault).purge_source("discord")

    assert not (vault / "01-Fragments" / "doomed.md").exists()
    assert (vault / "01-Fragments" / "kept.md").exists()


def test_a_note_linked_out_of_the_vault_is_never_reached(
    vault: Path, tmp_path: Path
) -> None:
    """The digest refuses such a note, and so does the purge."""
    outside = tmp_path / "outside.md"
    outside.write_text(
        f"---\ntype: fragment\nid: {ERASED}\ntitle: Theirs\n---\n\nTheirs.\n",
        encoding="utf-8",
    )
    (_unnamed(vault) / "alias.md").symlink_to(outside)

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert result.fragments_affected == 1
    assert "Theirs." in outside.read_text(encoding="utf-8")


@pytest.mark.parametrize("notes", [2, 9])
def test_each_digest_is_read_once_however_many_notes_go(
    copied: Path, monkeypatch: pytest.MonkeyPatch, notes: int
) -> None:
    """An import of thirty thousand must not read every digest for each (#2503)."""
    for number in range(1, notes):
        _write(copied, f"frag-2369a{number}", f"Sibling {number}", "x")
    kept = _write(copied, OTHER, "Harbour", "x", platform=SourcePlatform.MARKDOWN)
    shutil.move(kept, _unnamed(copied) / "harbour.md")
    (_unnamed(copied) / "copy.md").unlink()
    _digest(copied)
    reads: list[Path] = []
    read = unnamed_notes.read_digest

    def _counted(page: Path, data: bytes) -> unnamed_notes.UnnamedDigest | None:
        reads.append(page)
        return read(page, data)

    monkeypatch.setattr("creek.purge.engine.read_digest", _counted)

    result = PurgeEngine(copied).purge_source("journal")

    assert result.fragments_affected == notes
    assert len(reads) == len(set(reads)) == 2


def test_one_engine_reads_the_digests_again_for_its_next_purge(copied: Path) -> None:
    """What it knew of them belongs to one operation."""
    engine = PurgeEngine(copied)
    engine.purge_fragment("frag-nobody")
    _write(copied, OTHER, "Harbour", "Boats.")
    engine.purge_fragment(OTHER)
    digest = _digest(copied)

    engine.purge_fragment(ERASED)

    assert not digest.exists()


def test_the_cli_names_the_digest_it_deleted(copied: Path) -> None:
    """The owner is told which week to look for."""
    _digest(copied)

    ran = CliRunner().invoke(
        app,
        ["purge", "fragment", ERASED, "--yes", "--vault", str(copied)],
        env={"COLUMNS": "400"},
    )

    assert ran.exit_code == 0, ran.output
    assert "2026-W07.md" in ran.output
    assert _holding(copied, TITLE, BODY) == []


@pytest.mark.parametrize("tool", ["source", "daterange"])
def test_the_mcp_tools_erase_and_say_the_same(
    copied: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    """They run the one engine, so they reach the same files."""
    monkeypatch.setenv("CREEK_MCP_ELEVATED_TOKEN", ELEVATED)
    digest = _digest(copied)
    if tool == "source":
        answer = purge_source_tool(
            vault_path=copied, source_type="journal", auth_token=ELEVATED
        )
    else:
        answer = purge_daterange_tool(
            vault_path=copied,
            start=WEEK.isoformat(),
            end=WEEK.isoformat(),
            auth_token=ELEVATED,
        )

    assert answer["status"] == "ok"
    assert str(digest) in answer["deleted_files"]
    assert _holding(copied, TITLE, BODY) == []
