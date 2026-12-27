"""Place one reflection's entry, then find the past notes to read it beside.

The composition :func:`creek_mcp.tools.reflect.reflect_tool` calls between
admitting an entry and writing its prompt:

1. **Where the entry stands**: the labels Creek saved on it, else one short
   model call (:mod:`creek.classify.position`), else nowhere. The call is made
   only when there is past writing a position could find.
2. **Which past notes**: :func:`creek.vault.past_notes.find_past_notes`, limited
   to the caller's ceiling and to the entry's own privacy level.

Nothing here reads the vault. Reads go through the fragment index and open at
most the notes chosen. With an :class:`~creek_mcp.index_warmer.IndexWarmer` an
index that is not ready is never waited for: the reflection goes ahead with no
past notes and says so.
"""

from __future__ import annotations

import logging
import sqlite3
from itertools import chain
from typing import TYPE_CHECKING, Final, NamedTuple, TypeVar

from creek.classify.llm.providers import (
    PROVIDER_CALL_FAILURES,
    ProviderRateLimitError,
    RequestKeyRejectedError,
)
from creek.classify.position import (
    POSITION_MAX_OUTPUT_TOKENS,
    build_position_prompt,
    parse_position,
)
from creek.models import PrivacyTier
from creek.vault.index import open_index, open_ready_index
from creek.vault.past_notes import PastNoteQuery, Position, find_past_notes
from creek_mcp.tier_ceiling import tier_allowed, tier_sensitivity

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.vault.index import IndexedFragment, VaultIndex
    from creek.vault.past_notes import PastNote
    from creek_mcp.index_warmer import IndexWarmer
    from creek_mcp.tier_ceiling import TierCeiling

    ModelForBudget = Callable[[int], Callable[[str], str]]
    """Builds the request's own model for an output budget."""

logger = logging.getLogger(__name__)

LOOKUP_SECONDS: Final[float] = 3.0
"""Longest a reflection looks for past notes before going ahead with what it has."""

_T = TypeVar("_T")

INDEX_FAILURES: Final[tuple[type[Exception], ...]] = (
    sqlite3.Error,
    OSError,
    ValueError,
)
"""What an index that cannot answer raises; see :mod:`creek_mcp.vault_index`."""


class Entry(NamedTuple):
    """The entry being reflected on.

    Attributes:
        text: Its words.
        fragment_id: Its own id in the vault, when it has one.
        tier: Its classified privacy tier, when it was read from the vault.
            ``None`` for text the caller supplied, whose saved tier, if
            *sources* names one, is read from the index.
        sources: The source keys the vault may hold the caller's own text
            under, when *fragment_id* is not known.
    """

    text: str
    fragment_id: str | None = None
    tier: PrivacyTier | None = None
    sources: tuple[str, ...] = ()


class PastGrounding(NamedTuple):
    """What the vault offered one reflection.

    Attributes:
        position: Where the entry stands; nowhere when nobody could say.
        notes: The past notes to read it beside, at most three.
        ready: ``False`` when the index could not answer, so *notes* is empty
            for a reason other than "nothing fits".
        entry_id: The entry's own fragment, when the index holds it within the
            ceiling.
    """

    position: Position = Position()
    notes: tuple[PastNote, ...] = ()
    ready: bool = True
    entry_id: str | None = None


class _Start(NamedTuple):
    """What the index knows before anything is asked of a model."""

    row: IndexedFragment | None
    has_placed_writing: bool


def admitted_tiers(
    ceiling: TierCeiling, entry_tier: PrivacyTier | None
) -> frozenset[PrivacyTier]:
    """Return the tiers a past note may carry beside this entry.

    Never above the caller's ceiling, and never above the entry itself: a
    public entry is read beside public notes only.

    Args:
        ceiling: The caller's declared ceiling.
        entry_tier: The entry's classified tier, or ``None`` when it has none
            and the ceiling is the only signal.

    Returns:
        The admitted tiers.
    """
    return frozenset(
        tier
        for tier in PrivacyTier
        if tier_allowed(tier, ceiling)
        and (
            entry_tier is None or tier_sensitivity(tier) <= tier_sensitivity(entry_tier)
        )
    )


def ground_in_past_notes(
    entry: Entry,
    vault_path: Path,
    ceiling: TierCeiling,
    *,
    place: Callable[[str], Position],
    warmer: IndexWarmer | None = None,
) -> PastGrounding:
    """Return where *entry* stands and the past notes to read it beside.

    Args:
        entry: The admitted entry.
        vault_path: Vault root.
        ceiling: The caller's declared ceiling.
        place: Asks a model where an unlabelled entry stands. What it raises
            propagates.
        warmer: The server's background upkeep. ``None`` (a one-off call)
            builds and refreshes the index here and now instead.

    Returns:
        The position and notes, empty where the vault had nothing to offer.
    """

    def look(index: VaultIndex) -> _Start:
        row = _row_of(index, entry)
        if row is not None and not is_admitted(row, ceiling):
            # An entry the caller may not read says nothing, not even by how
            # the reflection turns out.
            row = None
        return _Start(row, index.has_placed_writing())

    start = _read(vault_path, warmer, look)
    if start is None:
        return PastGrounding(ready=False)
    position = Position() if start.row is None else Position.of(start.row)
    if not position.is_placed and start.has_placed_writing:
        position = place(entry.text).linked_as(position)
    saved_tier = None if start.row is None else PrivacyTier(start.row.declared_tier)
    query = PastNoteQuery(
        position=position,
        tiers=admitted_tiers(ceiling, entry.tier or saved_tier),
        entry_text=entry.text,
        entry_id=entry.fragment_id if start.row is None else start.row.id,
        entry_parent_id=None if start.row is None else start.row.parent_id,
    )
    notes = _read(
        vault_path,
        warmer,
        lambda index: find_past_notes(index, query, seconds=LOOKUP_SECONDS),
    )
    if notes is None:
        return PastGrounding(position, ready=False)
    return PastGrounding(
        position, tuple(notes), entry_id=None if start.row is None else start.row.id
    )


def _row_of(index: VaultIndex, entry: Entry) -> IndexedFragment | None:
    """Return the index row of *entry* itself, when the vault holds one."""
    if entry.fragment_id is not None:
        return index.get(entry.fragment_id)
    rows = chain.from_iterable(index.with_source(key) for key in entry.sources)
    return next(iter(rows), None)


def is_admitted(row: IndexedFragment, ceiling: TierCeiling) -> bool:
    """Return whether *row* holds a tier this vault knows, within *ceiling*."""
    return any(
        tier.value == row.declared_tier and tier_allowed(tier, ceiling)
        for tier in PrivacyTier
    )


def _read(
    vault_path: Path, warmer: IndexWarmer | None, read: Callable[[VaultIndex], _T]
) -> _T | None:
    """Return *read* of the index, or ``None`` when it cannot answer now."""
    try:
        if warmer is None:
            with open_index(vault_path) as index:
                index.refresh()
                return read(index)
        ready = open_ready_index(vault_path)
        if ready is None:
            warmer.rebuild(vault_path)
            return None
        with ready as index:
            answer = read(index)
        warmer.recheck(vault_path)
    except INDEX_FAILURES as exc:
        # The type only: a path or a stored value would name content.
        logger.warning("Past notes withheld: the index failed (%s)", type(exc).__name__)
        return None
    return answer


def placed_by_model(entry: str, llm: ModelForBudget) -> Position:
    """Ask the request's own model where *entry* stands, or say nowhere.

    A reply without a position is still a reply, so a failed or
    unreadable answer costs the past notes and nothing else. A rate limit and
    a refused key are raised instead: the call that writes the reply is about
    to meet the same answer.
    """
    try:
        answer = llm(POSITION_MAX_OUTPUT_TOKENS)(build_position_prompt(entry))
        return parse_position(answer)
    except (ProviderRateLimitError, RequestKeyRejectedError):
        raise
    except PROVIDER_CALL_FAILURES as exc:
        logger.warning("The entry could not be placed: %s", type(exc).__name__)
        return Position()


def origins_now(
    vault: Path, fragment_ids: set[str], ceiling: TierCeiling
) -> dict[str, str | None]:
    """Return each fragment still held within *ceiling*, and where it came from.

    Args:
        vault: The vault root.
        fragment_ids: The fragments to check, each against its file.
        ceiling: The caller's declared ceiling.

    Returns:
        ``source.origin_key`` by fragment id; empty when the index cannot say.
    """
    try:
        index = open_ready_index(vault)
        if index is None:
            return {}
        with index:
            rows = [index.get(fragment_id) for fragment_id in fragment_ids]
    except INDEX_FAILURES as exc:
        logger.warning("Past notes withheld: the index failed (%s)", type(exc).__name__)
        return {}
    return {
        row.id: row.source_id
        for row in rows
        if row is not None and is_admitted(row, ceiling)
    }
