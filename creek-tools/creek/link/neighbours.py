"""Vectorised cosine-neighbour discovery for density clustering (issue #790).

Eddy DBSCAN (:mod:`creek.link.eddies`) and paradox candidate generation
(:mod:`creek.generate.paradox`) both need, for every fragment, the other
fragments whose embedding cosine similarity clears a threshold. A pure-Python
double loop makes that O(N²) in interpreted code, which does not finish on a
~35k-fragment vault. This module mirrors the blocked-numpy approach used by
:func:`creek.link.embeddings._resonances_topk`: it L2-normalises
the embedding matrix once, then computes cosine similarities one row-block at a
time (``block @ matrix.T``) so peak memory is ``block_rows x N`` rather than the
full ``N x N`` product. The neighbour sets returned are identical (up to
float32 rounding at the exact threshold) to the exhaustive pairwise computation.
:func:`cosine_neighbour_graph` returns them as one compact ``int32`` sparse
graph, normalising a matrix the caller hands over in place (#2189).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Sequence

    import numpy as np
    from numpy.typing import NDArray

    from creek._pacing import CpuPacer

NEIGHBOUR_BLOCK_ROWS: Final[int] = 512
"""Row-block height for the blocked similarity matmul (peak mem = block x N)."""


def _normalise_in_place(matrix: NDArray[np.float32]) -> NDArray[np.float32]:
    """L2-normalise *matrix* row-wise in place, clamping zero norms.

    In place so the stage holds one copy of its vectors, not two (#2189);
    the values are exactly those ``matrix / norms`` would produce.

    Args:
        matrix: A ``(n, d)`` float32 embedding matrix the caller owns.

    Returns:
        *matrix* itself, normalised. Zero-norm rows become near-zero vectors
        (the divisor is clamped to ``1e-10``) so their cosine similarity to
        anything is ``0.0`` — matching the pure-Python zero-norm convention.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    matrix /= np.maximum(norms, 1e-10)
    return matrix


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


def cosine_neighbour_graph(
    matrix: NDArray[np.float32],
    threshold: float,
    *,
    block_rows: int = NEIGHBOUR_BLOCK_ROWS,
    pacer: CpuPacer | None = None,
) -> NeighbourGraph:
    """Return the cosine-neighbour graph of *matrix*'s rows.

    Row ``i``'s neighbours are the ascending indices ``j != i`` with cosine
    similarity ``>= threshold`` — exactly :func:`cosine_neighbours`. The
    matrix is normalised **in place**, so the caller hands over a copy it
    owns; similarities are computed one ``block_rows``-tall block at a time,
    so the only other memory that grows with ``n`` is ``block_rows x n``
    and the graph itself.

    Args:
        matrix: ``(n, d)`` float32 vectors, consumed by this call.
        threshold: Minimum cosine similarity for a neighbour to qualify.
        block_rows: Number of rows per similarity block (positive).
        pacer: Consulted after every block, to hold a managed vault's link
            job to its CPU duty cycle (#2192), or ``None``.

    Returns:
        The neighbour graph, one row per matrix row.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    n = int(matrix.shape[0])
    if n == 0:
        return NeighbourGraph(
            indptr=np.zeros(1, dtype=np.int64), indices=np.empty(0, dtype=np.int32)
        )
    unit = _normalise_in_place(matrix)
    counts = np.zeros(n, dtype=np.int64)
    blocks: list[NDArray[np.int32]] = []
    for start in range(0, n, block_rows):
        stop = min(start + block_rows, n)
        local, columns = np.nonzero(unit[start:stop] @ unit.T >= threshold)
        keep = columns != local + start
        counts[start:stop] = np.bincount(local[keep], minlength=stop - start)
        blocks.append(columns[keep].astype(np.int32))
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
    are computed one ``block_rows``-tall block at a time (``block @ matrix.T``)
    so peak memory is ``block_rows x n`` rather than the full ``n x n`` matrix.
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
        np.array(vectors, dtype=np.float32), threshold, block_rows=block_rows
    )
    return [graph.row(i).tolist() for i in range(len(graph))]
