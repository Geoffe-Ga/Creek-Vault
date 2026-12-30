"""The bulk embeddings pass holds its vectors as one float32 matrix (#2179).

Before this, every vector the link pass held was a Python ``list[float]`` —
a boxed 24-byte float plus an 8-byte pointer per element — and the pass held
several such copies at once: the whole loaded cache, the new vectors, the
cache rows rebuilt for every checkpoint write, the merged map. On the
managed-vault image the pass's peak RSS grew ~70 KB per fragment at 1024
dimensions, past a 1 GB Machine at the incident vault's 13k fragments.

The memory tests below measure the pass's peak traced heap per fragment and
hold it to a small multiple of the float32 row it stores, so they fail on any
representation that boxes the floats. The compatibility tests prove the
on-disk cache is unchanged in both directions: a parquet the old list-based
writer produced — and a legacy pre-#1904 one — loads into the matrix, and a
matrix-written parquet loads through the old reader with identical rows.
"""

from __future__ import annotations

import gc
import tracemalloc
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from creek._pacing import CpuPacer
from creek.config import CreekConfig
from creek.link import link_engine
from creek.link.embeddings import (
    CachedEmbedding,
    EmbeddingLinker,
    content_hash_for_text,
    fragment_embedding_text,
)
from creek.link.vector_matrix import (
    CACHE_ROW_GROUP_ROWS,
    CacheRowMeta,
    EmbeddingMatrix,
    GrowingMatrix,
    iter_cache_vectors,
)
from creek.models import Fragment, FragmentSource, SourcePlatform

if TYPE_CHECKING:
    from pathlib import Path

_DIMS = 384
"""The suite's mock model dimensionality (``tests/conftest.py``)."""

_ROW_BYTES = _DIMS * 4
"""One float32 row: the floor any per-vector representation can reach."""


def _fragments(count: int) -> list[Fragment]:
    return [
        Fragment(
            id=f"frag-2179matrix{index:04d}",
            title=f"Matrix fragment number {index}",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        )
        for index in range(count)
    ]


def _peak_bytes(call: object) -> int:
    """Return the traced-heap peak *call* reached above its starting point."""
    gc.collect()
    tracemalloc.start()
    try:
        base, _ = tracemalloc.get_traced_memory()
        call()  # type: ignore[operator]  # no issue: test helper takes a thunk
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak - base


def _pass(fragments: list[Fragment], cache_path: Path) -> link_engine.EmbeddingPass:
    return link_engine._load_or_compute_embeddings(
        fragments=fragments, config=CreekConfig(), cache_path=cache_path
    )


def _cold_peak(tmp_path: Path, count: int) -> int:
    fragments = _fragments(count)
    cache = tmp_path / f"cold-{count}.parquet"
    return _peak_bytes(lambda: _pass(fragments, cache))


def _warm_peak(tmp_path: Path, count: int) -> int:
    fragments = _fragments(count)
    cache = tmp_path / f"warm-{count}.parquet"
    _pass(fragments, cache)
    return _peak_bytes(lambda: _pass(fragments, cache))


class TestPassMemoryIsBoundedPerFragment:
    """Each extra fragment costs the pass a small multiple of one float32 row.

    Measured as the *slope* of the traced-heap peak between two corpus sizes,
    so the fixed costs (the mock model, imports warming up) cancel and only
    what grows with the corpus is left. Measured slopes at 384 dimensions:
    the list representation ~10.4 rows per fragment cold and warm; the matrix
    ~1.2 cold and ~2.5 warm. Four rows sits between, with margin either way.
    """

    _SMALL = 300
    _LARGE = 1200
    _BOUND = 4 * _ROW_BYTES

    def _slope(self, small: int, large: int) -> float:
        return (large - small) / (self._LARGE - self._SMALL)

    def test_a_cold_pass(self, tmp_path: Path) -> None:
        """Embedding every fragment and checkpointing the cache, from empty."""
        slope = self._slope(
            _cold_peak(tmp_path, self._SMALL), _cold_peak(tmp_path, self._LARGE)
        )

        assert slope <= self._BOUND, f"{slope / 1e3:.1f} KB per extra fragment"

    def test_a_warm_pass(self, tmp_path: Path) -> None:
        """Every vector served from the cache: the load path is bounded too."""
        slope = self._slope(
            _warm_peak(tmp_path, self._SMALL), _warm_peak(tmp_path, self._LARGE)
        )

        assert slope <= self._BOUND, f"{slope / 1e3:.1f} KB per extra fragment"

    def test_the_pass_hands_back_one_float32_matrix(self, tmp_path: Path) -> None:
        """The vectors are rows of one contiguous float32 array, not lists."""
        fragments = _fragments(20)

        vectors = _pass(fragments, tmp_path / "embeddings.parquet").vectors

        assert isinstance(vectors, EmbeddingMatrix)
        assert vectors.matrix.dtype == np.float32
        assert vectors.matrix.shape == (20, _DIMS)
        assert list(vectors) == [f.id for f in fragments]


def _legacy_entries(
    linker: EmbeddingLinker, fragments: list[Fragment]
) -> dict[str, CachedEmbedding]:
    rng = np.random.default_rng(7)
    vectors = {
        f.id: [float(x) for x in rng.standard_normal(_DIMS).astype(np.float32)]
        for f in fragments
    }
    return linker.build_cache_entries(fragments, vectors)


class TestCacheFormatIsUnchanged:
    """Old caches load into the matrix; matrix caches load through the old reader."""

    def test_a_cache_written_by_the_list_writer_is_reused_verbatim(
        self, tmp_path: Path
    ) -> None:
        """An existing vault's cache needs no migration and no recompute."""
        fragments = _fragments(12)
        cache = tmp_path / "embeddings.parquet"
        linker = EmbeddingLinker(config=CreekConfig().embeddings)
        entries = _legacy_entries(linker, fragments)
        linker.save_cache(entries, cache)

        result = _pass(fragments, cache)

        assert result.computed == 0
        assert result.reused == 12
        for fragment in fragments:
            assert result.vectors[fragment.id] == entries[fragment.id].vector

    def test_a_matrix_written_cache_reads_back_through_the_list_reader(
        self, tmp_path: Path
    ) -> None:
        """Same schema, same rows: an older release can read the new cache."""
        fragments = _fragments(9)
        cache = tmp_path / "embeddings.parquet"
        linker = EmbeddingLinker(config=CreekConfig().embeddings)
        written = _legacy_entries(linker, fragments)
        linker.save_cache(written, cache)
        legacy_schema = pq.read_schema(cache)

        result = _pass(fragments, cache)  # rewrites the cache through the matrix
        reread = linker.load_cache(cache)

        assert pq.read_schema(cache).equals(legacy_schema)
        assert set(reread) == {f.id for f in fragments}
        for fid, entry in reread.items():
            assert entry.vector == result.vectors[fid]
            assert entry.content_hash == written[fid].content_hash
            assert entry.model_name == written[fid].model_name

    def test_a_multi_row_group_cache_streams_and_reads_back_everywhere(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Bounded row groups and batches change nothing a reader can see."""
        monkeypatch.setattr("creek.link.embeddings.CACHE_ROW_GROUP_ROWS", 4)
        monkeypatch.setattr("creek.link.vector_matrix.CACHE_ROW_GROUP_ROWS", 3)
        fragments = _fragments(11)
        cache = tmp_path / "embeddings.parquet"

        cold = _pass(fragments, cache)
        cold_vectors = {fid: cold.vectors[fid] for fid in cold.vectors}
        warm = _pass(fragments, cache)
        legacy = EmbeddingLinker(config=CreekConfig().embeddings).load_cache(cache)

        assert pq.ParquetFile(cache).num_row_groups == 3
        assert warm.computed == 0
        assert warm.reused == 11
        assert {fid: warm.vectors[fid] for fid in warm.vectors} == cold_vectors
        assert {fid: entry.vector for fid, entry in legacy.items()} == cold_vectors

    def test_a_stale_later_row_is_not_rescued_by_a_fresh_earlier_one(
        self, tmp_path: Path
    ) -> None:
        """The last row for an id decides, before freshness — as the list reader."""
        fragment = _fragments(1)[0]
        cache = tmp_path / "embeddings.parquet"
        linker = EmbeddingLinker(config=CreekConfig().embeddings)
        fresh = _legacy_entries(linker, [fragment])[fragment.id]
        stale = CachedEmbedding(
            fragment_id=fresh.fragment_id,
            content_hash="0" * 64,
            model_name=fresh.model_name,
            vector=fresh.vector,
            computed_at=fresh.computed_at,
        )
        meta = [
            CacheRowMeta(
                fragment_id=e.fragment_id,
                content_hash=e.content_hash,
                model_name=e.model_name,
                computed_at=e.computed_at,
                route=e.route,
            )
            for e in (fresh, stale)
        ]
        linker.save_cache_matrix(
            meta, np.asarray([fresh.vector, stale.vector], dtype=np.float32), cache
        )

        assert _pass([fragment], cache).computed == 1

    def test_a_pre_1904_parquet_without_space_columns_still_loads(
        self, tmp_path: Path
    ) -> None:
        """The oldest cache shape: no route, dimensions or threshold column."""
        fragments = _fragments(3)
        cache = tmp_path / "embeddings.parquet"
        rows = [[0.5] * _DIMS, [0.25] * _DIMS, [0.125] * _DIMS]
        pq.write_table(
            pa.table(
                {
                    "fragment_id": [f.id for f in fragments],
                    "content_hash": [
                        content_hash_for_text(fragment_embedding_text(f))
                        for f in fragments
                    ],
                    "model_name": [CreekConfig().embeddings.model] * 3,
                    "embedding": pa.array(rows, type=pa.list_(pa.float32())),
                    "computed_at": pa.array(
                        [datetime(2026, 1, 1, tzinfo=UTC)] * 3,
                        type=pa.timestamp("us", tz="UTC"),
                    ),
                }
            ),
            cache,
        )

        result = _pass(fragments, cache)

        assert result.computed == 0
        assert [result.vectors[f.id] for f in fragments] == rows

    def test_a_ragged_cache_is_recomputed_rather_than_crashing(
        self, tmp_path: Path
    ) -> None:
        """Rows of unequal length are a malformed cache: recompute, as on corruption."""
        fragments = _fragments(2)
        cache = tmp_path / "embeddings.parquet"
        linker = EmbeddingLinker(config=CreekConfig().embeddings)
        entries = _legacy_entries(linker, fragments)
        short = entries[fragments[1].id]
        entries[fragments[1].id] = CachedEmbedding(
            fragment_id=short.fragment_id,
            content_hash=short.content_hash,
            model_name=short.model_name,
            vector=short.vector[:10],
            computed_at=short.computed_at,
        )
        linker.save_cache(entries, cache)

        with pytest.raises(ValueError, match="unequal"):
            list(iter_cache_vectors(cache))
        result = _pass(fragments, cache)

        assert result.computed == 2

    def test_a_cache_whose_vectors_are_not_lists_is_recomputed(
        self, tmp_path: Path
    ) -> None:
        """An ``embedding`` column of plain text is malformed, never a crash."""
        fragments = _fragments(2)
        cache = tmp_path / "embeddings.parquet"
        linker = EmbeddingLinker(config=CreekConfig().embeddings)
        linker.save_cache(_legacy_entries(linker, fragments), cache)
        table = pq.read_table(cache)
        text = pa.array(["not", "vectors"], type=pa.string())
        column = table.schema.get_field_index("embedding")
        pq.write_table(table.set_column(column, "embedding", text), cache)

        with pytest.raises(ValueError, match="no vector"):
            list(iter_cache_vectors(cache))
        result = _pass(fragments, cache)

        assert result.computed == 2

    def test_streaming_the_vectors_never_holds_the_whole_column(
        self, tmp_path: Path
    ) -> None:
        """Arrow's own buffers stay at a few row groups, not the file (#1594).

        pyarrow 25 began fetching every row group before the first batch
        unless told not to. ``tracemalloc`` cannot see that memory, so this
        reads Arrow's pool.
        """
        rows = CACHE_ROW_GROUP_ROWS * 16
        matrix = np.random.default_rng(1594).random((rows, _DIMS), dtype=np.float32)
        metas = [
            CacheRowMeta(
                fragment_id=f"frag-1594stream{index:05d}",
                content_hash="h",
                model_name="m",
                computed_at=datetime(2026, 12, 30, tzinfo=UTC),
                route="local",
            )
            for index in range(rows)
        ]
        cache = tmp_path / "embeddings.parquet"
        linker = EmbeddingLinker(config=CreekConfig().embeddings)
        linker.save_cache_matrix(metas, matrix, cache)

        base = pa.total_allocated_bytes()
        held = [pa.total_allocated_bytes() - base for _ in iter_cache_vectors(cache)]

        assert len(held) == 16
        assert max(held) < matrix.nbytes / 2


class TestEmbeddingMatrix:
    """The mapping view returns exactly the floats the list map held."""

    def test_a_lookup_is_the_float32_value_widened_exactly(self) -> None:
        """``float(np.float32)`` is what the list representation stored."""
        rows = np.asarray([[0.1, 0.2], [0.3, 0.4]], dtype=np.float32)
        matrix = EmbeddingMatrix(ids=("a", "b"), matrix=rows)

        assert matrix["b"] == [float(x) for x in rows[1]]
        assert "a" in matrix
        assert "c" not in matrix
        assert len(matrix) == 2

    def test_a_row_count_mismatch_is_refused(self) -> None:
        """A matrix cannot silently misalign ids and rows."""
        with pytest.raises(ValueError, match="row"):
            EmbeddingMatrix(ids=("a",), matrix=np.zeros((2, 3), dtype=np.float32))

    def test_the_growing_matrix_allocates_once_and_refuses_overflow(self) -> None:
        """Capacity is fixed up front; a batch past it is a bug, not a resize."""
        store = GrowingMatrix(3)
        store.extend(["a", "b"], [[1.0, 2.0], [3.0, 4.0]])
        store.extend(["c"], [[5.0, 6.0]])

        assert store.view()["c"] == [5.0, 6.0]
        with pytest.raises(ValueError, match="cannot place"):
            store.extend(["d"], [[7.0, 8.0]])

    def test_an_empty_growing_matrix_views_as_empty(self) -> None:
        """A pass with nothing to hold hands back an empty mapping."""
        assert len(GrowingMatrix(0).view()) == 0
        assert GrowingMatrix(0).filled().shape[0] == 0


class TestManagedVaultPacing:
    """The embed batches and the scan's row-blocks consult the pacer."""

    def test_the_pass_paces_every_batch_and_every_scan_block(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Two checkpoint batches and two scan blocks mean four pace calls."""
        monkeypatch.setattr(link_engine, "EMBEDDING_CHECKPOINT_BATCH", 5)
        monkeypatch.setattr("creek.link.embeddings._RESONANCE_BLOCK_ROWS", 5)
        calls: list[int] = []

        class _Counting(CpuPacer):
            def pace(self) -> float:
                calls.append(1)
                return 0.0

        link_engine._run_embeddings(
            fragments=_fragments(10),
            config=CreekConfig(),
            cache_path=tmp_path / "embeddings.parquet",
            pacer=_Counting(1.0),
        )

        assert len(calls) == 4

    def test_the_job_worker_passes_a_pacer_to_a_managed_link_job(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The link job takes the same managed-vault pacer as classification."""
        from creek_mcp.httpapi import pipeline as pipeline_module
        from creek_mcp.httpapi.jobs import StoredJob

        monkeypatch.setenv("CREEK_MANAGED_VAULT", "1")
        seen: list[object] = []

        def _capture(**kwargs: object) -> dict[str, object]:
            seen.append(kwargs.get("pacer"))
            return {"status": "refused", "reason": "captured"}

        monkeypatch.setattr(pipeline_module, "link_tool", _capture)
        record = StoredJob.model_construct(
            method="embeddings", ceiling="personal", consumer="c"
        )

        pipeline_module._link_outcome(tmp_path, record)

        assert len(seen) == 1
        assert isinstance(seen[0], CpuPacer)


def test_cache_row_meta_round_trips_through_the_table(tmp_path: Path) -> None:
    """Every metadata field survives a matrix write and a matrix read."""
    linker = EmbeddingLinker(config=CreekConfig().embeddings)
    meta = CacheRowMeta(
        fragment_id="frag-x",
        content_hash="h",
        model_name=linker.space.model,
        computed_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
        route=linker.space.route,
        dimensions=2,
        similarity_threshold=0.5,
    )
    cache = tmp_path / "embeddings.parquet"

    linker.save_cache_matrix([meta], np.asarray([[1.5, 2.5]], dtype=np.float32), cache)
    store = GrowingMatrix(1)
    loaded = linker.load_cache_into(cache, store)

    assert loaded == {"frag-x": meta}
    assert store.filled().tolist() == [[1.5, 2.5]]
