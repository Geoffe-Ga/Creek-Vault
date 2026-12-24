"""Tests for the past notes a reflection is read beside.

Two promises are pinned as **counts**, never as times, so neither can flake:
a lookup opens at most three files on an unchanged vault, and the work SQLite
does has one fixed ceiling whether the vault holds 2,000 notes or 50,000.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest

from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    FrequencyClassification,
    PrivacyTier,
    SourcePlatform,
    VoiceClassification,
    WavelengthClassification,
)
from creek.vault import index as index_module
from creek.vault.index import index_path, open_index
from creek.vault.past_notes import (
    MAX_NOTES_OPENED,
    MAX_PAST_NOTES,
    PASSAGE_MAX_CHARS,
    PastNote,
    PastNoteQuery,
    Position,
    Relation,
    find_past_notes,
    passage_of,
)
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from pathlib import Path

    from creek.vault.index import _Loaded

PERSONAL: Final = frozenset(
    {PrivacyTier.OPEN, PrivacyTier.PERSONAL, PrivacyTier.UNCLASSIFIED}
)
"""The declared tiers a ``personal`` ceiling admits."""

HERE: Final = Position(frequency="F3", phase="rising", dosage="toxic")
"""The entry's position in most tests."""

STEP_CEILING: Final[int] = 25_000
"""Most SQLite virtual-machine steps one lookup may take, at any vault size."""

STEP_STRIDE: Final[int] = 100
"""How many steps apart the progress handler fires."""

SMALL_VAULT: Final[int] = 2_000
LARGE_VAULT: Final[int] = 50_000


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a minimal vault root."""
    root = tmp_path / "vault"
    (root / "00-Creek-Meta").mkdir(parents=True)
    (root / "01-Fragments").mkdir()
    return root


def _write(
    vault: Path,
    name: str,
    *,
    frequency: str = "F3",
    phase: str = "rising",
    dosage: str = "toxic",
    mode: str = "unclassified",
    register: str | None = None,
    tier: PrivacyTier = PrivacyTier.PERSONAL,
    author: Authorship = Authorship.SELF,
    weight: float = 1.0,
    day: int = 1,
    body: str | None = None,
    title: str | None = None,
    origin_key: str | None = None,
    **extra: Any,
) -> Path:
    """Write one labelled note and return its file."""
    fragment = Fragment(
        id=f"frag-{name}",
        title=f"Note {name}" if title is None else title,
        source=FragmentSource(
            platform=SourcePlatform.JOURNAL, author=author, origin_key=origin_key
        ),
        privacy_tier=tier,
        voice_weight=weight,
        authored_at=f"2026-03-{day:02d}T09:00:00-08:00",
        frequency=FrequencyClassification(primary=frequency),
        wavelength=WavelengthClassification(phase=phase, dosage=dosage, mode=mode),
        voice=VoiceClassification(voice_register=register),
        **extra,
    )
    text = f"What {name} said that day." if body is None else body
    return VaultWriter(vault).write_fragment(fragment, body=text)


def _find(
    vault: Path,
    position: Position = HERE,
    *,
    tiers: frozenset[PrivacyTier] = PERSONAL,
    **query: Any,
) -> list[PastNote]:
    """Look up past notes in a freshly opened index."""
    with open_index(vault) as index:
        return find_past_notes(index, PastNoteQuery(position, tiers, **query))


def _names(notes: list[PastNote]) -> list[tuple[str, str]]:
    """Return ``(name, relation)`` for each note."""
    return [(n.fragment_id.removeprefix("frag-"), n.relation.value) for n in notes]


# ---- which notes ----------------------------------------------------------


def test_the_three_slots_are_same_place_other_dosage_and_nearest(vault: Path) -> None:
    """One from the same cell, one across the dosage, then the best remaining."""
    _write(vault, "same-old", day=1)
    _write(vault, "same-new", day=9)
    _write(vault, "medicine", dosage="medicine", day=5)
    _write(vault, "elsewhere", frequency="F8", phase="peaking", day=20)

    assert _names(_find(vault)) == [
        ("same-new", "same_place"),
        ("medicine", "other_dosage"),
        ("same-old", "nearest"),
    ]


def test_a_medicine_entry_is_answered_by_a_toxic_note(vault: Path) -> None:
    """The other dosage works in both directions."""
    _write(vault, "toxic")

    notes = _find(vault, Position(frequency="F3", phase="rising", dosage="medicine"))

    assert _names(notes) == [("toxic", "other_dosage")]


def test_an_ambiguous_entry_has_no_other_dosage(vault: Path) -> None:
    """Only medicine and toxic are each other's other side."""
    _write(vault, "toxic")

    notes = _find(vault, Position(frequency="F3", phase="rising", dosage="ambiguous"))

    assert _names(notes) == [("toxic", "nearest")]


def test_a_shared_thread_beats_a_newer_note_in_the_same_cell(vault: Path) -> None:
    """Links break ties inside the cross section."""
    _write(vault, "linked", day=1, threads=["thread-river"])
    _write(vault, "newer", day=9)
    position = Position(
        frequency="F3", phase="rising", dosage="toxic", threads=("thread-river",)
    )

    assert _names(_find(vault, position))[0] == ("linked", "same_place")


def test_register_and_mode_break_the_next_tie(vault: Path) -> None:
    """With no shared link, the note written in the same manner comes first."""
    _write(vault, "same-manner", day=1, mode="express", register="raw")
    _write(vault, "newer", day=9)
    position = Position(
        frequency="F3",
        phase="rising",
        dosage="toxic",
        mode="express",
        voice_register="raw",
    )

    assert _names(_find(vault, position))[0] == ("same-manner", "same_place")


def test_more_matching_dimensions_beat_a_shared_link(vault: Path) -> None:
    """The cross section ranks first, links second."""
    _write(vault, "two-dimensions", phase="peaking", day=1)
    _write(vault, "linked", frequency="F9", phase="peaking", eddies=["eddy-1"], day=9)
    position = Position(
        frequency="F3", phase="rising", dosage="toxic", eddies=("eddy-1",)
    )

    assert _names(_find(vault, position)) == [
        ("two-dimensions", "nearest"),
        ("linked", "nearest"),
    ]


def test_a_link_counts_however_it_is_spelled(vault: Path) -> None:
    """``[[River|the river]]`` and ``River`` are one thread."""
    _write(vault, "linked", day=1, threads=["[[River|the river]]"])
    _write(vault, "newer", day=9)
    position = Position(
        frequency="F3", phase="rising", dosage="toxic", threads=("River",)
    )

    assert _names(_find(vault, position))[0] == ("linked", "same_place")


def test_an_unplaced_entry_can_still_follow_its_links(vault: Path) -> None:
    """Links alone find notes; labels alone are not required."""
    _write(vault, "linked", eddies=["eddy-1"])
    _write(vault, "unlinked")

    assert _names(_find(vault, Position(eddies=("eddy-1",)))) == [("linked", "nearest")]


def test_an_entry_with_no_position_and_no_links_finds_nothing(vault: Path) -> None:
    """No label is guessed: nothing to go on means no notes."""
    _write(vault, "anything")

    assert _find(vault, Position(dosage="toxic"), entry_text="anything") == []
    assert not Position(dosage="toxic").is_placed
    assert HERE.is_placed


@pytest.mark.parametrize(
    "position", [Position(frequency="F3"), Position(phase="rising")]
)
def test_one_known_dimension_is_enough(vault: Path, position: Position) -> None:
    """A half-labelled entry falls back to its one dimension."""
    _write(vault, "partial")
    _write(vault, "elsewhere", frequency="F8", phase="peaking")

    assert _names(_find(vault, position)) == [("partial", "nearest")]


# ---- whose words, and which levels -----------------------------------------


def test_only_the_owners_own_writing_is_quoted(vault: Path) -> None:
    """An AI turn, another person's words and a zero voice weight are left out."""
    _write(vault, "ai", author=Authorship.AI)
    _write(vault, "other", author=Authorship.OTHER)
    _write(vault, "weightless", weight=0.0)
    _write(vault, "mine")

    assert _names(_find(vault)) == [("mine", "same_place")]


def test_a_borrowed_author_is_never_quoted(vault: Path) -> None:
    """A note filed under another author is not the owner's, whatever it says."""
    path = _write(vault, "borrowed")
    folder = vault / "11-Other-Authors" / "someone"
    folder.mkdir(parents=True)
    path.rename(folder / path.name)

    assert _find(vault) == []


def test_a_note_above_the_admitted_tiers_is_never_opened(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An intimate note contributes nothing, and its file is not even read."""
    _write(vault, "intimate", tier=PrivacyTier.INTIMATE)
    _write(vault, "personal")
    with open_index(vault) as index:
        opened = _spy_on_opens(monkeypatch)
        notes = find_past_notes(
            index, PastNoteQuery(HERE, frozenset({PrivacyTier.OPEN}))
        )

    assert notes == []
    assert opened == []
    assert _names(_find(vault)) == [("personal", "same_place")]


def test_a_level_raised_in_the_file_wins_over_the_index(vault: Path) -> None:
    """A note marked intimate in an editor is dropped before it is quoted."""
    path = _write(vault, "raised")
    _write(vault, "kept", day=2)
    with open_index(vault) as index:
        post = frontmatter.load(path)
        post["privacy_tier"] = "intimate"
        path.write_text(frontmatter.dumps(post), encoding="utf-8")

        notes = find_past_notes(index, PastNoteQuery(HERE, PERSONAL))
        stored = index.get("frag-raised")

    assert _names(notes) == [("kept", "same_place")]
    assert stored is not None
    assert stored.declared_tier == "intimate"


# ---- staleness --------------------------------------------------------------


def test_a_note_relabelled_outside_creek_loses_its_slot(vault: Path) -> None:
    """A chosen note is judged by its labels now, not by the index's."""
    path = _write(vault, "moved", day=9)
    _write(vault, "stayed", day=1)
    with open_index(vault) as index:
        post = frontmatter.load(path)
        post["frequency"] = {"primary": "F9"}
        path.write_text(frontmatter.dumps(post), encoding="utf-8")

        notes = find_past_notes(index, PastNoteQuery(HERE, PERSONAL))

    assert _names(notes) == [("stayed", "same_place")]


def test_a_deleted_note_is_passed_over_and_forgotten(vault: Path) -> None:
    """A file gone since the last refresh yields nothing and drops its row."""
    path = _write(vault, "gone", day=9, threads=["thread-1"])
    _write(vault, "kept", day=1)
    with open_index(vault) as index:
        path.unlink()
        notes = find_past_notes(index, PastNoteQuery(HERE, PERSONAL))
        links = index._connection.execute(
            "SELECT COUNT(*) FROM fragment_links"
        ).fetchone()

    assert _names(notes) == [("kept", "same_place")]
    assert links == (0,)


# ---- never the entry itself --------------------------------------------------


def test_the_entry_and_its_kin_are_never_quoted(vault: Path) -> None:
    """The entry, its parent, its sections and its siblings are left out."""
    _write(vault, "entry", parent_id="frag-parent")
    _write(vault, "parent")
    _write(vault, "child", parent_id="frag-entry")
    _write(vault, "sibling", parent_id="frag-parent")
    _write(vault, "stranger")

    notes = _find(vault, entry_id="frag-entry", entry_parent_id="frag-parent")

    assert _names(notes) == [("stranger", "same_place")]


def test_a_saved_copy_of_the_entry_is_not_quoted_back(vault: Path) -> None:
    """Without an id, the entry's own text rules its copies out."""
    _write(vault, "copy", body="I went to the river.\nIt was high.")
    _write(vault, "other")

    notes = _find(vault, entry_text="I went to  the river. It was high. More since.")

    assert _names(notes) == [("other", "same_place")]


def test_the_same_words_or_the_same_document_fill_one_slot(vault: Path) -> None:
    """Neither a duplicate nor a second section of one document is used."""
    _write(vault, "first", day=9, parent_id="frag-doc")
    _write(vault, "second", day=8, parent_id="frag-doc")
    _write(vault, "third", day=7)

    assert _names(_find(vault)) == [
        ("first", "same_place"),
        ("third", "nearest"),
    ]


def test_a_blank_note_is_passed_over(vault: Path) -> None:
    """A title with no words under it has nothing to quote."""
    _write(vault, "blank", day=9, body="  \n")
    _write(vault, "words", day=1)

    assert _names(_find(vault)) == [("words", "same_place")]


# ---- what a note carries -----------------------------------------------------


def test_a_note_carries_its_title_day_level_and_passage(vault: Path) -> None:
    """Everything the prompt and the reader need, and no file path."""
    _write(vault, "river", day=4, body="The river\nwas high.", tier=PrivacyTier.OPEN)

    (note,) = _find(vault)

    assert note.title == "Note river"
    assert note.written_on.isoformat() == "2026-03-04"
    assert note.passage == "The river was high."
    assert note.tier is PrivacyTier.OPEN
    assert note.relation is Relation.SAME_PLACE


@pytest.mark.parametrize(
    ("origin_key", "title", "expected"),
    [
        ("00-Creek-Meta/adepthood/journal/ab/41-3d91.md", "41-3d91", None),
        ("00-Creek-Meta/adepthood/journal/ab/41-3d91.md", "Low water", "Low water"),
        ("Imports/spring-letters.md", "spring-letters", "spring-letters"),
    ],
)
def test_only_a_journal_pages_made_up_file_name_is_no_title(
    vault: Path, origin_key: str, title: str, expected: str | None
) -> None:
    """A name made from an id says nothing; a document's own name does."""
    _write(vault, "river", title=title, origin_key=origin_key)

    (note,) = _find(vault)

    assert note.title == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Short.", "Short."),
        ("  \n ", ""),
        ("One sentence. " + "x" * PASSAGE_MAX_CHARS, "One sentence."),
        ("word " * PASSAGE_MAX_CHARS, ("word " * (PASSAGE_MAX_CHARS // 5)).strip()),
    ],
)
def test_a_passage_ends_at_a_sentence_or_a_whole_word(body: str, expected: str) -> None:
    """A long body is cut where a reader would stop."""
    assert passage_of(body) in (expected, expected.rsplit(" ", 1)[0])
    assert len(passage_of(body)) <= PASSAGE_MAX_CHARS


# ---- bounded work --------------------------------------------------------------


def _spy_on_opens(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Record every fragment file the index module parses from here on."""
    opened: list[Path] = []
    load = index_module._load_fragment

    def spy(path: Path) -> _Loaded | None:
        opened.append(path)
        return load(path)

    monkeypatch.setattr(index_module, "_load_fragment", spy)
    return opened


def test_an_unchanged_vault_has_only_the_chosen_files_opened(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forty candidates, three notes, three files."""
    for number in range(20):
        _write(vault, f"toxic-{number}", day=number + 1)
        _write(vault, f"medicine-{number}", dosage="medicine", day=number + 1)
    with open_index(vault) as index:
        opened = _spy_on_opens(monkeypatch)
        notes = find_past_notes(index, PastNoteQuery(HERE, PERSONAL))

    assert len(notes) == MAX_PAST_NOTES
    assert len(opened) == MAX_PAST_NOTES


def test_files_that_moved_on_cannot_make_a_lookup_open_the_vault(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every candidate gone stale still costs a fixed number of opens."""
    paths = [_write(vault, f"stale-{number}", day=number + 1) for number in range(20)]
    with open_index(vault) as index:
        for path in paths:
            post = frontmatter.load(path)
            post["privacy_tier"] = "intimate"
            path.write_text(frontmatter.dumps(post), encoding="utf-8")
        opened = _spy_on_opens(monkeypatch)
        notes = find_past_notes(index, PastNoteQuery(HERE, PERSONAL))

    assert notes == []
    assert len(opened) == MAX_NOTES_OPENED


def _multiply(vault: Path, total: int) -> None:
    """Fill the index with *total* rows spread over every cell, thread and eddy.

    Rows only: the lookup's cost is the index's, and writing 50,000 files would
    measure the disk instead.
    """
    connection = sqlite3.connect(index_path(vault))
    connection.execute("CREATE TEMP TABLE number (n INTEGER)")
    connection.executemany(
        "INSERT INTO number VALUES (?)", ((n,) for n in range(1, total + 1))
    )
    connection.commit()
    connection.executescript(
        """
        CREATE TEMP TABLE seed AS SELECT * FROM fragments LIMIT 1;
        CREATE TEMP TABLE many AS SELECT seed.*, n FROM number, seed;
        UPDATE many SET
            path = printf('01-Fragments/bulk/%06d.md', n),
            id = printf('frag-bulk-%06d', n),
            body_text_hash = printf('%d', n),
            primary_frequency = printf('F%d', 1 + n % 10),
            phase = (SELECT value FROM json_each(
                '["rising","peaking","withdrawal","diminishing",
                  "bottoming_out","restoration"]') WHERE key = (n / 10) % 6),
            dosage = (SELECT value FROM json_each(
                '["medicine","toxic","ambiguous"]') WHERE key = (n / 60) % 3),
            written_at = n;
        INSERT INTO fragment_links
            (path, kind, target, own_voice, declared_tier, written_at)
            SELECT path, 'thread', printf('thread-%d', n % 40), 1, declared_tier, n
            FROM many;
        ALTER TABLE many DROP COLUMN n;
        INSERT INTO fragments SELECT * FROM many;
        """
    )
    connection.close()


def _steps_of_a_lookup(vault: Path) -> int:
    """Return how many SQLite steps a linked, placed lookup takes."""
    position = Position(
        frequency="F3",
        phase="rising",
        dosage="toxic",
        threads=tuple(f"thread-{number}" for number in range(12)),
    )
    ticks = 0

    def tick() -> int:
        nonlocal ticks
        ticks += 1
        return 0

    with open_index(vault) as index:
        index._connection.set_progress_handler(tick, STEP_STRIDE)
        find_past_notes(index, PastNoteQuery(position, PERSONAL))
    return ticks * STEP_STRIDE


@pytest.mark.parametrize("size", [SMALL_VAULT, LARGE_VAULT])
def test_the_work_has_one_ceiling_at_any_vault_size(vault: Path, size: int) -> None:
    """2,000 notes and 50,000 notes fit under the same step ceiling."""
    _write(vault, "seed")
    with open_index(vault):
        pass
    _multiply(vault, size)

    assert _steps_of_a_lookup(vault) <= STEP_CEILING
