"""The eddies stage fits envelope v1's 800 MB at 50,000 fragments (#2300).

The capacity harness (#2205) measured the stage at 1,106 to 1,133 MB on a
50,000-fragment vault at 1,024 dimensions. What it held at its peak, besides
the vectors themselves, was a second full float32 copy of them (the gathered
block DBSCAN normalised in place) and a ``512 x n`` similarity block, which at
50,000 rows is another 100 MB of float32 plus its boolean mask.

These tests pin the fix: the neighbour graph reads the caller's matrix
without copying or modifying it, normalising one bounded tile at a time, and
its working memory no longer grows with the corpus. The equivalence tests pin
that the graph, and so every cluster, is exactly the one the old in-place
algorithm produced.
"""

from __future__ import annotations

import gc
import tracemalloc
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from pydantic import ValidationError

from creek.config import EmbeddingsConfig
from creek.link import embeddings as embeddings_module
from creek.link.embeddings import EmbeddingLinker
from creek.link.neighbours import NeighbourGraph, cosine_neighbour_graph
from creek.link.vector_matrix import (
    CACHE_ROW_GROUP_ROWS,
    CacheRowMeta,
    EmbeddingMatrix,
    GrowingMatrix,
    cache_table,
    read_cache_meta,
)
from creek.models import Fragment, VoiceClassification, WavelengthClassification
from creek.vault.index import open_index

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from numpy.typing import NDArray

_DIMS = 384
_ROW_BYTES = _DIMS * 4


def _old_graph(
    matrix: NDArray[np.float32], threshold: float, block_rows: int = 512
) -> NeighbourGraph:
    """The pre-#2300 production graph, verbatim: one normalised copy, full rows."""
    unit = matrix.copy()
    norms = np.linalg.norm(unit, axis=1, keepdims=True)
    unit /= np.maximum(norms, 1e-10)
    n = int(unit.shape[0])
    counts = np.zeros(n, dtype=np.int64)
    blocks: list[NDArray[np.int32]] = []
    for start in range(0, n, block_rows):
        stop = min(start + block_rows, n)
        local, columns = np.nonzero(unit[start:stop] @ unit.T >= threshold)
        keep = columns != local + start
        counts[start:stop] = np.bincount(local[keep], minlength=stop - start)
        blocks.append(columns[keep].astype(np.int32))
    indptr = np.zeros(n + 1, dtype=np.int64)
    np.cumsum(counts, out=indptr[1:])
    return NeighbourGraph(indptr=indptr, indices=np.concatenate(blocks))


def _clustered(count: int, dims: int = _DIMS, seed: int = 2300) -> NDArray[np.float32]:
    """Return *count* rows in tight clusters of 25, plus a few zero rows."""
    rng = np.random.default_rng(seed)
    clusters = -(-count // 25)
    centres = rng.standard_normal((clusters, dims))
    members = np.repeat(centres, 25, axis=0)[:count]
    rows = np.asarray(
        members + rng.standard_normal((count, dims)) * 0.4, dtype=np.float32
    )
    rows[::97] = 0.0
    return rows


def _assert_same(produced: NeighbourGraph, expected: NeighbourGraph) -> None:
    assert produced.indptr.tolist() == expected.indptr.tolist()
    assert produced.indices.tolist() == expected.indices.tolist()
    assert produced.indices.dtype == np.int32


def _peak_bytes(call: Callable[[], object]) -> int:
    """Return the traced-heap peak *call* reached above its starting point."""
    gc.collect()
    tracemalloc.start()
    try:
        base, _ = tracemalloc.get_traced_memory()
        call()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak - base


class TestTheGraphIsUnchanged:
    """Tiling changes how much is held at once, never a neighbour."""

    @pytest.mark.parametrize(
        ("count", "block_rows", "block_columns"),
        [
            (1, 1, 1),
            (300, 512, 4096),
            (701, 64, 100),
            (701, 1, 7),
            (1025, 512, 1024),
            (1537, 256, 513),
        ],
    )
    def test_matches_the_in_place_algorithm(
        self, count: int, block_rows: int, block_columns: int
    ) -> None:
        """Same rows, same ascending neighbours, whatever the tile shape."""
        rows = _clustered(count)
        expected = _old_graph(rows, 0.55)

        produced = cosine_neighbour_graph(
            rows, 0.55, block_rows=block_rows, block_columns=block_columns
        )

        _assert_same(produced, expected)

    def test_selected_rows_match_a_gathered_copy(self) -> None:
        """``rows=`` graphs exactly the gathered rows, in the order given."""
        matrix = _clustered(600)
        picks = np.random.default_rng(7).permutation(600)[:410]
        expected = _old_graph(matrix[picks], 0.55)

        produced = cosine_neighbour_graph(
            matrix, 0.55, rows=picks, block_rows=100, block_columns=150
        )

        _assert_same(produced, expected)

    def test_an_empty_selection_has_an_empty_graph(self) -> None:
        """No rows selected, no neighbours."""
        graph = cosine_neighbour_graph(
            _clustered(10), 0.5, rows=np.empty(0, dtype=np.intp)
        )

        assert len(graph) == 0
        assert graph.indices.tolist() == []


class TestTheCallersMatrixIsReadOnly:
    """The stage's one copy of its vectors is never normalised or copied."""

    def test_the_matrix_is_left_untouched(self) -> None:
        """Every value the caller handed over is still there afterwards."""
        rows = _clustered(300)
        before = rows.copy()

        cosine_neighbour_graph(rows, 0.55, block_rows=64, block_columns=90)

        assert np.array_equal(rows, before)

    def test_a_read_only_matrix_is_accepted(self) -> None:
        """A non-writeable array graphs fine: nothing is written to it."""
        rows = _clustered(120)
        expected = _old_graph(rows, 0.55)
        rows.setflags(write=False)

        _assert_same(cosine_neighbour_graph(rows, 0.55), expected)


class TestWorkingMemoryIsBounded:
    """The graph's working memory is its tiles, not a function of ``n``."""

    _SMALL = 1500
    _LARGE = 6000

    def _graph_peak(self, count: int) -> int:
        rows = _clustered(count)
        return _peak_bytes(
            lambda: cosine_neighbour_graph(
                rows, 0.55, block_rows=256, block_columns=1024
            )
        )

    def test_no_copy_of_the_matrix_is_made(self) -> None:
        """The peak at 6,000 rows is far below one copy of the vectors."""
        matrix_bytes = self._LARGE * _ROW_BYTES

        peak = self._graph_peak(self._LARGE)

        assert peak < matrix_bytes / 2, f"{peak / 1e6:.1f} MB"

    def test_the_peak_barely_grows_with_the_corpus(self) -> None:
        """Each extra row costs its neighbours and offsets, not a float32 row."""
        small = self._graph_peak(self._SMALL)
        large = self._graph_peak(self._LARGE)
        slope = (large - small) / (self._LARGE - self._SMALL)

        assert slope < _ROW_BYTES / 4, f"{slope:.0f} B per extra row"


class TestMatrixPositions:
    """An id list becomes row positions without touching a vector."""

    def test_positions_follow_the_keys_order(self) -> None:
        """``positions`` maps each key to its row, in the order asked for."""
        matrix = EmbeddingMatrix(
            ids=("a", "b", "c"),
            matrix=np.asarray([[1, 2], [3, 4], [5, 6]], dtype=np.float32),
        )

        assert matrix.positions(["c", "a"]).tolist() == [2, 0]
        assert matrix.positions([]).tolist() == []

    def test_an_unknown_key_is_refused(self) -> None:
        """A key with no row raises, as a lookup does."""
        matrix = EmbeddingMatrix(ids=("a",), matrix=np.ones((1, 2), dtype=np.float32))

        with pytest.raises(KeyError):
            matrix.positions(["z"])


def _canonical_pairs(
    unit: NDArray[np.float32], threshold: float
) -> list[tuple[int, int, float]]:
    """Every ``i < j`` pair whose canonical cosine reaches *threshold*.

    The canonical cosine is the float64 sum of the float32 unit vectors'
    elementwise products, rounded once to float32: a function of the two
    vectors alone, whatever the BLAS kernel, block shape or CPU.
    """
    wide = unit.astype(np.float64)
    pairs: list[tuple[int, int, float]] = []
    for i in range(int(unit.shape[0])):
        sims = (wide[i + 1 :] * wide[i]).sum(axis=1).astype(np.float32)
        above = np.nonzero(sims >= threshold)[0]
        pairs.extend((i, i + 1 + int(j), float(sims[j])) for j in above)
    return pairs


def _scan(rows: NDArray[np.float32]) -> embeddings_module._ResonanceScan:
    scan = _exact_linker()._prepare_scan(_as_matrix(rows.copy()), None, 2)
    assert scan is not None
    return scan


def _exact_linker() -> EmbeddingLinker:
    return EmbeddingLinker(config=EmbeddingsConfig(similarity_threshold=0.55))


def _as_matrix(rows: NDArray[np.float32]) -> EmbeddingMatrix:
    return EmbeddingMatrix(
        ids=tuple(f"r{i:05d}" for i in range(len(rows))), matrix=rows
    )


class TestTheResonanceScanIsUnchanged:
    """The embeddings stage's scan finds the same pairs whatever its block height.

    A float32 matrix product's rounding depends on the BLAS kernel, which some
    CPUs pick by the product's shape, so a block's raw similarities can move by
    an ulp with its height. Every similarity that could reach the threshold is
    therefore settled canonically, from its two vectors alone.
    """

    @pytest.mark.parametrize("elements", [1, 97 * 1100, 4 * 1024 * 1024])
    @pytest.mark.parametrize("method", ["exact", "topk"])
    def test_the_block_height_never_changes_a_pair(
        self, elements: int, method: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same pairs, same similarities, whatever the block height."""
        rows = _clustered(1100)
        linker = EmbeddingLinker(
            config=EmbeddingsConfig(similarity_threshold=0.55, resonance_method=method)
        )
        expected = linker.find_resonances(_as_matrix(rows.copy()))
        monkeypatch.setattr(embeddings_module, "_RESONANCE_BLOCK_ELEMENTS", elements)

        produced = linker.find_resonances(_as_matrix(rows.copy()))

        assert [r.model_dump() for r in produced] == [r.model_dump() for r in expected]
        assert len(expected) > 1000

    @pytest.mark.parametrize("elements", [1, 4 * 1024 * 1024])
    def test_the_exact_pairs_are_the_canonical_cosines(
        self, elements: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every pair at or above the threshold, each with its canonical cosine."""
        rows = _clustered(1100)
        monkeypatch.setattr(embeddings_module, "_RESONANCE_BLOCK_ELEMENTS", elements)
        scan = _scan(rows)

        produced = list(
            embeddings_module._resonances_exact(scan, embeddings_module._ScanStats())
        )

        assert produced == _canonical_pairs(scan.normalized, 0.55)

    def test_the_topk_similarities_are_the_canonical_cosines(self) -> None:
        """A top-k pick reports the same canonical cosine the exact scan does."""
        rows = _clustered(1100)
        scan = _scan(rows)
        canonical = {
            (i, j): sim for i, j, sim in _canonical_pairs(scan.normalized, 0.55)
        }

        produced = list(
            embeddings_module._resonances_topk(
                scan, embeddings_module._ScanStats(), top_k=5
            )
        )

        assert produced
        assert all(canonical[(i, j)] == sim for i, j, sim in produced)

    def test_a_pair_within_an_ulp_of_the_threshold_is_decided_canonically(self) -> None:
        """The threshold is compared with the canonical cosine, not a block's."""
        rows = _clustered(200)
        scan = _scan(rows)
        i, j, sim = _canonical_pairs(scan.normalized, 0.55)[0]
        beyond_sim = float(np.nextafter(np.float32(sim), np.float32(2)))
        above = [
            (a, b)
            for a, b, _ in embeddings_module._resonances_exact(
                replace(scan, threshold=sim), embeddings_module._ScanStats()
            )
        ]
        beyond = [
            (a, b)
            for a, b, _ in embeddings_module._resonances_exact(
                replace(scan, threshold=beyond_sim), embeddings_module._ScanStats()
            )
        ]

        assert (i, j) in above
        assert (i, j) not in beyond

    def test_block_rows_shrink_as_the_corpus_grows(self) -> None:
        """512 rows while they fit the budget, fewer beyond, never under two."""
        budget = embeddings_module._RESONANCE_BLOCK_ELEMENTS

        assert embeddings_module._resonance_block_rows(1000) == 512
        assert embeddings_module._resonance_block_rows(50_000) == budget // 50_000
        assert embeddings_module._resonance_block_rows(budget * 2) == 2
        assert embeddings_module._resonance_block_rows(0) == 512

    def test_the_count_matches_the_full_row_scan(self) -> None:
        """``count_resonances`` counts exactly the canonical pairs."""
        rows = _clustered(1300)

        unit = _scan(rows).normalized

        count = _exact_linker().count_resonances(_as_matrix(rows.copy()), consume=True)

        assert count == len(_canonical_pairs(unit, 0.55))


class TestTheResonanceScanIsBounded:
    """The scan's working memory is a tile, not a ``512 x n`` block."""

    _SMALL = 1500
    _LARGE = 6000

    @pytest.fixture(autouse=True)
    def _small_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A 2 MB block budget: small beside these corpora, as 16 MB is at 50k."""
        monkeypatch.setattr(embeddings_module, "_RESONANCE_BLOCK_ELEMENTS", 512 * 1024)

    def _scan_peak(self, count: int) -> int:
        matrix = _as_matrix(_clustered(count))
        return _peak_bytes(
            lambda: _exact_linker().count_resonances(matrix, consume=True)
        )

    def test_the_peak_is_far_below_one_copy_of_the_matrix(self) -> None:
        """At 6,000 rows the consumed scan holds well under the vectors' size."""
        peak = self._scan_peak(self._LARGE)

        assert peak < self._LARGE * _ROW_BYTES / 2, f"{peak / 1e6:.1f} MB"

    def test_the_peak_barely_grows_with_the_corpus(self) -> None:
        """Each extra row costs a few ids and offsets, not similarities."""
        small = self._scan_peak(self._SMALL)
        large = self._scan_peak(self._LARGE)
        slope = (large - small) / (self._LARGE - self._SMALL)

        assert slope < _ROW_BYTES / 4, f"{slope:.0f} B per extra row"


_SKELETON_NOTE = """---
type: fragment
id: frag-2300skel{index:04d}
title: Skeleton {index}
created: 2026-01-0{day}T10:00:00+00:00
source:
  platform: journal
privacy_tier: open
frequency:
  primary: F{day}
---
A body the skeleton never keeps.
"""


class TestSkeletonsShareTheirUnreadDefaults:
    """A skeleton's never-read classifications are one shared, frozen value.

    The link stages hold every fragment's skeleton at once, so at 50,000
    fragments a default ``wavelength`` and ``voice`` built per fragment cost
    about 50 MB for values no link stage reads (#2300).
    """

    def _skeletons(self, tmp_path: Path) -> list[Fragment]:
        notes = tmp_path / "vault" / "01-Fragments"
        notes.mkdir(parents=True)
        for index in range(3):
            (notes / f"note-{index}.md").write_text(
                _SKELETON_NOTE.format(index=index, day=index + 1), encoding="utf-8"
            )
        with open_index(tmp_path / "vault") as index:
            index.refresh()
            return [row.as_fragment() for row in index.iter()]

    def test_every_skeleton_holds_the_same_instances(self, tmp_path: Path) -> None:
        """One wavelength and one voice object across every skeleton."""
        skeletons = self._skeletons(tmp_path)

        assert len(skeletons) == 3
        assert len({id(s.wavelength) for s in skeletons}) == 1
        assert len({id(s.voice) for s in skeletons}) == 1

    def test_the_shared_values_are_the_defaults(self, tmp_path: Path) -> None:
        """They read exactly as a fragment's own defaults do."""
        skeleton = self._skeletons(tmp_path)[0]

        assert (
            skeleton.wavelength.model_dump() == WavelengthClassification().model_dump()
        )
        assert skeleton.voice.model_dump() == VoiceClassification().model_dump()

    def test_the_shared_values_cannot_be_changed(self, tmp_path: Path) -> None:
        """A write to one would reach every skeleton, so it is refused."""
        skeleton = self._skeletons(tmp_path)[0]

        with pytest.raises(ValidationError):
            skeleton.wavelength.descriptor = "changed"
        with pytest.raises(ValidationError):
            skeleton.voice.confidence = None


class TestCacheRowMetaIsCompact:
    """One cache row's metadata is a slotted record, not a dict-backed one."""

    def test_a_row_has_no_instance_dict(self) -> None:
        """Slots: 50,000 rows do not each carry a ``__dict__``."""
        meta = CacheRowMeta(
            fragment_id="f",
            content_hash="h",
            model_name="m",
            computed_at=datetime(2026, 12, 3, tzinfo=UTC),
            route="local",
        )

        assert not hasattr(meta, "__dict__")


class TestCacheMetadataIsStreamed:
    """The cache's metadata columns are read a row group at a time."""

    _ROWS = 6000

    def _cache(self, tmp_path: Path) -> Path:
        import pyarrow.parquet as pq

        metas = [
            CacheRowMeta(
                fragment_id=f"frag-2300meta{index:05d}",
                content_hash=f"{index:064x}",
                model_name="m",
                computed_at=datetime(2026, 12, 3, tzinfo=UTC),
                route="local",
                dimensions=4,
                similarity_threshold=0.5,
            )
            for index in range(self._ROWS)
        ]
        path = tmp_path / "embeddings.parquet"
        pq.write_table(
            cache_table(metas, np.ones((self._ROWS, 4), dtype=np.float32)),
            path,
            row_group_size=CACHE_ROW_GROUP_ROWS,
        )
        return path

    def test_every_row_is_read_in_file_order(self, tmp_path: Path) -> None:
        """Streaming changes nothing about what is read."""
        rows = list(read_cache_meta(self._cache(tmp_path)))

        assert len(rows) == self._ROWS
        assert rows[0]["fragment_id"] == "frag-2300meta00000"
        assert rows[-1]["fragment_id"] == f"frag-2300meta{self._ROWS - 1:05d}"
        assert "embedding" not in rows[0]

    def test_reading_never_holds_every_row_at_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rows come one row group at a time; the columns are never read whole.

        Asserted on the reader's calls rather than a traced-heap peak: under
        pytest, an import resolved mid-walk can run the assertion-rewrite hook,
        whose allocations land in the same window and swamp a 0.7 MB peak.
        """
        import pyarrow.parquet as pq

        path = self._cache(tmp_path)
        sizes: list[int] = []
        real: Callable[..., Iterator[Any]] = pq.ParquetFile.iter_batches

        def spy(parquet: object, **kwargs: object) -> Iterator[Any]:
            for batch in real(parquet, **kwargs):
                sizes.append(len(batch))
                yield batch

        def refuse(*_args: object, **_kwargs: object) -> None:
            msg = "the metadata columns were read whole"
            raise AssertionError(msg)

        monkeypatch.setattr(pq.ParquetFile, "iter_batches", spy)
        monkeypatch.setattr(pq.ParquetFile, "read", refuse)

        reader = read_cache_meta(path)
        first = next(reader)

        assert first["fragment_id"] == "frag-2300meta00000"
        assert sizes == [CACHE_ROW_GROUP_ROWS]
        assert sum(1 for _ in reader) == self._ROWS - 1
        assert max(sizes) == CACHE_ROW_GROUP_ROWS


class _RecordingPool:
    """Stands in for pyarrow's default pool and counts give-backs."""

    def __init__(self) -> None:
        self.released = 0

    def release_unused(self) -> None:
        self.released += 1


class TestArrowGivesItsBuffersBack:
    """Arrow's pool hands freed pages back to the OS after each cache read and write.

    Its allocator keeps freed pages for reuse, so the decode buffers of a
    50,000-row read and the encode buffers of the fold stayed resident
    through the clustering that follows: about 40 and 70 MB (#2300).
    """

    def _pool(self, monkeypatch: pytest.MonkeyPatch) -> _RecordingPool:
        import pyarrow as pa

        pool = _RecordingPool()
        monkeypatch.setattr(pa, "default_memory_pool", lambda: pool)
        return pool

    def _metas(self, count: int) -> list[CacheRowMeta]:
        return [
            CacheRowMeta(
                fragment_id=f"frag-2300pool{index:04d}",
                content_hash="h",
                model_name="m",
                computed_at=datetime(2026, 12, 3, tzinfo=UTC),
                route="local",
            )
            for index in range(count)
        ]

    def test_after_the_cache_is_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A save releases once its file is on disk."""
        linker = EmbeddingLinker(config=EmbeddingsConfig())
        pool = self._pool(monkeypatch)

        linker.save_cache_matrix(
            self._metas(3), np.ones((3, 4), dtype=np.float32), tmp_path / "c.parquet"
        )

        assert pool.released == 1

    def test_after_the_cache_is_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A streamed read releases once its rows are in the matrix."""
        linker = EmbeddingLinker(config=EmbeddingsConfig())
        path = tmp_path / "c.parquet"
        linker.save_cache_matrix(
            self._metas(3), np.ones((3, 4), dtype=np.float32), path
        )
        pool = self._pool(monkeypatch)
        store = GrowingMatrix(3)

        linker.load_cache_into(path, store)

        assert pool.released == 1
