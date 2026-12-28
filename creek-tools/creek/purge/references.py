"""Which pages name which notes, read once for a purge of many (#2503).

Erasing one note looks at every page of the vault: for links to it, for its id,
and for a page that claims one of its names. Doing that for each note of an
import read the vault as many times as the import had notes. This reads it once
and answers which pages to look at. What is done to a page is still decided by
the engine, from the page as it stands, so an answer may name a page too many
and must never leave one out.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

_ID_RUN: Final[re.Pattern[bytes]] = re.compile(rb"[\w-]+")
"""A run of the characters an id is made of.

The scrub finds an id where no such character stands beside it, so it finds
exactly the ids that are a whole run.
"""


class PageReferences:
    """What every page of a vault links to, mentions and is called."""

    def __init__(
        self,
        pages: Iterable[Path],
        *,
        ids: Iterable[str],
        read: Callable[[Path], bytes | None],
        links_in: Callable[[bytes], Iterable[str]],
        names_of: Callable[[Path], Iterable[str]],
    ) -> None:
        """Read every page once.

        Args:
            pages: Every page of the vault.
            ids: The ids of the notes about to be erased.
            read: Returns a page's bytes, or ``None`` for one it can't read.
            links_in: Returns every page name some bytes link to.
            names_of: Returns every name a page answers to.
        """
        self._links_in = links_in
        self._ids = {
            raw: note_id
            for note_id in ids
            if _ID_RUN.fullmatch(raw := note_id.encode())
        }
        self._linking: defaultdict[str, set[Path]] = defaultdict(set)
        self._mentioning: defaultdict[str, set[Path]] = defaultdict(set)
        self._named: defaultdict[str, set[tuple[Path, str]]] = defaultdict(set)
        for page in pages:
            for name in names_of(page):
                self._named[name.casefold()].add((page, name))
            data = read(page)
            if data is not None:
                self.note(page, data)

    def note(self, page: Path, data: bytes) -> None:
        """Record what *data* links to and mentions, as *page*'s words now.

        Called again when a page is rewritten: taking a link out can join what
        stood on either side of it into another.

        Args:
            page: The page.
            data: Its bytes.
        """
        for name in self._links_in(data):
            self._linking[name.casefold()].add(page)
        for run in set(_ID_RUN.findall(data)) & self._ids.keys():
            self._mentioning[self._ids[run]].add(page)

    def mentioning(self, note_id: str) -> list[Path] | None:
        """Return the pages that hold an id.

        Args:
            note_id: The id of a note being erased.

        Returns:
            The pages in path order, or ``None`` for an id this never looked
            for, which only a walk of the vault can answer.
        """
        if note_id not in self._ids.values():
            return None
        return sorted(self._mentioning.get(note_id, ()))

    def linking(self, folded: Iterable[str]) -> set[Path]:
        """Return the pages with a link spelled as one of some names.

        Args:
            folded: The names, case-folded.

        Returns:
            The pages.
        """
        return {page for name in folded for page in self._linking.get(name, ())}

    def claimants(self, folded: Iterable[str]) -> set[tuple[Path, str]]:
        """Return the pages that answer to one of some names.

        Args:
            folded: The names, case-folded.

        Returns:
            Each page with the exact spelling it claims.
        """
        return {claim for name in folded for claim in self._named.get(name, ())}


__all__ = ["PageReferences"]
