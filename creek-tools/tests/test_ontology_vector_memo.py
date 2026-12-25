"""The ontology agent's shared vectors are one float32 matrix (#2251 on #2190).

:class:`~creek.author.agents.OntologySpecialist` keeps its cached vectors for
the life of the specialist so concurrent ``gather()`` calls share one parquet
read (#2251). Kept as a ``dict[str, list[float]]`` that memo would cost about
32 bytes per float for the life of the process — the footprint #2190 removed
from the grounding path. These tests hold the memo to matrix-level retained
cost per fragment, measured as the slope between two cache sizes so fixed
costs cancel, and pin that the paradox candidates it yields are exactly the
ones the list reader's map yielded.
"""

from __future__ import annotations

import gc
import tracemalloc
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

import numpy as np

from creek.author import agents as agents_module
from creek.author.agents import DESK_PARADOX_PAIRS
from creek.config import CreekConfig
from creek.generate.paradox import ParadoxDetector
from creek.link.embeddings import EmbeddingLinker, embeddings_cache_path
from creek.link.vector_matrix import CacheRowMeta, EmbeddingMatrix
from tests.helpers import write_raw_fragment_file
from tests.synchronicity_support import seed_vector_cache

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

    from creek.generate.paradox import Passage

_DIMS: Final[int] = 1024
_ROW_BYTES: Final[int] = _DIMS * 4
"""One float32 row: the floor any per-vector representation can reach."""

_AT: Final[datetime] = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
_NOTES: Final[str] = "01-Fragments/Notes"

_CORPUS_SIZE: Final[int] = 24
"""Fragments in the equivalence corpus: far more candidate pairs than are kept."""

_CORPUS_DIMS: Final[int] = 16
_CLUSTER_NOISE: Final[float] = 0.15
"""Spread around the shared direction: close enough to clear the threshold."""


def _write_cache(path: Path, count: int, seed: int = 2251) -> None:
    """Write *count* random 1024-d rows in the default vector space."""
    linker = EmbeddingLinker(config=CreekConfig().embeddings)
    metas = [
        CacheRowMeta(
            fragment_id=f"frag-2251memo{index:05d}",
            content_hash=f"{index:064x}",
            model_name=linker.space.model,
            computed_at=_AT,
            route=linker.space.route,
        )
        for index in range(count)
    ]
    rng = np.random.default_rng(seed)
    matrix = rng.standard_normal((count, _DIMS)).astype(np.float32)
    path.parent.mkdir(parents=True, exist_ok=True)
    linker.save_cache_matrix(metas, matrix, path)


def _retained_by_memo(vault: Path) -> int:
    """Return the traced bytes a filled memo keeps once its read is done."""
    memo = agents_module._SharedVectors()
    config = CreekConfig()
    gc.collect()
    tracemalloc.start()
    try:
        base, _ = tracemalloc.get_traced_memory()
        memo.get(vault, config)
        gc.collect()
        retained, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert memo.get(vault, config)  # still held after the measurement
    return retained - base


class TestTheMemoIsMatrixLevelPerFragment:
    """Each cached fragment costs about one float32 row while it is shared.

    Measured slopes at 1,024 dimensions (traced heap; Arrow's own buffers
    are not traced): a ``dict[str, list[float]]`` memo retains ~31 KB
    (~7.6 rows) per fragment; the matrix memo ~4.2 KB (~1 row). The bound
    sits between, with margin either way.

    Each size is read several times and the lowest figure kept. The trace
    covers the whole process, so a cost paid once by whoever gets there first
    is charged to the read it lands in: a first import, or the interpreter's
    table of interned strings doubling, a single 7.7 MB block late in a full
    run that read as 12.7 KB per fragment. Such a cost lands in one read; what
    the memo keeps is in all of them. Three reads, because two costs did once
    land in two: the doubling, and the block the last test here allocates.
    """

    _SMALL = 300
    _LARGE = 1200
    _RETAINED_BOUND = 2 * _ROW_BYTES
    _READS = 3

    def _kept(self, tmp_path: Path, count: int) -> int:
        vault = tmp_path / f"vault-{count}"
        _write_cache(embeddings_cache_path(vault), count)
        return min(_retained_by_memo(vault) for _ in range(self._READS))

    def test_the_shared_memo(self, tmp_path: Path) -> None:
        """What one ``OntologySpecialist`` keeps between gathers."""
        small = self._kept(tmp_path, self._SMALL)
        large = self._kept(tmp_path, self._LARGE)
        kept = (large - small) / (self._LARGE - self._SMALL)

        assert kept <= self._RETAINED_BOUND, f"{kept / 1e3:.1f} KB kept per fragment"

    def test_a_one_time_process_cost_is_not_charged_to_the_memo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Blocks the process allocates once each, mid-read, do not fail the memo."""
        real = agents_module._cached_vectors
        process_wide: list[bytearray] = []

        def _read(vault: Path, config: CreekConfig) -> EmbeddingMatrix:
            if vault.name.endswith(str(self._LARGE)) and len(process_wide) < 2:
                process_wide.append(bytearray(8_000_000))
            return real(vault, config)

        monkeypatch.setattr(agents_module, "_cached_vectors", _read)
        self.test_the_shared_memo(tmp_path)
        assert len(process_wide) == 2


def test_the_memo_holds_a_float32_matrix(tmp_path: Path) -> None:
    """The shared vectors are matrix rows, not one list per fragment."""
    _write_cache(embeddings_cache_path(tmp_path), 5)

    vectors = agents_module._SharedVectors().get(tmp_path, CreekConfig())

    assert isinstance(vectors, EmbeddingMatrix)
    assert vectors.matrix.dtype == np.float32
    assert vectors.matrix.shape == (5, _DIMS)


def _seed_corpus(vault: Path) -> list[Passage]:
    """Write a fixed clustered corpus and its cache; return its passages.

    One fragment has no cached vector and one cached vector has no fragment,
    so both sides of the "only embedded fragments participate" rule are used.
    """
    rng = np.random.default_rng(2251)
    direction = rng.standard_normal(_CORPUS_DIMS)
    vectors: dict[str, list[float]] = {}
    for index in range(_CORPUS_SIZE):
        frag_id = f"frag-eq{index:02d}"
        write_raw_fragment_file(
            vault, _NOTES, frag_id, f"Note {index}", body=f"Body {index}."
        )
        noise = rng.standard_normal(_CORPUS_DIMS) * _CLUSTER_NOISE
        vectors[frag_id] = [float(x) for x in direction + noise]
    write_raw_fragment_file(vault, _NOTES, "frag-uncached", "Uncached", body="New.")
    vectors["frag-orphan"] = [float(x) for x in direction]
    seed_vector_cache(vault, vectors)
    return agents_module._load_passages(vault, None)


def _ids(pairs: list[tuple[Passage, Passage, float]]) -> list[tuple[str, str, float]]:
    return [(a.fragment.id, b.fragment.id, score) for a, b, score in pairs]


def test_the_matrix_memo_finds_the_list_readers_pairs(tmp_path: Path) -> None:
    """Identical candidates, scores and closest pairs as the dict form gave."""
    passages = _seed_corpus(tmp_path)
    config = CreekConfig()
    cached = EmbeddingLinker(config.embeddings).load_cache(
        embeddings_cache_path(tmp_path)
    )
    as_lists = {fid: entry.vector for fid, entry in cached.items()}
    detector = ParadoxDetector()
    memo = agents_module._SharedVectors()

    expected = detector.candidate_pairs(passages, as_lists)
    actual = detector.candidate_pairs(passages, memo.get(tmp_path, config))
    closest = agents_module._closest_pairs(tmp_path, config, passages, memo)

    assert len(expected) > DESK_PARADOX_PAIRS
    assert _ids(actual) == _ids(expected)
    reference = sorted(_ids(expected), key=lambda pair: (-pair[2], pair[0], pair[1]))[
        :DESK_PARADOX_PAIRS
    ]
    assert _ids(closest) == reference
