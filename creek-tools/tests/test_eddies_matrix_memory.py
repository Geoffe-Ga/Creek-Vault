"""The eddies stage clusters straight from the float32 matrix (#2189).

Before this, :meth:`EddyDetector._dbscan` read every vector out of the
:class:`~creek.link.vector_matrix.EmbeddingMatrix` the link pass hands it as a
fresh Python ``list[float]`` (about 32 bytes per float against 4), stacked
those lists into a new array and normalised that into a third copy, then kept
one Python ``list[int]`` of neighbours per fragment. On a 13,000-fragment
vault at 1,024 dimensions the stage peaked at 1,065 MB, past a managed
vault's 1 GB Machine.

The memory tests measure the slope of the stage's traced-heap peak between
two corpus sizes, so fixed costs cancel and only what grows with the corpus
is left, and hold it to a few float32 rows per fragment. The equivalence
tests pin that clustering is unchanged: the same clusters, the same member
order, from the matrix and from a plain dict of lists alike.
"""

from __future__ import annotations

import gc
import tracemalloc
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import numpy as np

from creek.link.eddies import EddyDetector
from creek.link.neighbours import cosine_neighbour_graph, cosine_neighbours
from creek.link.vector_matrix import EmbeddingMatrix, stack_rows
from creek.models import Fragment, FragmentSource, SourcePlatform

if TYPE_CHECKING:
    from collections.abc import Callable

    from numpy.typing import NDArray

_DIMS = 384
_ROW_BYTES = _DIMS * 4
"""One float32 row: the floor any per-vector representation can reach."""

_PER_CLUSTER = 25
_EPS = 0.3
_MIN_SAMPLES = 5


def _clustered(count: int, seed: int = 2189) -> NDArray[np.float32]:
    """Return *count* rows in tight clusters of ``_PER_CLUSTER`` members.

    Cluster centres are random unit vectors (near-orthogonal at 384
    dimensions); members sit within cosine ~0.87 of each other, well inside
    the default ``eps``, so every fragment has ``_PER_CLUSTER - 1``
    neighbours whatever the corpus size.
    """
    rng = np.random.default_rng(seed)
    clusters = -(-count // _PER_CLUSTER)
    centres = rng.standard_normal((clusters, _DIMS))
    centres /= np.linalg.norm(centres, axis=1, keepdims=True)
    members = np.repeat(centres, _PER_CLUSTER, axis=0)[:count]
    noise = rng.standard_normal((count, _DIMS)) * 0.02
    return np.asarray(members + noise, dtype=np.float32)


def _fragments(count: int) -> list[Fragment]:
    base = datetime(2024, 1, 1)
    return [
        Fragment(
            id=f"frag-2189eddy{index:05d}",
            title=f"Eddy fragment {index}",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            created=base + timedelta(hours=(index * 7919) % count),
        )
        for index in range(count)
    ]


def _matrix(fragments: list[Fragment], rows: NDArray[np.float32]) -> EmbeddingMatrix:
    return EmbeddingMatrix(ids=tuple(f.id for f in fragments), matrix=rows)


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


def _stage_peak(count: int) -> int:
    fragments = _fragments(count)
    detector = EddyDetector(_matrix(fragments, _clustered(count)))
    return _peak_bytes(lambda: detector.detect_eddies(fragments))


class TestStageMemoryIsBoundedPerFragment:
    """Each extra fragment costs the stage a few float32 rows, not boxed lists.

    Measured slopes at 384 dimensions with 24 neighbours per fragment: the
    list representation ~13 rows per fragment; the matrix path ~3. Six rows
    sits between, with margin either way. The slope includes the similarity
    block, which is ``block_rows x n`` and so grows with the corpus here.
    """

    _SMALL = 300
    _LARGE = 1200
    _BOUND = 6 * _ROW_BYTES

    def test_detecting_eddies_from_the_matrix(self) -> None:
        """The whole stage, from the matrix the link pass hands over."""
        small = _stage_peak(self._SMALL)
        large = _stage_peak(self._LARGE)
        slope = (large - small) / (self._LARGE - self._SMALL)

        assert slope <= self._BOUND, f"{slope / 1e3:.1f} KB per extra fragment"


class _NoBoxing(EmbeddingMatrix):
    """A matrix whose single-vector lookup is a test failure."""

    def __getitem__(self, key: str) -> list[float]:
        msg = f"DBSCAN boxed {key}'s row into a Python list"
        raise AssertionError(msg)


class TestNoRowIsBoxed:
    """DBSCAN reads the rows it clusters as one float32 block."""

    def test_dbscan_never_builds_a_per_fragment_list(self) -> None:
        """No row of the matrix becomes a Python ``list[float]``."""
        fragments = _fragments(60)
        rows = _clustered(60)
        detector = EddyDetector(
            _NoBoxing(ids=tuple(f.id for f in fragments), matrix=rows)
        )

        clusters = detector._dbscan([f.id for f in fragments])

        assert sorted(len(c) for c in clusters) == [10, 25, 25]

    def test_stacking_leaves_the_callers_matrix_untouched(self) -> None:
        """The stage normalises its own gathered copy, never the shared matrix."""
        fragments = _fragments(40)
        rows = _clustered(40)
        before = rows.copy()

        EddyDetector(_matrix(fragments, rows))._dbscan([f.id for f in fragments])

        assert np.array_equal(rows, before)


def _old_dbscan(
    ids: list[str], vectors: dict[str, list[float]], eps: float, min_samples: int
) -> list[list[str]]:
    """The pre-#2189 production DBSCAN, verbatim in its traversal order."""
    neighbours = cosine_neighbours([vectors[fid] for fid in ids], 1.0 - eps)
    unvisited, noise = -1, -2
    labels = [unvisited] * len(ids)
    cluster_id = 0
    for i in range(len(ids)):
        if labels[i] != unvisited:
            continue
        if len(neighbours[i]) + 1 < min_samples:
            labels[i] = noise
            continue
        labels[i] = cluster_id
        queue = neighbours[i].copy()
        while queue:
            current = queue.pop()
            if labels[current] == noise:
                labels[current] = cluster_id
                continue
            if labels[current] != unvisited:
                continue
            labels[current] = cluster_id
            if len(neighbours[current]) + 1 >= min_samples:
                queue.extend(neighbours[current])
        cluster_id += 1
    buckets: dict[int, list[str]] = {}
    for index, label in enumerate(labels):
        if label >= 0:
            buckets.setdefault(label, []).append(ids[index])
    return [buckets[label] for label in sorted(buckets)]


def _loose_corpus(count: int) -> tuple[list[Fragment], NDArray[np.float32]]:
    """Overlapping, noisy clusters: core, border and noise points all occur."""
    rng = np.random.default_rng(90)
    centres = rng.standard_normal((15, 24))
    picks = rng.integers(0, 15, size=count)
    rows = centres[picks] + rng.standard_normal((count, 24)) * 0.8
    return _fragments(count), np.asarray(rows, dtype=np.float32)


class TestClusteringIsUnchanged:
    """Same clusters, same member order, from either representation."""

    def test_dbscan_matches_the_old_traversal_exactly(self) -> None:
        """Border points land in the same cluster the old LIFO walk gave them."""
        fragments, rows = _loose_corpus(400)
        ids = [f.id for f in fragments]
        as_lists = {
            fid: [float(x) for x in row] for fid, row in zip(ids, rows, strict=True)
        }
        expected = _old_dbscan(ids, as_lists, _EPS, _MIN_SAMPLES)

        produced = EddyDetector(_matrix(fragments, rows), eps=_EPS)._dbscan(ids)

        assert len(expected) > 3
        assert sum(map(len, expected)) < len(ids)  # some noise was dropped
        assert produced == expected

    def test_detect_eddies_is_identical_from_a_dict_and_from_the_matrix(
        self,
    ) -> None:
        """A caller passing a plain mapping gets exactly what the matrix gives."""
        fragments, rows = _loose_corpus(300)
        as_lists = {
            f.id: [float(x) for x in row]
            for f, row in zip(fragments, rows, strict=True)
        }

        from_dict = EddyDetector(as_lists)
        from_matrix = EddyDetector(_matrix(fragments, rows))
        dict_eddies = from_dict.detect_eddies(fragments)
        matrix_eddies = from_matrix.detect_eddies(fragments)

        assert [e.model_dump() for e in matrix_eddies] == [
            e.model_dump() for e in dict_eddies
        ]
        assert from_matrix.eddy_members == from_dict.eddy_members


class TestNeighbourGraph:
    """The compact neighbour graph holds exactly the old neighbour lists."""

    def test_the_graph_rows_equal_the_list_api(self) -> None:
        """Row ``i`` of the graph is ``cosine_neighbours(...)[i]``."""
        _, rows = _loose_corpus(150)
        expected = cosine_neighbours(rows.tolist(), 0.6, block_rows=7)

        graph = cosine_neighbour_graph(rows.copy(), 0.6, block_rows=7)

        assert len(graph) == 150
        assert [graph.row(i).tolist() for i in range(150)] == expected
        assert graph.degrees().tolist() == [len(r) for r in expected]
        assert graph.indices.dtype == np.int32

    def test_an_empty_matrix_has_an_empty_graph(self) -> None:
        """No rows, no neighbours — and no shape error on a 1-D empty stack."""
        graph = cosine_neighbour_graph(np.empty((0,), dtype=np.float32), 0.5)

        assert len(graph) == 0
        assert graph.degrees().tolist() == []

    def test_the_list_api_accepts_an_array_without_mutating_it(self) -> None:
        """``cosine_neighbours`` copies before normalising in place."""
        rows = np.asarray([[3.0, 4.0], [6.0, 8.0], [0.0, 1.0]], dtype=np.float32)
        before = rows.copy()

        assert cosine_neighbours(rows, 0.9) == [[1], [0], []]
        assert np.array_equal(rows, before)


class TestStackRows:
    """Rows come out as one float32 block, in the order asked for."""

    def test_from_a_matrix(self) -> None:
        """The gathered block is a copy, in *ids* order."""
        matrix = EmbeddingMatrix(
            ids=("a", "b", "c"),
            matrix=np.asarray([[1, 2], [3, 4], [5, 6]], dtype=np.float32),
        )

        block = stack_rows(matrix, ["c", "a"])

        assert block.tolist() == [[5.0, 6.0], [1.0, 2.0]]
        assert not np.shares_memory(block, matrix.matrix)

    def test_from_a_dict(self) -> None:
        """A plain mapping stacks to the same float32 values."""
        block = stack_rows({"a": [1.0, 2.0], "b": [3.0, 4.0]}, ["b", "a"])

        assert block.dtype == np.float32
        assert block.tolist() == [[3.0, 4.0], [1.0, 2.0]]
