"""Clear what a deleted Voice Draft left in the vault's derived stores (#1854).

A Voice Draft is one note under ``11-Other-Authors/ai-as-user``
(:mod:`creek.voice_drafts`). Deleting that note alone can leave its fragment id,
and in the sidecar index its title, in:

* ``00-Creek-Meta/index.sqlite3``, the fragment index;
* ``00-Creek-Meta/embeddings.parquet`` and its checkpoints;
* the ingest ledgers, the writer's ``.id-index.jsonl`` files and its
  provenance log.

:func:`erase_draft_traces` removes the draft from each and then reads each back,
so a caller confirms an absence it has checked rather than one it assumed. A
draft's fragment id is derived from its external id, so the same call works after
the note is gone: a delete that failed part-way is finished by repeating it.

:class:`~creek.purge.engine.PurgeEngine` is not used because it looks for a
fragment under ``01-Fragments`` and ``10-Liminal/Unnamed`` only. Notes that
*cite* a draft are the owner's own and are left alone. No provenance withdrawal
event is written either: that event stops a link pass restoring a vector it
loaded earlier, and a link pass never loads this folder.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING

from creek._fslock import VaultLockTimeoutError
from creek.ingest.ledger import forget_fragment_ids
from creek.link.embeddings import (
    cache_contains_fragment_ids,
    embeddings_cache_path,
    purge_fragment_ids_from_cache,
)
from creek.purge.page_records import ErasedPages, forget_page_records
from creek.vault.index import index_fragment_removed, index_path, open_index

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)


def erase_draft_traces(vault_path: Path, note: Path, fragment_id: str) -> bool:
    """Remove a deleted draft from every derived store and verify it is gone.

    Safe to repeat, and cheap when there is nothing to remove. The caller holds
    the Voice Draft lock, so the draft cannot be written again in between.

    Args:
        vault_path: The vault root *note* was resolved under.
        note: The draft's own path, already deleted.
        fragment_id: The draft's fragment id.

    Returns:
        ``True`` once every store was read back without the draft. ``False``
        when one could not be read or rewritten; a later call can finish.
    """
    try:
        return (
            _indexed_nowhere(vault_path, note, fragment_id)
            and _recorded_nowhere(vault_path, note, fragment_id)
            and _embedded_nowhere(vault_path, fragment_id)
        )
    except (OSError, ValueError, sqlite3.Error, VaultLockTimeoutError) as exc:
        # The type only: a parquet or SQLite message can quote vault content.
        logger.warning(
            "A voice draft's derived traces could not be cleared (%s)",
            type(exc).__name__,
        )
        return False


def _indexed_nowhere(vault_path: Path, note: Path, fragment_id: str) -> bool:
    """Drop the draft's row from the fragment index, if the vault has one.

    A lookup re-checks each row against its file and removes one whose file is
    gone, so it repairs an upkeep write that failed as well as verifying it.
    """
    index_fragment_removed(note)
    if not index_path(vault_path).is_file():
        return True
    slot = note.relative_to(vault_path).as_posix()
    with open_index(vault_path) as index:
        return all(row.path != slot for row in index.find(fragment_id))


def _recorded_nowhere(vault_path: Path, note: Path, fragment_id: str) -> bool:
    """Erase the ledger, id-index and provenance rows that name the draft."""
    erased = ErasedPages(
        ids={fragment_id}, relpaths={note.relative_to(vault_path).as_posix()}
    )
    forget_fragment_ids(vault_path, [fragment_id])
    forget_page_records(vault_path, erased)
    return not (
        forget_fragment_ids(vault_path, [fragment_id], dry_run=True)
        or forget_page_records(vault_path, erased, dry_run=True)
    )


def _embedded_nowhere(vault_path: Path, fragment_id: str) -> bool:
    """Remove the draft's cached vector, touching the cache only if it has one."""
    cache = embeddings_cache_path(vault_path)
    if not cache_contains_fragment_ids(cache, [fragment_id]):
        return True
    purge_fragment_ids_from_cache(cache, [fragment_id])
    return not cache_contains_fragment_ids(cache, [fragment_id])
