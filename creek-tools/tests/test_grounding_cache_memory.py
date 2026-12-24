"""The grounding cache holds its vectors as one float32 matrix (#2190).

``RetrievalSpecialist`` — behind ``POST /v1/reflections`` and letters — read
``embeddings.parquet`` through ``pq.read_table(...).to_pylist()`` into a dict
of :class:`~creek.link.embeddings.CachedEmbedding`, each holding a Python
``list[float]`` (about 32 bytes per float against 4), and kept that dict for
the life of the process. The runtime auditor measured +495 MB at 8,000
fragments x 1,024 dimensions.

The memory tests hold what warming the specialist *retains*, and what the
load *peaks* at, to a small multiple of one float32 row per cached fragment,
measured as the slope between two cache sizes so fixed costs cancel. The
equivalence tests pin that the compact cache answers every lookup exactly as
the list reader did: the same rows admitted, the same floats, the same
freshness rule.
"""

from __future__ import annotations

import gc
import tracemalloc
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from creek.author.agents import RetrievalSpecialist
from creek.config import CreekConfig, EmbeddingsConfig
from creek.link.embeddings import (
    CachedEmbedding,
    EmbeddingLinker,
    embeddings_cache_path,
)
from creek.link.vector_matrix import CachedVectors, CacheRowMeta, EmbeddingMatrix

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_DIMS = 1024
_ROW_BYTES = _DIMS * 4
"""One float32 row: the floor any per-vector representation can reach."""

_AT = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _metas(linker: EmbeddingLinker, count: int, tag: str = "") -> list[CacheRowMeta]:
    return [
        CacheRowMeta(
            fragment_id=f"frag-2190grounding{tag}{index:05d}",
            content_hash=f"{index:064x}",
            model_name=linker.space.model,
            computed_at=_AT,
            route=linker.space.route,
        )
        for index in range(count)
    ]


def _write_cache(path: Path, count: int, seed: int = 2190) -> None:
    linker = EmbeddingLinker(config=CreekConfig().embeddings)
    rng = np.random.default_rng(seed)
    matrix = rng.standard_normal((count, _DIMS)).astype(np.float32)
    path.parent.mkdir(parents=True, exist_ok=True)
    linker.save_cache_matrix(_metas(linker, count), matrix, path)


def _measure(call: Callable[[], object]) -> tuple[int, int]:
    """Return *call*'s traced-heap peak and retained bytes, one-off costs left out.

    The traced heap is the whole interpreter's. CPython keeps every interned
    string in one table that grows when it fills, and deep in the suite that is
    a single 7.7 MB block, charged to whichever call interns the next name. The
    table has just made room when that happens, so it cannot grow again in the
    call right after. What a call costs *every* time is the smaller of two.
    """
    (first_peak, first_kept), (second_peak, second_kept) = _trace(call), _trace(call)
    return min(first_peak, second_peak), min(first_kept, second_kept)


def _trace(call: Callable[[], object]) -> tuple[int, int]:
    """Return the traced-heap peak and retained bytes of running *call* once."""
    gc.collect()
    tracemalloc.start()
    try:
        base, _ = tracemalloc.get_traced_memory()
        result = call()
        gc.collect()
        retained, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    del result
    return peak - base, retained - base


def test_a_one_off_cost_is_not_charged_to_the_call() -> None:
    """A block the interpreter grabs once is dropped; one per call is counted."""
    block = 8_000_000
    grabbed: list[bytearray] = []

    def grabs_once() -> None:
        if not grabbed:
            grabbed.append(bytearray(block))

    assert max(_measure(grabs_once)) < block / 100
    assert min(_measure(lambda: bytearray(block))) >= block


class TestWarmingIsBoundedPerFragment:
    """Each cached fragment costs about one float32 row, held and at peak.

    Measured slopes at 1,024 dimensions: the list reader retains ~7.7 rows
    per fragment and peaks at ~9.9; the matrix reader retains ~0.6 and peaks
    at ~1.5 (traced heap; Arrow's own buffers are not traced). The bounds sit
    between, with margin either way.
    """

    _SMALL = 300
    _LARGE = 1200
    _RETAINED_BOUND = 2 * _ROW_BYTES
    _PEAK_BOUND = 4 * _ROW_BYTES

    def _warm(self, tmp_path: Path, count: int) -> tuple[int, int]:
        vault = tmp_path / f"vault-{count}"
        _write_cache(embeddings_cache_path(vault), count)

        def warm() -> RetrievalSpecialist:
            specialist = RetrievalSpecialist()
            specialist.warm(vault)
            return specialist

        return _measure(warm)

    def test_warming_the_specialist(self, tmp_path: Path) -> None:
        """What ``GroundingSession`` keeps for the life of the process."""
        small_peak, small_kept = self._warm(tmp_path, self._SMALL)
        large_peak, large_kept = self._warm(tmp_path, self._LARGE)
        span = self._LARGE - self._SMALL
        kept = (large_kept - small_kept) / span
        peak = (large_peak - small_peak) / span

        assert kept <= self._RETAINED_BOUND, f"{kept / 1e3:.1f} KB kept per fragment"
        assert peak <= self._PEAK_BOUND, f"{peak / 1e3:.1f} KB peak per fragment"


def _vectors(linker: EmbeddingLinker, path: Path) -> CachedVectors:
    return linker.load_cache_vectors(path)


def _assert_same_as_list_reader(linker: EmbeddingLinker, path: Path) -> None:
    """Every row the list reader admits, and only those, with equal floats."""
    expected = linker.load_cache(path)
    compact = _vectors(linker, path)

    assert set(compact.vectors) == set(expected)
    assert len(compact) == len(expected)
    for fid, entry in expected.items():
        assert compact.fresh_vector(fid, entry.content_hash) == entry.vector
        assert compact.fresh_vector(fid, "f" * 64) is None


class TestTheCompactCacheMatchesTheListReader:
    """Same admission rule, same floats, same freshness check."""

    def test_a_matrix_written_cache(self, tmp_path: Path) -> None:
        """The cache the bulk link pass writes."""
        path = tmp_path / "embeddings.parquet"
        _write_cache(path, 7)

        _assert_same_as_list_reader(EmbeddingLinker(EmbeddingsConfig()), path)

    def test_rows_from_another_space_are_dropped(self, tmp_path: Path) -> None:
        """A model swap invalidates exactly the rows the list reader drops."""
        linker = EmbeddingLinker(EmbeddingsConfig())
        path = tmp_path / "embeddings.parquet"
        metas = _metas(linker, 4)
        foreign = CacheRowMeta(
            fragment_id=metas[1].fragment_id,
            content_hash=metas[1].content_hash,
            model_name="another-model",
            computed_at=_AT,
            route=linker.space.route,
        )
        rows = np.arange(5 * 3, dtype=np.float32).reshape(5, 3)
        linker.save_cache_matrix([*metas, foreign], rows, path)

        _assert_same_as_list_reader(linker, path)
        assert len(_vectors(linker, path)) == 4

    def test_the_later_row_for_an_id_wins(self, tmp_path: Path) -> None:
        """A duplicated id resolves to its last admitted row, as before."""
        linker = EmbeddingLinker(EmbeddingsConfig())
        path = tmp_path / "embeddings.parquet"
        first = _metas(linker, 1)[0]
        later = CacheRowMeta(
            fragment_id=first.fragment_id,
            content_hash="1" * 64,
            model_name=first.model_name,
            computed_at=_AT,
            route=first.route,
        )
        rows = np.asarray([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
        linker.save_cache_matrix([first, later], rows, path)

        _assert_same_as_list_reader(linker, path)
        assert _vectors(linker, path).fresh_vector(first.fragment_id, "1" * 64) == [
            0.0,
            1.0,
        ]

    def test_a_cache_the_list_writer_wrote(self, tmp_path: Path) -> None:
        """An existing vault's cache, written by ``save_cache``, needs nothing."""
        linker = EmbeddingLinker(EmbeddingsConfig())
        path = tmp_path / "embeddings.parquet"
        entries = {
            f"frag-{i}": CachedEmbedding(
                fragment_id=f"frag-{i}",
                content_hash=f"{i:064x}",
                model_name=linker.space.model,
                vector=[float(np.float32(0.1 * i + j)) for j in range(4)],
                computed_at=_AT,
            )
            for i in range(3)
        }
        linker.save_cache(entries, path)

        _assert_same_as_list_reader(linker, path)

    def test_a_pre_1904_parquet_without_space_columns(self, tmp_path: Path) -> None:
        """The oldest cache shape still loads, as a local-route cache."""
        linker = EmbeddingLinker(EmbeddingsConfig())
        path = tmp_path / "embeddings.parquet"
        pq.write_table(
            pa.table(
                {
                    "fragment_id": ["frag-a", "frag-b"],
                    "content_hash": ["a" * 64, "b" * 64],
                    "model_name": [linker.space.model] * 2,
                    "embedding": pa.array(
                        [[0.5, 0.25], [0.125, 1.0]], type=pa.list_(pa.float32())
                    ),
                    "computed_at": pa.array(
                        [_AT, _AT], type=pa.timestamp("us", tz="UTC")
                    ),
                }
            ),
            path,
        )

        _assert_same_as_list_reader(linker, path)
        assert len(_vectors(linker, path)) == 2

    def test_a_missing_cache_is_empty(self, tmp_path: Path) -> None:
        """No parquet yet: nothing cached, every fragment embeds live."""
        compact = _vectors(
            EmbeddingLinker(EmbeddingsConfig()), tmp_path / "absent.parquet"
        )

        assert len(compact) == 0
        assert compact.fresh_vector("frag-a", "a" * 64) is None


def test_the_compact_cache_is_a_float32_matrix(tmp_path: Path) -> None:
    """The specialist keeps one contiguous float32 array, not lists."""
    vault = tmp_path / "vault"
    _write_cache(embeddings_cache_path(vault), 5)
    specialist = RetrievalSpecialist()

    specialist.warm(vault)
    linker = EmbeddingLinker(EmbeddingsConfig())
    cache = specialist._get_cache(linker, vault)

    assert isinstance(cache, CachedVectors)
    assert isinstance(cache.vectors, EmbeddingMatrix)
    assert cache.vectors.matrix.dtype == np.float32
    assert cache.vectors.matrix.shape == (5, _DIMS)
