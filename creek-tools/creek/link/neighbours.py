"""Vectorised cosine-neighbour discovery for density clustering (issue #790).

Eddy DBSCAN (:mod:`creek.link.eddies`) and paradox candidate generation
(:mod:`creek.generate.paradox`) both need, for every fragment, the other
fragments whose embedding cosine similarity clears a threshold. A pure-Python
double loop makes that O(N²) in interpreted code, which does not finish on a
~35k-fragment vault. This module mirrors the blocked-numpy approach used by
:func:`creek.link.embeddings._resonances_topk`: cosine similarities are
computed one tile at a time (``rows @ columns.T`` over L2-normalised rows) so
peak memory is a tile rather than the full ``N x N`` product. The neighbour
sets returned are identical (up to float32 rounding at the exact threshold) to
the exhaustive pairwise computation. :func:`cosine_neighbour_graph` returns
them as one compact ``int32`` sparse graph (#2189), reading the caller's
matrix without copying or modifying it and normalising each tile's rows as it
goes, so its working memory is the tile, not the corpus (#2300).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from creek.link.vector_matrix import clamped_row_norms

if TYPE_CHECKING:
    from collections.abc import Sequence

    import numpy as np
    from numpy.typing import NDArray

    from creek._pacing import CpuPacer

NEIGHBOUR_BLOCK_ROWS: Final[int] = 1024
"""Row-block height of one similarity tile.

Each row block re-normalises the column rows it is compared against, so a
taller block makes fewer such passes: at 50,000 rows a 1,024-row block costs
what the pre-#2300 single normalised copy cost in CPU, where 512 rows cost a
quarter more.
"""

NEIGHBOUR_BLOCK_COLUMNS: Final[int] = 4096
"""Column-block width of one similarity tile (#2300).

A tile is ``block_rows x block_columns`` similarities, so the graph's working
memory is bounded by the tile, not by the corpus: at the defaults 16 MB of
float32 plus its 4 MB mask and 20 MB of normalised rows, where a full
``512 x n`` row block was 100 MB of float32 at 50,000 rows, beside a second
full copy of the vectors.
"""


@dataclass(frozen=True)
class _Rows:
    """The rows one graph is built over, read from the caller's matrix.

    Each block of rows is gathered and L2-normalised on demand into a fresh
    array, so the caller's matrix is neither copied whole nor modified
    (#2300). The values are exactly those an in-place ``matrix /= norms``
    would hold: the norms are computed row by row, as one whole-matrix
    ``np.linalg.norm(..., axis=1)`` computes them, and each row is divided
    by the same clamped float32 norm.

    Attributes:
        matrix: The caller's ``(m, d)`` float32 vectors, read only.
        index: The matrix rows the graph's rows are, in graph order, or
            ``None`` for every row in matrix order.
        divisors: Each graph row's clamped norm, ``(n, 1)`` float32.
    """

    matrix: NDArray[np.float32]
    index: NDArray[np.intp] | None
    divisors: NDArray[np.float32]

    @classmethod
    def over(cls, matrix: NDArray[np.float32], index: NDArray[np.intp] | None) -> _Rows:
        """Return the rows of *matrix* that *index* selects, with their norms.

        Args:
            matrix: The caller's vectors.
            index: Selected rows, or ``None`` for all of them.

        Returns:
            The selection, its norms computed a block at a time.
        """
        return cls(
            matrix=matrix, index=index, divisors=clamped_row_norms(matrix, index)
        )

    @property
    def count(self) -> int:
        """Return how many rows the graph has."""
        if self.index is None:
            return int(self.matrix.shape[0])
        return int(self.index.shape[0])

    def raw(self, start: int, stop: int) -> NDArray[np.float32]:
        """Return graph rows ``start:stop`` as stored: a view or a gather."""
        if self.index is None:
            return self.matrix[start:stop]
        gathered: NDArray[np.float32] = self.matrix[self.index[start:stop]]
        return gathered

    def unit(self, start: int, stop: int) -> NDArray[np.float32]:
        """Return graph rows ``start:stop`` L2-normalised, as a fresh array."""
        normalised: NDArray[np.float32] = (
            self.raw(start, stop) / self.divisors[start:stop]
        )
        return normalised


@dataclass(frozen=True)
class NeighbourGraph:
    """Every row's neighbours, packed as one compressed sparse row (#2189).

    One ``int32`` per neighbour instead of a Python ``list[int]`` per row
    (an 8-byte pointer plus a 28-byte int object per neighbour), so the
    graph costs ``4 x edges`` bytes plus one offset per row.

    Attributes:
        indptr: ``n + 1`` offsets; row ``i``'s neighbours are
            ``indices[indptr[i]:indptr[i + 1]]``.
        indices: Every row's ascending neighbour indices, concatenated.
    """

    indptr: NDArray[np.int64]
    indices: NDArray[np.int32]

    def __len__(self) -> int:
        """Return the number of rows."""
        return int(self.indptr.shape[0]) - 1

    def row(self, index: int) -> NDArray[np.int32]:
        """Return row *index*'s ascending neighbour indices, uncopied."""
        return self.indices[self.indptr[index] : self.indptr[index + 1]]

    def degrees(self) -> NDArray[np.int64]:
        """Return every row's neighbour count."""
        import numpy as np  # lazy: numpy lives in the [embeddings] extra

        return np.diff(self.indptr)


@dataclass(frozen=True)
class _Tiling:
    """The tile shape and threshold of one graph build.

    Attributes:
        threshold: Minimum cosine similarity for a neighbour.
        block_rows: Rows per tile.
        block_columns: Columns per tile.
    """

    threshold: float
    block_rows: int
    block_columns: int


def _row_block_hits(
    rows: _Rows, start: int, stop: int, tiling: _Tiling
) -> tuple[NDArray[np.int64], NDArray[np.int32]]:
    """Return one row block's neighbour counts and ascending neighbours.

    The block is compared against every row one column tile at a time; the
    hits are then ordered by row, stably, so each row's columns stay in the
    ascending order the tiles produced them in.

    Args:
        rows: The graph's rows.
        start: First row of the block.
        stop: One past its last row.
        tiling: The tile shape.

    Returns:
        Each block row's neighbour count, and the block's neighbours, row
        after row.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    block = rows.unit(start, stop)
    locals_: list[NDArray[np.intp]] = []
    columns: list[NDArray[np.intp]] = []
    for first in range(0, rows.count, tiling.block_columns):
        last = min(first + tiling.block_columns, rows.count)
        local, column = np.nonzero(block @ rows.unit(first, last).T >= tiling.threshold)
        locals_.append(local)
        columns.append(column + first)
    local = np.concatenate(locals_)
    column = np.concatenate(columns)
    keep = column != local + start
    local, column = local[keep], column[keep]
    order = np.argsort(local, kind="stable")
    counts = np.bincount(local, minlength=stop - start)
    return counts, column[order].astype(np.int32)


def cosine_neighbour_graph(
    matrix: NDArray[np.float32],
    threshold: float,
    *,
    rows: NDArray[np.intp] | None = None,
    block_rows: int = NEIGHBOUR_BLOCK_ROWS,
    block_columns: int = NEIGHBOUR_BLOCK_COLUMNS,
    pacer: CpuPacer | None = None,
) -> NeighbourGraph:
    """Return the cosine-neighbour graph of *matrix*'s rows.

    Row ``i``'s neighbours are the ascending indices ``j != i`` with cosine
    similarity ``>= threshold`` — exactly :func:`cosine_neighbours`. The
    matrix is only read (#2300): each tile normalises the rows it needs
    into a fresh array, so the memory that grows with ``n`` is the norms
    and the graph itself, and the stage keeps one copy of its vectors.

    Args:
        matrix: ``(m, d)`` float32 vectors; never modified.
        threshold: Minimum cosine similarity for a neighbour to qualify.
        rows: The matrix rows to graph, in the graph's row order, or
            ``None`` for every row. Graph index ``i`` is ``rows[i]``.
        block_rows: Rows per similarity tile (positive).
        block_columns: Columns per similarity tile (positive).
        pacer: Consulted after every row block, to hold a managed vault's
            link job to its CPU duty cycle (#2192), or ``None``.

    Returns:
        The neighbour graph, one row per selected row.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    selected = _Rows.over(matrix, rows)
    n = selected.count
    tiling = _Tiling(
        threshold=threshold, block_rows=block_rows, block_columns=block_columns
    )
    counts = np.zeros(n, dtype=np.int64)
    blocks: list[NDArray[np.int32]] = [np.empty(0, dtype=np.int32)]
    for start in range(0, n, block_rows):
        stop = min(start + block_rows, n)
        counts[start:stop], hits = _row_block_hits(selected, start, stop, tiling)
        blocks.append(hits)
        if pacer is not None:
            pacer.pace()
    indptr = np.zeros(n + 1, dtype=np.int64)
    np.cumsum(counts, out=indptr[1:])
    return NeighbourGraph(indptr=indptr, indices=np.concatenate(blocks))


def cosine_neighbours(
    vectors: Sequence[Sequence[float]] | NDArray[np.float32],
    threshold: float,
    *,
    block_rows: int = NEIGHBOUR_BLOCK_ROWS,
) -> list[list[int]]:
    """Return, per row, the ascending indices with cosine similarity >= *threshold*.

    Each row's own index is excluded (self-similarity is ``1.0``). Similarities
    are computed one tile at a time by :func:`cosine_neighbour_graph`, so peak
    memory is a tile rather than the full ``n x n`` matrix.
    The result is symmetric: ``j in out[i]`` iff ``i in out[j]``. The caller's
    *vectors* are never modified.

    Args:
        vectors: Row-major embedding vectors (all of equal length), as lists
            or as one array.
        threshold: Minimum cosine similarity for a neighbour to qualify.
        block_rows: Number of rows per similarity block (positive).

    Returns:
        A list of length ``len(vectors)``; entry ``i`` is the ascending list of
        neighbour indices ``j != i`` with ``cosine(i, j) >= threshold``.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    graph = cosine_neighbour_graph(
        np.asarray(vectors, dtype=np.float32), threshold, block_rows=block_rows
    )
    return [graph.row(i).tolist() for i in range(len(graph))]
