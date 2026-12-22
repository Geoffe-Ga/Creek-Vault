"""Answer a foreground read from the sidecar fragment index, or walk (#2200).

Every foreground ``/v1`` route and MCP tool that needs fragment metadata asks
:func:`creek.vault.index.open_index` instead of parsing every file under
``01-Fragments``. :func:`read_through_index` is the one place that decides what
happens when the index cannot answer: the route's own walking implementation
runs instead. A privacy decision is therefore never weaker than the walk's —
an unavailable index (a read-only vault, a locked or corrupt file SQLite
refuses) costs the old latency, never an "allow". So does a row whose stored
values do not parse, such as a hand-edited tier (#2292): it never answers.

The index is :meth:`~creek.vault.index.VaultIndex.refresh`-ed before it answers.
That is a ``stat``-only walk which opens no unchanged file, so a fragment
written or edited outside Creek (Obsidian, a text editor, a sync client) is
seen by the very request that follows the edit, exactly as the walk saw it.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Final, TypeVar

from creek._containment import escaping_child
from creek.models import Fragment
from creek.vault.index import index_path, open_index
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, try_load_fragment

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from creek.vault.index import IndexedFragment, VaultIndex

LoadedFragment = tuple[Path, Fragment, str, dict[str, object]]
"""One ``(path, fragment, body, raw)`` record, as the shared walk yields it."""

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_INDEX_FAILURES: Final[tuple[type[Exception], ...]] = (
    sqlite3.Error,
    OSError,
    ValueError,
)
"""What an index that cannot answer raises.

``ValueError`` is a stored value that does not parse (#2292): a
``declared_tier`` naming no :class:`~creek.models.PrivacyTier`, or a link list
that is not JSON. The row's stamp still matches its file, so the refresh does
not re-read it, and the walk answers for as long as the row stands.
"""

FRAGMENTS_SUBDIR = "01-Fragments"
"""The subtree the per-entry seams read, as their walks did."""


def read_through_index(
    vault_path: Path,
    read: Callable[[VaultIndex], _T],
    walk: Callable[[], _T],
    *,
    refresh: bool = True,
    create: bool = True,
) -> _T:
    """Return *read* of the refreshed index, or *walk* when the index cannot answer.

    Args:
        vault_path: Vault root.
        read: Answers the request from an open, freshly refreshed index.
        walk: Answers the same request by walking the vault, as before #2200.
        refresh: ``False`` for a *read* that only looks rows up by path
            (:meth:`~creek.vault.index.VaultIndex.at` checks and reads each
            file itself), so no file written outside Creek can be missed; and
            for the journal and upload overwrite gates' lookups by id, whose
            case for skipping the walk is stated on
            :func:`creek_mcp.tools.journal._existing_tier` (#1081) and
            :func:`creek_mcp.tools.upload._existing_tier` (#2327).
        create: ``False`` for a route published as writing nothing into the
            vault (``GET /v1/pipeline/status``, #2124), or one whose refusal
            is (the upload overwrite gate, #2327): it uses an index that
            already exists and walks when there is none, rather than build one.

    Returns:
        The answer, from whichever of the two could give it.
    """
    if not create and not index_path(vault_path).is_file():
        return walk()
    try:
        with open_index(vault_path) as index:
            if refresh:
                index.refresh()
            return read(index)
    except _INDEX_FAILURES as exc:
        # The exception's type only: a path in an OSError, or a stored value in
        # a ValueError, would name content.
        logger.warning(
            "The fragment index could not answer (%s); walking the vault instead",
            type(exc).__name__,
        )
    return walk()


def in_subtree(rows: Iterable[IndexedFragment], subtree: str) -> list[IndexedFragment]:
    """Return the rows of *rows* filed under *subtree*.

    Args:
        rows: Index rows.
        subtree: A corpus subtree such as ``01-Fragments``.

    Returns:
        The rows whose path lies under it, in their original order.
    """
    prefix = f"{subtree}/"
    return [row for row in rows if row.path.startswith(prefix)]


def walk_order(relpaths: Iterable[str]) -> list[str]:
    """Return *relpaths* in the order ``sorted(root.rglob("*.md"))`` visits them.

    :class:`~pathlib.Path` orders by path component, SQLite by the whole
    string, and the two disagree wherever a name sorts below ``/`` (``a-b``
    against ``a/b``). The walks this module replaces resolve "the first match"
    in the former order, so this restores it.

    Args:
        relpaths: Vault-relative POSIX paths.

    Returns:
        The same paths, in walk order.
    """
    return sorted(relpaths, key=Path)


def load_fragment_files(
    vault_path: Path, relpaths: Iterable[str]
) -> list[LoadedFragment]:
    """Load just the named files, by the rules of the shared vault walk.

    The per-file half of :func:`creek.vault.reader.iter_vault_fragments`,
    applied to the files an index lookup named rather than to a whole subtree:
    walk order, a leaf symlinked out of its subtree skipped, an unreadable file
    skipped, a non-fragment skipped. So a seam that used to filter that walk
    to one id now reads the same records from the same files, and only those.

    Args:
        vault_path: Vault root.
        relpaths: Vault-relative POSIX paths under a corpus subtree.

    Returns:
        The loaded records, in walk order.
    """
    loaded: list[LoadedFragment] = []
    for relpath in walk_order(relpaths):
        md_file = vault_path / relpath
        root = (vault_path / relpath.split("/", 1)[0]).resolve(strict=False)
        if escaping_child(md_file, root):
            continue
        try:
            record = try_load_fragment(md_file)
        except FRONTMATTER_LOAD_ERRORS:
            continue
        if record is not None:
            fragment, body, raw = record
            loaded.append((md_file, fragment, body, raw))
    return loaded
