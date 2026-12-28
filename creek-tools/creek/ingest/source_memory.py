"""Which note each of the owner's files became, for ``creek process`` (#2452).

An id hashes the text it names, so an edited page has a new one. The ledger is
what says it is the same page. ``creek ingest`` has always looked there;
``creek process`` assembles its notes itself and didn't, so each edit left the
old note behind and added another.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from creek.classify.constants import CLASSIFICATION_METHOD_KEY
from creek.ingest.pipeline import (
    directory_digest,
    establish_source_identity,
    ledger_body_hash,
    ledger_for_source,
    record_in_ledger,
    record_source_provenance,
    write_fragment_idempotent,
)
from creek.vault.reader import try_load_fragment

if TYPE_CHECKING:
    from pathlib import Path

    from creek.ingest.base import IngestedFragment, ParsedFragment
    from creek.ingest.ledger import SourceLedger
    from creek.models import Fragment
    from creek.vault.writer import VaultWriter


Standing = Literal["unknown", "gone", "edited", "filed"]
"""What an incoming note is to the vault, by its file."""


class SourceMemory:
    """The ledgers of one run over one folder, opened as their files turn up."""

    def __init__(
        self, writer: VaultWriter | None, vault_path: Path, source_path: Path
    ) -> None:
        """Open nothing yet.

        Args:
            writer: The run's vault writer, or ``None`` for a vault that isn't
                set up. It remembers nothing, and writing to it reports that.
            vault_path: The vault's root.
            source_path: The folder being read.
        """
        self._writer = writer
        self._vault_path = vault_path
        self._folder = (
            directory_digest(source_path.resolve()) if source_path.is_dir() else ""
        )
        self._ledgers: dict[str, SourceLedger | None] = {}
        self._by_key: dict[str, SourceLedger] = {}

    def introduce(
        self, source_type: str, parsed: ParsedFragment, fragment: Fragment
    ) -> None:
        """Record where *fragment* came from, and which ledger knows its file.

        Args:
            source_type: Registry key of the ingestor that read the file.
            parsed: What the ingestor read.
            fragment: The fragment made of it, changed in place.
        """
        ledger = self._ledger(source_type)
        if ledger is None or self._writer is None:
            record_source_provenance(parsed, fragment, self._vault_path)
            return
        establish_source_identity(
            ledger, self._writer, parsed, fragment, self._vault_path
        )
        if fragment.source.origin_key is not None:
            self._by_key[fragment.source.origin_key] = ledger

    def standing_of(self, item: IngestedFragment) -> Standing:
        """Say what *item* is to this vault, and give it the id of its note.

        Args:
            item: An incoming note. Its id is the one its text gives it, and is
                changed to its file's own when the ledger holds the file.

        Returns:
            ``unknown`` when no ledger holds its file, ``gone`` when one does
            and the owner has since removed the note, ``edited`` when the file
            says something else than the note does or is back after it was set
            aside as deleted, and ``filed`` when nothing has changed or the
            note is in its author's folder (#2555).
        """
        ledger, key = self._ledger_of(item), item.fragment.source.origin_key
        record = None if ledger is None or key is None else ledger.get(key)
        if record is None or self._writer is None:
            return "unknown"
        item.fragment.id = record.fragment_id
        if record.tombed:
            return "edited"
        if self._writer.is_filed_under_its_author(item.fragment):
            # An edit to somebody else's page has never reached its note: what
            # rewrites one looks in ``01-Fragments`` only (#1424).
            return "filed"
        if self._writer.find_fragment(record.fragment_id) is None:
            return "gone"
        same = record.content_hash == ledger_body_hash(item.body)
        return "filed" if same else "edited"

    def rewrite(self, item: IngestedFragment, threshold: float) -> Fragment | None:
        """Write an edited file's new text into the note it already has.

        Args:
            item: A note :meth:`standing_of` called ``edited``.
            threshold: How alike the two texts must be for the note to keep its
                classification (``reclassify_on_edit_threshold``).

        Returns:
            The note as it now stands when it has no classification, or has
            just lost one to the size of the edit; else ``None``.

        Raises:
            OSError: When the note can't be read or written.
            ValueError: When the note's header can't be read.
        """
        if self._writer is None:
            return None
        write_fragment_idempotent(
            self._ledger_of(item),
            self._writer,
            item.fragment,
            item.body,
            threshold,
            item.extra_frontmatter,
        )
        self.remember(item)
        path = self._writer.find_fragment(item.fragment.id)
        loaded = None if path is None else try_load_fragment(path)
        if loaded is None or CLASSIFICATION_METHOD_KEY in loaded[2]:
            return None
        return loaded[0]

    def remember(self, item: IngestedFragment) -> None:
        """Record which note *item*'s file became, once the vault holds it.

        Args:
            item: A note the vault holds, under the id it is filed by.
        """
        record_in_ledger(self._ledger_of(item), item.fragment, item.body)

    def _ledger(self, source_type: str) -> SourceLedger | None:
        """Return the ledger of one kind of file, opened once."""
        if self._writer is None:
            return None
        if source_type not in self._ledgers:
            ledger = ledger_for_source(source_type, self._vault_path)
            if ledger is not None:
                ledger.importing_folder = self._folder
            self._ledgers[source_type] = ledger
        return self._ledgers[source_type]

    def _ledger_of(self, item: IngestedFragment) -> SourceLedger | None:
        """Return the ledger that knows *item*'s file, if one does."""
        return self._by_key.get(item.fragment.source.origin_key or "")


__all__ = ["SourceMemory", "Standing"]
