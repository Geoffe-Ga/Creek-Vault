"""Erase the writer's own records of the pages a purge deleted (#2131).

:class:`~creek.vault.writer.VaultWriter` notes every page it writes in two
files that are not markdown, so the reference scrub never sees them:

* ``<folder>/.id-index.jsonl`` maps ``id`` to ``filename``; and
* ``00-Creek-Meta/Processing-Log/provenance.jsonl`` logs ``id`` and ``path``.

Older vaults hold that log as one JSON array, ``provenance.json``. Only the
writer's constructor migrates it, which a purge never calls, and never once the
new log has rows. So a purge cleans both (#2351).

A filename comes from the page's title, and a ``04-Praxis`` page's title is its
source fragment's first sentence. Deleting the page alone therefore left the
erased words on disk in both. The rows are physically removed, for the reason
:func:`creek.ingest.ledger.forget_fragment_ids` gives: appending a tombstone to
an append-only file leaves the original row where it was.

**A row is doomed when it names an erased id, or the erased file itself.** The
second arm catches a stale row that maps some other id onto a file that is now
gone. A surviving page's own row is never touched, even when its title, and so
its filename, is the same as the erased page's in another folder.

A compile's log of contradictions, ``paradoxes-during-compile.jsonl``, is
cleaned the same way: it holds a model's sentence about the notes it cites
(#2614).

**A torn index line is matched as text**, since a half-written row is exactly
what a crash leaves behind and no parser can read it. Such a line may also be
all that remains of a neighbour's record, and the writer only looks for a lost
record while it can see that the index is damaged. So an index that loses a
torn line is removed whole: a missing index is the one state the writer
rebuilds from the folder's own notes.

**An old array that will not parse is emptied** when its text names an erased
page. No row in it can be told from another, and the writer's migration would
discard the file unread.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Final

from creek._containment import escaping_child
from creek._fsio import atomic_rewrite_bytes
from creek._fslock import vault_lock
from creek.audit.log import (
    GENESIS_PREV_HASH,
    _hash_line,
    _thread_lock_holder_for,
    fcntl,
)
from creek.compile.engine import PARADOX_LOG_RELPATH
from creek.vault.links import read_header_meta
from creek.vault.writer import (
    INDEX_FILENAME,
    INDEX_LOCK_FILENAME,
    LEGACY_PROVENANCE_FILENAME,
    PROVENANCE_FILENAME,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator

logger = logging.getLogger(__name__)

_PROCESSING_LOG_RELPARTS: Final[tuple[str, str]] = ("00-Creek-Meta", "Processing-Log")
"""The folder the writer logs each page it creates in, relative to the vault."""

_PREV_HASH_KEY: Final[str] = "prev_hash"
"""The field :class:`creek.audit.AuditLog` chains its lines with."""


@dataclass
class ErasedPages:
    """The pages one purge operation has deleted, or in a dry run would.

    Attributes:
        ids: Every id those pages declared.
        relpaths: Their paths relative to the vault, POSIX-style.
    """

    ids: set[str] = field(default_factory=set)
    relpaths: set[str] = field(default_factory=set)

    def add(self, vault_path: Path, page: Path) -> None:
        """Record *page*, which must still be on disk so its id can be read.

        Args:
            vault_path: The vault root.
            page: The page about to be deleted, as walked under the root.
        """
        self.relpaths.add(page.relative_to(vault_path).as_posix())
        page_id = read_header_meta(page).get("id")
        if isinstance(page_id, str) and page_id.strip():
            self.ids.add(page_id)

    def names_in(self, reldir: str) -> set[str]:
        """Return the filenames erased from the folder *reldir*.

        Args:
            reldir: A vault-relative folder, POSIX-style.

        Returns:
            Bare filenames.
        """
        return {
            relpath.rpartition("/")[2]
            for relpath in self.relpaths
            if relpath.rpartition("/")[0] == reldir
        }


def forget_page_records(
    vault_path: Path,
    erased: ErasedPages,
    *,
    dry_run: bool = False,
) -> int:
    """Remove every index and provenance row naming an erased page.

    Args:
        vault_path: The vault root.
        erased: What the operation deleted. Nothing erased is a no-op, never a
            wildcard.
        dry_run: Count the rows and write nothing, not even a lock file.

    Returns:
        The number of rows removed, or that would be.

    Raises:
        OSError: When a record file cannot be read or rewritten. Propagated so
            the purge is recorded as partial rather than certified complete.
    """
    if not erased.relpaths:
        return 0
    removed = sum(
        _forget_index_rows(vault_path, index_path, erased, dry_run=dry_run)
        for index_path in _index_files(vault_path)
    )
    return (
        removed
        + _forget_provenance_rows(vault_path, erased, dry_run=dry_run)
        + _forget_legacy_provenance_rows(vault_path, erased, dry_run=dry_run)
        + _forget_paradox_rows(vault_path, erased, dry_run=dry_run)
    )


def _index_files(vault_path: Path) -> list[Path]:
    """Return every id index in the vault, refusing links that leave it.

    Args:
        vault_path: The vault root.

    Returns:
        Sorted index paths. All of them, not only the ones beside an erased
        page: a page that was moved leaves its old row in its old folder.
    """
    resolved_vault = vault_path.resolve(strict=False)
    found: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(vault_path, followlinks=False):
        if INDEX_FILENAME not in filenames:
            continue
        candidate = Path(dirpath) / INDEX_FILENAME
        if escaping_child(candidate, resolved_vault):
            logger.warning(
                "Skipping an id index whose symlink leaves the vault: %s", candidate
            )
            continue
        found.append(candidate)
    return sorted(found)


def _forget_index_rows(
    vault_path: Path,
    index_path: Path,
    erased: ErasedPages,
    *,
    dry_run: bool,
) -> int:
    """Remove the doomed rows from one ``.id-index.jsonl``.

    Rewritten under the folder's own index lock, the key every other index
    writer holds. The rename gives the file a new inode, which is what tells a
    live :class:`~creek.vault.writer.VaultWriter` to drop its cached copy.

    Args:
        vault_path: The vault root.
        index_path: The index to clean.
        erased: The erased pages.
        dry_run: Count only.

    Returns:
        The number of rows removed, or that would be.
    """
    names = erased.names_in(index_path.parent.relative_to(vault_path).as_posix())
    # Asked before the lock so that a folder with nothing to erase is not
    # left holding a lock file.
    if not _doomed_index_rows(index_path.read_bytes(), erased.ids, names):
        return 0
    lock_path = index_path.parent / INDEX_LOCK_FILENAME
    with nullcontext() if dry_run else vault_lock(lock_path):
        data = index_path.read_bytes()
        doomed = _doomed_index_rows(data, erased.ids, names)
        if doomed and not dry_run:
            _drop_index_lines(index_path, data.split(b"\n"), doomed)
    return len(doomed)


def _drop_index_lines(
    index_path: Path, lines: list[bytes], doomed: Collection[int]
) -> None:
    """Rewrite an index without its *doomed* lines, or remove it for a rebuild.

    Args:
        index_path: The index, whose lock the caller holds.
        lines: Every line the index holds.
        doomed: Positions in *lines* to leave out. A torn line among them, or
            nothing left to keep, removes the file (see the module docstring).
    """
    # Blank lines hold no record, so they are not carried over either.
    kept = [line for at, line in enumerate(lines) if line.strip() and at not in doomed]
    if not kept or any(_parse(lines[at]) is None for at in doomed):
        index_path.unlink()
    else:
        atomic_rewrite_bytes(index_path, b"".join(line + b"\n" for line in kept))


def _doomed_index_rows(
    data: bytes, ids: Collection[str], names: Collection[str]
) -> set[int]:
    """Return the line numbers of an index's doomed rows.

    Args:
        data: The index file's bytes.
        ids: Erased ids.
        names: Filenames erased from this index's own folder.

    Returns:
        Positions in ``data.split(b"\\n")``.
    """
    doomed: set[int] = set()
    torn: list[tuple[int, bytes]] = []
    needles = {*ids, *names}
    for at, line in enumerate(data.split(b"\n")):
        if not line.strip():
            continue
        row = _parse(line)
        if row is None:
            torn.append((at, line))
        elif row.get("id") in ids or row.get("filename") in names:
            doomed.add(at)
            # A moved page's old filename, which only its own rows know.
            needles.add(str(row.get("filename", "")))
    needles.discard("")
    doomed.update(at for at, line in torn if _mentions(line, needles))
    return doomed


def _processing_log(vault_path: Path, name: str) -> Path | None:
    """Return the processing log called *name*, if a purge may rewrite it.

    Args:
        vault_path: The vault root.
        name: The log's filename in the processing-log folder.

    Returns:
        Its path, or ``None`` when it is absent or is a link leaving the vault.
    """
    path = vault_path.joinpath(*_PROCESSING_LOG_RELPARTS, name)
    if not path.exists():
        return None
    if escaping_child(path, vault_path.resolve(strict=False)):
        logger.warning("Skipping a processing log linked out of the vault: %s", path)
        return None
    return path


def _forget_provenance_rows(
    vault_path: Path, erased: ErasedPages, *, dry_run: bool
) -> int:
    """Remove the doomed rows from the provenance log and re-chain the rest.

    The log is hash-chained, so taking a line out breaks the next one's link.
    The links are restored over the surviving rows, which is honest here
    because this file is an operational record and not a compliance one (see
    :mod:`creek.purge.meta`); ``audit/purge.jsonl`` is where an erasure is
    accounted for. A link that was already broken is left broken, so an earlier
    edit still fails verification afterwards.

    Args:
        vault_path: The vault root.
        erased: The erased pages.
        dry_run: Count only.

    Returns:
        The number of rows removed, or that would be.
    """
    path = _processing_log(vault_path, PROVENANCE_FILENAME)
    if path is None:
        return 0
    return _forget_chained_rows(
        path, lambda line: _names_erased_page(line, erased), dry_run=dry_run
    )


def _forget_paradox_rows(
    vault_path: Path, erased: ErasedPages, *, dry_run: bool
) -> int:
    """Remove what a compile logged about an erased note (#2614).

    ``creek compile`` logs each contradiction a model saw between notes, in the
    model's words, with the ids of the notes.

    Args:
        vault_path: The vault root.
        erased: The erased pages.
        dry_run: Count only.

    Returns:
        The number of rows removed, or that would be.
    """
    path = _processing_log(vault_path, PARADOX_LOG_RELPATH.name)
    if path is None:
        return 0
    return _forget_chained_rows(
        path, lambda line: _cites_erased_note(line, erased.ids), dry_run=dry_run
    )


def _forget_chained_rows(
    path: Path, doomed: Callable[[bytes], bool], *, dry_run: bool
) -> int:
    """Remove rows from a hash-chained log and re-chain the rest.

    Args:
        path: The log.
        doomed: Whether a raw line must go.
        dry_run: Count only.

    Returns:
        The number of rows removed, or that would be.
    """
    with _locked_log(path) as handle:
        lines = [line for line in handle.read().split(b"\n") if line.strip()]
        kept = [not doomed(line) for line in lines]
        removed = kept.count(False)
        if removed and not dry_run:
            survivors = _rechained(lines, kept)
            atomic_rewrite_bytes(path, b"".join(row + b"\n" for row in survivors))
    return removed


def _forget_legacy_provenance_rows(
    vault_path: Path, erased: ErasedPages, *, dry_run: bool
) -> int:
    """Remove the doomed rows from an unmigrated ``provenance.json`` (#2351).

    The rows left are written back as an array, so the writer's one-shot
    migration still replays them. The array is not hash-chained, and nothing
    appends to it, so there is no lock to take.

    Args:
        vault_path: The vault root.
        erased: The erased pages.
        dry_run: Count only.

    Returns:
        The number of rows removed, or that would be. An array that will not
        parse counts as one row.
    """
    path = _processing_log(vault_path, LEGACY_PROVENANCE_FILENAME)
    if path is None:
        return 0
    data = path.read_bytes()
    rows = _parse_array(data)
    if rows is None:
        kept: list[object] = []
        removed = int(_mentions(data, {*erased.ids, *erased.relpaths}))
    else:
        kept = [
            row
            for row in rows
            if not _names_erased_page(json.dumps(row).encode("utf-8"), erased)
        ]
        removed = len(rows) - len(kept)
    if removed and not dry_run:
        atomic_rewrite_bytes(path, json.dumps(kept, indent=2).encode("utf-8"))
    return removed


@contextmanager
def _locked_log(path: Path) -> Iterator[BinaryIO]:
    """Open an audit log for reading under the two locks its appender takes.

    They are taken in the order :meth:`creek.audit.AuditLog.append` takes them.
    One window is accepted: another *process* that opened the log just before
    the caller's rename appends its row to the replaced file, and that row is
    lost. Every ingest, classify, link and purge holds the content-mutation
    lock, so none of those can be that process.

    Args:
        path: The log, which must exist.

    Yields:
        The open file.
    """
    # Bound to a name: the registry holds it weakly, so an unnamed holder
    # would be collected and the next appender given a different lock.
    holder = _thread_lock_holder_for(path)
    with holder.lock, path.open("rb") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        # Closing the handle releases the flock.
        yield handle


def _names_erased_page(line: bytes, erased: ErasedPages) -> bool:
    """Report whether one provenance line names an erased id or page.

    ``path`` is absolute under the vault root as it was when the page was
    written, so it is compared by its tail: a vault that has since been moved
    still matches.

    Args:
        line: One raw line of the log.
        erased: The erased pages.

    Returns:
        ``True`` when the line must not survive.
    """
    row = _parse(line)
    if row is None:
        return _mentions(line, {*erased.ids, *erased.relpaths})
    path = str(row.get("path", ""))
    return row.get("id") in erased.ids or any(
        path == relpath or path.endswith(f"/{relpath}") for relpath in erased.relpaths
    )


def _cites_erased_note(line: bytes, ids: Collection[str]) -> bool:
    """Report whether one line of the compile's paradox log cites an erased note.

    Args:
        line: One raw line of the log.
        ids: Erased ids.

    Returns:
        ``True`` when the line must not survive.
    """
    row = _parse(line)
    cited = row.get("fragment_ids") if row is not None else None
    if not isinstance(cited, list):
        return _mentions(line, ids)
    return any(note_id in ids for note_id in cited)


def _rechained(lines: list[bytes], kept: list[bool]) -> list[bytes]:
    """Return the kept *lines* with their hash links restored.

    Args:
        lines: Every line of the log, in order.
        kept: Whether each line survives.

    Returns:
        The surviving lines. One whose link did not hold before the erasure is
        returned byte for byte.
    """
    survivors: list[bytes] = []
    before = after = GENESIS_PREV_HASH
    for line, keep in zip(lines, kept, strict=True):
        expected, before = before, _hash_bytes(line)
        if not keep:
            continue
        row = _parse(line)
        survivor = line
        if row is not None and row.get(_PREV_HASH_KEY) == expected:
            relinked = json.dumps(row | {_PREV_HASH_KEY: after}, sort_keys=True)
            survivor = relinked.encode("utf-8")
        survivors.append(survivor)
        after = _hash_bytes(survivor)
    return survivors


def _hash_bytes(line: bytes) -> str:
    """Return the chain hash of a raw line, as the audit log computes it."""
    return _hash_line(line.decode("utf-8", errors="replace"))


def _parse_array(data: bytes) -> list[object] | None:
    """Return *data* as a JSON array, or ``None`` when it is not one."""
    try:
        rows = json.loads(data)
    except ValueError:
        return None
    return rows if isinstance(rows, list) else None


def _parse(line: bytes) -> dict[str, object] | None:
    """Return *line* as a JSON object, or ``None`` when it is not one."""
    try:
        row = json.loads(line)
    except ValueError:
        # JSONDecodeError and UnicodeDecodeError are both ValueErrors.
        return None
    return row if isinstance(row, dict) else None


def _mentions(line: bytes, needles: Iterable[str]) -> bool:
    """Report whether a raw *line* contains any of *needles*, in either spelling.

    The writers escape non-ASCII text, so a name is looked for both as itself
    and as ``json.dumps`` spells it.

    Args:
        line: A line no parser could read.
        needles: Ids and filenames.

    Returns:
        ``True`` on the first match.
    """
    return any(
        shape.encode("utf-8", errors="surrogatepass") in line
        for needle in needles
        for shape in (needle, json.dumps(needle)[1:-1])
    )
