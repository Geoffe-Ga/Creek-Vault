"""Embedding vectors as one contiguous float32 matrix with an id index (#2179).

The bulk link pass used to hold every vector as a Python ``list[float]``:
24 bytes per boxed float plus an 8-byte pointer, so a 1024-dimensional vector
cost ~32 KB where its float32 row costs 4 KB, and the pass held several such
copies at once — the loaded cache, the new vectors, the cache rows rebuilt for
every checkpoint write, the merged map. Measured on the managed-vault image
the pass's peak RSS grew ~70 KB per fragment at 1024 dimensions, which puts a
13k-fragment vault past its 1 GB Machine (incident 2026-11-29).

Here a pass's vectors live in **one** preallocated float32 matrix, read from
and written to the parquet cache column-wise, so the memory a pass holds is
``rows x dimensions x 4`` bytes — the resonance scan normalises that same
matrix in place once the cache is written, and the cache is streamed into
and out of it in bounded row groups. The
on-disk schema is byte-for-byte the one :meth:`EmbeddingLinker.save_cache`
writes — ``embedding`` stays ``list<float32>`` — so an existing cache, and a
cache checkpointed part-way by #2173, loads unchanged in both directions.

:class:`EmbeddingMatrix` is a ``Mapping[str, list[float]]`` so the consumers
that read single vectors (the thread detector, the eddy detector's temporal
filter) keep their exact float64 arithmetic: a lookup returns that row as a
fresh ``list[float]``, allocated per lookup and dropped by the caller, never
retained. Eddy clustering takes its rows as one block through
:func:`stack_rows` instead (#2189).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime  # noqa: TC003  # no issue: runtime dataclass field
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    import numpy as np
    from numpy.typing import NDArray

_EMBEDDING_COLUMN: Final[str] = "embedding"
_RAGGED: Final[str] = "embedding cache rows have unequal vector lengths"
_NULL_VECTOR: Final[str] = "embedding cache has a row with no vector"


def _empty(dimensions: int = 0) -> NDArray[np.float32]:
    """Return a zero-row float32 matrix of *dimensions* columns."""
    import numpy as np  # lazy: numpy lives in the [embeddings-cache] extra

    return np.empty((0, dimensions), dtype=np.float32)


@dataclass(frozen=True, eq=False)
class EmbeddingMatrix(Mapping[str, list[float]]):
    """Fragment vectors stored as the rows of one float32 matrix.

    Attributes:
        ids: Fragment IDs, in row order. Iteration follows this order.
        matrix: ``(len(ids), dimensions)`` float32 array; row ``i`` is
            ``ids[i]``'s vector.
    """

    ids: tuple[str, ...]
    matrix: NDArray[np.float32]
    _index: dict[str, int] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Index the ids and check the matrix has one row per id.

        Raises:
            ValueError: When the row count and the id count differ.
        """
        if self.matrix.shape[0] != len(self.ids):
            msg = f"{self.matrix.shape[0]} row(s) for {len(self.ids)} id(s)"
            raise ValueError(msg)
        object.__setattr__(self, "_index", {fid: i for i, fid in enumerate(self.ids)})

    @classmethod
    def empty(cls) -> EmbeddingMatrix:
        """Return a matrix holding no vectors."""
        return cls(ids=(), matrix=_empty())

    def __getitem__(self, key: str) -> list[float]:
        """Return *key*'s vector as a fresh ``list[float]``.

        Raises:
            KeyError: When *key* has no row.
        """
        vector: list[float] = self.matrix[self._index[key]].tolist()
        return vector

    def rows(self, keys: Sequence[str]) -> NDArray[np.float32]:
        """Return *keys*' rows as one fresh ``(len(keys), d)`` float32 array.

        One gather, no per-row ``list[float]`` (#2189): the copy is the
        caller's to normalise in place.

        Raises:
            KeyError: When a key has no row.
        """
        import numpy as np  # lazy: numpy lives in the [embeddings-cache] extra

        index = np.fromiter(
            (self._index[key] for key in keys), dtype=np.intp, count=len(keys)
        )
        gathered: NDArray[np.float32] = self.matrix[index]
        return gathered

    def __iter__(self) -> Iterator[str]:
        """Iterate over the ids in row order."""
        return iter(self.ids)

    def __len__(self) -> int:
        """Return the number of vectors."""
        return len(self.ids)

    def __contains__(self, key: object) -> bool:
        """Return whether *key* has a row, without building its vector."""
        return key in self._index


def stack_rows(
    vectors: Mapping[str, list[float]], keys: Sequence[str]
) -> NDArray[np.float32]:
    """Return *keys*' vectors as one fresh float32 matrix, in *keys* order.

    An :class:`EmbeddingMatrix` gathers its rows directly; any other mapping
    (a caller's plain dict of lists) is stacked from its lists. Either way
    the result is a copy the caller owns and may modify.

    Args:
        vectors: Fragment ID to vector.
        keys: The IDs to stack; every one must be in *vectors*.

    Returns:
        A ``(len(keys), d)`` float32 array.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings-cache] extra

    if isinstance(vectors, EmbeddingMatrix):
        return vectors.rows(keys)
    return np.array([vectors[key] for key in keys], dtype=np.float32)


@dataclass(frozen=True, eq=False)
class CachedVectors:
    """A loaded cache's vectors and each row's freshness key (#2190).

    What the grounding path keeps for the life of a process: one float32
    matrix plus a fragment ID to ``content_hash`` table, in place of a
    :class:`~creek.link.embeddings.CachedEmbedding` holding a Python
    ``list[float]`` per row. Only rows of the reader's own vector space are
    loaded, so the hash is the one fact left to check per lookup.

    Attributes:
        vectors: The admitted rows' vectors.
        content_hashes: Fragment ID to the hash of the text its row embeds.
    """

    vectors: EmbeddingMatrix
    content_hashes: Mapping[str, str]

    @classmethod
    def empty(cls) -> CachedVectors:
        """Return a cache holding no rows."""
        return cls(vectors=EmbeddingMatrix.empty(), content_hashes={})

    def __len__(self) -> int:
        """Return the number of cached rows."""
        return len(self.vectors)

    def __contains__(self, fragment_id: object) -> bool:
        """Return whether *fragment_id* has a cached row, fresh or not."""
        return fragment_id in self.content_hashes

    def fresh_vector(self, fragment_id: str, content_hash: str) -> list[float] | None:
        """Return *fragment_id*'s vector when its row embeds *content_hash*.

        Args:
            fragment_id: The fragment whose vector is wanted.
            content_hash: The hash of the fragment's current embedding text.

        Returns:
            The row as a fresh ``list[float]`` — the same floats the list
            reader held — or ``None`` on a miss or a stale row.
        """
        if self.content_hashes.get(fragment_id) != content_hash:
            return None
        return self.vectors[fragment_id]


@dataclass(frozen=True)
class CacheRowMeta:
    """Everything one cache row records except its vector.

    The same facts :class:`~creek.link.embeddings.CachedEmbedding` carries,
    with the vector held in a matrix row instead.

    Attributes:
        fragment_id: Stable ID of the embedded fragment.
        content_hash: SHA-256 of the embedded text.
        model_name: The model the vector was produced with.
        computed_at: UTC time the vector was produced.
        route: The route that produced it.
        dimensions: The recorded vector length, or ``None`` for a legacy row.
        similarity_threshold: The recorded threshold, or ``None``.
    """

    fragment_id: str
    content_hash: str
    model_name: str
    computed_at: datetime
    route: str
    dimensions: int | None = None
    similarity_threshold: float | None = None


CACHE_ROW_GROUP_ROWS: Final[int] = 1024
"""Rows per parquet row group the matrix writer emits, and per read batch.

Parquet encodes and decodes a column one row group at a time, so this bounds
the writer's buffers and the streaming reader's per-batch decode to about
``1024 x dimensions x 4`` bytes instead of the whole cache. Any release reads
a multi-row-group file exactly as it reads a single-group one.
"""


def read_cache_meta(path: Path) -> list[dict[str, Any]]:
    """Read every row's metadata columns, leaving ``embedding`` on disk.

    Args:
        path: An existing cache parquet.

    Returns:
        One plain row per cache row, in file order; columns a legacy parquet
        lacks are simply absent from its rows.
    """
    import pyarrow.parquet as pq  # lazy: pyarrow lives in [embeddings-cache]

    parquet = pq.ParquetFile(path)
    names = [n for n in parquet.schema_arrow.names if n != _EMBEDDING_COLUMN]
    # The direct reader, single-threaded: the dataset reader behind
    # ``read_table`` and per-thread decode buffers both cost far more than
    # these few short columns (#2179).
    rows: list[dict[str, Any]] = parquet.read(
        columns=names, use_threads=False
    ).to_pylist()
    return rows


def iter_cache_vectors(path: Path) -> Iterator[tuple[int, NDArray[np.float32]]]:
    """Yield the ``embedding`` column as ``(first_row, block)`` float32 blocks.

    Streams one batch at a time, so a caller copying the rows it wants into
    its own matrix never holds the whole column.

    Args:
        path: An existing cache parquet.

    Yields:
        The block's first row number and its ``(rows, d)`` vectors — a view
        of the decoded batch, valid until the next block.

    Raises:
        ValueError: When a row has no vector, or rows differ in length — a
            malformed cache the caller treats as unreadable and recomputes.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings-cache] extra
    import pyarrow.parquet as pq

    first = 0
    dimensions: int | None = None
    parquet = pq.ParquetFile(path)
    for batch in parquet.iter_batches(
        batch_size=CACHE_ROW_GROUP_ROWS, columns=[_EMBEDDING_COLUMN], use_threads=False
    ):
        column = batch.column(0)
        if column.null_count:
            raise ValueError(_NULL_VECTOR)
        lengths = np.diff(column.offsets.to_numpy())
        if dimensions is None and len(lengths):
            dimensions = int(lengths[0])
        if not np.all(lengths == dimensions):
            raise ValueError(_RAGGED)
        flat = column.flatten().to_numpy(zero_copy_only=False)
        rows = len(column)
        yield first, np.asarray(flat, dtype=np.float32).reshape(rows, dimensions or 0)
        first += rows


def cache_table(metas: Sequence[CacheRowMeta], matrix: NDArray[np.float32]) -> Any:
    """Build the cache parquet table for *metas* and their *matrix* rows.

    The schema is exactly the one :meth:`EmbeddingLinker.save_cache` writes,
    column for column and type for type, so either writer's output loads
    through either reader. The ``embedding`` column is assembled from the
    matrix's own buffer with computed offsets — zero-copy, no per-float
    boxing.

    Args:
        metas: One metadata row per matrix row, in row order.
        matrix: ``(len(metas), d)`` float32 vectors.

    Returns:
        A ``pyarrow.Table``.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings-cache] extra
    import pyarrow as pa

    rows = len(metas)
    dimensions = int(matrix.shape[1]) if rows else 0
    flat = np.ascontiguousarray(matrix, dtype=np.float32).reshape(-1)
    offsets = pa.array(
        np.arange(rows + 1, dtype=np.int32) * dimensions, type=pa.int32()
    )
    embedding = pa.ListArray.from_arrays(offsets, pa.array(flat, type=pa.float32()))
    return pa.table(
        {
            "fragment_id": pa.array([m.fragment_id for m in metas], type=pa.string()),
            "content_hash": pa.array([m.content_hash for m in metas], type=pa.string()),
            "model_name": pa.array([m.model_name for m in metas], type=pa.string()),
            _EMBEDDING_COLUMN: embedding,
            "computed_at": pa.array(
                [m.computed_at for m in metas], type=pa.timestamp("us", tz="UTC")
            ),
            "route": pa.array([m.route for m in metas], type=pa.string()),
            "dimensions": pa.array([m.dimensions for m in metas], type=pa.int32()),
            "similarity_threshold": pa.array(
                [m.similarity_threshold for m in metas], type=pa.float64()
            ),
        },
    )


class GrowingMatrix:
    """A float32 matrix filled batch by batch, allocated once.

    The bulk pass knows up front how many rows it can end with — the fresh
    cache rows plus every fragment still to embed — so it allocates that
    matrix once, when the first vector fixes the dimensionality, and copies
    each batch into its next free rows. :meth:`view` exposes the filled rows
    without copying, which is what the checkpoint writes and the final scan
    read.
    """

    def __init__(self, capacity: int) -> None:
        """Prepare for at most *capacity* rows; nothing is allocated yet.

        Args:
            capacity: The most rows this matrix will ever hold.
        """
        self._capacity = capacity
        self._ids: list[str] = []
        self._matrix: NDArray[np.float32] | None = None

    def extend(self, ids: Sequence[str], rows: Any) -> None:
        """Append *rows* (an ``(len(ids), d)`` array-like) under *ids*.

        Args:
            ids: The rows' fragment IDs.
            rows: Their vectors — a float32 matrix or a list of vectors.

        Raises:
            ValueError: When the rows would overflow the capacity or do not
                match the dimensionality already fixed.
        """
        import numpy as np  # lazy: numpy lives in the [embeddings-cache] extra

        if not ids:
            return
        block = np.asarray(rows, dtype=np.float32)
        start = len(self._ids)
        stop = start + len(ids)
        if self._matrix is None:
            self._matrix = np.empty((self._capacity, block.shape[1]), dtype=np.float32)
        if stop > self._capacity or block.shape != (len(ids), self._matrix.shape[1]):
            msg = f"cannot place {block.shape} rows at {start} of {self._matrix.shape}"
            raise ValueError(msg)
        self._matrix[start:stop] = block
        self._ids.extend(ids)

    @property
    def ids(self) -> list[str]:
        """The IDs filled so far, in row order."""
        return self._ids

    def filled(self) -> NDArray[np.float32]:
        """Return the filled rows as an uncopied ``(len(ids), d)`` slice."""
        if self._matrix is None:
            return _empty()
        return self._matrix[: len(self._ids)]

    def view(self) -> EmbeddingMatrix:
        """Return the filled rows as an :class:`EmbeddingMatrix`, uncopied."""
        if self._matrix is None:
            return EmbeddingMatrix.empty()
        return EmbeddingMatrix(ids=tuple(self._ids), matrix=self.filled())
