"""The last similarity-edge count, remembered beside the embeddings cache (#2193).

``creek link --method embeddings`` reports how many above-threshold pairs the
vault's vectors form, and that count costs an all-pairs scan: 8.7 CPU-seconds
at 13,000 fragments on one core, held under the content lock. The count is a
pure function of the scan's inputs — which fragments have a vector, what text
each was embedded from, the hierarchy that suppresses trivial pairs, the
fragments' tiers, the vector space and the scan settings — so a pass that
embedded nothing and finds every input unchanged reports the count the last
pass persisted here instead of scanning again.

The memo holds a SHA-256 fingerprint of those inputs and the count, never a
fragment id, title or vector. A missing, damaged or foreign memo is simply not
trusted, and the scan runs. Erasure deletes it with the vectors it was taken
over (:func:`~creek.link.embeddings.purge_fragment_ids_from_cache`,
:func:`~creek.link.embeddings.delete_embeddings_cache`, #2280).
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import asdict
from typing import TYPE_CHECKING, Final

from creek._fsio import atomic_write_text
from creek.link.embeddings import content_hash_for_text, fragment_embedding_text

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

    from creek.link.embeddings import EmbeddingLinker
    from creek.models import Fragment

logger = logging.getLogger(__name__)

EDGE_MEMO_SUFFIX: Final[str] = ".edges.json"
"""Suffix of the memo file written beside the embeddings cache."""

EDGE_MEMO_VERSION: Final[int] = 1
"""Bumped whenever the scan's semantics change, so an older count is retired."""

_HIERARCHY_FIELDS: Final[frozenset[str]] = frozenset(
    {"id", "parent_id", "child_ids", "privacy_tier"}
)
"""The fragment fields the count depends on besides its embedded text."""


def edge_memo_path(cache_path: Path) -> Path:
    """Return the memo path beside *cache_path*.

    Args:
        cache_path: The embeddings cache parquet.

    Returns:
        ``<cache_path>.edges.json``.
    """
    return cache_path.with_name(cache_path.name + EDGE_MEMO_SUFFIX)


def scan_fingerprint(
    linker: EmbeddingLinker,
    fragments: Sequence[Fragment],
    vector_ids: Iterable[str],
    sibling_skip_window: int,
    *,
    row_hashes: Mapping[str, str],
) -> str:
    """Return a digest of every input the similarity-edge count depends on.

    Each fragment's text is fingerprinted by the hash recorded on the cache
    row its vector came from (#2311), so replacing a title vector with a
    title-plus-body one changes the fingerprint even though the fragment did
    not change. A fragment with no vector is fingerprinted by its title
    recipe's hash. Under the title recipe both are the title's hash, so the
    payload is byte for byte the one :data:`EDGE_MEMO_VERSION` ``1`` wrote.

    Args:
        linker: The pass's linker; its space and scan settings are hashed.
        fragments: The whole loaded corpus, embedded or not: an unembedded
            fragment still shapes the hierarchy that suppresses pairs.
        vector_ids: The ids holding a vector, in scan order.
        sibling_skip_window: The adjacent-sibling suppression radius.
        row_hashes: The ``content_hash`` of the cache row each served vector
            came from, by fragment id.

    Returns:
        A hex SHA-256 digest.
    """
    config = linker.config
    payload = {
        "space": asdict(linker.space),
        "threshold": config.similarity_threshold,
        "method": config.resonance_method,
        "top_k": config.resonance_top_k,
        "window": sibling_skip_window,
        "vectors": list(vector_ids),
        "fragments": [
            [
                fragment.model_dump(mode="json", include=set(_HIERARCHY_FIELDS)),
                row_hashes.get(fragment.id)
                or content_hash_for_text(fragment_embedding_text(fragment)),
            ]
            for fragment in sorted(fragments, key=lambda frag: frag.id)
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def read_edge_memo(path: Path, fingerprint: str) -> int | None:
    """Return the remembered count when it was taken over *fingerprint*'s inputs.

    Args:
        path: The memo file.
        fingerprint: The current pass's :func:`scan_fingerprint`.

    Returns:
        The remembered edge count, or ``None`` when the memo is missing,
        unreadable, of another version, or taken over other inputs.
    """
    try:
        memo = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(memo, dict):
        return None
    if memo.get("version") != EDGE_MEMO_VERSION:
        return None
    if memo.get("fingerprint") != fingerprint:
        return None
    edges = memo.get("similarity_edges")
    if type(edges) is not int or edges < 0:
        return None
    return edges


def write_edge_memo(path: Path, fingerprint: str, edges: int) -> None:
    """Remember *edges* as the count over *fingerprint*'s inputs.

    A failed write is logged and dropped: it costs the next pass one scan.

    Args:
        path: The memo file; its parent directory must exist.
        fingerprint: The pass's :func:`scan_fingerprint`.
        edges: The similarity-edge count the scan returned.
    """
    memo = {
        "version": EDGE_MEMO_VERSION,
        "fingerprint": fingerprint,
        "similarity_edges": edges,
    }
    try:
        atomic_write_text(path, json.dumps(memo, sort_keys=True))
    except OSError as exc:
        logger.warning(
            "Failed to persist the similarity-edge memo to %s: %s",
            path,
            type(exc).__name__,
        )
