"""Vault-driven linking engine for the ``creek link`` command.

Builds the working set of ``<vault>/01-Fragments/`` from the sidecar index
(#2199, #2201) — each row's bodiless skeleton, no file opened — dispatches to the
chosen linker stage (embeddings, eddies, or threads), and reports
the resulting link count back to the CLI. Honours ``--rebuild`` by deleting
the cached embeddings parquet so the embedding linker recomputes from
scratch.

The eddies and threads linkers materialise their output inline — they write
one markdown page per detected cluster/thread (under ``03-Eddies/`` /
``02-Threads/{status}/``) and update each member fragment's ``eddies:`` /
``threads:`` frontmatter with the corresponding wiki-link, so the CLI's
summary counts match what operators see on disk.

Each page is named by a model (#2159): between detection and the write,
:func:`creek.link.cluster_names.name_clusters` asks the pass's
:class:`~creek.link.cluster_names.ClusterNamer`, within each member's privacy
tier. A cluster no model named keeps its structural placeholder, tagged
``needs-name``, and is counted in :attr:`LinkSummary.names_pending`.
"""

from __future__ import annotations

import importlib
import logging
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, Generic, Protocol, TypeAlias, TypeVar

import frontmatter

from creek._fsio import atomic_rewrite_text
from creek.classify.privacy_filter import tier_sensitivity
from creek.embedding_text import embedding_hash
from creek.link.cluster_names import (
    ClusterNamer,
    NamingOutcome,
    drop_placeholder_pages,
    existing_pages,
    name_clusters,
    rename_member_links,
    replaced_links,
)
from creek.link.eddies import EddyDetector
from creek.link.edge_memo import (
    edge_memo_path,
    read_edge_memo,
    scan_fingerprint,
    write_edge_memo,
)
from creek.link.embeddings import (
    LOCAL_EMBEDDING_ROUTE,
    EmbeddingLinker,
    EmbeddingModelUnavailableError,
    cache_checkpoint_files,
    discard_cache_checkpoints,
    embeddings_cache_path,
    recipe_for_route,
)
from creek.link.recipe_rows import (
    TITLE_INPUTS,
    EmbeddingInputs,
    EmbeddingSource,
    PassRows,
)
from creek.link.thread_windows import (
    read_window_memo,
    threads_memo_path,
    write_window_memo,
)
from creek.link.threads import ThreadDetector
from creek.link.vector_matrix import GrowingMatrix
from creek.vault.index import index_fragment_written, open_index
from creek.vault.mutations import (
    ContentMutationHold,
    Fingerprint,
    file_fingerprint,
    hold_content_mutation_in_batches,
)
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, try_load_fragment
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from contextlib import AbstractContextManager

    import numpy as np
    from numpy.typing import NDArray

    from creek._pacing import CpuPacer
    from creek.config import CreekConfig
    from creek.link.embeddings import TextEmbedder
    from creek.link.vector_matrix import CacheRowMeta
    from creek.models import Fragment
    from creek.vault.index import IndexedFragment


class _Materialisable(Protocol):
    """A detected link model that can be written to the vault as a page.

    Both :class:`~creek.models.Eddy` and :class:`~creek.models.Thread` satisfy
    this — the generic materialiser needs an ``id`` and ``title`` for logging,
    and the naming step sets ``title`` and ``tags`` (#2159).
    """

    id: str
    title: str
    tags: list[str]


_M = TypeVar("_M", bound=_Materialisable)

logger = logging.getLogger(__name__)

_CACHE_STACK_MODULES: tuple[str, ...] = ("numpy", "pyarrow.parquet")
"""Modules the bulk pass needs whatever the route: similarity maths and cache.

Both ship in the ``embeddings-cache`` extra, which the managed image installs
without the local model (#1904).
"""

EMBEDDING_CHECKPOINT_BATCH: Final[int] = 256
"""Fragments embedded between two cache checkpoints of the bulk pass.

Each batch is checkpointed as it finishes rather than once at the end, so a
pass killed, timed out or restarted part-way keeps every finished batch and a
retry embeds only what is left. Before this, a cold pass over a ~13k-fragment
vault persisted nothing until the last vector, and no retry ever converged.
A checkpoint appends only its own batch beside the cache, and the pass folds
them into the cache once, at its end (#2193), so the vectors written stay
linear in the corpus however small the batch.
"""


LINK_REWRITE_BATCH_SIZE: Final[int] = 25
"""Member fragments stamped per content-lock hold by the eddies/threads stages.

A big cluster's members are rewritten a batch at a time, with the lock let go
between batches (#2202), so a journal save waits for one batch of rewrites
rather than for every member of every cluster.
"""

_FRAGMENTS_SUBTREE: Final[str] = "01-Fragments"
"""The corpus subtree the link stages cover."""

_Seen: TypeAlias = "tuple[Path, Fingerprint | None]"
"""Where a fragment was loaded from, and its file's fingerprint then (#2202)."""


def _unlocked(hold: ContentMutationHold | None) -> AbstractContextManager[None]:
    """Let *hold* go for a block, or do nothing when there is no hold.

    ``None`` is the direct caller of a stage helper (a test, or a tool that
    owns its own boundary): it keeps whatever it holds for the whole call.

    Args:
        hold: The pass's content-lock hold, or ``None``.

    Returns:
        A context manager that releases the lock for its block.
    """
    return nullcontext() if hold is None else hold.released()


@dataclass(frozen=True)
class LinkSummary:
    """Counts produced by a single ``creek link`` run.

    The structured fields make the contract per-method explicit so the
    CLI can phrase what actually happened — pairwise similarity edges
    computed in memory are *not* per-fragment frontmatter links, and an
    eddy cluster *detected* in memory is not the same as an eddy file
    *written* to disk. ``link_count`` is preserved as a back-compat
    mirror of the method-specific count; it is the field that must never
    be used as an operator-facing "how much was persisted" number.

    Attributes:
        method: Linker that was run (``embeddings`` / ``eddies`` /
            ``threads``).
        fragment_count: Number of fragments loaded from the vault.
        link_count: Generic count for back-compat; mirrors the
            method-specific count (resonance edges, eddies detected, or
            threads detected).
        similarity_edges: Pairwise cosine-similarity edges discovered in
            memory. **Not persisted** — the parquet caches the embedding
            *vectors*, not the edges between them, and there is no
            resonance writer to persist them to (#1303). Only populated
            for ``method == "embeddings"`` (zero elsewhere).
        eddies_detected: Eddy clusters returned by the detector. Only
            populated for ``method == "eddies"``.
        eddies_written: Eddy markdown files persisted under
            ``03-Eddies/`` by the materialisation step. Equal to
            ``eddies_detected`` when every write succeeds; smaller when
            duplicate-id collisions short-circuit a write or the writer
            fails. Only populated for ``method == "eddies"``.
        member_fragments_updated: Fragments whose on-disk ``eddies:`` or
            ``threads:`` frontmatter was rewritten to include a new wiki-link.
            Populated for ``method == "eddies"`` and ``method == "threads"``.
        threads_detected: Narrative threads returned by the detector. Only
            populated for ``method == "threads"``.
        threads_written: Thread markdown pages persisted under
            ``02-Threads/{status}/`` by the materialisation step. Equal to
            ``threads_detected`` when every write succeeds; smaller when a
            write fails. Only populated for ``method == "threads"``.
        largest_cluster_fragments: Member count of the biggest eddy or
            thread emitted. The operator-visible proof that no cluster
            swallowed the vault (issue #880); ``0`` when nothing was
            detected.
        clusters_split: Clusters that exceeded the configured ceiling and
            were re-clustered at a tighter parameter.
        oversized_discarded: Fragments dropped to noise because their
            cluster stayed above the ceiling even after the split budget
            was spent. Those fragments carry no ``eddies:``/``threads:``
            link at all, so a non-zero value is worth an operator's
            attention.
        fragments_embedded: Vectors this run actually computed — cache
            misses only. A run whose parquet is warm reports ``0`` here
            even though every fragment had an embedding available, which
            is what lets ``creek process`` attribute local-model work to
            the run that paid for it instead of re-counting the corpus
            (#1303).
        vectors_persisted: Rows present in
            ``00-Creek-Meta/embeddings.parquet`` as written by *this* run.
            Deliberately distinct from ``fragments_embedded``: the cache is
            rewritten whole from fresh cache hits plus new vectors, so a
            fully warm run persists the entire corpus while computing none
            of it. ``0`` means nothing reached disk — an empty vault, or a
            swallowed ``OSError`` from the cache write. The CLI reports
            this rather than asserting that vectors were cached (#1337).
        skipped_materialisation: Eddies or threads detected whose page never
            reached disk — every one when the vault lacks the dirs a
            :class:`VaultWriter` needs, or each write that raised ``OSError``.
            Both paths log and carry on, so before #2125 this number lived only
            in the log and a caller read the pass as clean. ``0`` for the
            methods that materialise nothing.
        intimate_skipped: Fragments an off-device route's chokepoint refused
            by tier — INTIMATE, or no recognisable tier — so they were never
            sent and carry no vector (#2154). Skipped, not failed: ``0`` on
            the local route, which embeds every fragment on the device.
        names_pending: Eddies or threads written under their structural
            placeholder, tagged ``needs-name``, because no model could name
            them: none configured or reachable, none allowed to see any
            member by tier, or a failed or unusable answer (#2159). Their
            membership is written; only the name was refused. ``0`` for
            ``embeddings``.
        vectors_due: Vectors served from the title alone while the route's
            recipe embeds title plus body, left for a later pass to replace
            (#2311). ``0`` under the title recipe, which every route uses
            until #2313.
    """

    method: str
    fragment_count: int
    link_count: int
    similarity_edges: int = 0
    eddies_detected: int = 0
    eddies_written: int = 0
    member_fragments_updated: int = 0
    threads_detected: int = 0
    threads_written: int = 0
    largest_cluster_fragments: int = 0
    clusters_split: int = 0
    oversized_discarded: int = 0
    fragments_embedded: int = 0
    vectors_persisted: int = 0
    vectors_due: int = 0
    skipped_materialisation: int = 0
    intimate_skipped: int = 0
    names_pending: int = 0


@dataclass(frozen=True)
class EmbeddingPass:
    """Embedding vectors for one linker stage, plus how they were obtained.

    :func:`_load_or_compute_embeddings` used to return the vector map
    alone, which made "how many fragments did this run actually embed?"
    unanswerable — callers could only fall back to ``len(fragments)``,
    counting every cache hit as fresh local-model work (#1303).

    Attributes:
        vectors: Fragment ID to embedding vector, covering every fragment
            handed to the pass. The bulk pass hands back an
            :class:`~creek.link.vector_matrix.EmbeddingMatrix` — one float32
            matrix, not one Python list per fragment (#2179).
        computed: Vectors computed by the model on this pass (cache
            misses).
        reused: Vectors served verbatim from the on-disk parquet cache.
        persisted: Rows this pass actually wrote to the parquet — ``0``
            when the write failed or never happened. Required, with no
            default: the number has to be *measured* by the write, and a
            default would let a future pass silently under-report the one
            thing the field exists to make honest (#1337).
        due: Served vectors embedded from the title alone while the recipe
            embeds title plus body (#2311): kept and served until a later
            pass replaces them. Always ``0`` under the title recipe.
        row_hashes: The ``content_hash`` of the cache row each served vector
            came from, by fragment id: what the edge memo fingerprints.
    """

    vectors: Mapping[str, list[float]]
    computed: int
    reused: int
    persisted: int
    due: int = 0
    row_hashes: Mapping[str, str] = field(default_factory=dict)


def run_link(
    *,
    vault_path: Path,
    config: CreekConfig,
    method: str,
    rebuild: bool,
    embedder: TextEmbedder | None = None,
    pacer: CpuPacer | None = None,
    namer: ClusterNamer | None = None,
) -> LinkSummary:
    """Link a vault, holding its mutation boundary to load and to write.

    The corpus is loaded under the content lock; the embed batches, the
    resonance scan, the clustering and the naming calls run with it let go;
    each cache checkpoint and each batch of page writes and member rewrites
    takes it back (#2202). Before writing, the pass re-checks what it loaded:
    a cluster with a member withdrawn meanwhile is not written at all (its
    name and membership came from that member), and a member rewritten
    meanwhile is not stamped. A journal save therefore waits for one batch,
    not for the pass, and a withdrawal still leaves no trace.

    Args:
        vault_path: Vault root.
        config: Loaded Creek configuration.
        method: ``"embeddings"``, ``"eddies"``, or ``"threads"``.
        rebuild: Whether to invalidate the embeddings cache first.
        embedder: A non-local embedding route (#1904) — the attested pool on
            a managed vault with no writer's key — or ``None`` for the local
            sentence-transformer. Each fragment's own tier reaches its
            chokepoint, so an INTIMATE fragment gets no vector on that route.
        pacer: Holds the embed batches and resonance scan (#2179), and the
            eddies and threads clustering and member rewrites (#2192), to a
            CPU duty cycle (a managed vault's ``/v1`` job), or ``None``.
        namer: Names the eddies and threads the pass writes (#2159), or
            ``None`` when no model is available: every page then keeps its
            structural placeholder and counts in ``names_pending``.

    Returns:
        A :class:`LinkSummary` capturing per-method counts.

    Raises:
        EmbeddingModelUnavailableError: When the ``threads`` stage got no
            vector at all for a non-empty vault: threads join on similarity
            only, so there is nothing to join on (#2159).
        creek.vault.mutations.ContentMutationBusyError: When another content
            mutation held the shared boundary past its bounded wait, so the
            pass never started (#2087). A
            :class:`~creek._fslock.VaultLockTimeoutError` raised *under* the
            hold — by a lock taken while working — propagates as itself.
    """
    with hold_content_mutation_in_batches(vault_path) as hold:
        return _run_link_with_content_lock_held(
            vault_path=vault_path,
            config=config,
            method=method,
            rebuild=rebuild,
            embedder=embedder,
            pacer=pacer,
            namer=namer,
            hold=hold,
        )


def _run_link_with_content_lock_held(
    *,
    vault_path: Path,
    config: CreekConfig,
    method: str,
    rebuild: bool,
    embedder: TextEmbedder | None = None,
    pacer: CpuPacer | None = None,
    namer: ClusterNamer | None = None,
    hold: ContentMutationHold,
) -> LinkSummary:
    """Implement :func:`run_link`, entered with its content lock held.

    Args:
        vault_path: Vault root.
        config: Loaded Creek configuration.
        method: ``"embeddings"``, ``"eddies"``, or ``"threads"``.
        rebuild: When ``True`` and ``method == "embeddings"``, delete
            the cached embeddings parquet before recomputing.
        embedder: The non-local embedding route, or ``None`` for local.
        pacer: See :func:`run_link`.
        namer: See :func:`run_link`.
        hold: The pass's content-lock hold, taken.

    Returns:
        A :class:`LinkSummary` capturing per-method counts.
    """
    cache_path = embeddings_cache_path(vault_path)
    # ``--rebuild`` is documented as "invalidate the embeddings cache",
    # so only act on it for the embeddings linker. The eddy and thread
    # methods don't own the cache and shouldn't side-effect it — eddy
    # *consumes* the cache, so blowing it away under that method would
    # silently force a recompute the operator didn't ask for.
    if rebuild and method == "embeddings":
        # A killed pass's unfolded checkpoints are cache rows too (#2193).
        discard_cache_checkpoints(cache_path)
        if cache_path.exists():
            cache_path.unlink()
            logger.info("Removed cached embeddings parquet at %s", cache_path)

    fragments, seen, sources = _load_fragments(vault_path)

    if not fragments:
        return LinkSummary(method=method, fragment_count=0, link_count=0)

    route = LOCAL_EMBEDDING_ROUTE if embedder is None else embedder.space.route
    summary = _dispatch(
        method=method,
        fragments=fragments,
        config=config,
        cache_path=cache_path,
        vault_path=vault_path,
        embedder=embedder,
        pacer=pacer,
        namer=namer,
        stage=_StageLock(hold=hold, seen=seen, pacer=pacer),
        inputs=EmbeddingInputs(
            recipe=recipe_for_route(route), vault_path=vault_path, sources=sources
        ),
    )
    if embedder is None:
        return summary
    withheld = sum(embedder.refuses(fragment.privacy_tier) for fragment in fragments)
    return replace(summary, intimate_skipped=withheld)


def _dispatch(
    *,
    method: str,
    fragments: list[Fragment],
    config: CreekConfig,
    cache_path: Path,
    vault_path: Path,
    embedder: TextEmbedder | None,
    pacer: CpuPacer | None,
    namer: ClusterNamer | None,
    stage: _StageLock,
    inputs: EmbeddingInputs = TITLE_INPUTS,
) -> LinkSummary:
    """Run the one stage *method* names over the loaded *fragments*.

    Args:
        method: ``"embeddings"``, ``"eddies"``, or ``"threads"``.
        fragments: The loaded corpus, never empty.
        config: Loaded Creek configuration.
        cache_path: The embeddings parquet.
        vault_path: Vault root.
        embedder: The non-local embedding route, or ``None`` for local.
        pacer: See :func:`run_link`.
        namer: See :func:`run_link`.
        stage: The pass's hold and what it loaded.
        inputs: The route's text recipe and the loaded index rows (#2311).

    Returns:
        The stage's :class:`LinkSummary`.

    Raises:
        ValueError: For a method no stage answers to — ``temporal`` among
            them since #2159 — rather than running another stage under its
            name.
    """
    if method == "embeddings":
        link_count, embedding_pass = _run_embeddings(
            fragments=fragments,
            config=config,
            cache_path=cache_path,
            embedder=embedder,
            pacer=pacer,
            stage=stage,
            inputs=inputs,
        )
        return LinkSummary(
            method=method,
            fragment_count=len(fragments),
            link_count=link_count,
            similarity_edges=link_count,
            fragments_embedded=embedding_pass.computed,
            vectors_persisted=embedding_pass.persisted,
            vectors_due=embedding_pass.due,
        )
    if method == "threads":
        return _run_threads(
            fragments=fragments,
            config=config,
            cache_path=cache_path,
            embedder=embedder,
            vault_path=vault_path,
            pacer=pacer,
            namer=namer,
            stage=stage,
            inputs=inputs,
        )

    if method != "eddies":
        msg = f"unknown link method {method!r}"
        raise ValueError(msg)
    return _run_eddies(
        fragments=fragments,
        config=config,
        cache_path=cache_path,
        embedder=embedder,
        vault_path=vault_path,
        pacer=pacer,
        namer=namer,
        stage=stage,
        inputs=inputs,
    )


@dataclass(frozen=True)
class _StageLock:
    """A link pass's hold and what it loaded under it (#2202).

    Attributes:
        hold: The pass's content-lock hold.
        seen: Every loaded fragment's file and fingerprint, by id: what the
            write phase re-checks before it writes anything derived from them.
        pacer: The pass's CPU pacer, or ``None``: consulted between rewrite
            batches, only while the lock is let go (#2192), so a paced sleep
            never holds a journal save behind it.
    """

    hold: ContentMutationHold
    seen: Mapping[str, _Seen]
    pacer: CpuPacer | None = None

    def between_batches(self) -> None:
        """Let go of the lock for a moment, pacing the pass while it is let go."""
        with self.hold.released():
            if self.pacer is not None:
                self.pacer.pace()

    def changed(self) -> set[str]:
        """Return the loaded fragment ids whose file is gone or is not what we read.

        The test :func:`_rewrite_member` makes before stamping a member, so a
        cluster page and its members' links are written or skipped on one rule
        (#2278).
        """
        return {
            fid
            for fid, (path, fingerprint) in self.seen.items()
            if fingerprint is None or file_fingerprint(path) != fingerprint
        }

    def any_withdrawn(self) -> bool:
        """Return whether a loaded fragment's file is gone (#2374).

        An erasure that ran while the lock was let go has already deleted the
        memos beside the cache. One written after it would cover the erased
        fragment again, so a pass that sees this writes none. A file that was
        only edited is no reason to withhold one.
        """
        return any(not path.exists() for path, _ in self.seen.values())


def _run_threads(
    *,
    fragments: list[Fragment],
    config: CreekConfig,
    cache_path: Path,
    embedder: TextEmbedder | None = None,
    vault_path: Path,
    pacer: CpuPacer | None = None,
    namer: ClusterNamer | None = None,
    stage: _StageLock,
    inputs: EmbeddingInputs = TITLE_INPUTS,
) -> LinkSummary:
    """Detect narrative threads and materialise one page per thread inline.

    Mirrors :func:`_run_eddies`: the existing :class:`ThreadDetector` already
    produces fully-formed :class:`~creek.models.Thread` models and a membership
    map, and :meth:`VaultWriter.write_thread` already routes a page under
    ``02-Threads/{Active,Dormant,Resolved}/`` by the thread's status. The only
    missing step was the bulk filesystem write — previously a page existed only
    when an operator ran ``creek compile`` per thread, leaving 02-Threads
    near-empty while fragments carried ``threads:`` links to non-existent pages.

    Embeddings are loaded from cache to feed the detector's similarity join —
    the only join since #2159 — and ``thread_min_fragments`` comes from
    config. The detector reuses every window the previous pass's memo
    (:mod:`creek.link.thread_windows`, beside the cache) remembers, so a
    nothing-changed pass computes no similarity at all (#2299). The
    function then names each thread, writes one page per thread and
    rewrites each member fragment's ``threads:`` frontmatter so the
    wiki-links resolve to the pages now on disk.

    Args:
        fragments: Fragments loaded from the vault.
        config: Loaded Creek configuration.
        cache_path: Embeddings parquet path.
        embedder: The non-local embedding route, or ``None`` for local.
        vault_path: Vault root.
        pacer: See :func:`run_link`.
        namer: See :func:`run_link`.
        stage: The pass's hold and what it loaded.
        inputs: The route's text recipe and the loaded index rows (#2311).

    Returns:
        A populated :class:`LinkSummary` for the threads method.

    Raises:
        EmbeddingModelUnavailableError: When the pass holds no vector at
            all: threads join on similarity only (#2159), so a pass with
            nothing to compare is refused rather than reported as a clean
            pass that found no thread.
    """
    embedding_pass = _load_or_compute_embeddings(
        fragments=fragments,
        config=config,
        cache_path=cache_path,
        embedder=embedder,
        pacer=pacer,
        hold=stage.hold,
        inputs=inputs,
    )
    if not embedding_pass.vectors:
        msg = (
            f"threads need embedding vectors and none of {len(fragments)} "
            "fragment(s) has one"
        )
        raise EmbeddingModelUnavailableError(msg)
    memo_path = threads_memo_path(cache_path)
    previous = read_window_memo(memo_path)
    with stage.hold.released():
        detector = ThreadDetector.from_linking_config(
            embedding_pass.vectors,
            config.linking,
            pacer=pacer,
            window_memo=previous,
        )
        threads = detector.detect_threads(
            fragments,
            min_fragments=config.linking.thread_min_fragments,
        )
    # The memo is a cache sidecar: written with the hold taken back (#2299).
    if not stage.any_withdrawn():
        write_window_memo(memo_path, detector.window_memo)
    logger.info(
        "Thread windows: %d computed, %d reused",
        detector.windows_computed,
        detector.windows_reused,
    )

    if not threads:
        return LinkSummary(
            method="threads",
            fragment_count=len(fragments),
            link_count=0,
            clusters_split=detector.clusters_split,
            oversized_discarded=detector.oversized_discarded,
            fragments_embedded=embedding_pass.computed,
            vectors_persisted=embedding_pass.persisted,
            vectors_due=embedding_pass.due,
        )

    written_threads, fragments_updated, pending = _name_write_and_stamp(
        threads,
        detector.thread_members,
        _ClusterKind(
            name="thread",
            write=lambda writer, thread: writer.write_thread(thread),
            assign=detector.assign_fragments_to_threads,
            links_field="threads",
        ),
        fragments=fragments,
        vault_path=vault_path,
        namer=namer,
        stage=stage,
    )

    return LinkSummary(
        method="threads",
        fragment_count=len(fragments),
        link_count=len(threads),
        threads_detected=len(threads),
        threads_written=len(written_threads),
        skipped_materialisation=len(threads) - len(written_threads),
        member_fragments_updated=fragments_updated,
        names_pending=pending,
        largest_cluster_fragments=_largest_cluster(detector.thread_members),
        clusters_split=detector.clusters_split,
        oversized_discarded=detector.oversized_discarded,
        fragments_embedded=embedding_pass.computed,
        vectors_persisted=embedding_pass.persisted,
        vectors_due=embedding_pass.due,
    )


def _run_eddies(
    *,
    fragments: list[Fragment],
    config: CreekConfig,
    cache_path: Path,
    embedder: TextEmbedder | None = None,
    vault_path: Path,
    pacer: CpuPacer | None = None,
    namer: ClusterNamer | None = None,
    stage: _StageLock,
    inputs: EmbeddingInputs = TITLE_INPUTS,
) -> LinkSummary:
    """Detect eddies and materialise them inline.

    Inline materialisation is chosen over deferring to ``creek compile``
    for two reasons:

    1. The detector already produces fully-formed :class:`Eddy` models
       and a membership map; the only missing step is the filesystem
       write — :meth:`VaultWriter.write_eddy` already exists.
    2. The ``creek compile`` flow is a per-target manual invocation; it
       is not the bulk persistence path for detected eddies.

    The function:

    * runs DBSCAN over the cached embeddings,
    * writes one ``Eddy`` markdown file per detected cluster under
      ``03-Eddies/``,
    * rewrites each member fragment's ``eddies:`` frontmatter to include
      the corresponding ``[[Eddy Title]]`` wiki-link (no rewrites for
      fragments that already carried the link).

    Disk failures degrade gracefully: a write that raises ``OSError`` is
    logged and skipped so a single bad file cannot block the rest of
    the run, and the returned summary reflects the partial work.

    Args:
        fragments: Fragments loaded from the vault.
        config: Loaded Creek configuration.
        cache_path: Embeddings parquet path.
        embedder: The non-local embedding route, or ``None`` for local.
        vault_path: Vault root.
        pacer: See :func:`run_link`.
        namer: See :func:`run_link`.
        stage: The pass's hold and what it loaded.
        inputs: The route's text recipe and the loaded index rows (#2311).

    Returns:
        A populated :class:`LinkSummary` for the eddies method.
    """
    embedding_pass = _load_or_compute_embeddings(
        fragments=fragments,
        config=config,
        cache_path=cache_path,
        embedder=embedder,
        pacer=pacer,
        hold=stage.hold,
        inputs=inputs,
    )
    with stage.hold.released():
        detector = EddyDetector.from_linking_config(
            embedding_pass.vectors,
            config.linking,
            pacer=pacer,
        )
        eddies = detector.detect_eddies(
            fragments,
            min_fragments=config.linking.eddy_min_fragments,
        )

    if not eddies:
        return LinkSummary(
            method="eddies",
            fragment_count=len(fragments),
            link_count=0,
            clusters_split=detector.clusters_split,
            oversized_discarded=detector.oversized_discarded,
            fragments_embedded=embedding_pass.computed,
            vectors_persisted=embedding_pass.persisted,
            vectors_due=embedding_pass.due,
        )

    written_eddies, fragments_updated, pending = _name_write_and_stamp(
        eddies,
        detector.eddy_members,
        _ClusterKind(
            name="eddy",
            write=lambda writer, eddy: writer.write_eddy(eddy),
            assign=detector.assign_fragments_to_eddies,
            links_field="eddies",
        ),
        fragments=fragments,
        vault_path=vault_path,
        namer=namer,
        stage=stage,
    )

    return LinkSummary(
        method="eddies",
        fragment_count=len(fragments),
        link_count=len(eddies),
        eddies_detected=len(eddies),
        eddies_written=len(written_eddies),
        skipped_materialisation=len(eddies) - len(written_eddies),
        member_fragments_updated=fragments_updated,
        names_pending=pending,
        largest_cluster_fragments=_largest_cluster(detector.eddy_members),
        clusters_split=detector.clusters_split,
        oversized_discarded=detector.oversized_discarded,
        fragments_embedded=embedding_pass.computed,
        vectors_persisted=embedding_pass.persisted,
        vectors_due=embedding_pass.due,
    )


def _largest_cluster(members_by_id: dict[str, list[str]]) -> int:
    """Return the member count of the biggest cluster in a membership map.

    Args:
        members_by_id: Cluster ID to member fragment IDs, as exposed by
            :attr:`EddyDetector.eddy_members` /
            :attr:`ThreadDetector.thread_members`.

    Returns:
        The largest membership size, or ``0`` when nothing was detected.
    """
    return max((len(members) for members in members_by_id.values()), default=0)


@dataclass(frozen=True)
class _ClusterKind(Generic[_M]):
    """How one cluster kind is written and stamped onto its members.

    Attributes:
        name: ``"eddy"`` or ``"thread"``.
        write: The :class:`VaultWriter` method that persists one page.
        assign: The detector's member-stamping method.
        links_field: The fragment field the stamp writes.
    """

    name: str
    write: Callable[[VaultWriter, _M], Path]
    assign: Callable[[list[Fragment], list[_M]], list[Fragment]]
    links_field: str


def _name_write_and_stamp(
    models: list[_M],
    members_by_id: Mapping[str, Sequence[str]],
    kind: _ClusterKind[_M],
    *,
    fragments: list[Fragment],
    vault_path: Path,
    namer: ClusterNamer | None,
    stage: _StageLock,
) -> tuple[list[_M], int, int]:
    """Name the detected clusters, write their pages, then stamp members.

    Materialise first, then stamp: a member must never cite a page a failed
    write left absent from the vault (#1382). A placeholder page a model named
    this pass is replaced, and its members' links move to the new name. Last,
    a page the pass replaced whole loses its members' links (#1381), so
    ``creek archive-superseded`` can tell that nothing cites it.

    The naming calls run with the content lock let go (#2202). Once it is
    taken back, a cluster with a member withdrawn or edited meanwhile is
    dropped whole: its name and its membership were derived from what that
    member said, so writing it would put withdrawn content back in the vault,
    or describe text that has changed (#2278). The next pass clusters what is
    there then.

    Args:
        models: The detected eddies or threads.
        members_by_id: Member fragment ids by cluster id.
        kind: How this kind is written and stamped.
        fragments: The loaded corpus.
        vault_path: Vault root.
        namer: The pass's namer, or ``None``.
        stage: The pass's hold and what it loaded.

    Returns:
        ``(written, fragments_updated, names_pending)``.
    """
    by_id = {fragment.id: fragment for fragment in fragments}
    members = {
        cluster_id: [by_id[fid] for fid in ids if fid in by_id]
        for cluster_id, ids in members_by_id.items()
    }
    pages = existing_pages(vault_path, kind.name)
    with stage.hold.released():
        outcome = name_clusters(
            models,
            members,
            namer=None if namer is None else namer.with_bodies(_body_reader(stage)),
            pages=pages,
            kind=kind.name,
            taken=_other_kind_titles(vault_path, kind.name),
        )
    kept, outcome = _still_whole(models, members_by_id, outcome, stage)
    outcome = drop_placeholder_pages(kept, outcome, pages)
    field = kind.links_field
    written = _materialise_link_models(
        kept, vault_path, kind=kind.name, write=kind.write
    )
    updated = _renamed_links(kind.assign(fragments, written), outcome, written, field)
    fragments_updated = _persist_fragment_link_updates(
        original=fragments, updated=updated, stage=stage, links_field=field
    )
    replaced = replaced_links(
        fragments,
        pages,
        detected=models,
        members={fid for model in written for fid in members_by_id[model.id]},
        links_field=field,
    )
    live = {f"[[{model.title}]]" for model in written}
    _drop_replaced_links(replaced, live=live, stage=stage, links_field=field)
    return written, fragments_updated, outcome.pending


def _other_kind_titles(vault_path: Path, kind: str) -> set[str]:
    """Return every eddy's title for a thread, and every thread's for an eddy.

    A page is found by its name alone, so the two can't share one (#2455).
    """
    other = "eddy" if kind == "thread" else "thread"
    return {page.title for page in existing_pages(vault_path, other).values()}


def _still_whole(
    models: list[_M],
    members_by_id: Mapping[str, Sequence[str]],
    outcome: NamingOutcome,
    stage: _StageLock,
) -> tuple[list[_M], NamingOutcome]:
    """Drop every cluster a member of which moved while the lock was let go.

    A withdrawn member's content must not come back as a page (#2202), and an
    edited one's name and summary would describe a body that no longer exists
    (#2278). The next pass clusters and names what is there then.

    Args:
        models: The detected clusters, named.
        members_by_id: Member fragment ids by cluster id.
        outcome: The naming step's outcome.
        stage: The pass's hold and what it loaded.

    Returns:
        The clusters whose every member is the file the pass loaded, and
        *outcome* with renames for the dropped ones removed, so their
        placeholder pages stay.
    """
    changed = stage.changed()
    kept = [
        model for model in models if changed.isdisjoint(members_by_id.get(model.id, ()))
    ]
    kept_ids = {model.id for model in kept}
    renamed = {cid: pair for cid, pair in outcome.renamed.items() if cid in kept_ids}
    return kept, replace(outcome, renamed=renamed)


def _body_reader(stage: _StageLock) -> Callable[[str], str]:
    """Return a reader of one fragment's body, opened only when asked (#2201).

    A naming prompt shows a few members' excerpts, so it reads those few
    files, one at a time, through the paths the pass resolved under the lock:
    no walk, and never every body at once (#1790).

    Args:
        stage: The pass's hold and what it loaded.

    Returns:
        A reader returning the body of a fragment id, or ``""`` when its file
        is gone, unreadable, or now holds another fragment.
    """

    def body_of(fragment_id: str) -> str:
        entry = stage.seen.get(fragment_id)
        record = None if entry is None else _reload_member(entry[0], fragment_id)
        if record is None or record[0].id != fragment_id:
            return ""
        return record[1]

    return body_of


def _renamed_links(
    updated: list[Fragment],
    outcome: NamingOutcome,
    written: Sequence[_Materialisable],
    links_field: str,
) -> list[Fragment]:
    """Move members' placeholder links to the names a model gave this pass.

    Only a cluster whose named page was written moves: a failed write keeps
    the placeholder link, which still resolves to nothing new.

    Args:
        updated: Fragments as stamped by the detector.
        outcome: The naming step's outcome.
        written: The models whose pages landed.
        links_field: ``"eddies"`` or ``"threads"``.

    Returns:
        The fragments, with each renamed link moved.
    """
    landed = {model.id for model in written}
    renamed = {cid: pair for cid, pair in outcome.renamed.items() if cid in landed}
    if not renamed:
        return updated
    moved: list[Fragment] = []
    for fragment in updated:
        links = getattr(fragment, links_field)
        relinked = rename_member_links(links, renamed)
        moved.append(
            fragment
            if relinked == links
            else fragment.model_copy(update={links_field: relinked})
        )
    return moved


def _materialise_link_models(
    models: Sequence[_M],
    vault_path: Path,
    *,
    kind: str,
    write: Callable[[VaultWriter, _M], Path],
) -> list[_M]:
    """Persist each detected link *model* as a markdown page via *write*.

    Shared by the eddies and threads linkers: both already produce
    fully-formed models and own a :class:`VaultWriter` page-writer
    (:meth:`~VaultWriter.write_eddy` / :meth:`~VaultWriter.write_thread`), so
    the only generic step is the filesystem write. Using :class:`VaultWriter`
    keeps per-directory ID indexing, atomic create, and provenance logging
    consistent with the rest of the pipeline. A failed write (``OSError`` from a
    full disk or read-only volume) is logged and the remaining models are still
    attempted — losing one page should not break the others.

    Returns the models rather than their paths because the caller must stamp
    member wiki-links for exactly the pages that landed (#1382).

    Args:
        models: Detected models to write (each carries ``id`` + ``title``).
        vault_path: Vault root.
        kind: Human-readable model kind for log messages (``"eddy"`` /
            ``"thread"``).
        write: The :class:`VaultWriter` method that persists one model and
            returns its path.

    Returns:
        The models whose pages were successfully written, in input order.
    """
    try:
        writer = VaultWriter(vault_path=vault_path)
    except FileNotFoundError:
        # The vault scaffold is incomplete (no ``00-Creek-Meta`` or
        # ``01-Fragments`` yet). The link engine is invoked against
        # whatever the operator points at; we shouldn't crash on a
        # half-set-up vault when there's nothing to materialise into.
        logger.warning(
            "Skipping %s materialisation: vault %s is missing required dirs",
            kind,
            vault_path,
        )
        return []

    written: list[_M] = []
    for model in models:
        try:
            write(writer, model)
        except OSError as exc:
            # The id, never the title: a thread or eddy title is derived from
            # the fragments it gathers (#2211).
            logger.warning(
                "Failed to write %s %s under %s: %s",
                kind,
                model.id,
                vault_path,
                type(exc).__name__,
            )
            continue
        written.append(model)
    return written


def _persist_fragment_link_updates(
    *,
    original: list[Fragment],
    updated: list[Fragment],
    stage: _StageLock,
    links_field: str,
) -> int:
    """Rewrite fragment frontmatter when a link list (eddies/threads) changed.

    Only a fragment whose *links_field* differs between the loaded and the
    assigned copy is touched, so an unchanged member's file is never opened
    (#2201). Its file is resolved through the index row the pass loaded under
    the lock, never by walking the corpus again (#1790), and re-read there, so
    its body and every other frontmatter key (operator-applied tags,
    ``classification_method``) are preserved verbatim — the same approach the
    classify engine uses for in-place fragment rewrites.

    The rewrites go :data:`LINK_REWRITE_BATCH_SIZE` at a time with the content
    lock let go between batches (#2202), the pass's pacer consulted while it
    is (#2192). The first batch cites every page the pass wrote, however many
    (#1381), and each is re-checked first: a
    fragment rewritten or withdrawn since the pass loaded it is left as it is
    now, because the stamp was computed from the copy that no longer exists
    (and would carry that copy's other fields back with it).

    Args:
        original: Fragments as loaded from disk.
        updated: Fragments returned by the detector's ``assign_*`` method. Must
            be the same length as *original* and in the same order.
        stage: The pass's hold and what it loaded.
        links_field: ``"eddies"`` or ``"threads"``: the field the stamp writes.

    Returns:
        Number of fragment files that were successfully rewritten.
    """
    size = LINK_REWRITE_BATCH_SIZE
    leading, pending = _one_citer_each(original, updated, links_field)
    first = max(size, len(leading))
    written = 0
    for start, end in pairwise([0, *range(first, len(pending), size), len(pending)]):
        if start:
            stage.between_batches()
        written += sum(
            _rewrite_member(after, stage.seen.get(after.id), links_field)
            for after in pending[start:end]
        )
    return written


def _one_citer_each(
    original: list[Fragment], updated: list[Fragment], links_field: str
) -> tuple[list[Fragment], list[Fragment]]:
    """Order the changed fragments so every new link is stamped once first.

    The first batch then leaves no page this pass wrote uncited when the lock
    is let go, where ``creek archive-superseded`` would take it for a
    superseded one (#1381). The most private fragments go first: a title is as
    private as the most private fragment citing it, so it has its full tier
    from its first citation on.

    Args:
        original: Fragments as loaded from disk.
        updated: The same fragments, as the detector assigned them.
        links_field: ``"eddies"`` or ``"threads"``.

    Returns:
        The fragments that each bring a link no earlier one brought, then all
        the changed fragments with those in front.
    """
    leading: list[Fragment] = []
    rest: list[Fragment] = []
    stamped: set[str] = set()
    pairs = sorted(
        zip(original, updated, strict=True),
        key=lambda pair: -tier_sensitivity(pair[0].privacy_tier),
    )
    for before, after in pairs:
        links = getattr(after, links_field)
        if links == getattr(before, links_field):
            continue
        new = set(links).difference(getattr(before, links_field), stamped)
        (leading if new else rest).append(after)
        stamped |= new
    return leading, [*leading, *rest]


def _reload_member(
    md_path: Path, fragment_id: str
) -> tuple[Fragment, str, dict[str, object]] | None:
    """Re-read a member's file for its stamp, or ``None`` when it cannot be.

    Args:
        md_path: The member's file.
        fragment_id: Its id, for the log line (never its path or title).

    Returns:
        ``(fragment, body, raw)``, or ``None`` when the file is unreadable or
        no longer a Creek fragment.
    """
    try:
        return try_load_fragment(md_path)
    except FRONTMATTER_LOAD_ERRORS as exc:
        logger.warning(
            "Failed to re-read fragment %s: %s", fragment_id, type(exc).__name__
        )
        return None


def _rewrite_member(after: Fragment, seen: _Seen | None, links_field: str) -> int:
    """Stamp one member's link list onto its file, if the file is unchanged.

    The pass loaded only the member's skeleton, so the stamp is applied to the
    fragment re-read from the file: the bytes written are what stamping the
    fully loaded fragment wrote before #2201.

    Args:
        after: The member as the detector assigned it.
        seen: Where it was loaded from and its fingerprint then, or ``None``
            when it has no backing file (an in-memory fragment).
        links_field: ``"eddies"`` or ``"threads"``.

    Returns:
        ``1`` when the file was rewritten, ``0`` when it was skipped or the
        write failed.
    """
    if seen is None:
        # The fragment landed in the detector via the in-memory path but has
        # no backing file. Skip rather than crash: nothing to update.
        logger.debug(
            "Skipping fragment frontmatter update for %s: no file on disk", after.id
        )
        return 0
    md_path, fingerprint = seen
    if file_fingerprint(md_path) != fingerprint:
        logger.debug("Skipping %s: it changed since the pass loaded it", after.id)
        return 0
    record = _reload_member(md_path, after.id)
    if record is None:
        return 0
    return int(_write_links(md_path, record, links_field, getattr(after, links_field)))


def _drop_replaced_links(
    replaced: Mapping[str, Sequence[Fragment]],
    *,
    live: Collection[str],
    stage: _StageLock,
    links_field: str,
) -> None:
    """Take each replaced page's link off the fragments that cite it (#1381).

    The least private fragment lets go first, and a link stops at the first
    one that cannot let go. A thread or eddy title is as private as the most
    private fragment citing it, so a pass stopped part-way leaves the title
    at the tier it had. The next pass takes up what is left.

    Args:
        replaced: From :func:`~creek.link.cluster_names.replaced_links`.
        live: The links this pass stamped.
        stage: The pass's hold and what it loaded.
        links_field: ``"eddies"`` or ``"threads"``.
    """
    done = 0
    for link, citers in replaced.items():
        for citer in citers:
            if done and done % LINK_REWRITE_BATCH_SIZE == 0:
                stage.between_batches()
            done += 1
            path = stage.seen[citer.id][0]
            if not _drop_link(path, citer.id, link, live, links_field):
                break


def _drop_link(
    md_path: Path,
    fragment_id: str,
    link: str,
    live: Collection[str],
    links_field: str,
) -> bool:
    """Take *link* off one fragment that carries the link replacing it.

    Args:
        md_path: The fragment's file.
        fragment_id: Its id, for the log line.
        link: The replaced page's wiki-link.
        live: The links this pass stamped; the file must hold one.
        links_field: ``"eddies"`` or ``"threads"``.

    Returns:
        Whether the fragment no longer cites the page.
    """
    record = _reload_member(md_path, fragment_id)
    if record is None:
        return False
    links: list[str] = getattr(record[0], links_field)
    if link not in links:
        return True
    if not any(entry in live for entry in links):
        return False
    kept = [entry for entry in links if entry != link]
    return _write_links(md_path, record, links_field, kept)


def _write_links(
    md_path: Path,
    record: tuple[Fragment, str, dict[str, object]],
    links_field: str,
    links: list[str],
) -> bool:
    """Rewrite one fragment's file with *links* as its *links_field* list.

    Args:
        md_path: The fragment's file.
        record: The file as just read by :func:`_reload_member`.
        links_field: ``"eddies"`` or ``"threads"``.
        links: The list to write.

    Returns:
        Whether the write landed.
    """
    fragment, body, raw = record
    stamped = fragment.model_copy(update={links_field: links})
    metadata = raw.copy()
    metadata.update(stamped.model_dump(mode="json"))
    post = frontmatter.Post(content=body)
    post.metadata.update(metadata)
    try:
        atomic_rewrite_text(md_path, frontmatter.dumps(post))
        index_fragment_written(md_path)
    except OSError as exc:
        logger.warning(
            "Failed to rewrite fragment %s at %s: %s",
            fragment.id,
            md_path,
            type(exc).__name__,
        )
        return False
    return True


def _run_embeddings(
    *,
    fragments: list[Fragment],
    config: CreekConfig,
    cache_path: Path,
    embedder: TextEmbedder | None = None,
    pacer: CpuPacer | None = None,
    stage: _StageLock | None = None,
    inputs: EmbeddingInputs = TITLE_INPUTS,
) -> tuple[int, EmbeddingPass]:
    """Compute embeddings, optionally re-using the on-disk cache.

    Args:
        fragments: Fragments to embed.
        config: Loaded Creek configuration.
        cache_path: Where to read/write the cached embeddings parquet.
        embedder: The non-local embedding route, or ``None`` for local.
        pacer: Holds the embed batches and the scan's row-blocks to a CPU
            duty cycle (a managed vault, #2179), or ``None`` to run unpaced.
        stage: The pass's hold, let go for the embed batches and the scan
            (#2202), and what it loaded; ``None`` keeps whatever the caller
            holds.
        inputs: The route's text recipe and the loaded index rows (#2311).

    Returns:
        ``(resonance_edges_discovered, embedding_pass)``. The edge count is
        obtained from :meth:`~EmbeddingLinker.count_resonances`, which walks
        the same traversal as ``find_resonances`` without materialising a
        ``Resonance`` per pair — the objects were only ever built to call
        ``len`` on them, at a measured ~1KB of heap each (#1337). Nothing
        about the edges reaches the vault: there is no ``Resonance`` writer
        anywhere in the codebase and :class:`~creek.models.Fragment` has no
        ``resonances`` field (#1303). Only the vectors are persisted, in
        the parquet cache, and the pass reports how many rows landed there.

        The count is remembered beside the cache with a fingerprint of its
        inputs (:mod:`creek.link.edge_memo`). A pass that embedded nothing
        and finds the same fingerprint reports the remembered count without
        the all-pairs scan (#2193).
    """
    hold = None if stage is None else stage.hold
    embedding_pass = _load_or_compute_embeddings(
        fragments=fragments,
        config=config,
        cache_path=cache_path,
        embedder=embedder,
        pacer=pacer,
        hold=hold,
        inputs=inputs,
    )

    linker = EmbeddingLinker(config=config.embeddings, embedder=embedder)
    window = config.linking.hierarchy_sibling_skip_window
    memo = edge_memo_path(cache_path)
    fingerprint = scan_fingerprint(
        linker,
        fragments,
        embedding_pass.vectors,
        window,
        row_hashes=embedding_pass.row_hashes,
    )
    remembered = (
        read_edge_memo(memo, fingerprint) if embedding_pass.computed == 0 else None
    )
    if remembered is not None:
        logger.info("Inputs unchanged; reusing %d similarity edge(s)", remembered)
        return remembered, embedding_pass

    # FEAT-024: hierarchy-aware filtering needs both the fragment map
    # (parent/child relations) and the configured sibling skip window.
    fragments_by_id = {f.id: f for f in fragments}
    # Pure computation over the in-memory vectors, nothing written: unlocked.
    with _unlocked(hold):
        edges = linker.count_resonances(
            embedding_pass.vectors,
            fragments_by_id,
            sibling_skip_window=window,
            pacer=pacer,
            # The vectors are already persisted and nothing reads them after
            # the count, so the scan normalises them in place: one matrix.
            consume=True,
        )
    # The memo is a cache sidecar: written with the hold taken back.
    if stage is None or not stage.any_withdrawn():
        write_edge_memo(memo, fingerprint, edges)
    return edges, embedding_pass


def _load_or_compute_embeddings(
    *,
    fragments: list[Fragment],
    config: CreekConfig,
    cache_path: Path,
    embedder: TextEmbedder | None = None,
    pacer: CpuPacer | None = None,
    hold: ContentMutationHold | None = None,
    inputs: EmbeddingInputs = TITLE_INPUTS,
) -> EmbeddingPass:
    """Return embeddings for *fragments*, hitting the cache when fresh.

    The cache is consulted per-fragment, under the recipe *inputs* carries
    (#2311, :mod:`creek.link.recipe_rows`): a row in the active vector space
    whose ``content_hash`` is the fragment's target hash is **fresh** and
    reused verbatim; under the title-and-body recipe a row holding the
    fragment's title hash is **due**, served until a new vector replaces it;
    anything else is recomputed. ``--rebuild`` handling lives upstream (the
    cache file is deleted before this function runs), so a missing file
    naturally degrades to a full recompute.

    Memory (#2179): every vector the pass holds lives in **one** float32
    matrix, allocated once with a row per fragment. The fresh and due cache
    rows are streamed into it straight from the parquet, a batch at a time;
    each embedded batch fills the next rows or overwrites the due rows it
    replaces — so the pass's vectors cost ``fragments x dimensions x 4``
    bytes however many checkpoints it writes. Body text, under the
    title-and-body recipe, is held for one batch at a time.

    Args:
        fragments: Fragments to embed.
        config: Loaded Creek configuration.
        cache_path: Embedding cache path.
        embedder: The non-local embedding route, or ``None`` for local.
        pacer: Consulted after every embed batch, or ``None``.
        hold: The pass's content-lock hold, let go for each embed batch
            (#2202); ``None`` keeps whatever the caller holds.
        inputs: The text recipe and the index rows the pass loaded; the
            default is the title recipe for a caller with no index rows.

    Returns:
        An :class:`EmbeddingPass` carrying the vectors, the split between
        freshly computed, cache-served and due entries, and the row count
        the cache write actually landed on disk.
    """
    _require_cache_stack()
    linker = EmbeddingLinker(config=config.embeddings, embedder=embedder)

    rows = _safe_load_cache(linker, cache_path, fragments, inputs)
    reused = len(rows.fresh_ids)

    persisted = _embed_with_checkpoints(
        linker, fragments, rows, cache_path, _BatchRun(inputs, pacer, hold)
    )
    logger.info(
        "Embedding vectors: %d computed, %d reused, %d due",
        rows.computed,
        reused,
        len(rows.due_rows),
    )
    return EmbeddingPass(
        vectors=rows.store.view(),
        computed=rows.computed,
        reused=reused,
        persisted=persisted,
        due=len(rows.due_rows),
        row_hashes=rows.row_hashes(),
    )


@dataclass(frozen=True)
class _BatchRun:
    """How each embed batch of one pass runs.

    Attributes:
        inputs: The text recipe and where its texts come from (#2311).
        pacer: Consulted after every batch, or ``None``.
        hold: The pass's content-lock hold, let go while each batch is
            embedded and paced and taken back to read the next batch's
            bodies and to checkpoint (#2202); ``None`` keeps whatever the
            caller holds.
    """

    inputs: EmbeddingInputs
    pacer: CpuPacer | None
    hold: ContentMutationHold | None


def _checkpoint_batches(
    fragments: list[Fragment], rows: PassRows
) -> list[list[Fragment]]:
    """Split the fragments still needing a vector into checkpoint batches.

    Fragments with no row come first, then due ones (#2311). A fully warm
    run is one batch of the whole corpus — every fragment is skipped,
    nothing is embedded, no checkpoint is written, and the cache is still
    rewritten once by the fold, as it always was (#1337).

    Args:
        fragments: All fragments in this run.
        rows: What the pass already serves.

    Returns:
        Batches of at most :data:`EMBEDDING_CHECKPOINT_BATCH` fragments.
    """
    pending = rows.pending(fragments)
    if not pending:
        return [fragments]
    size = EMBEDDING_CHECKPOINT_BATCH
    return [pending[start : start + size] for start in range(0, len(pending), size)]


def _embed_batch(
    linker: EmbeddingLinker,
    batch: list[Fragment],
    rows: PassRows,
    texts: Mapping[str, str] | None,
) -> list[int]:
    """Embed one batch into *rows*; return the filled rows it placed.

    Args:
        linker: Linker bound to the current embeddings config and route.
        batch: The fragments to send; a fragment in ``rows.fresh_ids`` is
            skipped.
        rows: The pass's rows; the answered vectors overwrite their due row
            or are appended.
        texts: The batch's embedding texts by id, or ``None`` for the title
            recipe, which builds them from the fragments as it always has.

    Returns:
        The rows now holding this batch's vectors, one per answered fragment.
    """
    if texts is None:
        vectors = linker.generate_embeddings(batch, existing_ids=rows.fresh_ids)
    else:
        vectors = linker.generate_embeddings(
            batch, existing_ids=rows.fresh_ids, texts=texts
        )
    answered = [frag for frag in batch if frag.id in vectors]
    if not answered:
        return []
    hashes = (
        None
        if texts is None
        else {frag.id: embedding_hash(texts[frag.id]) for frag in answered}
    )
    metas = linker.cache_metas(
        answered,
        dimensions=len(vectors[answered[0].id]),
        computed_at=datetime.now(tz=UTC),
        hashes=hashes,
    )
    return rows.place(metas, vectors)


def _embed_with_checkpoints(
    linker: EmbeddingLinker,
    fragments: list[Fragment],
    rows: PassRows,
    cache_path: Path,
    run: _BatchRun,
) -> int:
    """Embed the cache misses batch by batch, checkpointing after every batch.

    An exception from the route or the model propagates exactly as before,
    but every batch finished before it is already on disk, so the retry
    resumes from there instead of from zero (#2173). Each checkpoint appends
    only its own batch beside the cache, and the pass folds them into the
    cache once — at its end, or on the way out of an exception it sees — so
    a cold pass writes each vector at most twice rather than once per later
    checkpoint (#2193). A pass killed outright leaves its checkpoints for the
    next pass to read back.

    Each batch's vectors go straight into the pass's matrix and its cache
    metadata into *rows*, and each write reads the rows from the matrix, so
    no cache row is ever rebuilt as Python objects (#2179).

    Args:
        linker: Linker bound to the current embeddings config and route.
        fragments: All fragments in this run.
        rows: The pass's rows, already holding the fresh and due cache rows.
        cache_path: Embedding cache path.
        run: The recipe, pacer and hold each batch runs under. Each batch is
            embedded, and paced, with the hold let go, and each checkpoint
            takes it back (#2202): the cache writer drops every row whose
            fragment was withdrawn meanwhile.

    Returns:
        The rows the fold landed in the cache.
    """
    try:
        _embed_batches(linker, fragments, rows, cache_path, run)
    except Exception:
        # Fold what finished, so readers of the cache see it, then fail as
        # before. A write failure here is logged by the fold, never raised
        # over the original error.
        _persist_cache(linker, rows.metas, rows.store, cache_path)
        raise
    return _persist_cache(linker, rows.metas, rows.store, cache_path)


def _embed_batches(
    linker: EmbeddingLinker,
    fragments: list[Fragment],
    rows: PassRows,
    cache_path: Path,
    run: _BatchRun,
) -> None:
    """Embed and checkpoint each batch until done or the route stops.

    A non-local route that comes back short of what it was allowed to answer
    has stopped — the pool stops at its first failed request — so the pass
    ends there rather than dialling it once per remaining batch; what it did
    answer is kept.

    Under the title-and-body recipe each batch's bodies are read just before
    the hold is let go for its model call (#2311): the reads see the files
    the lock protects, and only that batch's texts are ever in memory.

    Args:
        linker: Linker bound to the current embeddings config and route.
        fragments: All fragments in this run.
        rows: The pass's rows; filled in place.
        cache_path: Embedding cache path.
        run: The recipe, pacer and hold each batch runs under.
    """
    for batch in _checkpoint_batches(fragments, rows):
        if not _run_batch(linker, batch, rows, cache_path, run):
            logger.warning(
                "Embedding route stopped answering after %d new vector(s); "
                "the rest are left for the next pass.",
                rows.computed,
            )
            break


def _run_batch(
    linker: EmbeddingLinker,
    batch: list[Fragment],
    rows: PassRows,
    cache_path: Path,
    run: _BatchRun,
) -> bool:
    """Read, embed, pace and checkpoint one batch.

    Args:
        linker: Linker bound to the current embeddings config and route.
        batch: The checkpoint batch.
        rows: The pass's rows; filled in place.
        cache_path: Embedding cache path.
        run: The recipe, pacer and hold the batch runs under.

    Returns:
        Whether the route answered everything it was allowed to: ``False``
        means it stopped, and the pass ends.
    """
    pending = [frag for frag in batch if frag.id not in rows.fresh_ids]
    texts = run.inputs.batch_texts(linker, pending)
    sent = batch if texts is None else [f for f in pending if f.id in texts]
    with _unlocked(run.hold):
        placed = _embed_batch(linker, sent, rows, texts)
        if run.pacer is not None:
            run.pacer.pace()
    if placed:
        # The hold is taken back here: the checkpoint writer drops every
        # row whose fragment was withdrawn while the batch was out.
        _checkpoint(linker, rows, placed, cache_path)
    return len(placed) >= linker.admitted(
        [frag for frag in sent if frag.id not in rows.fresh_ids]
    )


def _checkpoint(
    linker: EmbeddingLinker,
    rows: PassRows,
    placed: list[int],
    cache_path: Path,
) -> None:
    """Append the batch just embedded — the rows *placed* — as a checkpoint.

    A failed write is logged and the pass carries on: it loses only what an
    interruption could have resumed, and the fold still persists the rows.

    Args:
        linker: Linker bound to the current embeddings config.
        rows: The pass's rows.
        placed: The filled rows the batch's vectors landed in.
        cache_path: Embedding cache path.
    """
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        linker.save_cache_checkpoint(
            [rows.metas[index] for index in placed],
            _batch_matrix(rows.store, placed),
            cache_path,
        )
    except OSError as exc:
        logger.warning(
            "Failed to checkpoint embeddings beside %s: %s",
            cache_path,
            type(exc).__name__,
        )


def _batch_matrix(store: GrowingMatrix, placed: list[int]) -> NDArray[np.float32]:
    """Return *store*'s rows *placed*: an uncopied tail when they are one.

    Under the title recipe a batch is always appended, so its rows are the
    matrix's last ones and the checkpoint reads them in place, as before
    (#2179). Only a batch that replaced due rows is gathered into a copy.
    """
    filled = store.filled()
    start = len(filled) - len(placed)
    if placed == list(range(start, len(filled))):
        return filled[start:]
    return filled[placed]


def _require_cache_stack() -> None:
    """Refuse the bulk pass up front when it could not finish.

    Without numpy the pass cannot compute a single edge and without pyarrow it
    cannot persist the vectors it bought, so on the pool route a missing module
    used to surface only *after* every cache miss had been embedded and paid
    for, as a bare ``ModuleNotFoundError`` deep inside the cache writer. Failing
    here spends nothing and names the extra that fixes it.

    Raises:
        ModuleNotFoundError: When a module of the ``embeddings-cache`` extra
            cannot be imported. The message names the module and the extra.
    """
    for module in _CACHE_STACK_MODULES:
        try:
            importlib.import_module(module)
        except ImportError as exc:
            msg = (
                f"The bulk link pass needs {module!r} from the "
                "creek-tools[embeddings-cache] extra (numpy, pyarrow); "
                "nothing was embedded."
            )
            raise ModuleNotFoundError(msg, name=module) from exc


def _safe_load_cache(
    linker: EmbeddingLinker,
    cache_path: Path,
    fragments: list[Fragment],
    inputs: EmbeddingInputs = TITLE_INPUTS,
) -> PassRows:
    """Stream the fresh, then the due, cache rows into a new pass matrix.

    The target and title hashes come from the index rows the pass loaded
    (#2311), so judging a row opens no fragment file. A corrupt or malformed
    file degrades to an empty cache — and a fresh, empty matrix, since a read
    that failed part-way may have filled rows.

    Args:
        linker: Linker bound to the current embeddings config.
        cache_path: Cache parquet path.
        fragments: All fragments in this run; the matrix has a row for each.
        inputs: The recipe and the index rows the hashes are read from.

    Returns:
        The pass's rows: the fresh rows, then the due ones.
    """
    targets = inputs.targets(fragments, linker)
    titles = inputs.due_hashes(fragments, linker)
    # A killed pass's checkpoints are newer than the cache they were going to
    # be folded into, so they are read first, newest first, and an id is
    # taken from the first file that still holds it fresh (#2193).
    newest_first = [*reversed(cache_checkpoint_files(cache_path)), cache_path]
    try:
        return _read_rows(linker, newest_first, len(fragments), targets, titles)
    except (OSError, ValueError):
        logger.warning("Cached embeddings unreadable; recomputing")
        return PassRows.empty(len(fragments))


def _read_rows(
    linker: EmbeddingLinker,
    paths: list[Path],
    capacity: int,
    targets: Mapping[str, str],
    titles: Mapping[str, str],
) -> PassRows:
    """Read every fresh row, then every due row of an id with no fresh one.

    Two sweeps, so a fresh row wins over a due one for one id whichever file
    each is in (#2311). The second runs only under the title-and-body
    recipe; under the title recipe *titles* is empty and nothing is due.

    Args:
        linker: Linker bound to the current embeddings config.
        paths: The cache files, newest first.
        capacity: Rows the matrix may hold: one per fragment.
        targets: Each fragment's target hash.
        titles: Each fragment's title hash, where it differs from the target.

    Returns:
        The pass's rows.
    """
    store = GrowingMatrix(capacity)
    fresh: dict[str, CacheRowMeta] = {}
    due: dict[str, CacheRowMeta] = {}

    def _fresh(meta: CacheRowMeta) -> bool:
        fid = meta.fragment_id
        return targets.get(fid) == meta.content_hash and fid not in fresh

    def _due(meta: CacheRowMeta) -> bool:
        fid = meta.fragment_id
        return (
            titles.get(fid) == meta.content_hash and fid not in fresh and fid not in due
        )

    for path in paths:
        fresh.update(linker.load_cache_into(path, store, keep=_fresh))
    if titles:
        for path in paths:
            due.update(linker.load_cache_into(path, store, keep=_due))
    return PassRows(
        store=store,
        metas=[*fresh.values(), *due.values()],
        fresh_ids=set(fresh),
        due_rows={fid: len(fresh) + offset for offset, fid in enumerate(due)},
    )


def _persist_cache(
    linker: EmbeddingLinker,
    metas: list[CacheRowMeta],
    store: GrowingMatrix,
    cache_path: Path,
) -> int:
    """Fold the pass's rows into the cache, degrading gracefully on IO errors.

    The rows are exactly this run's fragments with a vector: the fresh cache
    hits, the due rows (each replaced in place once re-embedded, #2311), then
    everything else embedded so far — the same set and order the cache always
    held after a pass, plus the due rows not yet replaced, so a recipe change
    never leaves the cache smaller than it was. The pass's checkpoints are
    dropped once the cache holds their rows (#2193).

    Args:
        linker: Linker bound to the current embeddings config.
        metas: Cache metadata, one per filled row of *store*.
        store: The pass's matrix.
        cache_path: Cache parquet path.

    Returns:
        Rows actually written to *cache_path* — the whole merged entry set
        on success, ``0`` when the write raised. The cache is rewritten
        whole, so on a fully warm run this is the corpus size even though
        no vector was computed (#1337).
    """
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return linker.fold_cache_checkpoints(metas, store.filled(), cache_path)
    except OSError as exc:
        # Disk full / permission denied / read-only volume. Linking
        # itself succeeded — losing the cache only costs a recompute on
        # the next run, so we degrade gracefully instead of crashing.
        # The operator still learns about it: the zero returned here is
        # what the CLI prints instead of claiming vectors were cached.
        logger.warning(
            "Failed to persist embeddings cache to %s: %s",
            cache_path,
            type(exc).__name__,
        )
        return 0


def _load_fragments(
    vault_path: Path,
) -> tuple[list[Fragment], dict[str, _Seen], dict[str, EmbeddingSource]]:
    """Build the working set of ``<vault>/01-Fragments/`` from the index (#2201).

    The index is refreshed first by a ``stat``-only walk, so a file written
    outside Creek is in it and a removed one is not; only a new or changed
    file is read, once, by that refresh. Each row then becomes its skeleton
    fragment — the fields the stages read, with no body and no raw
    frontmatter — so the working set's memory does not grow with the bodies
    and an unchanged vault opens no fragment file. The index reads files with
    the same validation and containment rules as
    :func:`creek.vault.reader.iter_vault_fragments`, and the fragments come
    back in the order that walk yielded them.

    Args:
        vault_path: Vault root.

    Returns:
        The sorted skeleton :class:`Fragment` instances; each one's file and
        fingerprint by id, what the write phase re-checks (#2202); and each
        one's row path and two embedding hashes by id, what the embeddings
        pass judges its cache rows by without opening a file (#2311).
    """
    with open_index(vault_path) as index:
        index.refresh()
        rows = sorted(index.iter(subtree=_FRAGMENTS_SUBTREE), key=_walk_order)
    fragments: list[Fragment] = []
    seen: dict[str, _Seen] = {}
    sources: dict[str, EmbeddingSource] = {}
    for row in rows:
        path = vault_path / row.path
        fragment = row.as_fragment()
        fragments.append(fragment)
        seen[fragment.id] = (path, _fingerprint_of(path, row.stamp))
        sources[fragment.id] = EmbeddingSource(
            row.path, row.content_hash, row.body_text_hash, row.declared_tier
        )
    return fragments, seen, sources


def _walk_order(row: IndexedFragment) -> PurePosixPath:
    """Order rows as a sorted ``rglob`` walk of the subtree yields their files."""
    return PurePosixPath(row.path)


def _fingerprint_of(path: Path, stamp: tuple[int, int]) -> Fingerprint | None:
    """Return *path*'s fingerprint if it is still the file the row was read from.

    Args:
        path: The row's file.
        stamp: The row's ``(mtime_ns, size)``.

    Returns:
        The fingerprint, or ``None`` when the file changed since the row was
        read, so the write phase leaves the file alone.
    """
    fingerprint = file_fingerprint(path)
    if fingerprint is None or (fingerprint[2], fingerprint[1]) != stamp:
        return None
    return fingerprint
