"""How close each cached note is to one question (#2605, #2609).

``creek.link.query_similarity`` scores the embeddings cache as it streams off
the disk. These tests pin the arithmetic, the refusals, and that the vectors
are never held.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from creek.config import EmbeddingsConfig
from creek.link.embeddings import (
    EmbeddingLinker,
    EmbeddingModelUnavailableError,
    EmbeddingRefusedError,
    EmbeddingSpace,
    embeddings_cache_path,
)
from creek.link.query_similarity import (
    EmbeddingCacheUnreadableError,
    cached_similarities,
)
from creek.link.vector_matrix import CACHE_ROW_GROUP_ROWS
from creek.models import PrivacyTier
from tests.helpers import save_note_vectors, write_raw_fragment_file

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path
    from unittest.mock import MagicMock

_QUESTION = "what I am looking for"


@pytest.fixture
def linker(mock_sentence_transformer: MagicMock) -> EmbeddingLinker:
    """Return a local linker whose model puts every question at (3, 4)."""
    encode = mock_sentence_transformer.return_value.encode
    encode.side_effect = None
    encode.return_value = [3.0, 4.0]
    return EmbeddingLinker(EmbeddingsConfig())


def _note(vault: Path, frag_id: str) -> None:
    """Write one note under ``01-Fragments/Notes``."""
    write_raw_fragment_file(vault, "01-Fragments/Notes", frag_id, f"Title {frag_id}")


def _scores(linker: EmbeddingLinker, vault: Path) -> dict[str, float]:
    """Return each cached note's score."""
    rows = cached_similarities(
        linker, embeddings_cache_path(vault), _QUESTION, tier=PrivacyTier.OPEN
    )
    return {fragment_id: row.score for fragment_id, row in rows.items()}


def test_a_score_is_the_cosine_with_the_question(
    tmp_path: Path, linker: EmbeddingLinker
) -> None:
    """Length does not count, a right angle is 0, and an all-zero row is 0."""
    vectors = {
        "frag-same": (6.0, 8.0),
        "frag-side": (-4.0, 3.0),
        "frag-x": (1.0, 0.0),
        "frag-zero": (0.0, 0.0),
    }
    for frag_id in vectors:
        _note(tmp_path, frag_id)
    save_note_vectors(tmp_path, vectors)

    assert _scores(linker, tmp_path) == {
        "frag-same": 1.0,
        "frag-side": 0.0,
        "frag-x": 0.6,
        "frag-zero": 0.0,
    }


def test_equal_vectors_score_equal_across_blocks(
    tmp_path: Path, linker: EmbeddingLinker
) -> None:
    """A row's place in the file does not decide a tie the caller must break."""
    from datetime import UTC, datetime

    from creek.link.embeddings import CachedEmbedding

    rows = {
        f"frag-{index}": CachedEmbedding(
            fragment_id=f"frag-{index}",
            content_hash="h",
            model_name=linker.space.model,
            vector=[0.1, 0.7],
            computed_at=datetime(2026, 1, 1, tzinfo=UTC),
            route=linker.space.route,
        )
        for index in range(CACHE_ROW_GROUP_ROWS + 5)
    }
    cache = embeddings_cache_path(tmp_path)
    cache.parent.mkdir(parents=True)
    linker.save_cache(rows, cache)

    scores = _scores(linker, tmp_path)

    assert len(scores) == len(rows)
    assert len(set(scores.values())) == 1


def test_no_cache_scores_nothing_and_loads_no_model(
    tmp_path: Path, linker: EmbeddingLinker, mock_sentence_transformer: MagicMock
) -> None:
    """With nothing to compare, the question is not embedded."""
    assert _scores(linker, tmp_path) == {}
    mock_sentence_transformer.assert_not_called()


def test_a_cache_that_is_not_a_cache_is_refused(
    tmp_path: Path, linker: EmbeddingLinker
) -> None:
    """A damaged file is a refusal every caller already knows, not a crash."""
    cache = embeddings_cache_path(tmp_path)
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"not a parquet file")

    with pytest.raises(EmbeddingCacheUnreadableError) as refused:
        _scores(linker, tmp_path)

    assert isinstance(refused.value, EmbeddingModelUnavailableError)
    assert str(cache) not in str(refused.value)


def test_rows_of_another_length_are_refused(
    tmp_path: Path, linker: EmbeddingLinker
) -> None:
    """Vectors the question cannot be compared with give no number."""
    _note(tmp_path, "frag-long")
    save_note_vectors(tmp_path, {"frag-long": (1.0, 0.0, 0.0)})

    with pytest.raises(EmbeddingCacheUnreadableError):
        _scores(linker, tmp_path)


class _Route:
    """A hosted route that records what it was sent and answers nothing."""

    space = EmbeddingSpace(route="pool", model="m")

    def __init__(self) -> None:
        """Start with nothing sent."""
        self.sent: list[tuple[str, object]] = []

    def refuses(self, tier: object) -> bool:
        """Refuse nothing."""
        return False

    def embed(self, items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        """Record *items* and return no vector."""
        self.sent.extend(items)
        return [None for _item in items]


def test_a_hosted_route_is_sent_the_question_alone_with_its_tier(
    tmp_path: Path,
) -> None:
    """One text leaves, the caller's own, and a route that stops is a refusal."""
    _note(tmp_path, "frag-a")
    save_note_vectors(tmp_path, {"frag-a": (1.0, 0.0)})
    route = _Route()

    with pytest.raises(EmbeddingRefusedError):
        _scores(EmbeddingLinker(EmbeddingsConfig(), embedder=route), tmp_path)

    assert route.sent == [(_QUESTION, PrivacyTier.OPEN)]
