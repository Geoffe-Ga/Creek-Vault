"""Per-entry journal revisions and their durable withdrawal tombstones (#2233).

A journal write that lands after a later withdrawal of the same entry must not
recreate it. The two requests meet only at
:func:`creek_mcp.tools.journal.journal_mutation_lock_path`, and that lock does
not order its waiters, so a ``PUT`` accepted before a ``DELETE`` can still win
the lock second. Nothing on the consumer's side can order itself after a write
whose answer it never received.

So a consumer may stamp each write and each withdrawal of an entry with a
monotonically increasing ``revision``, and this module keeps, per
``(consumer scope, external_id)``, the highest revision applied and the highest
revision withdrawn. :func:`creek_mcp.tools.journal.journal_ingest_tool` refuses,
under the lock, a write whose revision is not above both. A request that
carries no revision neither reads nor writes this state, so a consumer that
never sends one is served exactly as before.

**The record outlives the purge.** A withdrawal unlinks the staged entry, its
fragment and its recovery marker; the tombstone lives in its own directory,
which neither the purge engine's staged-entry sweep
(:data:`creek.ingest.journal_staging.JOURNAL_STAGING_RELDIR`) nor the
withdrawal's own cleanup touches.

**It is content-free.** One small JSON file per identity, named by a digest
of the scope and the external id (the scheme the withdrawal's recovery marker
already uses), holding two integers. No body, path, title or external id is
written.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Final

from creek._fsio import atomic_write_text

if TYPE_CHECKING:
    from collections.abc import Mapping

JOURNAL_REVISIONS_RELDIR: Final[Path] = Path(
    "00-Creek-Meta/adepthood/journal-revisions"
)
"""Where revision records live: beside, never inside, the staged journal."""

_RECORD_VERSION: Final[int] = 1
"""The on-disk record's schema version."""

_APPLIED: Final[str] = "applied"
_TOMBSTONE: Final[str] = "tombstone"
_VERSION: Final[str] = "version"


class RevisionRecordError(ValueError):
    """A revision record exists but cannot be trusted."""


@dataclass(frozen=True)
class RevisionState:
    """The revisions one journal identity has seen.

    Attributes:
        applied: The highest revision written, or ``None`` when no revisioned
            write has landed.
        tombstone: The highest revision withdrawn, or ``None`` when no
            revisioned withdrawal has run.
    """

    applied: int | None = None
    tombstone: int | None = None

    def admits(self, revision: int) -> bool:
        """Return whether a write at *revision* is newer than everything seen.

        Args:
            revision: The incoming write's revision.

        Returns:
            ``True`` when *revision* is strictly above both the last applied
            revision and the tombstone.
        """
        return all(
            mark is None or revision > mark for mark in (self.applied, self.tombstone)
        )


def revision_record_path(
    vault_path: Path, consumer_scope: str | None, external_id: str
) -> Path:
    """Return the record path for one identity, revealing neither input.

    Args:
        vault_path: The vault root.
        consumer_scope: The authenticated consumer, or ``None`` for a local
            caller. JSON-encoded with the id before hashing, so no pair of
            scope and id can collide with another.
        external_id: The caller's journal id.

    Returns:
        The record's path under :data:`JOURNAL_REVISIONS_RELDIR`.
    """
    key = json.dumps([consumer_scope, external_id], ensure_ascii=True)
    digest = sha256(key.encode("utf-8")).hexdigest()
    return vault_path / JOURNAL_REVISIONS_RELDIR / f"{digest}.json"


def _mark(raw: Mapping[str, object], key: str) -> int | None:
    """Return one validated revision mark from a parsed record.

    Raises:
        RevisionRecordError: When the mark is neither absent nor a
            non-negative integer.
    """
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RevisionRecordError("invalid journal revision record")
    return value


def read_revision_state(path: Path) -> RevisionState:
    """Read one identity's record, or the empty state when there is none.

    Args:
        path: From :func:`revision_record_path`.

    Returns:
        The recorded state.

    Raises:
        RevisionRecordError: When a record exists but cannot be read or
            parsed. Treating it as absent would drop a tombstone.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return RevisionState()
    except (OSError, UnicodeDecodeError) as exc:
        raise RevisionRecordError("unreadable journal revision record") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RevisionRecordError("invalid journal revision record") from exc
    if not isinstance(raw, dict) or raw.get(_VERSION) != _RECORD_VERSION:
        raise RevisionRecordError("invalid journal revision record")
    return RevisionState(applied=_mark(raw, _APPLIED), tombstone=_mark(raw, _TOMBSTONE))


def _write_revision_state(path: Path, state: RevisionState) -> None:
    """Atomically persist *state* at *path*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        _APPLIED: state.applied,
        _TOMBSTONE: state.tombstone,
        _VERSION: _RECORD_VERSION,
    }
    atomic_write_text(path, json.dumps(payload, sort_keys=True) + "\n")


def record_applied(path: Path, revision: int) -> None:
    """Record that a write at *revision* landed.

    Called under the journal mutation lock, only after the write succeeded
    and only for a revision the state admitted, so *revision* is the new
    maximum.

    Args:
        path: From :func:`revision_record_path`.
        revision: The write's revision.

    Raises:
        RevisionRecordError: When the existing record cannot be trusted.
    """
    state = read_revision_state(path)
    _write_revision_state(path, replace(state, applied=revision))


def record_tombstone(path: Path, revision: int) -> None:
    """Record that the identity was withdrawn at *revision*, durably.

    The tombstone only ever rises, so a late, lower withdrawal cannot reopen
    a window a higher one closed. A record that cannot be trusted is replaced
    rather than refused: a withdrawal is an erasure, and it must not be
    blocked by bookkeeping. The replacement keeps only this tombstone, which
    is the conservative reading of an unknown past.

    Args:
        path: From :func:`revision_record_path`.
        revision: The withdrawal's revision.
    """
    try:
        state = read_revision_state(path)
    except RevisionRecordError:
        state = RevisionState()
    current = state.tombstone
    tombstone = revision if current is None else max(current, revision)
    _write_revision_state(path, replace(state, tombstone=tombstone))
