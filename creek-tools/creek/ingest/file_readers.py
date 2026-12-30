"""Which import type already filed a file, so that no other files it again.

Several types can read one file: a spreadsheet is text too, and the generic
type reads any text. :mod:`creek.ingest.routing` settles that within one run
of ``creek process``. Two runs know nothing of each other, so importing a
folder as documents and then as generic files gave each text file two notes
(#2474). The type that filed a file first keeps it.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from creek.ingest.generic import SOURCE_CODE_EXTENSIONS
from creek.ingest.pipeline import (
    LEDGERED_SOURCES,
    derive_source_key,
    ledger_for_source,
)
from creek.models import SourcePlatform
from creek.vault.links import read_header_meta

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from creek.ingest.base import ParsedFragment
    from creek.vault.writer import VaultWriter

_UNLEDGERED: Final[Mapping[str, str]] = {
    SourcePlatform.CODE: "code",
    SourcePlatform.SPREADSHEET: "spreadsheet",
    SourcePlatform.SUBSTACK: "substack",
}
"""The types that keep no ledger and share files with one that does."""

_SHARED_SUFFIXES: Final[frozenset[str]] = (
    frozenset({".csv", ".html", ".htm"}) | SOURCE_CODE_EXTENSIONS
)
"""The files those types share. Only for these are the notes themselves read,
which takes a while in a large vault. A Markdown page is not one: its platform
can be ``code`` because its owner said so, or because a Creek from before #2606
guessed so from its words.
"""


class FileReaders:
    """The import types that filed each file one vault holds notes of."""

    def __init__(self, writer: VaultWriter, vault_path: Path) -> None:
        """Read nothing yet; ledgers and notes are read when first needed.

        Args:
            writer: A writer for the vault, which knows what notes it holds.
            vault_path: The vault's root.
        """
        self._writer = writer
        self._vault_path = vault_path
        self._ledgers = {
            name: ledger_for_source(name, vault_path)
            for name in sorted(LEDGERED_SOURCES)
        }
        self._notes: dict[str, set[str]] | None = None

    def of(self, source_path: str) -> set[str]:
        """Return the types whose notes of this file the vault holds.

        Args:
            source_path: Where the file is.

        Returns:
            Their registry names. Empty for a file with no note, a note its
            owner deleted, and a note that doesn't say who wrote it.
        """
        key = derive_source_key(source_path, self._vault_path)
        return self._in_ledgers(key) | self._in_notes(key)

    def another_has(self, source_type: str, source_path: str) -> bool:
        """Return whether a type other than *source_type* filed this file.

        Args:
            source_type: The type about to file it.
            source_path: Where the file is.

        Returns:
            ``False`` too when both have, as in a vault filled before #1304.
        """
        key = derive_source_key(source_path, self._vault_path)
        ledgered = self._in_ledgers(key)
        if source_type in ledgered:
            return False
        # No two types without a ledger read the same kind of file, so there is
        # no need to read the notes for one of them.
        if source_type not in LEDGERED_SOURCES and not ledgered:
            return False
        readers = ledgered | self._in_notes(key)
        return bool(readers) and source_type not in readers

    def _in_ledgers(self, key: str) -> set[str]:
        """Return the types whose ledger maps *key* to a note the vault holds."""
        return {
            name
            for name, ledger in self._ledgers.items()
            if ledger is not None
            and (record := ledger.get(key)) is not None
            and self._writer.find_fragment(record.fragment_id) is not None
        }

    def _in_notes(self, key: str) -> set[str]:
        """Return the types without a ledger that the notes of *key* name."""
        if PurePosixPath(key).suffix.lower() not in _SHARED_SUFFIXES:
            return set()
        if self._notes is None:
            self._notes = self._read_notes()
        return self._notes.get(key, set())

    def _read_notes(self) -> dict[str, set[str]]:
        """Return the types without a ledger behind each file's notes.

        A note that a ledger knows is left out, since the generic type calls a
        program ``code`` as well.
        """
        ledgered = {
            record.fragment_id
            for ledger in self._ledgers.values()
            if ledger is not None
            for key in ledger.live_keys()
            if (record := ledger.get(key)) is not None
        }
        found: dict[str, set[str]] = defaultdict(set)
        for path in (self._vault_path / "01-Fragments").rglob("*.md"):
            meta = read_header_meta(path)
            source = meta.get("source")
            if not isinstance(source, dict) or meta.get("id") in ledgered:
                continue
            reader = _UNLEDGERED.get(str(source.get("platform")))
            original = source.get("original_file")
            if reader is not None and isinstance(original, str):
                found[derive_source_key(original, self._vault_path)].add(reader)
        return found


def leave_what_others_filed(
    fragments: Sequence[ParsedFragment],
    source_type: str,
    ledger_source: str | None,
    writer: VaultWriter,
    vault_path: Path,
) -> tuple[list[ParsedFragment], list[str]]:
    """Take out the files that already have a note another type made.

    Args:
        fragments: What a run read.
        source_type: The type it read them as.
        ledger_source: The ledger it borrows, if any. Nothing is left out of
            such a run: its files are staged for that type alone.
        writer: The run's vault writer.
        vault_path: The vault's root.

    Returns:
        The fragments to file, and what to tell the user if any was left out.
        That names no file, so it can go to an assistant.
    """
    if ledger_source is not None:
        return list(fragments), []
    readers = FileReaders(writer, vault_path)
    taken = {
        path
        for path in {fragment.source_path for fragment in fragments}
        if readers.another_has(source_type, path)
    }
    if not taken:
        return list(fragments), []
    return [item for item in fragments if item.source_path not in taken], [
        f"{len(taken)} file(s) already have a note made by another import type, "
        "and were left alone so that none has two. To pick up an edit, import "
        f"with that type or run creek process. To have {source_type!r} read one "
        "instead, purge its note first."
    ]


__all__ = ["FileReaders", "leave_what_others_filed"]
