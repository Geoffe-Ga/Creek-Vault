"""How private the note is that a part was split from (#2620).

A part carries its own ``privacy_tier``, and an owner who marks a note does not
go looking for its parts. :func:`~creek.vault.reader.iter_vault_fragments` and
the index cover the parts by themselves. This is for a walk that decides about
one file at a time.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING, Final, NamedTuple

from creek.vault.index import open_index
from creek.vault.reader import CORPUS_SUBDIRS, at_tier, iter_vault_fragments
from creek.vault.tier_reading import as_private_as

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from creek.models import Fragment

logger = logging.getLogger(__name__)

_INDEX_FAILURES: Final = (sqlite3.Error, OSError, ValueError)
"""What an index that cannot answer raises. The walk answers then."""


class _Family(NamedTuple):
    """How private each fragment is, and which parts each note has."""

    tiers: dict[str, str]
    parts: dict[str, frozenset[str]]

    @classmethod
    def of(cls, tiers: dict[str, str], parents: dict[str, str]) -> _Family:
        """Return it from the tier and the parent of each fragment."""
        parts: dict[str, set[str]] = {}
        for part, note in parents.items():
            parts.setdefault(note, set()).add(part)
        return cls(tiers, {note: frozenset(found) for note, found in parts.items()})


class NotesAbove:
    """The tiers of one vault's notes, for the parts below them.

    The index holds every row at the strictest tier above it, so one read of it
    answers for a whole walk. A vault that was never split asks nothing.
    """

    def __init__(self, vault_path: Path) -> None:
        """Remember the vault; nothing is read until a part comes by."""
        self._vault_path = vault_path
        self._family: _Family | None = None

    def cover(self, fragment: Fragment) -> Fragment:
        """Return *fragment*, at least as private as the note above it."""
        if fragment.parent_id is None:
            return fragment
        return at_tier(fragment, {}, self._held().get(fragment.parent_id))[0]

    def mark(self, raw: dict[str, object]) -> dict[str, object]:
        """Return the front matter *raw* with the tier that covers it.

        Args:
            raw: A file's front matter, before anything validated it.

        Returns:
            *raw* itself, or a copy at the stricter tier of the note above.
        """
        note = raw.get("parent_id")
        above = self._held().get(note) if isinstance(note, str) else None
        if above is None:
            return raw
        stricter = as_private_as(raw.get("privacy_tier"), above)
        return raw if stricter is None else raw | {"privacy_tier": stricter.value}

    def tier(self, fragment_id: str) -> str | None:
        """Return how private *fragment_id* is, or ``None`` when it isn't there."""
        return self._held().get(fragment_id)

    def below(self, note: Fragment) -> frozenset[str]:
        """Return the ids of the parts of *note*, and of their parts.

        They are known from the note, which names them, and from the parts,
        whose files name the note above them.
        """
        held, parts = self._read_once()
        found = {part for part in note.child_ids if part in held}
        left = [note.id, *note.child_ids]
        while left:
            new = parts.get(left.pop(), frozenset()) - found
            found |= new
            left.extend(new)
        return frozenset(found)

    def _held(self) -> dict[str, str]:
        """Return the tier of each fragment by id."""
        return self._read_once().tiers

    def _read_once(self) -> _Family:
        """Return what the vault's files say, read the first time only."""
        if self._family is None:
            self._family = self._read()
        return self._family

    def _read(self) -> _Family:
        """Return it from the index, or from a walk when the index fails."""
        try:
            with open_index(self._vault_path) as index:
                index.refresh()
                return _Family.of(index.tiers(), index.parents())
        except _INDEX_FAILURES as exc:
            logger.warning(
                "The fragment index could not answer (%s); walking the vault instead",
                type(exc).__name__,
            )
        tiers: dict[str, str] = {}
        parents: dict[str, str] = {}
        for note in self._walk():
            held = tiers.setdefault(note.id, note.privacy_tier)
            tiers[note.id] = as_private_as(held, note.privacy_tier) or held
            if note.parent_id is not None:
                parents[note.id] = note.parent_id
        return _Family.of(tiers, parents)

    def _walk(self) -> Iterator[Fragment]:
        """Yield every fragment of the vault."""
        for subdir in CORPUS_SUBDIRS:
            if (root := self._vault_path / subdir).is_dir():
                for _path, note, _body, _raw in iter_vault_fragments(root):
                    yield note
