"""An older praxis page, served in its source's own words.

Until Creek-Vault#2549 a page's whole body was one sentence made from its own
header: "Praxis `Rest first` is a insight (proposed); review as_needed." It says
nothing about the practice, and it shows a stored value to a reader. Pages
already in a vault are never rewritten, so one whose body is still exactly that
sentence is read as a new page would be written: its source's first words, and
a link to them. A page the owner has written in is theirs and is left alone.

Only an admitted page comes here, so its source is within the caller's ceiling;
an intimate source is only linked, as :func:`creek.classify.praxis_writer.page_words`
does when it writes one.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from creek.classify.praxis_writer import page_words
from creek.classify.privacy_filter import raw_privacy_tier
from creek.vault.notes_above import NotesAbove
from creek.vault.reader import iter_vault_fragments
from creek_mcp.vault_index import (
    FRAGMENTS_SUBDIR,
    in_subtree,
    load_fragment_files,
    read_through_index,
)

if TYPE_CHECKING:
    from collections.abc import Collection
    from pathlib import Path

    from creek.vault.index import VaultIndex

_MADE_FROM_ITS_HEADER: Final[re.Pattern[str]] = re.compile(
    r"Praxis `.*` is an? [a-z]+ \([a-z]+\)(?:; review [a-z_]+)?\."
)
"""The whole body of a page written before #2549, or by the bare writer."""


_SOURCE_LINE: Final[re.Pattern[str]] = re.compile(
    r"\s*^From \[\[[^\]\n]*\]\]\.\s*\Z", re.MULTILINE
)
"""The last line :func:`creek.classify.praxis_writer.page_words` writes."""


def says_nothing(body: str) -> bool:
    """Return whether *body* is only the sentence made from a page's own header.

    Args:
        body: A praxis page's body or excerpt.

    Returns:
        ``True`` when nothing else is written there.
    """
    return _MADE_FROM_ITS_HEADER.fullmatch(body.strip()) is not None


def without_source_line(body: str) -> str:
    """Return *body* without the closing line that only links its source.

    Args:
        body: A praxis page's body.

    Returns:
        The body up to that line, or all of it when it does not end on one.
    """
    return _SOURCE_LINE.sub("", body)


def words_of_sources(vault_path: Path, ids: Collection[str]) -> dict[str, str]:
    """Return the body a page about each source would be written with today.

    Args:
        vault_path: Vault root.
        ids: Source fragment ids, each one admitted already.

    Returns:
        Source id to page body. An id whose file cannot be read is left out.
    """
    if not ids:
        return {}
    loaded = read_through_index(
        vault_path,
        lambda index: load_fragment_files(vault_path, _paths_of(index, ids)),
        lambda: [
            record
            for record in iter_vault_fragments(vault_path / FRAGMENTS_SUBDIR)
            if record[1].id in ids
        ],
        refresh=False,
    )
    notes_above = NotesAbove(vault_path)
    words: dict[str, str] = {}
    for path, fragment, body, raw in loaded:
        tier = raw_privacy_tier(notes_above.mark(raw))
        words.setdefault(fragment.id, page_words(fragment, body, path, tier))
    return words


def _paths_of(index: VaultIndex, ids: Collection[str]) -> list[str]:
    """Return the file of every fragment in *ids*."""
    rows = [row for fragment_id in sorted(ids) for row in index.find(fragment_id)]
    return [row.path for row in in_subtree(rows, FRAGMENTS_SUBDIR)]
