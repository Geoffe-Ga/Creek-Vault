"""Embedding-based fragment linker using sentence-transformers.

Provides the ``EmbeddingLinker`` class which generates vector embeddings
for fragments and finds semantic resonances between them using cosine
similarity.  Uses locally-run sentence-transformers with disk-based
persistence via parquet so per-fragment freshness can be tracked across
runs (INC-006).

**Two vector spaces, never compared (#1904, ADR-0018).** A managed vault with
no writer's key may have its grounding embeddings computed by the attested
shared pool instead (ADR-0016 Decision 1 item 13). That model is not
``all-MiniLM-L6-v2``, so its vectors live in a different space. Every
persisted row therefore records the :class:`EmbeddingSpace` it was written
under — route, model, dimensionality and similarity threshold — and
:meth:`EmbeddingLinker.load_cache` admits only rows from the active space, so
a switch is a detectable mismatch that re-embeds rather than a silent
comparison of incommensurable vectors. A parquet written before the space was
recorded reads as the local route, which is the only route that existed.
"""

from __future__ import annotations

import importlib
import json
import logging
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

from pydantic import BaseModel

from creek._fsio import atomic_replace_path
from creek._fslock import vault_lock
from creek.embedding_text import (
    EmbeddingRecipe,
    embedding_hash,
    fragment_embedding_text,
)
from creek.link.thread_windows import border_band
from creek.link.vector_matrix import (
    CACHE_ROW_GROUP_ROWS,
    CachedVectors,
    CacheRowMeta,
    EmbeddingMatrix,
    GrowingMatrix,
    cache_table,
    clamped_row_norms,
    iter_cache_vectors,
    read_cache_meta,
    release_arrow_memory,
)

# FragmentLevel is a Literal alias that Pydantic resolves at class-creation
# time when building ``Resonance``'s field schema; moving it under
# TYPE_CHECKING would leave the symbol undefined and crash the import.
from creek.models import (
    FragmentLevel,  # noqa: TC001  # Issue #255: Pydantic runtime resolution
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
    from pathlib import Path

    import numpy as np
    from numpy.typing import NDArray
    from sentence_transformers import SentenceTransformer as SentenceTransformerType

    from creek._pacing import CpuPacer
    from creek.config import EmbeddingsConfig
    from creek.models import Fragment

_DEFAULT_LEVEL: Final[FragmentLevel] = "document"
"""Fallback level for fragments not present in the supplied lookup map.

When :meth:`EmbeddingLinker.find_resonances` is called without a
``fragments`` argument (the flat-fragment / pre-FEAT-020 contract), every
resonance reports both endpoints at ``"document"`` level — which matches
``Fragment.level``'s own default and keeps the regression test honest.
"""

logger = logging.getLogger(__name__)

EMBEDDINGS_CACHE_FILENAME: Final[str] = "embeddings.parquet"
"""Canonical name for the per-vault embeddings cache (INC-006)."""

EMBEDDINGS_CACHE_DIR: Final[str] = "00-Creek-Meta"
"""Vault subdirectory that holds the embeddings cache."""

EMBEDDINGS_CACHE_LOCK_FILENAME: Final[str] = "embeddings.lock"
"""Cross-process lock serialising canonical cache replacement and scrubbing."""

EMBEDDINGS_CHECKPOINT_SUFFIX: Final[str] = ".checkpoints"
"""Suffix of the directory beside a cache that holds its pass checkpoints.

The bulk pass appends each checkpoint batch there as its own small parquet and
folds them all into the cache once, at the end of the pass (#2193), so a cold
pass writes each vector a bounded number of times instead of rewriting every
row gathered so far after every batch. A pass killed before its fold leaves
them for the next pass to resume from.
"""

_CHECKPOINT_GLOB: Final[str] = "[0-9][0-9][0-9][0-9][0-9][0-9].parquet"
"""The names :meth:`EmbeddingLinker.save_cache_checkpoint` gives, in order."""

_PROVENANCE_RELPARTS: Final[tuple[str, str, str]] = (
    EMBEDDINGS_CACHE_DIR,
    "Processing-Log",
    "provenance.jsonl",
)
"""Operational membership log consulted before a canonical cache save."""

_RESONANCE_BLOCK_ROWS: Final[int] = 512
"""Row-block size for chunked resonance similarity (#596).

Similarities are computed one block of rows at a time so peak memory is
``block_rows x N`` floats rather than the full ``N x N`` matrix — keeping
resonance discovery tractable at ≥50k fragments. The block is shorter on a
large corpus: see :func:`_resonance_block_rows` (#2300)."""

_RESONANCE_BLOCK_ELEMENTS: Final[int] = 8 * 1024 * 1024
"""Most similarities one row block may hold: 32 MB of float32 (#2300).

A fixed 512-row block is ``512 x N`` similarities, 100 MB of float32 at
50,000 fragments, which with the vectors themselves put the embeddings stage
past envelope v1's 800 MB. :func:`_resonance_block_rows` shrinks the block as
the corpus grows so it never holds more than this many.
"""


_MIN_RESONANCE_BLOCK_ROWS: Final[int] = 2
"""The smallest block :func:`_resonance_block_rows` returns: a ``gemm`` product."""


def _resonance_block_rows(n: int) -> int:
    """Return the rows per similarity block for an *n*-row scan.

    :data:`_RESONANCE_BLOCK_ROWS` while ``block x n`` fits in
    :data:`_RESONANCE_BLOCK_ELEMENTS`, fewer beyond, never fewer than two,
    so a block stays a ``gemm`` product. The height never changes a pair:
    :func:`_settle_row` decides every similarity that could reach the
    threshold from its two vectors alone.

    Args:
        n: Rows in the scan.

    Returns:
        A positive row count.
    """
    fitting = _RESONANCE_BLOCK_ELEMENTS // max(n, 1)
    return max(_MIN_RESONANCE_BLOCK_ROWS, min(_RESONANCE_BLOCK_ROWS, fitting))


_SETTLE_CHUNK_ROWS: Final[int] = 4096
"""Most candidates :func:`_settle_row` widens to float64 at once: 12 MB at 384 dims."""


def _settle_row(
    scan: _ResonanceScan, i: int, row: NDArray[np.float32], first: int
) -> None:
    """Give each similarity in ``row[first:]`` near the threshold its canonical value.

    A float32 matrix product's rounding depends on the BLAS kernel, and some
    CPUs pick the kernel by the product's shape, so one block height can put a
    similarity an ulp away from another's (#2300). The canonical cosine is the
    float64 sum of the two unit vectors' elementwise products, rounded once to
    float32: numpy reduces each row along its own axis, so the value depends on
    the two vectors alone, never on the block, the kernel or how many
    candidates are settled together. A block value more than
    :func:`~creek.link.thread_windows.border_band` below the threshold cannot
    have a canonical value at or above it, so only the rest are recomputed.

    Args:
        scan: The prepared scan.
        i: The row's fragment index.
        row: Fragment *i*'s block similarities, rewritten in place.
        first: The first column that matters to the caller.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    unit = scan.normalized
    floor = np.float64(scan.threshold - border_band(int(unit.shape[1])))
    near = np.nonzero(row[first:] >= floor)[0] + first
    anchor = unit[i].astype(np.float64)
    for start in range(0, len(near), _SETTLE_CHUNK_ROWS):
        chunk = near[start : start + _SETTLE_CHUNK_ROWS]
        row[chunk] = (
            (unit[chunk].astype(np.float64) * anchor).sum(axis=1).astype(np.float32)
        )


LOCAL_EMBEDDING_ROUTE: Final[str] = "local"
"""Route label for vectors from the vault's own sentence-transformer."""

POOL_EMBEDDING_ROUTE: Final[str] = "pool"
"""Route label for vectors served by the attested shared pool (#1904)."""

REQUEST_KEY_EMBEDDING_ROUTE_PREFIX: Final[str] = "request_key:"
"""Route-label prefix of the writer's own key; the vendor follows (#2154).

E.g. ``request_key:openai``: the spelling ``inference_source`` uses for a
request-keyed answer.

Defined here, beside the other route labels, so :func:`recipe_for_route`
names every route without importing the request-key route behind the link
stage; :mod:`creek.classify.llm.request_key_embeddings` imports it.
"""

_ROUTE_RECIPES: Final[Mapping[str, EmbeddingRecipe]] = MappingProxyType(
    {
        # Nothing leaves the vault on the local route (ADR-0004): it embeds
        # the title and a bounded excerpt of the body (#2313).
        LOCAL_EMBEDDING_ROUTE: EmbeddingRecipe.TITLE_AND_BODY,
        # Hosted: titles until the owner decides what may leave a vault (#2314).
        POOL_EMBEDDING_ROUTE: EmbeddingRecipe.TITLE,
    }
)
"""The text recipe of each named route (#2311, #2313). A changed row is a reviewed edit.

Pinned whole by ``tests/test_embedding_recipe_pass.py``.
"""

_REQUEST_KEY_RECIPE: Final[EmbeddingRecipe] = EmbeddingRecipe.TITLE
"""The recipe of every ``request_key:*`` route: titles until #2314 decides."""


def recipe_for_route(route: str) -> EmbeddingRecipe:
    """Return the text recipe a route embeds (#2311).

    Args:
        route: A route label: :data:`LOCAL_EMBEDDING_ROUTE`,
            :data:`POOL_EMBEDDING_ROUTE`, or one starting with
            :data:`REQUEST_KEY_EMBEDDING_ROUTE_PREFIX`.

    Returns:
        The route's :class:`~creek.embedding_text.EmbeddingRecipe`.

    Raises:
        ValueError: For a route the table does not name. No route is given a
            recipe by default: what leaves a vault is decided per route.
    """
    recipe = _ROUTE_RECIPES.get(route)
    if recipe is not None:
        return recipe
    if route.startswith(REQUEST_KEY_EMBEDDING_ROUTE_PREFIX):
        return _REQUEST_KEY_RECIPE
    msg = f"no embedding text recipe for route {route!r}"
    raise ValueError(msg)


@dataclass(frozen=True)
class EmbeddingSpace:
    """The identity of one vector space: what produced a vector, and how to read it.

    Two vectors may be compared only when they share a space. The local route
    keeps its pre-#1904 rule — the model name alone, because that is all a
    legacy parquet recorded — so a self-hosted vault reads every row it wrote
    before this field existed. The pool route pins all four facts, as ADR-0016
    Decision 1 item 13 requires: a pool reporting another model, another
    dimensionality or another calibrated threshold is a different space.

    Attributes:
        route: :data:`LOCAL_EMBEDDING_ROUTE` or :data:`POOL_EMBEDDING_ROUTE`.
        model: The embedding model identifier.
        dimensions: The pinned vector length, or ``None`` when the route does
            not pin one (local).
        similarity_threshold: The pinned resonance threshold, or ``None`` when
            the route does not pin one (local reads it from vault config).
    """

    route: str
    model: str
    dimensions: int | None = None
    similarity_threshold: float | None = None

    def admits(self, row: CachedEmbedding) -> bool:
        """Return whether *row* was written in exactly this space.

        Args:
            row: A persisted cache row.

        Returns:
            ``True`` only when the route and model match and, for every fact
            this space pins, the row recorded the same value — and, for a
            pinned dimensionality, the vector really has that length.
        """
        return self.admits_meta(
            route=row.route,
            model_name=row.model_name,
            dimensions=row.dimensions,
            similarity_threshold=row.similarity_threshold,
        ) and self.admits_length(len(row.vector))

    def admits_meta(
        self,
        *,
        route: str,
        model_name: str,
        dimensions: int | None,
        similarity_threshold: float | None,
    ) -> bool:
        """Apply every fact of :meth:`admits` except the vector's real length.

        The matrix reader (#2179) judges a row's metadata before it decodes
        any vector, then the length once per block via :meth:`admits_length`;
        together the two are exactly :meth:`admits`.

        Args:
            route: The row's recorded route.
            model_name: The row's recorded model.
            dimensions: The row's recorded dimensionality, or ``None``.
            similarity_threshold: The row's recorded threshold, or ``None``.

        Returns:
            Whether the recorded facts place the row in this space.
        """
        if route != self.route or model_name != self.model:
            return False
        if self.dimensions is not None and dimensions != self.dimensions:
            return False
        return (
            self.similarity_threshold is None
            or similarity_threshold == self.similarity_threshold
        )

    def admits_length(self, vector_length: int) -> bool:
        """Return whether a vector of *vector_length* floats fits this space.

        Args:
            vector_length: The vector's actual length.

        Returns:
            ``True`` unless this space pins another dimensionality.
        """
        return self.dimensions is None or vector_length == self.dimensions


class TextEmbedder(Protocol):
    """A non-local embedding route the linker delegates to (#1904).

    The only implementation is
    :class:`creek.classify.llm.pool_embeddings.PoolEmbedder`; the protocol
    lives here so this module never imports the pool at load time.
    """

    @property
    def space(self) -> EmbeddingSpace:
        """The vector space every vector this route returns belongs to."""

    def refuses(self, tier: object) -> bool:
        """Return whether content of *tier* may never be sent on this route."""

    def embed(self, items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        """Return one vector per ``(text, tier)`` item, ``None`` where refused."""


class EmbeddingModelUnavailableError(RuntimeError):
    """The configured sentence-transformer model could not be loaded (GAP-008).

    Raised by :meth:`EmbeddingLinker.load_model` when the underlying
    ``sentence_transformers.SentenceTransformer(...)`` call fails — most
    commonly because the model weights have not been downloaded and the
    host has no network access, but also covers torch/transformers
    import-time failures or a corrupt cache directory. The exception
    message names the requested model so the operator can act without
    rummaging through a stack trace deep inside torch.
    """


EMBEDDING_MODEL_UNAVAILABLE_REASON: Final[str] = "embedding model unavailable"
"""The fixed refusal a tool answers when :class:`EmbeddingModelUnavailableError` fires.

Content-free by construction: the exception's own message names the configured
model, the cache directory and the third-party loader error verbatim, which is
operator remediation, not something an MCP or ``/v1`` client may be handed
(#2065). ``creek.link`` and ``creek.report`` return this instead and keep the
detail on their operator log record's traceback;
:func:`creek_mcp.httpapi.pipeline.pipeline_refusal_code` maps it, by exact
equality, to ``503 inference_unavailable`` (#2152; ``503 unavailable`` below
contract 0.41), and a durable job that ends on it publishes
``failure_code: "inference_unavailable"``. It lives beside the exception, as
:data:`creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON` lives beside its
lock, so neither tool module has to import the other (#1772).
"""


class EmbeddingRefusedError(EmbeddingModelUnavailableError):
    """A non-local embedding route produced no vector for a required text.

    Raised by :meth:`EmbeddingLinker.generate_embedding` when the route refused
    the text's tier at the chokepoint, or could not answer usably (identity
    mismatch, transport failure, wrong dimensionality). A subclass of
    :class:`EmbeddingModelUnavailableError` so every caller that already
    degrades to "no grounding" on an unloadable model degrades identically
    here. The message is fixed and content-free.
    """


class Resonance(BaseModel):
    """A semantic resonance edge between two fragments (FEAT-024).

    Replaces the old ``(fragment_a_id, fragment_b_id, similarity)`` tuple
    so downstream surfaces (synchronicity detection, mining) can read
    the structural level of each endpoint without re-joining against the
    fragment table. The two ``*_level`` fields default to ``"document"``
    so flat-fragment vaults — where no hierarchy has been carved —
    report a stable, predictable value rather than ``None``.

    Attributes:
        fragment_a_id: ID of the first fragment in the resonance.
        fragment_b_id: ID of the second fragment in the resonance.
        similarity: Cosine similarity between the two embedding vectors.
        from_level: Structural level of ``fragment_a_id``'s fragment.
        to_level: Structural level of ``fragment_b_id``'s fragment.
    """

    fragment_a_id: str
    fragment_b_id: str
    similarity: float
    from_level: FragmentLevel = _DEFAULT_LEVEL
    to_level: FragmentLevel = _DEFAULT_LEVEL


@dataclass(frozen=True)
class CachedEmbedding:
    """A persisted embedding row with the metadata needed to revalidate it.

    Attributes:
        fragment_id: Stable ID of the embedded fragment.
        content_hash: SHA-256 of the text that was embedded; a mismatch
            against the current fragment text triggers a recompute.
        model_name: Sentence-transformer model identifier the vector was
            produced with. Entries for other models are invalidated on
            load so a model swap forces a full recompute.
        vector: The embedding vector itself.
        computed_at: UTC timestamp at which the vector was produced.
        route: The route that produced it (:data:`LOCAL_EMBEDDING_ROUTE` for
            every row written before #1904).
        dimensions: The vector length the row was written under, or ``None``
            for a legacy row.
        similarity_threshold: The resonance threshold the row was written
            under, or ``None`` for a legacy row.
    """

    fragment_id: str
    content_hash: str
    model_name: str
    vector: list[float]
    computed_at: datetime
    route: str = LOCAL_EMBEDDING_ROUTE
    dimensions: int | None = None
    similarity_threshold: float | None = None


_ROUTE_REFUSED: Final[str] = (
    "the embedding route produced no vector for this text; grounding degrades"
)


def _cached_row(row: Mapping[str, Any]) -> CachedEmbedding:
    """Return one parquet row as a :class:`CachedEmbedding`.

    The three space columns are absent from a parquet written before #1904;
    such a row is a local-route row with no recorded dimensionality or
    threshold, which is exactly what produced it.

    Args:
        row: One row of ``pq.read_table(...).to_pylist()``.

    Returns:
        The typed entry.
    """
    meta = _cache_row_meta(row)
    return CachedEmbedding(
        fragment_id=meta.fragment_id,
        content_hash=meta.content_hash,
        model_name=meta.model_name,
        vector=[float(x) for x in row["embedding"]],
        computed_at=meta.computed_at,
        route=meta.route,
        dimensions=meta.dimensions,
        similarity_threshold=meta.similarity_threshold,
    )


def _cache_row_meta(row: Mapping[str, Any]) -> CacheRowMeta:
    """Return one parquet row's metadata, applying the legacy defaults.

    Shared by the list reader (:func:`_cached_row`) and the matrix reader
    (#2179), so both read a legacy row identically: a parquet written before
    #1904 has no ``route``/``dimensions``/``similarity_threshold`` columns,
    and such a row is a local-route row with neither fact recorded.

    Args:
        row: One row's metadata columns, as plain values.

    Returns:
        The row's :class:`~creek.link.vector_matrix.CacheRowMeta`.
    """
    computed_at = row["computed_at"]
    if computed_at.tzinfo is None:
        computed_at = computed_at.replace(tzinfo=UTC)
    return CacheRowMeta(
        fragment_id=row["fragment_id"],
        content_hash=row["content_hash"],
        model_name=row["model_name"],
        computed_at=computed_at,
        route=row.get("route") or LOCAL_EMBEDDING_ROUTE,
        dimensions=row.get("dimensions"),
        similarity_threshold=row.get("similarity_threshold"),
    )


def content_hash_for_text(text: str) -> str:
    """Return the freshness hash of the embedding source text.

    A name kept for this stage's callers; the hash itself is defined once,
    by :func:`creek.embedding_text.embedding_hash`.

    Args:
        text: The exact string the embedding will (or did) consume.

    Returns:
        Lowercase 64-character hex digest used as the freshness key.
    """
    return embedding_hash(text)


def _text_of(fragment: Fragment, texts: Mapping[str, str] | None) -> str:
    """Return *fragment*'s embedding text: the caller's, or the title recipe's."""
    return fragment_embedding_text(fragment) if texts is None else texts[fragment.id]


def embeddings_cache_path(vault_path: Path) -> Path:
    """Return the canonical embeddings parquet path inside a vault.

    Args:
        vault_path: Vault root directory.

    Returns:
        ``<vault>/00-Creek-Meta/embeddings.parquet``.
    """
    return vault_path / EMBEDDINGS_CACHE_DIR / EMBEDDINGS_CACHE_FILENAME


def embeddings_cache_lock_path(vault_path: Path) -> Path:
    """Return the cross-process mutation lock for one vault's cache."""
    return vault_path / EMBEDDINGS_CACHE_DIR / "locks" / EMBEDDINGS_CACHE_LOCK_FILENAME


def cache_checkpoint_dir(cache_path: Path) -> Path:
    """Return the directory holding *cache_path*'s unfolded pass checkpoints.

    Args:
        cache_path: The embeddings cache parquet.

    Returns:
        ``<cache_path>.checkpoints`` beside the cache.
    """
    return cache_path.with_name(cache_path.name + EMBEDDINGS_CHECKPOINT_SUFFIX)


def cache_checkpoint_files(cache_path: Path) -> list[Path]:
    """Return *cache_path*'s unfolded checkpoint parquets, oldest first.

    Args:
        cache_path: The embeddings cache parquet.

    Returns:
        The checkpoint files in the order they were written; empty when no
        pass has left any.
    """
    directory = cache_checkpoint_dir(cache_path)
    if not directory.is_dir():
        return []
    return sorted(directory.glob(_CHECKPOINT_GLOB))


def discard_cache_checkpoints(cache_path: Path) -> None:
    """Remove *cache_path*'s unfolded checkpoints, under the cache's lock.

    ``--rebuild`` calls this beside deleting the cache, so a rebuilt pass
    cannot resume from vectors the operator asked to recompute.

    Args:
        cache_path: The embeddings cache parquet.
    """
    with _cache_lock(cache_path):
        _discard_checkpoints_locked(cache_path)


def _discard_checkpoints_locked(cache_path: Path) -> None:
    """Remove the checkpoints while the caller holds the cache's lock.

    A file that cannot be removed is logged and left: the next pass reads it
    under the later-row-wins rule, so it costs a read, never a wrong vector.
    """
    for path in cache_checkpoint_files(cache_path):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "Could not remove embedding checkpoint %s: %s",
                path,
                type(exc).__name__,
            )
    with suppress(OSError):
        cache_checkpoint_dir(cache_path).rmdir()


def _delete_link_memos(cache_path: Path) -> None:
    """Delete the memos link passes keep beside *cache_path* (#2280, #2374).

    The similarity-edge memo and the thread-window memo hold no id, title or
    vector, but their digests were taken over fragments' ids, text hashes,
    dates and vectors, so someone holding an exact copy of the erased state
    could confirm it. The next link pass recomputes both.

    Raises:
        OSError: When a memo exists and cannot be deleted. The other one has
            been tried by then.
    """
    # Lazy: ``edge_memo`` imports this module.
    from creek.link.edge_memo import edge_memo_path
    from creek.link.thread_windows import threads_memo_path

    stuck: OSError | None = None
    for memo in (edge_memo_path(cache_path), threads_memo_path(cache_path)):
        try:
            memo.unlink(missing_ok=True)
        except OSError as exc:
            stuck = exc
    if stuck is not None:
        raise stuck


def _cache_files(cache_path: Path) -> list[Path]:
    """Return the cache and its unfolded checkpoints: every file holding rows."""
    return [cache_path, *cache_checkpoint_files(cache_path)]


def _cache_vault(cache_path: Path) -> Path | None:
    """Return the vault root when *cache_path* is the canonical cache path."""
    if (
        cache_path.name == EMBEDDINGS_CACHE_FILENAME
        and cache_path.parent.name == EMBEDDINGS_CACHE_DIR
    ):
        return cache_path.parent.parent
    return None


def _cache_lock(cache_path: Path) -> AbstractContextManager[None]:
    """Return a cross-process lock for canonical caches, a no-op otherwise."""
    vault = _cache_vault(cache_path)
    if vault is None:
        return nullcontext()
    return vault_lock(embeddings_cache_lock_path(vault))


def _withdrawn_fragment_ids(vault_path: Path) -> set[str]:
    """Return IDs whose latest operational provenance event is withdrawal.

    The append-only provenance chain is the durable membership authority used
    by the journal withdrawal path.  Consulting its latest event immediately
    before replacing the canonical cache prevents a linker that loaded an old
    snapshot from restoring a row after that fragment was withdrawn.  A later
    write event clears the tombstone naturally, so re-ingesting the same stable
    identity remains cacheable.

    Raises:
        OSError: If a present provenance log cannot be read.
        ValueError: If a present line is not valid JSON.
    """
    path = vault_path.joinpath(*_PROVENANCE_RELPARTS)
    if not path.exists():
        return set()
    withdrawn: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            continue
        fragment_id = record.get("id")
        event_type = record.get("type")
        if not isinstance(fragment_id, str) or not isinstance(event_type, str):
            continue
        if event_type == "withdrawal":
            withdrawn.add(fragment_id)
        else:
            withdrawn.discard(fragment_id)
    return withdrawn


def cache_contains_fragment_ids(cache_path: Path, fragment_ids: Iterable[str]) -> bool:
    """Return whether the cache still contains any requested fragment ID.

    Canonical reads share the mutation lock with cache saves and purge
    rewrites.  A malformed or unreadable parquet is intentionally allowed to
    raise: an erasure caller cannot prove absence from bytes it could not read.
    """
    ids_set = set(fragment_ids)
    if not ids_set:
        return False
    with _cache_lock(cache_path):
        import pyarrow.parquet as pq  # lazy: pyarrow lives in [embeddings]

        # A pass's unfolded checkpoints hold vectors too (#2193).
        return any(
            fragment_id in ids_set
            for path in _cache_files(cache_path)
            if path.exists()
            for fragment_id in pq.read_table(
                path,
                columns=["fragment_id"],
            )["fragment_id"].to_pylist()
        )


def purge_fragment_ids_from_cache(
    cache_path: Path,
    fragment_ids: Iterable[str],
    *,
    dry_run: bool = False,
) -> int:
    """Remove rows whose ``fragment_id`` matches *fragment_ids* (GAP-001).

    The purge engine deletes fragments from disk but, before this hook,
    left their cached embedding vectors in
    ``<vault>/00-Creek-Meta/embeddings.parquet``. That broke the
    right-to-be-forgotten contract for intimate-tier content because
    sentence-transformer embeddings are partially invertible. This helper
    is the per-row scrubber the engine now calls.

    A missing cache file is treated as zero rows removed (cache simply
    has not been built yet) rather than an error, so the purge engine
    can call this unconditionally without first probing the filesystem.

    The surviving rows are staged beside *cache_path* and committed with
    ``os.replace``, so a scrub that fails part-way leaves the cache it
    was scrubbing byte-intact (#1441).

    The link passes' memos are deleted too, whether or not a row matched
    (#2280, #2374): a digest also covers fragments that have no vector.

    Args:
        cache_path: Embeddings parquet path (typically the result of
            :func:`embeddings_cache_path`).
        fragment_ids: IDs whose rows should be dropped.
        dry_run: When ``True``, count matches without rewriting the file.

    Returns:
        Number of rows actually removed (or that would be removed in a
        dry run). Zero when the file is missing, the id set is empty,
        or no rows match.

    Raises:
        OSError: When a cache file cannot be rewritten or a memo cannot be
            deleted, so the purge is recorded as partial.
    """
    ids_set = set(fragment_ids)
    if not ids_set:
        return 0

    with _cache_lock(cache_path):
        # Each unfolded checkpoint is scrubbed exactly like the cache (#2193).
        removed = sum(
            _purge_fragment_ids_from_cache_locked(path, ids_set, dry_run=dry_run)
            for path in _cache_files(cache_path)
        )
        if not dry_run:
            _delete_link_memos(cache_path)
        return removed


def _purge_fragment_ids_from_cache_locked(
    cache_path: Path,
    fragment_ids: set[str],
    *,
    dry_run: bool,
) -> int:
    """Implement cache row removal while the canonical mutation lock is held."""
    if not cache_path.exists():
        return 0

    import pyarrow as pa  # lazy: pyarrow lives in the [embeddings] extra
    import pyarrow.parquet as pq

    table = pq.read_table(cache_path)
    ids_in_cache = table["fragment_id"].to_pylist()
    keep_mask = [fid not in fragment_ids for fid in ids_in_cache]
    removed = len(ids_in_cache) - sum(keep_mask)
    if removed == 0:
        return 0

    if not dry_run:
        keep_array = pa.array(keep_mask, type=pa.bool_())
        # Staged and swapped in, not rewritten in place: a scrub that
        # dies part-way must not destroy the cache it was scrubbing
        # (#1441).
        with atomic_replace_path(cache_path) as staged:
            pq.write_table(
                table.filter(keep_array),
                staged,
                compression="snappy",
            )
        logger.info(
            "Purged %d row(s) from embeddings cache %s",
            removed,
            cache_path,
        )
    return removed


def delete_embeddings_cache(cache_path: Path, *, dry_run: bool = False) -> int:
    """Delete the entire embeddings cache file (GAP-001 vault path).

    ``creek purge vault`` wipes every fragment, so a row-by-row scrub is
    pointless overhead. Deleting the parquet file outright also matches
    the threat model's expectation that nothing of intimate-tier content
    survives a full-vault purge — including the embedding vectors,
    which are partially invertible.

    An unreadable cache is deleted anyway and reported as zero rows
    (#1480). ``pq.read_metadata`` raises ``ArrowInvalid`` — a
    ``ValueError`` subclass — on a truncated or corrupt parquet, and
    this function is the last statement of ``purge_vault``'s body, so
    letting that escape allowed a **derived** file to veto a
    right-to-be-forgotten erasure. This cache is also the likeliest file
    in a vault to be half-written, because it is the only one produced
    by a bulk binary writer that a killed ``creek link`` can leave
    truncated. Failing to *count* the rows must never stop them being
    *removed*: the file is destroyed either way, so the erasure is
    complete and only the size of the record degrades — under-claiming,
    which is the safe direction (#1340). The count is not recoverable by
    any other means once the bytes are gone, so zero is the honest
    answer and the ``WARNING`` is what tells the operator it is a floor
    rather than a fact.

    The link passes' memos beside the cache go with it (#2280, #2374), under
    the same rule: one that cannot be deleted is a ``WARNING``, not a veto.

    Args:
        cache_path: Embeddings parquet path.
        dry_run: When ``True``, count rows but leave the file alone.

    Returns:
        Number of rows that were in the file when it was deleted
        (or that would be deleted in a dry run). Zero when the file
        does not exist, and zero when it could not be parsed.
    """
    with _cache_lock(cache_path):
        # The pass's unfolded checkpoints are deleted, and counted, with it.
        removed = sum(
            _delete_embeddings_cache_locked(path, dry_run=dry_run)
            for path in _cache_files(cache_path)
        )
        if not dry_run:
            with suppress(OSError):
                cache_checkpoint_dir(cache_path).rmdir()
            try:
                _delete_link_memos(cache_path)
            except OSError as exc:
                logger.warning(
                    "A link memo beside %s could NOT be deleted (%s). It holds "
                    "only digests and counts. Remove it by hand.",
                    cache_path,
                    type(exc).__name__,
                )
        return removed


def _delete_embeddings_cache_locked(cache_path: Path, *, dry_run: bool) -> int:
    """Implement whole-cache deletion while its canonical lock is held."""
    if not cache_path.exists():
        return 0

    import pyarrow.parquet as pq  # lazy: pyarrow lives in the [embeddings] extra

    try:
        row_count = int(pq.read_metadata(cache_path).num_rows)
    except (OSError, ValueError) as exc:
        # ``ArrowInvalid`` subclasses ``ValueError``; ``OSError`` covers a
        # file that vanished or turned unreadable between the exists()
        # check and the parse. Log the exception *type* only — the same
        # rule the purge audit follows, since a parquet error message can
        # quote a column name derived from vault content.
        logger.warning(
            "Embeddings cache %s could not be read (%s); deleting it anyway "
            "and reporting 0 row(s) removed",
            cache_path,
            type(exc).__name__,
        )
        row_count = 0
    if not dry_run:
        try:
            cache_path.unlink(missing_ok=True)
        except OSError as exc:
            # The whole point of #1480 is that a bad embeddings cache must not
            # veto an erasure — and a bare unlink() reinstated exactly that.
            # The handler above deliberately tolerates a file that vanished or
            # turned unreadable between exists() and the parse; unlink() would
            # then raise FileNotFoundError straight back out of purge_vault.
            # A directory standing at this path raises IsADirectoryError the
            # same way. Both are OSError, both are the veto again.
            #
            # missing_ok=True covers the vanished case outright. Anything else
            # is a real erasure SHORTFALL, so it is loud rather than silent:
            # the cache may still hold vectors derived from purged content.
            # Type only, never the message — a parquet error can quote a column
            # name derived from vault content.
            logger.warning(
                "Embeddings cache %s could NOT be deleted (%s): this erasure "
                "is PARTIAL and the cache may still hold vectors derived from "
                "the purged content. Remove it by hand.",
                cache_path,
                type(exc).__name__,
            )
            return 0
        logger.info(
            "Deleted embeddings cache %s (%d row(s) removed)",
            cache_path,
            row_count,
        )
    return row_count


def _load_sentence_transformer(
    model_name: str,
    cache_folder: str | None,
) -> SentenceTransformerType:
    """Import and instantiate SentenceTransformer at runtime.

    Lazy import avoids loading torch at module import time.

    Args:
        model_name: HuggingFace model identifier.
        cache_folder: Local directory for caching downloaded models.

    Returns:
        A loaded SentenceTransformer instance.
    """
    from sentence_transformers import SentenceTransformer

    return cast(
        "SentenceTransformerType",
        SentenceTransformer(model_name, cache_folder=cache_folder),
    )


def _hierarchy_index(
    fragments: Mapping[str, Fragment] | None,
) -> tuple[dict[str, frozenset[str]], dict[str, tuple[str, int]]]:
    """Precompute ancestor sets and sibling positions for hierarchy filtering.

    Two derived structures keep the per-pair check in
    :meth:`EmbeddingLinker.find_resonances` O(1) amortised:

    - ``ancestors[fid]`` is the frozen set of every fragment ID reachable
      by walking ``parent_id`` upward from *fid*. Used by the
      ancestor/descendant pair check.
    - ``sibling_positions[child_id] = (parent_id, index)`` records each
      child's slot in its parent's ``child_ids`` list. Built from the
      *parent's* declaration so the index is anchored in the canonical
      sibling order (which the FEAT-021 splitter emits deterministically).

    Args:
        fragments: Mapping of fragment ID to :class:`Fragment`, or
            ``None`` when no hierarchy data is available.

    Returns:
        A tuple ``(ancestors, sibling_positions)``. Both maps are empty
        when *fragments* is ``None`` or empty — suppression then becomes
        a no-op without special-casing in the caller.
    """
    if not fragments:
        return {}, {}

    sibling_positions: dict[str, tuple[str, int]] = {}
    for parent_id, parent in fragments.items():
        for index, child_id in enumerate(parent.child_ids):
            sibling_positions[child_id] = (parent_id, index)

    ancestors: dict[str, frozenset[str]] = {}
    for fid, frag in fragments.items():
        chain: set[str] = set()
        current = frag.parent_id
        # Cycle guard: ``current in chain`` catches a self-referential or
        # circular parent_id link without raising. The vault writer never
        # produces these, but a hand-edited fragment could.
        while current and current not in chain:
            chain.add(current)
            next_frag = fragments.get(current)
            current = next_frag.parent_id if next_frag is not None else None
        ancestors[fid] = frozenset(chain)
    return ancestors, sibling_positions


def _level_lookup(
    ids: list[str],
    fragments: Mapping[str, Fragment] | None,
) -> dict[str, FragmentLevel]:
    """Return a level lookup for every embedded fragment ID.

    Missing or absent entries fall back to ``"document"`` so the
    resulting :class:`Resonance` records carry a meaningful value even
    when the caller has not threaded a fragment map through.

    Args:
        ids: Fragment IDs that appeared in the embedding map.
        fragments: Optional mapping of fragment ID to :class:`Fragment`.

    Returns:
        A mapping of fragment ID to its declared level.
    """
    if not fragments:
        return dict.fromkeys(ids, _DEFAULT_LEVEL)
    return {fid: _level_for(fid, fragments) for fid in ids}


def _level_for(fid: str, fragments: Mapping[str, Fragment]) -> FragmentLevel:
    """Return the level of *fid* in *fragments*, falling back to ``"document"``."""
    frag = fragments.get(fid)
    if frag is None:
        return _DEFAULT_LEVEL
    return frag.level


def _top_k_neighbours(
    row: NDArray[np.float32],
    i: int,
    threshold: float,
    top_k: int,
) -> list[int]:
    """Return the indices of fragment *i*'s top-*top_k* above-*threshold* neighbours.

    Excludes ``i`` itself (cosine self-similarity is 1.0). Uses
    :func:`numpy.argpartition` to select the *top_k* largest among the
    above-threshold candidates in O(c) rather than fully sorting the row, where
    *c* is the candidate count. The returned indices are unordered — the caller
    re-sorts the final edge list into the canonical ``(i, j)`` order.

    Tie-breaking is implementation-defined: ``argpartition`` is not stable, so
    when more than *top_k* candidates share the same similarity, which of the
    tied neighbours fall inside the cap is unspecified (and may differ across
    numpy versions). Edges above the cut are always exact and above threshold.

    Args:
        row: Cosine similarities of fragment *i* against every fragment.
        i: The query fragment's index (excluded from its own neighbours).
        threshold: Minimum similarity for a neighbour to qualify.
        top_k: Maximum neighbours to keep.

    Returns:
        Up to *top_k* neighbour indices, each with ``row[idx] >= threshold``.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    candidates = np.nonzero(row >= threshold)[0]
    candidates = candidates[candidates != i]
    if candidates.size == 0:
        return []
    if candidates.size > top_k:
        candidate_sims = row[candidates]
        keep = np.argpartition(candidate_sims, candidates.size - top_k)[
            candidates.size - top_k :
        ]
        candidates = candidates[keep]
    return [int(idx) for idx in candidates]


def _is_hierarchy_suppressed(
    a_id: str,
    b_id: str,
    *,
    ancestors: dict[str, frozenset[str]],
    sibling_positions: dict[str, tuple[str, int]],
    sibling_skip_window: int,
) -> bool:
    """Return whether the pair ``(a_id, b_id)`` is hierarchy-trivial.

    Suppression triggers when *either* fragment is an ancestor of the
    other (via ``parent_id`` chain), *or* both fragments share a parent
    and their indices in that parent's ``child_ids`` differ by at most
    *sibling_skip_window*. A non-positive window disables the sibling
    check; ancestor suppression always applies.

    Args:
        a_id: First fragment ID.
        b_id: Second fragment ID.
        ancestors: Precomputed ancestor sets (see :func:`_hierarchy_index`).
        sibling_positions: Precomputed sibling positions (idem).
        sibling_skip_window: Adjacent-sibling suppression radius (``>= 0``).

    Returns:
        ``True`` if the pair should be dropped from the resonance graph.
    """
    if b_id in ancestors.get(a_id, frozenset()):
        return True
    if a_id in ancestors.get(b_id, frozenset()):
        return True
    if sibling_skip_window <= 0:
        return False
    pos_a = sibling_positions.get(a_id)
    pos_b = sibling_positions.get(b_id)
    if pos_a is None or pos_b is None:
        return False
    parent_a, index_a = pos_a
    parent_b, index_b = pos_b
    if parent_a != parent_b:
        return False
    return abs(index_a - index_b) <= sibling_skip_window


@dataclass(frozen=True, eq=False)
class _ResonanceScan:
    """Everything the pair traversal needs, derived once from the raw inputs.

    Built by :meth:`EmbeddingLinker._prepare_scan` and shared verbatim by
    :meth:`~EmbeddingLinker.find_resonances` and
    :meth:`~EmbeddingLinker.count_resonances` so the two entry points
    cannot diverge on their inputs — including on how they *fail*. The
    ragged-input ``ValueError`` numpy raises while stacking ``vectors``
    happens inside the shared preparation step, so both surfaces raise it
    identically (#1337).

    ``eq=False`` because ``normalized`` is a numpy array: the generated
    ``__eq__`` would raise ``ValueError`` ("truth value of an array … is
    ambiguous") and the generated ``__hash__`` a ``TypeError``, so a frozen
    dataclass would otherwise advertise equality and hashability it cannot
    honour. Identity comparison is the honest contract — a scan is a
    one-shot bundle of derived inputs, never a key or a value to compare.

    Attributes:
        ids: Fragment IDs in the row order of ``normalized``.
        normalized: L2-normalised embedding matrix, so a dot product of
            two rows is their cosine similarity.
        threshold: Minimum cosine similarity for a pair to be emitted.
        ancestors: Precomputed ancestor sets (see :func:`_hierarchy_index`).
        sibling_positions: Precomputed sibling positions (idem).
        levels: Fragment ID to declared structural level, used only when
            materialising :class:`Resonance` records.
        sibling_skip_window: Adjacent-sibling suppression radius.
    """

    ids: list[str]
    normalized: NDArray[np.float32]
    threshold: float
    ancestors: dict[str, frozenset[str]]
    sibling_positions: dict[str, tuple[str, int]]
    levels: dict[str, FragmentLevel]
    sibling_skip_window: int
    pacer: CpuPacer | None = None

    def pace(self) -> None:
        """Consult the pass's CPU pacer, if any, between row-blocks (#2179)."""
        if self.pacer is not None:
            self.pacer.pace()


@dataclass
class _ScanStats:
    """Mutable tally the lazy pair scan writes back to its caller.

    A generator cannot return a value alongside what it yields, so the
    hierarchy-suppression count — which the exact and top-k paths both
    accumulate mid-traversal — travels in this holder instead. The caller
    owns it and reads it only after fully consuming the generator; a
    partial consumer would see a partial tally.

    Attributes:
        suppressed: Above-threshold pairs dropped as hierarchy-trivial
            (ancestor/descendant, or siblings inside the skip window).
    """

    suppressed: int = 0


def _resonances_exact(
    scan: _ResonanceScan,
    stats: _ScanStats,
) -> Iterator[tuple[int, int, float]]:
    """Lazily yield every above-threshold pair ``(i, j, similarity)``, ``i < j``.

    Computes the upper triangle one row-block at a time so peak memory is
    ``block_rows x N`` rather than the full matrix. The laziness is the
    point: :meth:`EmbeddingLinker.count_resonances` consumes this without
    ever holding an edge, which is what keeps counting allocation-free at
    35k fragments (#1337).

    Args:
        scan: Prepared inputs shared with the other entry point.
        stats: Mutable tally; ``suppressed`` is incremented in place.

    Yields:
        ``(i, j, similarity)`` triples in ascending ``(i, j)`` index order,
        where ``i`` and ``j`` index :attr:`_ResonanceScan.ids`.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    ids = scan.ids
    n = len(ids)
    block_rows = _resonance_block_rows(n)
    for start in range(0, n, block_rows):
        stop = min(start + block_rows, n)
        block_sims = scan.normalized[start:stop] @ scan.normalized.T
        for local_index, i in enumerate(range(start, stop)):
            row = block_sims[local_index]
            _settle_row(scan, i, row, i + 1)
            # Upper triangle only: fragment i against each j > i.
            above = np.nonzero(row[i + 1 :] >= scan.threshold)[0]
            for offset in above:
                j = i + 1 + int(offset)
                if _is_hierarchy_suppressed(
                    ids[i],
                    ids[j],
                    ancestors=scan.ancestors,
                    sibling_positions=scan.sibling_positions,
                    sibling_skip_window=scan.sibling_skip_window,
                ):
                    stats.suppressed += 1
                    continue
                yield i, j, float(row[j])
        del block_sims
        scan.pace()


def _resonances_topk(
    scan: _ResonanceScan,
    stats: _ScanStats,
    *,
    top_k: int,
) -> Iterator[tuple[int, int, float]]:
    """Yield each fragment's *top_k* best above-threshold neighbours.

    Bounds the edge set to O(n·k). Each directed (i -> neighbour) pick is
    folded to its undirected ``(i < j)`` form and de-duplicated, so the
    output is always a subset of the exact path's edges; the picks are then
    sorted into the same ascending ``(i, j)`` order the exact path emits.

    Unlike :func:`_resonances_exact` this is a generator for signature
    parity only — dedup-then-sort is inherently eager, so the full O(n·k)
    pick list is materialised before the first triple is yielded. That
    bound is small enough not to be the #1337 heap problem; pretending to
    stream here would only hide the allocation.

    Args:
        scan: Prepared inputs shared with the other entry point.
        stats: Mutable tally; ``suppressed`` is incremented in place.
        top_k: Maximum neighbours to keep per fragment.

    Yields:
        ``(i, j, similarity)`` triples in ascending ``(i, j)`` index order.
    """
    ids = scan.ids
    n = len(ids)
    seen: set[tuple[int, int]] = set()
    picked: list[tuple[int, int, float]] = []
    block_rows = _resonance_block_rows(n)
    for start in range(0, n, block_rows):
        stop = min(start + block_rows, n)
        block_sims = scan.normalized[start:stop] @ scan.normalized.T
        for local_index, i in enumerate(range(start, stop)):
            row = block_sims[local_index]
            _settle_row(scan, i, row, 0)
            for j in _top_k_neighbours(row, i, scan.threshold, top_k):
                lo, hi = (i, j) if i < j else (j, i)
                if (lo, hi) in seen:
                    continue
                seen.add((lo, hi))
                if _is_hierarchy_suppressed(
                    ids[lo],
                    ids[hi],
                    ancestors=scan.ancestors,
                    sibling_positions=scan.sibling_positions,
                    sibling_skip_window=scan.sibling_skip_window,
                ):
                    stats.suppressed += 1
                    continue
                picked.append((lo, hi, float(row[j])))
        del block_sims
        scan.pace()
    # Tuples sort lexicographically; (lo, hi) keys are unique (deduped via
    # ``seen``), so this yields ascending (i, j) order without a key.
    picked.sort()
    yield from picked


def _log_scan_result(scan: _ResonanceScan, stats: _ScanStats, count: int) -> None:
    """Log the outcome of a fully-consumed pair scan.

    Args:
        scan: The prepared scan that was traversed.
        stats: The tally the traversal wrote to. Only meaningful once the
            generator has been drained.
        count: Number of resonances the traversal produced.
    """
    if stats.suppressed:
        logger.info(
            "Suppressed %d hierarchy-trivial resonance(s) "
            "(ancestor/descendant or adjacent siblings within %d)",
            stats.suppressed,
            scan.sibling_skip_window,
        )
    logger.info("Found %d resonance(s)", count)


def _write_rows_locked(
    metas: Sequence[CacheRowMeta],
    matrix: NDArray[np.float32],
    path: Path,
    vault: Path | None,
) -> int:
    """Write matrix rows to *path* while the caller holds the cache's lock.

    Args:
        metas: One metadata row per matrix row.
        matrix: ``(len(metas), d)`` float32 vectors.
        path: Destination parquet; its parent must already exist.
        vault: The vault whose withdrawn fragments are left out, or ``None``
            for a cache outside a vault.

    Returns:
        The number of rows written.
    """
    import pyarrow.parquet as pq  # lazy: pyarrow lives in the [embeddings] extra

    rows = list(range(len(metas)))
    if vault is not None:
        withdrawn = _withdrawn_fragment_ids(vault)
        rows = [i for i in rows if metas[i].fragment_id not in withdrawn]
    if len(rows) == len(metas):
        table = cache_table(metas, matrix)
    else:
        table = cache_table([metas[i] for i in rows], matrix[rows])
    with atomic_replace_path(path) as staged:
        # Bounded row groups: the writer encodes one group at a time,
        # and the streaming reader decodes one at a time (#2179).
        pq.write_table(
            table,
            staged,
            compression="snappy",
            row_group_size=CACHE_ROW_GROUP_ROWS,
        )
    release_arrow_memory()
    logger.info("Saved %d embedding cache row(s) to %s", len(rows), path)
    return len(rows)


class EmbeddingLinker:
    """Generate embeddings and find semantic resonances between fragments.

    Uses sentence-transformers to encode fragment text into dense vectors,
    then computes pairwise cosine similarity to discover resonances above
    the configured threshold.

    Attributes:
        config: The embeddings configuration specifying model and threshold.
    """

    def __init__(
        self,
        config: EmbeddingsConfig,
        *,
        embedder: TextEmbedder | None = None,
    ) -> None:
        """Initialise the EmbeddingLinker with the given configuration.

        Args:
            config: Embeddings configuration with model name and
                similarity threshold.
            embedder: A non-local route to embed through instead of the local
                sentence-transformer (#1904), or ``None`` for the local
                default. When given, its pinned model and threshold replace
                the configured ones, because a threshold calibrated for one
                model's cosine distribution is meaningless for another's
                (ADR-0004 fact 2) and a writable vault config must not be able
                to move a pinned space.
        """
        self._embedder = embedder
        if embedder is not None:
            pinned = embedder.space
            overrides: dict[str, object] = {"model": pinned.model}
            if pinned.similarity_threshold is not None:
                overrides["similarity_threshold"] = pinned.similarity_threshold
            config = config.model_copy(update=overrides)
        self.config = config
        self._model: SentenceTransformerType | None = None

    @property
    def space(self) -> EmbeddingSpace:
        """The vector space this linker reads, writes and embeds in.

        Returns:
            The route's pinned space, or the local space named by the
            configured model.
        """
        if self._embedder is not None:
            return self._embedder.space
        return EmbeddingSpace(route=LOCAL_EMBEDDING_ROUTE, model=self.config.model)

    def embed_texts(
        self, items: Sequence[tuple[str, object]]
    ) -> list[list[float] | None]:
        """Embed ``(text, tier)`` items, one vector or ``None`` per item.

        On a non-local route the whole list goes to the route as one call, so
        it can batch, gate each item's tier at the chokepoint and stop at the
        first failure; a refused or unanswered item is ``None``. The local
        route embeds each text exactly as :meth:`generate_embedding` always
        has — one encode per text, tier ignored, because nothing leaves the
        device — so its vectors are bit-identical to the pre-#1904 path.

        Args:
            items: ``(text, tier)`` pairs, in the order vectors are wanted.

        Returns:
            One entry per item, aligned with *items*.
        """
        if self._embedder is not None:
            return self._embedder.embed(items)
        return [self.generate_embedding(text) for text, _tier in items]

    def load_model(self) -> SentenceTransformerType:
        """Load the sentence-transformer model, caching after first call.

        Returns:
            The loaded SentenceTransformer model instance.

        Raises:
            EmbeddingModelUnavailableError: When the underlying
                ``sentence_transformers.SentenceTransformer(...)`` call
                fails (model weights missing and no network, corrupt
                cache, torch import error, …). The message names the
                model and points at the remediation so the operator does
                not have to read a torch stack trace (GAP-008).
        """
        if self._model is None:
            logger.info("Loading embedding model '%s'", self.config.model)
            try:
                self._model = _load_sentence_transformer(
                    self.config.model,
                    self.config.cache_dir,
                )
            except Exception as exc:
                # GAP-008: any underlying-library failure (OSError,
                # RuntimeError, ImportError from torch, …) becomes a
                # typed error so callers can branch on identity rather
                # than parsing third-party messages.
                cache_hint = (
                    f"cache directory {self.config.cache_dir!r}"
                    if self.config.cache_dir
                    else "the default sentence-transformers cache directory"
                )
                msg = (
                    f"sentence-transformers could not load embedding model "
                    f"{self.config.model!r}. The model weights are usually "
                    f"downloaded automatically on first use; this failure "
                    f"typically means the host has no network access on the "
                    f"first run, or the weights in {cache_hint} are corrupt. "
                    f"Remediation: run `creek link --method embeddings` once "
                    f"on a machine with network access to populate the cache, "
                    f"then copy the cache directory to the offline host. "
                    f"Underlying error: {exc!s}"
                )
                raise EmbeddingModelUnavailableError(msg) from exc
        return self._model

    def generate_embedding(self, text: str, *, tier: object = None) -> list[float]:
        """Generate a vector embedding for a single text string.

        Args:
            text: The text to encode.
            tier: The text's privacy tier. Ignored on the local route; on a
                non-local route it is handed to the chokepoint, and the
                default ``None`` is untiered and therefore refused (#2016).

        Returns:
            A list of floats representing the embedding vector.

        Raises:
            EmbeddingRefusedError: When a non-local route produced no vector.
        """
        if self._embedder is not None:
            vector = self._embedder.embed([(text, tier)])[0]
            if vector is None:
                raise EmbeddingRefusedError(_ROUTE_REFUSED)
            return vector
        import numpy as np  # lazy: numpy lives in the [embeddings] extra

        raw = self.load_model().encode(text)
        embedding = np.asarray(raw, dtype=np.float32)
        return [float(x) for x in embedding]

    def generate_embeddings(
        self,
        fragments: list[Fragment],
        *,
        existing_ids: set[str] | None = None,
        texts: Mapping[str, str] | None = None,
    ) -> dict[str, list[float]]:
        """Generate vector embeddings for a list of fragments.

        Encodes each fragment's text using the configured
        sentence-transformer model.  Fragments whose IDs appear in
        *existing_ids* are skipped (incremental mode).

        Args:
            fragments: List of fragments to generate embeddings for.
            existing_ids: Fragment IDs to skip (already embedded).
            texts: Each fragment's embedding text by id, built by the caller
                through :mod:`creek.embedding_text` (#2311), or ``None`` for
                the title recipe's
                :func:`~creek.embedding_text.fragment_embedding_text`, as a
                caller with no body in hand embeds (#2312). When given, it
                must hold every fragment not skipped.

        Returns:
            A mapping of fragment IDs to their embedding vectors.
        """
        if not fragments:
            return {}

        skip = existing_ids or set()
        to_embed = [f for f in fragments if f.id not in skip]

        if not to_embed:
            logger.info("All %d fragment(s) already embedded, skipping", len(fragments))
            return {}

        logger.info(
            "Generating embeddings for %d fragment(s) using model '%s'",
            len(to_embed),
            self.config.model,
        )

        if self._embedder is not None:
            return self._route_embeddings(to_embed, texts)

        import numpy as np  # lazy: numpy lives in the [embeddings] extra

        model = self.load_model()
        show_progress = logger.isEnabledFor(logging.INFO)
        raw = model.encode(
            [_text_of(f, texts) for f in to_embed],
            show_progress_bar=show_progress,
            batch_size=self.config.batch_size,
        )
        vectors = np.asarray(raw, dtype=np.float32)

        return {
            frag.id: [float(x) for x in vectors[i]] for i, frag in enumerate(to_embed)
        }

    def admitted(self, fragments: Sequence[Fragment]) -> int:
        """Return how many of *fragments* this linker's route may answer.

        The local route answers every fragment. A non-local route answers
        only the fragments its chokepoint does not refuse by tier, so a batch
        that comes back short of this count is a route that stopped — not a
        batch of tiers it was never allowed to see.

        Args:
            fragments: Fragments about to be embedded.

        Returns:
            The number of vectors a route that did not stop would return.
        """
        return sum(not self.refuses(fragment) for fragment in fragments)

    def refuses(self, fragment: Fragment) -> bool:
        """Return whether this linker's route may never be sent *fragment*.

        Args:
            fragment: A fragment about to be embedded.

        Returns:
            ``False`` on the local route, which sends nothing; on a non-local
            route, whether its chokepoint refuses the fragment's own tier.
        """
        return self.refuses_tier(fragment.privacy_tier)

    def refuses_tier(self, tier: object) -> bool:
        """Return whether this linker's route may never be sent content of *tier*.

        Args:
            tier: A privacy tier, as a member or its value.

        Returns:
            ``False`` on the local route; on a non-local route, its
            chokepoint's answer for *tier*.
        """
        return self._embedder is not None and self._embedder.refuses(tier)

    def _route_embeddings(
        self, fragments: list[Fragment], texts: Mapping[str, str] | None = None
    ) -> dict[str, list[float]]:
        """Embed *fragments* through the non-local route, each with its own tier.

        The fragment's own ``privacy_tier`` is what reaches the chokepoint —
        never a batch-level tier — so an INTIMATE fragment is refused before
        any request is built, and a fragment the route did not answer is
        simply absent: the next pass embeds it (content-hash freshness), which
        is what makes an interrupted re-embed resumable.

        Args:
            fragments: Fragments still needing a vector.
            texts: Their embedding texts by id, or ``None`` for
                :func:`fragment_embedding_text`.

        Returns:
            Fragment ID to vector, for every fragment the route answered.
        """
        items = [(_text_of(f, texts), f.privacy_tier) for f in fragments]
        vectors = self.embed_texts(items)
        embedded = {
            frag.id: vector
            for frag, vector in zip(fragments, vectors, strict=True)
            if vector is not None
        }
        if len(embedded) < len(fragments):
            logger.warning(
                "Embedding route answered %d of %d fragment(s); the rest were "
                "refused by tier or left for the next pass.",
                len(embedded),
                len(fragments),
            )
        return embedded

    def save_cache(
        self,
        entries: Mapping[str, CachedEmbedding],
        path: Path,
    ) -> None:
        """Persist freshness-aware cache entries as a parquet file.

        Each entry carries the fragment ID, content hash, model name,
        embedding vector, and computation timestamp so a subsequent load
        can revalidate per fragment rather than treating the file as
        opaque.

        The parquet is staged beside *path* and committed with
        ``os.replace``, so a write that fails part-way leaves any
        previous cache byte-intact (#1441).

        Args:
            entries: Mapping of fragment ID to :class:`CachedEmbedding`.
            path: Destination parquet path; parent dirs must already exist.
        """
        import pyarrow as pa  # lazy: pyarrow lives in the [embeddings] extra
        import pyarrow.parquet as pq

        vault = _cache_vault(path)
        with _cache_lock(path):
            selected = entries
            if vault is not None:
                withdrawn = _withdrawn_fragment_ids(vault)
                selected = {
                    fragment_id: entry
                    for fragment_id, entry in entries.items()
                    if fragment_id not in withdrawn
                }
            self._save_cache_locked(selected, path, pa=pa, pq=pq)

    @staticmethod
    def _save_cache_locked(
        entries: Mapping[str, CachedEmbedding],
        path: Path,
        *,
        pa: Any,
        pq: Any,
    ) -> None:
        """Replace one cache from a caller holding its canonical lock."""
        rows = list(entries.values())
        table = pa.table(
            {
                "fragment_id": pa.array(
                    [row.fragment_id for row in rows],
                    type=pa.string(),
                ),
                "content_hash": pa.array(
                    [row.content_hash for row in rows],
                    type=pa.string(),
                ),
                "model_name": pa.array(
                    [row.model_name for row in rows],
                    type=pa.string(),
                ),
                "embedding": pa.array(
                    [row.vector for row in rows],
                    type=pa.list_(pa.float32()),
                ),
                "computed_at": pa.array(
                    [row.computed_at for row in rows],
                    type=pa.timestamp("us", tz="UTC"),
                ),
                # The vector space each row was written in (#1904), so a
                # route, model, dimensionality or threshold change is a
                # detectable mismatch rather than a silent mixing of spaces.
                "route": pa.array([row.route for row in rows], type=pa.string()),
                "dimensions": pa.array(
                    [row.dimensions for row in rows],
                    type=pa.int32(),
                ),
                "similarity_threshold": pa.array(
                    [row.similarity_threshold for row in rows],
                    type=pa.float64(),
                ),
            },
        )
        # Staged beside the target and swapped in, so a write that dies
        # part-way — full disk, ``SIGKILL`` — leaves the previous cache
        # intact rather than destroying a corpus-wide embed (#1441).
        with atomic_replace_path(path) as staged:
            pq.write_table(table, staged, compression="snappy")
        logger.info("Saved %d embedding cache row(s) to %s", len(rows), path)

    def load_cache(self, path: Path) -> dict[str, CachedEmbedding]:
        """Load freshness-aware cache entries from a parquet file.

        Only entries written in this linker's :attr:`space` are kept — a
        model swap, a route switch (local to pool or back), or a change of
        pinned dimensionality or threshold fully invalidates them, so the
        next run recomputes rather than comparing vectors across spaces
        (#1904). A row written before the space was recorded is a local-route
        row, which preserves every self-hosted vault's existing cache.

        Args:
            path: Parquet file produced by :meth:`save_cache`.

        Returns:
            Mapping of fragment ID to :class:`CachedEmbedding`. Empty if
            the file does not exist (treated as a cache miss so the
            engine can fall through to a full recompute without raising),
            and empty on a non-local route whose host has no parquet reader
            — that route can still embed live, and a cache it cannot read is
            only a cost, never a different answer.
        """
        if not path.exists():
            return {}
        try:
            import pyarrow.parquet as pq  # lazy: pyarrow lives in [embeddings]
        except ImportError:
            if self._embedder is None:
                raise
            logger.warning("No parquet reader on this host; embedding live only")
            return {}

        data = pq.read_table(path).to_pylist()
        space = self.space
        result: dict[str, CachedEmbedding] = {}
        skipped = 0
        for row in data:
            entry = _cached_row(row)
            if not space.admits(entry):
                skipped += 1
                continue
            result[entry.fragment_id] = entry
        if skipped:
            logger.info(
                "Discarded %d cached embedding(s) from other vector space(s); "
                "active model is '%s'",
                skipped,
                space.model,
            )
        logger.info("Loaded %d embedding cache row(s) from %s", len(result), path)
        return result

    def load_cache_into(
        self,
        path: Path,
        store: GrowingMatrix,
        keep: Callable[[CacheRowMeta], bool] | None = None,
    ) -> dict[str, CacheRowMeta]:
        """Copy the admitted cache rows *keep* accepts straight into *store*.

        The bulk pass's reader (#2179). The metadata is read first, without
        the vectors, so the rows to keep are known before any vector is
        decoded; the ``embedding`` column is then streamed a batch at a time
        and only the kept rows are copied into the caller's matrix. The
        whole column never exists in memory at once — not as Python lists,
        and not as one decoded Arrow buffer either.

        A row is admitted under exactly :meth:`load_cache`'s rule, and when an
        id appears twice the later row wins, as it does there. Reads every
        parquet :meth:`save_cache` or :meth:`save_cache_matrix` has written,
        a legacy pre-#1904 one included.

        Args:
            path: The cache parquet.
            store: The matrix the kept rows are appended to, in file order.
            keep: Narrows the admitted rows further (the bulk pass keeps only
                rows still fresh for their fragment), or ``None`` for all.

        Returns:
            Fragment ID to metadata, for exactly the rows appended. Empty
            when the file is missing, or on a non-local route whose host has
            no parquet reader.

        Raises:
            ValueError: When the cache is malformed (a row with no vector, or
                rows of unequal length) — read by the caller as unreadable.
        """
        if not self._cache_readable(path):
            return {}
        metas = [_cache_row_meta(row) for row in read_cache_meta(path)]
        wanted = set(self._admitted_rows(metas, keep).values())
        taken = self._stream_rows(path, metas, wanted, store)
        logger.info("Loaded %d embedding cache row(s) from %s", len(taken), path)
        return taken

    def load_cache_vectors(self, path: Path) -> CachedVectors:
        """Load the admitted cache rows as one float32 matrix (#2190).

        The compact twin of :meth:`load_cache` for a reader that keeps the
        cache (the grounding path): the same rows admitted — this linker's
        space only, the later row winning for a repeated id — and the same
        floats, held as matrix rows beside an id to ``content_hash`` table
        rather than one ``list[float]`` per row. Streamed through
        :meth:`load_cache_into`'s reader, so the whole column is never
        decoded at once either.

        Args:
            path: The cache parquet.

        Returns:
            The admitted rows. Empty when the file is missing, or on a
            non-local route whose host has no parquet reader.

        Raises:
            ValueError: When the cache is malformed (a row with no vector, or
                rows of unequal length).
        """
        if not self._cache_readable(path):
            return CachedVectors.empty()
        metas = [_cache_row_meta(row) for row in read_cache_meta(path)]
        wanted = set(self._admitted_rows(metas, None).values())
        store = GrowingMatrix(len(wanted))
        taken = self._stream_rows(path, metas, wanted, store)
        logger.info("Loaded %d embedding cache row(s) from %s", len(taken), path)
        return CachedVectors(
            vectors=store.view(),
            content_hashes={fid: meta.content_hash for fid, meta in taken.items()},
        )

    def _cache_readable(self, path: Path) -> bool:
        """Return whether *path* exists and this host can read parquet.

        Args:
            path: The cache parquet.

        Returns:
            ``False`` when the file is missing, or on a non-local route whose
            host has no parquet reader — that route can still embed live.

        Raises:
            ImportError: When the local route has no parquet reader.
        """
        if not path.exists():
            return False
        try:
            importlib.import_module("pyarrow.parquet")
        except ImportError:
            if self._embedder is None:
                raise
            logger.warning("No parquet reader on this host; embedding live only")
            return False
        return True

    def _stream_rows(
        self,
        path: Path,
        metas: Sequence[CacheRowMeta],
        wanted: set[int],
        store: GrowingMatrix,
    ) -> dict[str, CacheRowMeta]:
        """Copy the *wanted* file rows' vectors into *store*, a block at a time.

        Args:
            path: The cache parquet.
            metas: Every row's metadata, in file order.
            wanted: The file rows to copy.
            store: The matrix the rows are appended to.

        Returns:
            Fragment ID to metadata, for exactly the rows appended.

        Raises:
            ValueError: When the cache is malformed.
        """
        taken: dict[str, CacheRowMeta] = {}
        for first, block in iter_cache_vectors(path):
            if not self.space.admits_length(block.shape[1]):
                break
            rows = [i for i in range(first, first + len(block)) if i in wanted]
            if rows:
                store.extend(
                    [metas[i].fragment_id for i in rows],
                    block[[i - first for i in rows]],
                )
                taken.update((metas[i].fragment_id, metas[i]) for i in rows)
        release_arrow_memory()
        return taken

    def _admitted_rows(
        self,
        metas: Sequence[CacheRowMeta],
        keep: Callable[[CacheRowMeta], bool] | None,
    ) -> dict[str, int]:
        """Return the row number to read for each admitted id, the last winning.

        The vector-length half of the space rule needs the vectors, so it is
        applied while streaming them (:meth:`EmbeddingSpace.admits_length`).

        Args:
            metas: Every row's metadata, in file order.
            keep: The caller's further filter, or ``None``.

        Returns:
            Fragment ID to the file row to copy.
        """
        space = self.space
        chosen: dict[str, int] = {}
        skipped = 0
        for i, meta in enumerate(metas):
            if not space.admits_meta(
                route=meta.route,
                model_name=meta.model_name,
                dimensions=meta.dimensions,
                similarity_threshold=meta.similarity_threshold,
            ):
                skipped += 1
                continue
            chosen.pop(meta.fragment_id, None)
            chosen[meta.fragment_id] = i
        if skipped:
            logger.info(
                "Discarded %d cached embedding(s) from other vector space(s); "
                "active model is '%s'",
                skipped,
                space.model,
            )
        if keep is None:
            return chosen
        # The caller's filter judges each id's *winning* row, so a stale later
        # row is not rescued by a fresh earlier one — as in :meth:`load_cache`.
        return {fid: i for fid, i in chosen.items() if keep(metas[i])}

    def save_cache_matrix(
        self,
        metas: Sequence[CacheRowMeta],
        matrix: NDArray[np.float32],
        path: Path,
    ) -> int:
        """Persist rows held as a matrix, in :meth:`save_cache`'s exact format.

        Same lock, same withdrawn-fragment filter and same staged
        ``os.replace`` as :meth:`save_cache`; only the representation the
        rows arrive in differs (#2179).

        Args:
            metas: One metadata row per matrix row.
            matrix: ``(len(metas), d)`` float32 vectors.
            path: Destination parquet; parent dirs must already exist.

        Returns:
            The number of rows written.
        """
        with _cache_lock(path):
            return _write_rows_locked(metas, matrix, path, _cache_vault(path))

    def save_cache_checkpoint(
        self,
        metas: Sequence[CacheRowMeta],
        matrix: NDArray[np.float32],
        cache_path: Path,
    ) -> int:
        """Append one checkpoint batch beside *cache_path*, not into it (#2193).

        The batch lands as the next numbered parquet in
        :func:`cache_checkpoint_dir`, under the cache's own lock and
        withdrawn-fragment filter, so a checkpoint writes only the rows it
        adds. :meth:`fold_cache_checkpoints` later folds them into the cache.

        Args:
            metas: One metadata row per matrix row.
            matrix: ``(len(metas), d)`` float32 vectors of this batch only.
            cache_path: The cache the checkpoint belongs to.

        Returns:
            The number of rows written.
        """
        directory = cache_checkpoint_dir(cache_path)
        with _cache_lock(cache_path):
            directory.mkdir(parents=True, exist_ok=True)
            written = cache_checkpoint_files(cache_path)
            sequence = int(written[-1].stem) + 1 if written else 1
            return _write_rows_locked(
                metas,
                matrix,
                directory / f"{sequence:06d}.parquet",
                _cache_vault(cache_path),
            )

    def fold_cache_checkpoints(
        self,
        metas: Sequence[CacheRowMeta],
        matrix: NDArray[np.float32],
        cache_path: Path,
    ) -> int:
        """Replace the cache with the pass's rows, then drop its checkpoints.

        *metas* and *matrix* must already hold every checkpointed row the
        pass read back: the fold is the one full rewrite a pass makes (#2193),
        written by :meth:`save_cache_matrix`'s writer under one hold of the
        lock, so no reader sees the checkpoints gone before the cache has
        their rows.

        Args:
            metas: One metadata row per matrix row.
            matrix: ``(len(metas), d)`` float32 vectors.
            cache_path: The cache parquet; parent dirs must already exist.

        Returns:
            The number of rows written to the cache.
        """
        with _cache_lock(cache_path):
            written = _write_rows_locked(
                metas, matrix, cache_path, _cache_vault(cache_path)
            )
            _discard_checkpoints_locked(cache_path)
            return written

    def cache_metas(
        self,
        fragments: Sequence[Fragment],
        *,
        dimensions: int,
        computed_at: datetime,
        hashes: Mapping[str, str] | None = None,
    ) -> list[CacheRowMeta]:
        """Return the cache metadata for vectors just computed for *fragments*.

        The matrix twin of :meth:`build_cache_entries`, field for field.

        Args:
            fragments: The fragments embedded, in the vectors' row order.
            dimensions: The vectors' length, recorded on every row.
            computed_at: When the vectors were produced.
            hashes: The hash of the text each fragment was embedded from, by
                id (#2311), or ``None`` for :func:`fragment_embedding_text`'s.

        Returns:
            One :class:`CacheRowMeta` per fragment.
        """
        space = self.space
        return [
            CacheRowMeta(
                fragment_id=frag.id,
                content_hash=(
                    content_hash_for_text(fragment_embedding_text(frag))
                    if hashes is None
                    else hashes[frag.id]
                ),
                model_name=space.model,
                computed_at=computed_at,
                route=space.route,
                dimensions=dimensions,
                similarity_threshold=self.config.similarity_threshold,
            )
            for frag in fragments
        ]

    def build_cache_entries(
        self,
        fragments: list[Fragment],
        vectors: Mapping[str, list[float]],
        *,
        hashes: Mapping[str, str] | None = None,
    ) -> dict[str, CachedEmbedding]:
        """Pair freshly-computed vectors with their freshness metadata.

        Each row's hash is the caller's, or else that of the title recipe's
        text, built by :func:`creek.embedding_text.fragment_embedding_text`
        (#2312): the twin of :meth:`generate_embeddings` called without
        ``texts``.

        Args:
            fragments: Fragments whose embeddings were just computed.
            vectors: Mapping of fragment ID to embedding vector for the
                fragments that were actually re-encoded this run.
            hashes: The hash of the text each vector was embedded from, by
                id (#2313), or ``None`` for the title recipe's.

        Returns:
            Mapping of fragment ID to :class:`CachedEmbedding` covering
            every fragment present in ``vectors``.
        """
        computed_at = datetime.now(tz=UTC)
        by_id = {f.id: f for f in fragments}
        space = self.space
        return {
            frag_id: CachedEmbedding(
                fragment_id=frag_id,
                content_hash=(
                    content_hash_for_text(fragment_embedding_text(by_id[frag_id]))
                    if hashes is None
                    else hashes[frag_id]
                ),
                model_name=space.model,
                vector=vector.copy(),
                computed_at=computed_at,
                route=space.route,
                dimensions=len(vector),
                similarity_threshold=self.config.similarity_threshold,
            )
            for frag_id, vector in vectors.items()
        }

    def find_resonances(
        self,
        embeddings: Mapping[str, list[float]],
        fragments: Mapping[str, Fragment] | None = None,
        *,
        sibling_skip_window: int = 2,
    ) -> list[Resonance]:
        """Find semantic resonances between fragments via cosine similarity.

        Computes pairwise cosine similarity for all embedding pairs and
        returns those above the configured threshold. When *fragments*
        is provided, FEAT-024 hierarchy-aware suppression applies:

        - Pairs where one fragment is an ancestor of the other (via the
          ``parent_id`` chain) are dropped — same text at two granularities
          is not a resonance.
        - Pairs sharing a ``parent_id`` whose positions in the parent's
          ``child_ids`` differ by at most *sibling_skip_window* are
          dropped as topically continuous neighbours.

        With no *fragments* mapping (the flat-fragment contract) the
        suppression is inert and behaviour is identical to pre-FEAT-024.

        Callers that only need the edge total should use
        :meth:`count_resonances`, which walks the same traversal without
        building a :class:`Resonance` per pair.

        Args:
            embeddings: Mapping of fragment IDs to their embedding vectors.
            fragments: Optional mapping of fragment ID to :class:`Fragment`
                used for hierarchy-aware suppression and level metadata.
            sibling_skip_window: Adjacent-sibling suppression radius;
                ``0`` disables sibling suppression (ancestor suppression
                still applies).

        Returns:
            A list of :class:`Resonance` records, one per qualifying pair,
            in ascending ``(i, j)`` fragment-index order.
        """
        scan = self._prepare_scan(embeddings, fragments, sibling_skip_window)
        if scan is None:
            return []

        stats = _ScanStats()
        # The comprehension drains the generator, so ``stats.suppressed`` is
        # complete by the time it is logged. A future *partial* consumer of
        # :meth:`_scan_pairs` would see only a partial tally.
        resonances = [
            Resonance(
                fragment_a_id=scan.ids[i],
                fragment_b_id=scan.ids[j],
                similarity=similarity,
                from_level=scan.levels[scan.ids[i]],
                to_level=scan.levels[scan.ids[j]],
            )
            for i, j, similarity in self._scan_pairs(scan, stats)
        ]
        _log_scan_result(scan, stats, len(resonances))
        return resonances

    def count_resonances(
        self,
        embeddings: Mapping[str, list[float]],
        fragments: Mapping[str, Fragment] | None = None,
        *,
        sibling_skip_window: int = 2,
        pacer: CpuPacer | None = None,
        consume: bool = False,
    ) -> int:
        """Count the resonances :meth:`find_resonances` would return.

        Returns exactly ``len(find_resonances(...))`` for the same inputs,
        including identical hierarchy suppression, discovery strategy and
        failure modes — both entry points derive their inputs from the same
        :meth:`_prepare_scan` and walk the same generator.

        It exists because the count is sometimes all a caller wants.
        ``creek link --method embeddings`` reports the similarity-edge
        total and then discards the edges: nothing in the codebase persists
        a :class:`Resonance`. Materialising one Pydantic model per edge just
        to call :func:`len` on the list costs a measured ~1,017 bytes per
        edge, which extrapolates to tens of gigabytes of heap at the
        documented 35k-fragment scale. This path allocates nothing per edge
        (#1337).

        Args:
            embeddings: Mapping of fragment IDs to their embedding vectors.
            fragments: Optional mapping of fragment ID to :class:`Fragment`
                used for hierarchy-aware suppression.
            sibling_skip_window: Adjacent-sibling suppression radius;
                ``0`` disables sibling suppression (ancestor suppression
                still applies).
            pacer: Consulted after every row-block, to hold the scan to a
                CPU duty cycle on a managed vault; ``None`` runs unpaced.
            consume: When *embeddings* is an
                :class:`~creek.link.vector_matrix.EmbeddingMatrix` the caller
                is finished with, normalise its rows in place rather than into
                a second full-size copy (#2179). The matrix is left
                L2-normalised. Ignored for any other mapping.

        Returns:
            The number of qualifying resonance edges.
        """
        scan = self._prepare_scan(
            embeddings, fragments, sibling_skip_window, pacer=pacer, consume=consume
        )
        if scan is None:
            return 0

        stats = _ScanStats()
        count = sum(1 for _ in self._scan_pairs(scan, stats))
        _log_scan_result(scan, stats, count)
        return count

    def _prepare_scan(
        self,
        embeddings: Mapping[str, list[float]],
        fragments: Mapping[str, Fragment] | None,
        sibling_skip_window: int,
        *,
        pacer: CpuPacer | None = None,
        consume: bool = False,
    ) -> _ResonanceScan | None:
        """Derive the inputs both resonance entry points traverse.

        Shared so :meth:`find_resonances` and :meth:`count_resonances`
        cannot drift on normalisation, hierarchy indexing, the threshold or
        the too-small-to-pair guard — and so a malformed corpus (vectors of
        unequal length) raises from the same place on both (#1337).

        Args:
            embeddings: Mapping of fragment IDs to their embedding vectors.
            fragments: Optional mapping of fragment ID to :class:`Fragment`.
            sibling_skip_window: Adjacent-sibling suppression radius.
            pacer: The scan's CPU pacer, or ``None``.
            consume: Normalise an :class:`EmbeddingMatrix` in place.

        Returns:
            A :class:`_ResonanceScan`, or ``None`` when fewer than two
            embeddings were supplied — no pair can exist, so the caller
            returns its empty answer without logging a traversal.
        """
        ids = list(embeddings.keys())
        if len(ids) < 2:
            return None

        logger.info(
            "Finding resonances among %d embedding(s) with threshold %.2f",
            len(ids),
            self.config.similarity_threshold,
        )

        import numpy as np  # lazy: numpy lives in the [embeddings] extra

        # An :class:`EmbeddingMatrix` already is the stacked float32 matrix;
        # rebuilding it from per-id lists would box every float again (#2179).
        vectors = (
            embeddings.matrix
            if isinstance(embeddings, EmbeddingMatrix)
            else np.array([embeddings[id_] for id_ in ids], dtype=np.float32)
        )
        # Block by block: a whole-matrix norm squares every vector into a
        # temporary as large as the matrix (#2300).
        norms = clamped_row_norms(vectors)
        if consume and isinstance(embeddings, EmbeddingMatrix):
            # Same float32 division, written over the caller's own rows.
            normalized = np.divide(vectors, norms, out=vectors)
        else:
            normalized = vectors / norms

        ancestors, sibling_positions = _hierarchy_index(fragments)
        return _ResonanceScan(
            ids=ids,
            normalized=normalized,
            threshold=self.config.similarity_threshold,
            ancestors=ancestors,
            sibling_positions=sibling_positions,
            levels=_level_lookup(ids, fragments),
            sibling_skip_window=sibling_skip_window,
            pacer=pacer,
        )

    def _scan_pairs(
        self,
        scan: _ResonanceScan,
        stats: _ScanStats,
    ) -> Iterator[tuple[int, int, float]]:
        """Dispatch to the configured pair-discovery strategy.

        ``exact`` (default) emits every above-threshold pair; ``topk`` keeps
        only each fragment's k best neighbours. Both compute similarities one
        row-block at a time via vectorized matmul (never the full NxN matrix)
        and emit pairs in ascending ``(i, j)`` index order.

        Args:
            scan: Prepared inputs from :meth:`_prepare_scan`.
            stats: Mutable tally the chosen strategy writes suppression
                counts into.

        Returns:
            An iterator of ``(i, j, similarity)`` triples.
        """
        if self.config.resonance_method == "topk":
            return _resonances_topk(scan, stats, top_k=self.config.resonance_top_k)
        return _resonances_exact(scan, stats)
