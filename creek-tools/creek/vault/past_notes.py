"""Find the few past notes one entry should be read beside.

A reflection quotes the owner's own earlier writing back to them. This module
chooses that writing: at most :data:`MAX_PAST_NOTES` notes, picked by where the
entry *stands* (its frequency, phase and dosage) rather than by comparing it
with every note in the vault.

1. One note from the **same place**: the entry's frequency, phase and dosage.
2. One from the **other dosage** at the same frequency and phase: medicine
   beside a toxic entry, toxic beside a medicine one.
3. The **nearest** of what is left, filling any slot the first two could not:
   most matching dimensions first, then most shared threads and eddies, then
   the same register and mode, then the newest.

**Only labels a model or the owner gave.** Position comes from the saved
classification and links. Nothing here reads words to decide what is related:
no keyword, no word overlap, no rule that guesses a label. An entry with no
position and no links finds nothing.

**Bounded by design.** Every query reads a fixed number of rows straight off an
index (:meth:`~creek.vault.index.VaultIndex.own_in_cell`,
:meth:`~creek.vault.index.VaultIndex.own_linked`), so the cost does not grow
with the vault, and a file is opened only for a note about to be used.
``tests/test_past_notes.py`` pins both as counts.

**The file always wins.** A chosen note is opened, and its own front matter
decides again whether it is the owner's writing, whether its privacy level is
admitted and whether it still belongs where the index said. One that no longer
does is passed over.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum
from itertools import product
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from creek.ingest.journal_staging import JOURNAL_STAGING_RELDIR, is_journal_note_name
from creek.models import Dosage, Frequency, Phase, PrivacyTier
from creek.time import LA_TZ
from creek.vault.index import LinkKind, link_targets

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from creek.vault.index import IndexedFragment, VaultIndex

MAX_PAST_NOTES: Final[int] = 3
"""Most past notes one entry is read beside.

Matches what Adepthood's privacy policy tells the writer: up to three other
pieces of their own writing may go with an entry.
"""

MAX_NOTES_OPENED: Final[int] = 6
"""Most files one lookup opens, notes it had to pass over included."""

PASSAGE_MAX_CHARS: Final[int] = 700
"""Longest passage taken from one note."""

_CELL_ROWS: Final[int] = 8
"""Rows read per privacy level from a cell matching two or three dimensions."""

_WIDE_ROWS: Final[int] = 2
"""Rows read per privacy level from each cell matching one dimension."""

_LINK_ROWS: Final[int] = 8
"""Rows read per privacy level from one thread or eddy."""

_LINK_TARGETS: Final[int] = 8
"""Most threads and eddies of the entry that are followed."""

_UNPLACED: Final[str] = "unclassified"
"""How every dimension spells "no label"."""

_OTHER_DOSAGE: Final[dict[str, str]] = {
    Dosage.MEDICINE.value: Dosage.TOXIC.value,
    Dosage.TOXIC.value: Dosage.MEDICINE.value,
}

_FREQUENCIES: Final[tuple[str, ...]] = tuple(item.value for item in Frequency)
_PHASES: Final[tuple[str, ...]] = tuple(item.value for item in Phase)
_DOSAGES: Final[tuple[str, ...]] = tuple(item.value for item in Dosage)

Cell = tuple[str, str, str]
"""One ``(frequency, phase, dosage)``."""


class Relation(StrEnum):
    """Why a past note was chosen."""

    SAME_PLACE = "same_place"
    OTHER_DOSAGE = "other_dosage"
    NEAREST = "nearest"


@dataclass(frozen=True)
class Position:
    """Where an entry stands: the labels past notes are found by.

    Attributes:
        frequency: The primary frequency, or ``unclassified``.
        phase: The wavelength phase, or ``unclassified``.
        dosage: The wavelength dosage, or ``unclassified``.
        mode: The engagement mode, or ``unclassified``.
        orientation: The orientation, or ``unclassified``.
        voice_register: The voice register, or ``None``.
        threads: Names of the threads the entry belongs to.
        eddies: Names of the eddies the entry belongs to.
    """

    frequency: str = _UNPLACED
    phase: str = _UNPLACED
    dosage: str = _UNPLACED
    mode: str = _UNPLACED
    orientation: str = _UNPLACED
    voice_register: str | None = None
    threads: tuple[str, ...] = ()
    eddies: tuple[str, ...] = ()

    @property
    def is_placed(self) -> bool:
        """Return whether a frequency or a phase is known."""
        return self.frequency != _UNPLACED or self.phase != _UNPLACED

    def linked_as(self, other: Position) -> Position:
        """Return this position with *other*'s threads and eddies."""
        return replace(self, threads=other.threads, eddies=other.eddies)

    @classmethod
    def of(cls, row: IndexedFragment) -> Position:
        """Return the position saved on one indexed fragment."""
        return cls(
            frequency=row.primary_frequency,
            phase=row.phase,
            dosage=row.dosage,
            mode=row.mode,
            orientation=row.orientation,
            voice_register=row.voice_register,
            threads=tuple(link_targets(row.threads)),
            eddies=tuple(link_targets(row.eddies)),
        )


@dataclass(frozen=True)
class PastNote:
    """One of the owner's own past notes, read from its file just now.

    Attributes:
        fragment_id: The note's id.
        title: Its title, or ``None`` for a journal page nobody named.
        written_on: The day it was written, or ingested when no date is known.
        passage: Its opening, at most :data:`PASSAGE_MAX_CHARS` characters.
        tier: Its declared privacy tier.
        relation: Why it was chosen.
        origin: Its ``source.origin_key``, which says whose page it is.
    """

    fragment_id: str
    title: str | None
    written_on: date
    passage: str
    tier: PrivacyTier
    relation: Relation
    origin: str | None = None


@dataclass(frozen=True)
class PastNoteQuery:
    """What to look for, and what may be used.

    Attributes:
        position: Where the entry stands.
        tiers: The declared tiers a note may carry. The caller derives it from
            its ceiling and the entry's own tier; anything else is never read.
        entry_text: The entry, so a saved copy of it is never quoted back.
        entry_id: The entry's own fragment id, when the vault holds one.
        entry_parent_id: The fragment the entry was split from, if any.
    """

    position: Position
    tiers: frozenset[PrivacyTier]
    entry_text: str = ""
    entry_id: str | None = None
    entry_parent_id: str | None = None


def _title_of(row: IndexedFragment) -> str | None:
    """Return *row*'s title, or ``None`` when Creek made it up.

    A journal page sent without a title is filed under its day, and an older
    one under a name made from its id. Neither says anything beside the page's
    own date, and a model shown it may repeat it.
    """
    source = PurePosixPath(row.source_id or "")
    staged = source.is_relative_to(JOURNAL_STAGING_RELDIR.as_posix())
    made_up = row.title == source.stem or is_journal_note_name(row.title)
    return None if staged and made_up else row.title


def passage_of(body: str) -> str:
    """Return the opening of *body*, flattened and cut at a sentence end.

    Args:
        body: A note's body.

    Returns:
        At most :data:`PASSAGE_MAX_CHARS` characters, ``""`` for a blank body.
        A body with no sentence end in range is cut at its last whole word.
    """
    text = " ".join(body.split())
    if len(text) <= PASSAGE_MAX_CHARS:
        return text
    window = text[:PASSAGE_MAX_CHARS]
    end = max(window.rfind(stop) for stop in (". ", "! ", "? "))
    return window[: end + 1] if end > 0 else window.rsplit(" ", 1)[0]


def find_past_notes(
    index: VaultIndex, query: PastNoteQuery, *, seconds: float | None = None
) -> list[PastNote]:
    """Return the past notes the entry in *query* should be read beside.

    Args:
        index: The vault's open fragment index. It need not be refreshed: each
            note used is checked against its file.
        query: The entry's position and what may be used.
        seconds: Stop opening notes after this long and return those already
            chosen. ``None`` sets no limit: the work is bounded either way.

    Returns:
        At most :data:`MAX_PAST_NOTES` notes, same place first, then the other
        dosage, then the nearest. Empty when nothing qualifies.
    """
    deadline = None if seconds is None else time.monotonic() + seconds
    return _Lookup(index, query, deadline).run()


class _Lookup:
    """One :func:`find_past_notes` call: its budget and what it has chosen."""

    def __init__(
        self, index: VaultIndex, query: PastNoteQuery, deadline: float | None
    ) -> None:
        """Bind the call to its index and query."""
        self._index = index
        self._query = query
        self._deadline = deadline
        self._tiers = sorted(tier.value for tier in query.tiers)
        self._entry = " ".join(query.entry_text.split())
        self._chosen: list[PastNote] = []
        self._rows: list[IndexedFragment] = []
        self._tried: set[str] = set()

    def run(self) -> list[PastNote]:
        """Fill the three slots in order."""
        position = self._query.position
        cell = (position.frequency, position.phase, position.dosage)
        linked = self._linked()
        if _UNPLACED not in cell:
            self._take_one(self._ranked([*self._cell(cell), *linked], cell), cell)
        other = _OTHER_DOSAGE.get(position.dosage)
        if other is not None and _UNPLACED not in cell:
            opposite = (position.frequency, position.phase, other)
            rows = self._ranked([*self._cell(opposite), *linked], opposite)
            self._take_one(rows, opposite)
        for rows in self._nearest(linked):
            self._fill(rows)
        return self._chosen

    def _cell(self, cell: Cell, rows: int = _CELL_ROWS) -> list[IndexedFragment]:
        """Return the newest rows of *cell* across the admitted tiers."""
        return [
            row
            for tier in self._tiers
            for row in self._index.own_in_cell(*cell, tier, limit=rows)
        ]

    def _linked(self) -> list[IndexedFragment]:
        """Return the newest notes sharing a thread or eddy with the entry."""
        position = self._query.position
        targets = [
            *((LinkKind.THREAD, target) for target in position.threads),
            *((LinkKind.EDDY, target) for target in position.eddies),
        ]
        return [
            row
            for (kind, target), tier in product(targets[:_LINK_TARGETS], self._tiers)
            for row in self._index.own_linked(kind, target, tier, limit=_LINK_ROWS)
        ]

    def _nearest(
        self, linked: list[IndexedFragment]
    ) -> Iterator[list[IndexedFragment]]:
        """Yield ranked pools, each read only if the slots are still not full."""
        position = self._query.position
        near = [row for cell in _cells_near(position) for row in self._cell(cell)]
        yield self._ranked([*near, *linked])
        if self._open_slots():
            wide = [
                row
                for cell in _cells_wide(position)
                for row in self._cell(cell, _WIDE_ROWS)
            ]
            yield self._ranked(wide)

    def _open_slots(self) -> bool:
        """Return whether another note may still be opened and chosen."""
        return (
            len(self._chosen) < MAX_PAST_NOTES
            and len(self._tried) < MAX_NOTES_OPENED
            and (self._deadline is None or time.monotonic() < self._deadline)
        )

    def _ranked(
        self, rows: Iterable[IndexedFragment], cell: Cell | None = None
    ) -> list[IndexedFragment]:
        """Return *rows* once each, best first, limited to *cell* when given."""
        unique = {row.path: row for row in rows if cell in (None, _cell_of(row))}
        return sorted(unique.values(), key=self._closeness)

    def _closeness(self, row: IndexedFragment) -> tuple[int, int, int, int, str]:
        """Return a sort key placing the note nearest the entry first."""
        position = self._query.position
        dimensions = sum(
            mine == theirs != _UNPLACED
            for mine, theirs in zip(
                _position_cell(position), _cell_of(row), strict=True
            )
        )
        shared = _shared_links(position, row)
        manner = (position.voice_register == row.voice_register is not None) + (
            position.mode == row.mode != _UNPLACED
        )
        return (-dimensions, -shared, -manner, -row.written_at, row.path)

    def _take_one(self, rows: list[IndexedFragment], cell: Cell) -> None:
        """Choose the first of *rows* that its file still places in *cell*."""
        relation = (
            Relation.SAME_PLACE
            if cell == _position_cell(self._query.position)
            else Relation.OTHER_DOSAGE
        )
        for row in rows:
            if not self._open_slots():
                return
            if self._use(row, relation, lambda now: _cell_of(now) == cell):
                return

    def _fill(self, rows: list[IndexedFragment]) -> None:
        """Choose from *rows*, best first, until the slots are full."""
        for row in rows:
            if not self._open_slots():
                return
            self._use(row, Relation.NEAREST, self._is_related)

    def _is_related(self, row: IndexedFragment) -> bool:
        """Return whether *row* shares a frequency, a phase, or a link."""
        position = self._query.position
        return (
            position.frequency == row.primary_frequency != _UNPLACED
            or position.phase == row.phase != _UNPLACED
            or _shared_links(position, row) > 0
        )

    def _use(
        self,
        row: IndexedFragment,
        relation: Relation,
        still_fits: Callable[[IndexedFragment], bool],
    ) -> bool:
        """Open *row*'s file and choose it if everything still holds."""
        if row.path in self._tried or self._repeats(row):
            return False
        self._tried.add(row.path)
        note = self._index.read_note(row.path)
        if note is None or not self._may_quote(note.row) or not still_fits(note.row):
            return False
        flat = " ".join(note.body.split())
        if not flat or (self._entry and (flat in self._entry or self._entry in flat)):
            return False
        now = note.row
        self._rows.append(now)
        self._chosen.append(
            PastNote(
                fragment_id=now.id,
                title=_title_of(now),
                written_on=datetime.fromtimestamp(now.written_at, tz=LA_TZ).date(),
                passage=passage_of(note.body),
                tier=PrivacyTier(now.declared_tier),
                relation=relation,
                origin=now.source_id,
            )
        )
        return True

    def _may_quote(self, row: IndexedFragment) -> bool:
        """Return whether the file, as it is now, is the owner's and admitted."""
        return row.own_voice and row.declared_tier in self._tiers

    def _repeats(self, row: IndexedFragment) -> bool:
        """Return whether *row* is the entry, its kin, or a note already chosen."""
        query = self._query
        if _is_kin(row, query.entry_id, query.entry_parent_id):
            return True
        return any(
            row.body_text_hash == chosen.body_text_hash
            or _is_kin(row, chosen.id, chosen.parent_id)
            for chosen in self._rows
        )


def _shared_links(position: Position, row: IndexedFragment) -> int:
    """Return how many threads and eddies *row* shares with *position*."""
    return len({*position.threads}.intersection(link_targets(row.threads))) + len(
        {*position.eddies}.intersection(link_targets(row.eddies))
    )


def _is_kin(row: IndexedFragment, other: str | None, parent: str | None) -> bool:
    """Return whether *row* is *other*, its parent, its child or its sibling."""
    if other is None:
        return False
    return row.id in (other, parent) or (
        row.parent_id is not None and row.parent_id in (other, parent)
    )


def _cell_of(row: IndexedFragment) -> Cell:
    """Return the cell *row* is filed in."""
    return (row.primary_frequency, row.phase, row.dosage)


def _position_cell(position: Position) -> Cell:
    """Return the cell *position* names, unplaced dimensions included."""
    return (position.frequency, position.phase, position.dosage)


def _cells_near(position: Position) -> list[Cell]:
    """Return the cells sharing at least two of *position*'s dimensions."""
    frequency, phase, dosage = _position_cell(position)
    cells: list[Cell] = []
    if _UNPLACED not in (frequency, phase):
        cells.extend((frequency, phase, item) for item in _DOSAGES)
    if _UNPLACED not in (frequency, dosage):
        cells.extend((frequency, item, dosage) for item in _PHASES)
    if _UNPLACED not in (phase, dosage):
        cells.extend((item, phase, dosage) for item in _FREQUENCIES)
    return list(dict.fromkeys(cells))


def _cells_wide(position: Position) -> list[Cell]:
    """Return the cells sharing only *position*'s frequency or only its phase."""
    frequency, phase, _dosage = _position_cell(position)
    cells: list[Cell] = []
    if frequency != _UNPLACED:
        cells.extend((frequency, *rest) for rest in product(_PHASES, _DOSAGES))
    if phase != _UNPLACED:
        cells.extend(
            (item, phase, dosage) for item, dosage in product(_FREQUENCIES, _DOSAGES)
        )
    return list(dict.fromkeys(cells))
