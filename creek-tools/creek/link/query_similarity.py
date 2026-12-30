"""How close each cached note is to one question, read off the cache (#2605, #2609).

A feature that picks notes by meaning needs one number per note: the cosine
between the note's cached vector and the vector of what it is looking for.
:func:`cached_similarities` streams the embeddings cache through
:meth:`~creek.link.embeddings.EmbeddingLinker.load_cache_into`, scores each
block as it is decoded and drops it, so it holds one float and one hash per
note and never the vectors. At 50,000 notes of 1,024 dimensions the matrix
those vectors fill is 205 MB, on a vault with 1 GB.

Only the question is embedded here. A note with no row, or whose row embeds a
text the note no longer has, has no score: nothing is guessed for it, and the
caller says that it was left out. No note's text goes anywhere, so a note's
privacy tier has nothing to decide in this module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, NamedTuple

from creek.link.embeddings import EmbeddingModelUnavailableError
from creek.link.vector_matrix import GrowingMatrix, clamped_row_norms

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from creek.link.embeddings import EmbeddingLinker
    from creek.link.recipe_rows import ReaderRecipe
    from creek.models import Fragment, PrivacyTier

SCORE_DECIMALS: Final[int] = 6
"""Decimals a score keeps, so two equal vectors score equal.

A float32 product can differ in its last bit with a row's place in its block,
and a caller's tie-break must decide such a pair, not the block.
"""

CACHE_UNREADABLE_MESSAGE: Final[str] = (
    "the embeddings cache cannot be read on this host; run "
    "`creek link --method embeddings` to rebuild it"
)
"""The fixed, content-free message of :class:`EmbeddingCacheUnreadableError`."""


class EmbeddingCacheUnreadableError(EmbeddingModelUnavailableError):
    """The cached vectors are there and cannot be compared with the question."""

    def __init__(self) -> None:
        """Carry the fixed message."""
        super().__init__(CACHE_UNREADABLE_MESSAGE)


class CachedSimilarity(NamedTuple):
    """One cached row's closeness to the question.

    Attributes:
        content_hash: The hash of the text the row embeds.
        score: The cosine, to :data:`SCORE_DECIMALS` places.
    """

    content_hash: str
    score: float


class _ScoringSink(GrowingMatrix):
    """Takes the cache's rows as a matrix would, and keeps their scores alone."""

    def __init__(self, question: Sequence[float]) -> None:
        """Hold the question's unit vector.

        Args:
            question: The vector every row is compared with.
        """
        import numpy as np  # lazy: numpy lives in the [embeddings-cache] extra

        super().__init__(capacity=0)
        row = np.asarray(question, dtype=np.float32).reshape(1, -1)
        self._question = (row / clamped_row_norms(row))[0]
        self.scores: dict[str, float] = {}

    def extend(self, ids: Sequence[str], rows: Any) -> None:
        """Score *rows* under *ids* and let them go.

        Args:
            ids: The rows' fragment ids.
            rows: Their ``(len(ids), d)`` float32 vectors.
        """
        cosines = (rows @ self._question) / clamped_row_norms(rows)[:, 0]
        self.scores.update(
            (fragment_id, round(float(cosine), SCORE_DECIMALS))
            for fragment_id, cosine in zip(ids, cosines, strict=True)
        )


def cached_similarities(
    linker: EmbeddingLinker,
    cache_path: Path,
    question: str,
    *,
    tier: PrivacyTier | None,
) -> dict[str, CachedSimilarity]:
    """Return how close every cached note is to *question*.

    Args:
        linker: The vault's linker. Its space decides which rows count.
        cache_path: The embeddings cache.
        question: What is being looked for; the only text embedded.
        tier: The question's own tier, for a non-local route. ``None`` is
            untiered, which such a route refuses.

    Returns:
        Fragment id to its row's hash and score. Empty with no cache, in
        which case the question is not embedded either.

    Raises:
        EmbeddingModelUnavailableError: When the question cannot be embedded,
            or (:class:`EmbeddingCacheUnreadableError`) the cache not read.
    """
    if not cache_path.exists():
        return {}
    try:
        sink = _ScoringSink(linker.generate_embedding(question, tier=tier))
        rows = linker.load_cache_into(cache_path, sink)
    except (ImportError, ValueError) as exc:
        raise EmbeddingCacheUnreadableError from exc
    return {
        fragment_id: CachedSimilarity(meta.content_hash, sink.scores[fragment_id])
        for fragment_id, meta in rows.items()
    }


def current_score(
    similarities: Mapping[str, CachedSimilarity],
    recipe: ReaderRecipe,
    fragment: Fragment,
    body: str,
) -> float | None:
    """Return *fragment*'s score, or ``None`` when no row speaks for it as it is.

    Args:
        similarities: What :func:`cached_similarities` returned.
        recipe: The linker's route's recipe: which rows a reader is served.
        fragment: The note.
        body: Its body as its file holds it now.

    Returns:
        The score of a row that embeds the note's current text (or, until the
        link pass replaces it, its current title); ``None`` otherwise.
    """
    row = similarities.get(fragment.id)
    if row is None or row.content_hash not in recipe.served(fragment, body):
        return None
    return row.score
