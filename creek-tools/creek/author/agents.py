"""Specialist agents for the Creek Writing Desk.

The Graph, Retrieval, and Ontology specialists are real: Graph walks a
bounded backlink graph over the vault from the note whose cached embedding is
closest to the query (#2609), and says so when it has none to start from;
Retrieval ranks fragments by semantic similarity to the query, reusing
:mod:`creek.link.embeddings`, fused with a lexical score over each fragment's
text (:mod:`creek.author.lexical`); Ontology aggregates the canonical APTITUDE
frequencies / phases / modes / dosages the model's classification wrote, and
surfaces — never resolves — the paradoxes a model finds among the closest
cached-vector pairs (#2235). Every specialist returns structured,
provenance-tracked
:class:`~creek.author.models.EvidenceBundle`s — claims paired with their
``source_fragments`` (and an ``author_slug`` for borrowed evidence).
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass
from itertools import starmap
from typing import TYPE_CHECKING, Final, Protocol, TypeVar, runtime_checkable

from creek.author.lexical import bm25_scores, fuse_rankings
from creek.author.models import (
    EvidenceBundle,
    EvidenceClaim,
    OntologyAnalysis,
    OntologyParadox,
    WalkStats,
)
from creek.classify.privacy_filter import (
    PrivacyTierOverride,
    raw_privacy_tier,
    tier_within_override,
)
from creek.classify.weighted import WeightedDimension
from creek.generate.liminal_judge import (
    LiminalJudgmentRefusedError,
    Passage,
    liminal_judge_from_config,
)
from creek.generate.paradox import (
    PARADOX_EMBEDDINGS_UNAVAILABLE_REASON,
    ParadoxDetector,
    ParadoxEmbeddingsUnavailableError,
)
from creek.link.embeddings import (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    LOCAL_EMBEDDING_ROUTE,
    EmbeddingLinker,
    EmbeddingModelUnavailableError,
    EmbeddingRefusedError,
    content_hash_for_text,
    embeddings_cache_path,
)
from creek.link.query_similarity import cached_similarities, current_score
from creek.link.recipe_rows import ReaderRecipe
from creek.models import (
    Dosage,
    Frequency,
    Mode,
    Phase,
    PrivacyTier,
    VoiceRegister,
)
from creek.vault.reader import CORPUS_SUBDIRS, iter_vault_fragments

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from enum import StrEnum
    from pathlib import Path

    from creek.classify.llm.base import LLMProvider
    from creek.config import CreekConfig, EmbeddingsConfig
    from creek.link.embeddings import TextEmbedder
    from creek.link.query_similarity import CachedSimilarity
    from creek.link.vector_matrix import CachedVectors, EmbeddingMatrix
    from creek.models import Fragment

logger = logging.getLogger(__name__)

DESK_PARADOX_PAIRS: Final[int] = 12
"""Most candidate pairs one desk run asks the model about: the closest ones.

The ontology analysis is corpus-wide and runs on every draft, so it shows the
model only the pairs whose cached vectors lie closest together, two
contradiction prompts' worth (:data:`~creek.generate.liminal_judge.PAIR_BATCH`).
"""

_MIN_PAIR_PASSAGES: Final[int] = 2
"""Fewest passages that make a candidate pair; below it no vector is read."""


_DimT = TypeVar("_DimT", bound="StrEnum")

#: Obsidian wikilink target, ignoring any ``|alias`` or ``#heading`` suffix.
_WIKILINK = re.compile(r"\[\[([^\]|#]+)")


@runtime_checkable
class Specialist(Protocol):
    """A specialist agent that contributes structured evidence.

    Implementations expose a stable :attr:`name` (used in the conductor's
    plan) and a :meth:`gather` method returning an :class:`EvidenceBundle`.
    """

    name: str

    def gather(
        self,
        query: str,
        vault: Path,
        *,
        override: PrivacyTierOverride | None = None,
    ) -> EvidenceBundle:
        """Return structured evidence for *query* drawn from *vault*.

        *override* is the privacy admission ceiling (#660): fragments above it
        are excluded from the evidence. ``None`` defaults to ``OPEN``.
        """
        ...


def _load_config(vault: Path) -> CreekConfig:
    """Load the vault's config (defaults when no file is present)."""
    from creek.config import load_vault_config

    return load_vault_config(vault)


def _load_raw_corpus(
    vault: Path,
    *,
    records: Sequence[tuple[Fragment, str]] | None = None,
) -> list[tuple[Fragment, str]]:
    """Return unfiltered ``(fragment, body)`` records across the corpus."""
    if records is not None:
        return list(records)
    return [
        (fragment, body)
        for sub in CORPUS_SUBDIRS
        for _path, fragment, body, _meta in iter_vault_fragments(vault / sub)
    ]


def _load_corpus(
    vault: Path,
    override: PrivacyTierOverride | None = None,
    *,
    records: Sequence[tuple[Fragment, str]] | None = None,
) -> list[tuple[Fragment, str]]:
    """Return admitted ``(fragment, body)`` records across the corpus subtrees.

    Fragments whose ``privacy_tier`` exceeds *override* are excluded (#660), so
    above-ceiling content never enters ranking, the link graph, or the evidence.
    ``override`` of ``None`` defaults to ``OPEN`` (the most restrictive).
    *records* lets an owner supply a request-scoped, already-parsed corpus;
    admission is still applied here rather than baked into that snapshot.
    """
    return _admit_corpus(_load_raw_corpus(vault, records=records), override)


def _admit_corpus(
    records: list[tuple[Fragment, str]],
    override: PrivacyTierOverride | None,
) -> list[tuple[Fragment, str]]:
    """Return the request-local admission projection of raw *records*."""
    return [
        (fragment, body)
        for fragment, body in records
        if tier_within_override(fragment.privacy_tier, override)
    ]


def fragment_tier_map(
    vault: Path,
    override: PrivacyTierOverride | None = None,
) -> dict[str, PrivacyTier]:
    """Return a ``{fragment_id: privacy_tier}`` map for the admitted corpus (#661).

    Built from the same override-filtered corpus the specialists gather from, so
    the desk can derive a run's *content tier* (the most-sensitive tier actually
    in the evidence) and route the voice call accordingly.

    This is the **admitted** view of the corpus, and it diverges from the leak
    gate's on purpose. Here an id seen twice resolves last-wins in
    :data:`~creek.vault.reader.CORPUS_SUBDIRS` order over records that already
    passed ``tier_within_override``, because the question is "what is in the
    evidence this run may use". The HARD gate at
    :func:`creek.author.checks._resolve_cited_tiers` reads the *unfiltered*
    corpus and resolves most-restrictive-wins, because its question is "what is
    the true tier of the text this draft reproduces" — a gate that only saw the
    admitted view would be blind to exactly the content it exists to catch.
    The divergence is deliberate, and pinned by
    ``test_leak_gate_reads_the_true_tier_while_the_router_reads_the_admitted_one``
    in ``tests/test_reflection.py``, so a future "make these agree" cleanup has
    to argue with a named assertion rather than a silent assumption.

    Args:
        vault: Vault root.
        override: The privacy admission ceiling (matches the gather override).

    Returns:
        A mapping of admitted fragment id to its :class:`PrivacyTier`.
    """
    return {
        fragment.id: fragment.privacy_tier
        for fragment, _ in _load_corpus(vault, override)
    }


EXCERPT_MAX_CHARS: Final[int] = 700
"""Upper bound on the fragment text one evidence claim carries to the voice agent.

Enough for a paragraph of the owner's own phrasing; small enough that the
graph walk's breadth x depth bound keeps the whole evidence block to tens of
kilobytes rather than the corpus.
"""

_WHITESPACE_RUN: Final[re.Pattern[str]] = re.compile(r"\s+")


def _excerpt(body: str) -> str | None:
    """Return a whitespace-collapsed, sentence-bounded excerpt of *body*.

    Cut at the last sentence end inside :data:`EXCERPT_MAX_CHARS` so the voice
    agent never imitates a sentence that stops mid-thought; a body with no
    sentence end in range is cut at the last word and marked with an ellipsis.
    """
    text = _WHITESPACE_RUN.sub(" ", body).strip()
    if not text:
        return None
    if len(text) <= EXCERPT_MAX_CHARS:
        return text
    window = text[:EXCERPT_MAX_CHARS]
    end = max(window.rfind(". "), window.rfind("! "), window.rfind("? "))
    if end > 0:
        return window[: end + 1]
    return window.rsplit(" ", 1)[0] + " …"


def _fragment_claim(fragment: Fragment, body: str = "") -> EvidenceClaim:
    """Render a fragment as a structured claim, carrying attribution and text."""
    return EvidenceClaim(
        claim=fragment.title,
        source_fragments=[fragment.id],
        author_slug=fragment.source.author_slug,
        excerpt=_excerpt(body),
    )


@dataclass(frozen=True)
class DeskRoute:
    """Where one desk run's texts are embedded (#2626).

    The route is chosen by the caller, from the vault's configuration, and
    the desk's agents share it. Each text's own tier still meets the
    route's gate, so choosing one admits nothing.

    Attributes:
        embedder: The route's embedder, or ``None`` for the local model.
        query_tier: The tier the request itself is sent at. A non-local route
            refuses an intimate request and, the default, an untiered one.
    """

    embedder: TextEmbedder | None = None
    query_tier: PrivacyTier | None = None


LOCAL_DESK_ROUTE: Final[DeskRoute] = DeskRoute()
"""The local model, which sends nothing anywhere: a desk's default route."""


_QUERY_NOT_EMBEDDED: Final[str] = "the grounding query was not embedded"

_POOL_SESSIONLESS_LIVE_EMBEDS: Final[int] = 256
"""Live-embed bound for a pool-routed gather that was given no session cache.

A non-local route is metered and every dial is a request to a vendor, so it is
never unbounded even when a caller passes no budget; the figure is the
reflection path's own (#1034) and one pool batch.
"""


def _cosine(left: list[float], right: list[float]) -> float:
    """Return the cosine similarity of two vectors (``0.0`` if degenerate).

    NumPy is used when it is installed and pure Python otherwise. It lives in
    the ``[embeddings]`` extra, which the managed vault image does not install,
    and since #1904 that image can still rank: its vectors come from the
    attested pool, not from a local model that would have needed the extra.
    """
    try:
        import numpy as np  # lazy: numpy lives in the [embeddings] extra
    except ImportError:
        return _cosine_pure(left, right)

    a = np.asarray(left, dtype=float)
    b = np.asarray(right, dtype=float)
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(a @ b / denom) if denom else 0.0


def _cosine_pure(left: list[float], right: list[float]) -> float:
    """Return :func:`_cosine` without NumPy (``0.0`` if degenerate)."""
    denom = math.sqrt(math.fsum(x * x for x in left)) * math.sqrt(
        math.fsum(y * y for y in right)
    )
    if not denom:
        return 0.0
    return math.fsum(x * y for x, y in zip(left, right, strict=True)) / denom


def _cached_vector(
    fragment: Fragment,
    body: str,
    cache: CachedVectors,
    recipe: ReaderRecipe,
) -> list[float] | None:
    """Return *fragment*'s cached embedding, or ``None`` when none is served.

    A cached vector is trusted only when the fragment id is in *cache* and its
    stored ``content_hash`` is one :meth:`ReaderRecipe.served` names: the hash
    of the text the link pass embeds for the fragment on this route (#2312),
    or, under the title-and-body recipe, its title hash — a due row, served
    until the pass replaces it, so a recipe change alone never spends a live
    embed. Under the title recipe that is the title hash alone, byte for byte
    the key before #2312. A miss or a stale hash yields ``None``, and the
    caller falls back to a live embed of :meth:`ReaderRecipe.text`.

    **Why this returns ``None`` instead of embedding.** Deciding to spend a live
    embed is the caller's call, because only :func:`_rank_fragments` knows how
    many are left in the per-call budget. Folding the fallback in here would
    make the spend invisible to the counter.

    Args:
        fragment: The corpus fragment whose vector is wanted.
        body: The fragment's body, as its retrieval record carries it.
        cache: Persisted, model-filtered cache keyed by fragment id.
        recipe: The route's recipe, as a reader follows it.

    Returns:
        The fragment's cached vector, or ``None`` on a miss or a stale hash.
    """
    if fragment.id not in cache:
        return None
    for content_hash in recipe.served(fragment, body):
        vector = cache.fresh_vector(fragment.id, content_hash)
        if vector is not None:
            return vector
    return None


def _live_cached_vector(
    fragment: Fragment,
    body: str,
    cache: dict[str, tuple[str, list[float]]],
    recipe: ReaderRecipe,
) -> list[float] | None:
    """Return a fresh session-only vector, evicting a stale one.

    The key and freshness rule deliberately match the persisted parquet cache:
    a row is fresh when it holds the hash of :meth:`ReaderRecipe.text`, the
    text it was embedded from (#2312). The value is kept small: only the
    content hash and vector needed by a later request.  A stale row is removed
    so a changed fragment can spend the freed bounded slot again.
    """
    cached = cache.get(fragment.id)
    if cached is None:
        return None
    content_hash, vector = cached
    if content_hash != recipe.target(fragment, body):
        del cache[fragment.id]
        return None
    return vector


def _fragment_vector(
    record: tuple[Fragment, str],
    linker: EmbeddingLinker,
    persisted_cache: CachedVectors,
    live_cache: dict[str, tuple[str, list[float]]] | None,
    recipe: ReaderRecipe,
    *,
    may_embed: bool,
) -> tuple[list[float] | None, bool]:
    """Resolve one fragment vector and report whether it was embedded live.

    A miss is embedded from :meth:`ReaderRecipe.text`, the text the link pass
    embeds for it, with the fragment's own tier handed to a non-local route.
    """
    fragment, body = record
    vector = _cached_vector(fragment, body, persisted_cache, recipe)
    if vector is None and live_cache is not None:
        vector = _live_cached_vector(fragment, body, live_cache, recipe)
    if vector is not None or not may_embed or live_cache is not None:
        return vector, False

    text = recipe.text(fragment, body)
    vector = _embed_one(linker, text, fragment.privacy_tier)
    return vector, True


def _embed_one(linker: EmbeddingLinker, text: str, tier: object) -> list[float]:
    """Embed one text, handing *tier* to the route only when it is not local.

    The local call is byte-for-byte the pre-#1904 one — no tier argument —
    because the local route sends nothing anywhere and every caller that
    observes it keeps seeing the call it always saw.
    """
    if linker.space.route == LOCAL_EMBEDDING_ROUTE:
        return linker.generate_embedding(text)
    return linker.generate_embedding(text, tier=tier)


def _live_cache_targets(
    corpus: list[tuple[Fragment, str]],
    persisted_cache: CachedVectors,
    max_entries: int,
    recipe: ReaderRecipe,
) -> list[tuple[Fragment, str]]:
    """Return the tier-blind, deterministic prefix the live cache may hold."""
    if max_entries <= 0:
        return []
    targets: list[tuple[Fragment, str]] = []
    seen: set[str] = set()
    for fragment, body in sorted(corpus, key=lambda record: record[0].id):
        if (
            fragment.id in seen
            or _cached_vector(fragment, body, persisted_cache, recipe) is not None
        ):
            continue
        seen.add(fragment.id)
        targets.append((fragment, body))
        if len(targets) == max_entries:
            break
    return targets


def _refresh_live_cache(
    corpus: list[tuple[Fragment, str]],
    linker: EmbeddingLinker,
    persisted_cache: CachedVectors,
    live_cache: dict[str, tuple[str, list[float]]],
    *,
    max_entries: int,
    max_live_embeds: int | None,
    query: tuple[str, object] | None = None,
) -> tuple[set[str], list[float] | None]:
    """Reconcile the bounded shared cache from the unfiltered corpus.

    Membership is the first *max_entries* persisted-cache misses in fragment-id
    order, before any caller override is applied.  Removing non-target rows
    first prevents a previous ceiling from reserving capacity.  Freshness is
    checked before the embed budget, so a stale target frees and refills its own
    deterministic slot in the same call rather than letting a later id take it.
    A persisted row the route's recipe serves, fresh or due, is no target
    (#2312), and each target is embedded from :meth:`ReaderRecipe.text`.

    Every live embed goes through :meth:`EmbeddingLinker.embed_texts` as one
    call, each fragment with its **own** tier (#1904): on the pool route that is
    one batched request whose chokepoint refuses INTIMATE titles per item, and
    on the local route it is the same per-text encode as before. When *query*
    is given it rides at the front of that same call, so a warm pool-routed
    vault spends exactly one short vector per reflection.

    Returns:
        Fragment ids embedded during this refresh, and the query's vector when
        *query* was given (``None`` otherwise).

    Raises:
        EmbeddingRefusedError: When *query* was given and no vector came back
            for it; the fragment vectors that did come back are kept.
    """
    recipe = ReaderRecipe.of(linker)
    targets = _live_cache_targets(corpus, persisted_cache, max_entries, recipe)
    _evict_non_targets(live_cache, [fragment for fragment, _body in targets])

    pending = _pending_live_embeds(targets, live_cache, max_live_embeds, recipe)
    texts = list(starmap(recipe.text, pending))
    items: list[tuple[str, object]] = [] if query is None else [query]
    items.extend(
        (text, fragment.privacy_tier)
        for text, (fragment, _body) in zip(texts, pending, strict=True)
    )
    vectors = linker.embed_texts(items) if items else []
    query_vector = vectors.pop(0) if query is not None else None
    embedded = _store_live_vectors(
        live_cache, [fragment for fragment, _body in pending], texts, vectors
    )
    if query is not None and query_vector is None:
        raise EmbeddingRefusedError(_QUERY_NOT_EMBEDDED)
    return embedded, query_vector


def _evict_non_targets(
    live_cache: dict[str, tuple[str, list[float]]], targets: list[Fragment]
) -> None:
    """Drop every live row whose fragment is no longer a refresh target."""
    target_ids = {fragment.id for fragment in targets}
    for fragment_id in tuple(live_cache):
        if fragment_id not in target_ids:
            del live_cache[fragment_id]


def _store_live_vectors(
    live_cache: dict[str, tuple[str, list[float]]],
    fragments: list[Fragment],
    texts: list[str],
    vectors: list[list[float] | None],
) -> set[str]:
    """Store every vector that came back, keyed by content hash; return their ids."""
    embedded: set[str] = set()
    for fragment, text, vector in zip(fragments, texts, vectors, strict=True):
        if vector is None:
            continue
        live_cache[fragment.id] = (content_hash_for_text(text), vector)
        embedded.add(fragment.id)
    return embedded


def _pending_live_embeds(
    targets: list[tuple[Fragment, str]],
    live_cache: dict[str, tuple[str, list[float]]],
    max_live_embeds: int | None,
    recipe: ReaderRecipe,
) -> list[tuple[Fragment, str]]:
    """Return the targets this call will embed, in order, within the budget."""
    pending: list[tuple[Fragment, str]] = []
    for fragment, body in targets:
        if _live_cached_vector(fragment, body, live_cache, recipe) is not None:
            continue
        if max_live_embeds is not None and len(pending) >= max_live_embeds:
            continue
        pending.append((fragment, body))
    return pending


def _embedded_for_ranking(
    fragment: Fragment,
    embedded_live: bool,
    refreshed_ids: set[str] | None,
) -> bool:
    """Return whether this request newly embedded *fragment* by either path."""
    if embedded_live:
        return True
    return refreshed_ids is not None and fragment.id in refreshed_ids


def _rank_fragments(
    query: str,
    corpus: list[tuple[Fragment, str]],
    linker: EmbeddingLinker,
    cache: CachedVectors,
    max_live_embeds: int | None = None,
    live_cache: dict[str, tuple[str, list[float]]] | None = None,
    live_embedded_ids: set[str] | None = None,
    *,
    query_vec: list[float] | None = None,
    query_tier: object = None,
) -> list[tuple[float, Fragment]]:
    """Rank *corpus* fragments by semantic similarity to *query* (descending).

    Embeds the query once with the reused *linker* and scores each fragment
    against it, drawing fresh cached vectors from *cache* to avoid re-embedding
    unchanged fragments (the cache is a pure optimisation — a hit yields the
    same vector a live embed would). Ties break by fragment id for determinism.
    Raises :class:`EmbeddingModelUnavailableError` when the embedding model
    cannot load.

    **The live-embed budget.** *max_live_embeds* bounds how many cache misses
    this one call may embed from scratch; ``None`` (the default) is unbounded,
    i.e. byte-for-byte today's behaviour, which is what keeps
    :func:`default_specialists` and the Writing Desk unchanged. When the budget
    runs out the remaining un-cached fragments are **dropped from the ranking**
    rather than embedded. That is a strict *narrowing*: a dropped fragment
    yields no title, no id and no body, and the budget is applied only to a
    corpus that ``_load_corpus`` has already filtered by the caller's override,
    so it can never admit a fragment the ceiling excluded.

    When *live_cache* is supplied, this function only reads it. Its owner has
    already populated a tier-blind, content-hash-validated prefix from the raw
    corpus; ranking still receives only this request's admitted projection.

    **What the cap costs, stated plainly.** Because the budget is spent walking
    ids in order, a bounded pass on a cold cache ranks an **id-ordered prefix of
    the corpus, not the corpus** — so the genuinely best matches can be dropped
    unscored, and the caller gets fewer and lower-ranked results. That is a
    quality loss, not merely a work saving, and it is *invisible in the return
    value*: a truncated pass and a thin vault produce the same shape. So budget
    exhaustion emits one ``WARNING`` per call carrying the counts (ranked,
    admitted, embedded, skipped). Counts only — no fragment id, title or body —
    because this logger carries no tier. The durable fix for an operator seeing
    it is ``creek link --method embeddings``, which fills the cache so nothing
    needs a live embed at all.

    **Spend order is deterministic and vault-layout independent.** The corpus is
    walked in fragment-id order, not in ``CORPUS_SUBDIRS``/directory order, so
    *which* fragments spend a bounded budget does not depend on filesystem
    traversal. The unbounded path is provably unaffected by this: the final
    ``scored.sort`` keys on ``(-score, id)``, a total order, so the input
    iteration order cannot change the output when nothing is dropped.

    Args:
        query: The user query to rank fragments against.
        corpus: ``(fragment, body)`` records to score.
        linker: The reused embedding linker.
        cache: Persisted, model-filtered embedding cache keyed by fragment id.
        max_live_embeds: Maximum cache misses this call may embed live, or
            ``None`` for unbounded (the default, and today's behaviour).
        live_cache: Optional owner-scoped, already-refreshed vector cache.
        live_embedded_ids: Ids the owner embedded while refreshing this call,
            used only for the content-free budget diagnostic.
        query_vec: The query's vector, when the refresh already embedded it
            in its own batch; otherwise it is embedded here.
        query_tier: The query's tier, handed to a non-local route's
            chokepoint (ignored by the local route).

    Returns:
        ``(cosine, fragment)`` pairs ordered by similarity descending, id
        tie-break. The scores are kept so :func:`_relevance_order` can tell a
        genuine tie (identical titles embed identically) from a ranking.
    """
    if query_vec is None:
        query_vec = _embed_one(linker, query, query_tier)
    recipe = ReaderRecipe.of(linker)
    remaining = max_live_embeds
    embedded = 0
    skipped = 0
    scored: list[tuple[float, str, Fragment]] = []
    for record in sorted(corpus, key=lambda record: record[0].id):
        fragment = record[0]
        has_budget = remaining is None or remaining > 0
        vector, embedded_live = _fragment_vector(
            record,
            linker,
            cache,
            live_cache,
            recipe,
            may_embed=has_budget,
        )
        if vector is None:
            skipped += 1
            continue
        if _embedded_for_ranking(fragment, embedded_live, live_embedded_ids):
            embedded += 1
        if embedded_live and remaining is not None:
            remaining -= 1
        scored.append((_cosine(query_vec, vector), fragment.id, fragment))
    if skipped:
        # Once per call, never per fragment: this is the only runtime signal that
        # the ranking universe was a prefix of the corpus rather than the corpus.
        # Without it a capped pass is indistinguishable from a genuinely thin
        # vault -- the caller sees fewer, lower-ranked results and nothing says
        # why. Counts only: no fragment id, title or body, because this logger
        # carries no tier and is not covered by the caller's ceiling.
        logger.warning(
            "Live-embed budget exhausted: ranked %d of %d admitted fragment(s) "
            "(%d embedded live, %d skipped for budget %s). Ranking used an "
            "id-ordered prefix, so the best matches may not have been scored. "
            "Run 'creek link --method embeddings' to fill the cache.",
            len(scored),
            len(corpus),
            embedded,
            skipped,
            max_live_embeds,
        )
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [(score, fragment) for score, _id, fragment in scored]


class RetrievalSpecialist:
    """Semantic-retrieval specialist over raw, reference, and other-author text.

    Holds a lazily-created :class:`EmbeddingLinker` on the instance so a
    long-lived specialist reused across :meth:`gather` calls loads the
    sentence-transformer model only once. The linker is instance-level (never a
    module global) so a fresh ``RetrievalSpecialist()`` per test starts cold and
    the conftest model mock cannot leak across tests.

    **Owner-scoped lifetime is not a violation of that (#1034).** "Never a
    module global" bounds the *scope*, not the *lifetime*: an instance owned by
    one ``build_server`` / one ``create_app`` and reused for that owner's calls
    is still per-owner state that a fresh test constructs cold. What is
    forbidden is a process-global or an ``lru_cache``, either of which would
    carry one test's mocked model into the next.
    :class:`creek_mcp.tools.reflect.GroundingSession` is that owner-scoped
    holder, and it keeps exactly one specialist at a time.

    **What may and may not be shared across calls.** Only the two memo slots —
    the model handle and the parquet id→vector map — are call-independent. The
    parquet is read unfiltered and is already tier-blind, and the map is only
    ever *read* for ids the current call independently admitted, so sharing it
    changes **when** it is read, never **what** it contains. Everything
    override-derived — the admitted record list, ranked order, top-k slice,
    returned bundle and live-embed counter — is a local of :meth:`gather` and
    must stay one. The session-owned live map is the third shared structure,
    but its bounded membership is reconciled from the unfiltered raw corpus
    before admission, so it too carries no caller's selection. An
    override-derived instance attribute would be a privacy leak, not an
    optimisation, and
    ``test_a_warmed_specialist_mutates_nothing_across_calls_at_any_ceiling``
    fails on the instance key set the moment one is added.

    **Two consequences of the longer lifetime, decided rather than discovered.**

    - :meth:`_get_linker` binds ``config.embeddings`` at first use, so an
      operator editing ``embeddings.model`` under a running server is picked up
      at restart rather than on the next call. Keying by vault does not close
      this: the vault path is unchanged.
    - A re-run of ``creek link`` no longer lands on the next reflection. This is
      harmless because :func:`_cached_vector` validates ``content_hash`` against
      the fragment's current text, so a stale map entry can only cause a live
      re-embed — never a wrong vector.
    """

    name = "retrieval"

    def __init__(
        self,
        *,
        linker: EmbeddingLinker | None = None,
        max_live_embeds: int | None = None,
        embedder: TextEmbedder | None = None,
        query_tier: PrivacyTier | None = None,
    ) -> None:
        """Initialise the specialist with an optional pre-built linker.

        Args:
            linker: An embedding linker to reuse; when ``None`` (the default,
                as in :func:`default_specialists`) one is created lazily on
                first :meth:`gather` and cached on the instance.
            max_live_embeds: Maximum cache misses any one :meth:`gather` may
                embed live, or ``None`` (the default) for unbounded — today's
                behaviour, which is what keeps the Writing Desk unchanged. This
                is a fixed ceiling, not a counter: the counter is a local of
                :func:`_rank_fragments`, so one call's spend never bounds the
                next one's.
            embedder: A non-local embedding route (#1904) — the attested pool
                — or ``None`` for the local sentence-transformer. Fixed for
                the instance's life, because it fixes the vector space of
                every vector the instance reads or produces.
            query_tier: The tier of the requests this instance serves, for a
                :meth:`gather` that names none and for
                :meth:`seed_similarities`. A desk run serves one request, so
                it is fixed here (#2626); ``None`` leaves a request untiered.
        """
        self._embedder = embedder
        self._query_tier = query_tier
        self._linker = linker
        self._cache: CachedVectors | None = None
        self._cache_vault: Path | None = None
        self._max_live_embeds = max_live_embeds

    def _get_linker(self, config: CreekConfig) -> EmbeddingLinker:
        """Return the instance's linker, creating and caching it on first use.

        Args:
            config: The loaded vault config supplying embeddings settings.

        Returns:
            The reused :class:`EmbeddingLinker` for this specialist instance.
        """
        if self._linker is None:
            self._linker = EmbeddingLinker(config.embeddings, embedder=self._embedder)
        return self._linker

    def _get_cache(
        self,
        linker: EmbeddingLinker,
        vault: Path,
    ) -> CachedVectors:
        """Return the persisted embeddings cache, read once per instance + vault.

        The parquet is loaded on first use for a given vault and reused across
        later :meth:`gather` calls so the desk does not re-read it every call.
        Staleness is harmless: ``_cached_vector`` validates each entry's
        ``content_hash`` against the fragment's current text, so a fragment
        re-embedded into the parquet after this instance cached the dict simply
        falls back to a live embed — never a wrong vector. A different *vault*
        reloads.

        Args:
            linker: The reused linker whose ``load_cache_vectors`` reads the parquet.
            vault: The vault whose embeddings cache is read.

        Returns:
            The cached vectors as one float32 matrix (empty when absent, #2190).
        """
        if self._cache is None or self._cache_vault != vault:
            self._cache = linker.load_cache_vectors(embeddings_cache_path(vault))
            self._cache_vault = vault
        return self._cache

    def seed_similarities(
        self, query: str, vault: Path, config: CreekConfig
    ) -> tuple[dict[str, CachedSimilarity], ReaderRecipe]:
        """Return how close each cached note is to *query*, for the link walk.

        On this instance rather than the graph agent so that one desk run
        loads one model. The vectors are scored as they stream off the cache
        and none is kept (:mod:`creek.link.query_similarity`). The query goes
        at the instance's own tier, so a non-local route refuses an intimate
        or an untiered one.

        Args:
            query: The desk's request.
            vault: The vault whose embeddings cache is read.
            config: Its loaded config.

        Returns:
            The similarities by fragment id, unfiltered by any ceiling, and
            the recipe that says which of them are current.

        Raises:
            EmbeddingModelUnavailableError: When the query cannot be embedded
                or the cache cannot be read.
        """
        linker = self._get_linker(config)
        rows = cached_similarities(
            linker, embeddings_cache_path(vault), query, tier=self._query_tier
        )
        return rows, ReaderRecipe.of(linker)

    def warm(self, vault: Path) -> None:
        """Fill both memo slots for *vault* now, so no :meth:`gather` has to.

        Exists for the concurrency case (#1034). ``/v1`` serves reads in anyio
        worker threads with several per-consumer slots, so two first requests
        can be inside :meth:`gather` at once; both would find ``self._linker``
        and ``self._cache`` empty and each would construct a linker and read the
        parquet. Atomic rebinding prevents corruption, not duplication. Doing
        every instance mutation **once, before the instance is shared**, is what
        makes "one construction, one parquet read, one model load" true rather
        than merely likely — and what lets
        ``test_a_warmed_specialist_mutates_nothing_across_calls_at_any_ceiling``
        assert that a warmed specialist is thereafter read-only.

        The one mutation left inside a concurrent :meth:`gather` is
        :meth:`EmbeddingLinker.load_model`'s lazy ``self._model`` assignment,
        reached on the first live embed. It is idempotent and rebinds
        atomically, so the worst case is two model loads with one winner —
        never a wrong vector. Callers wanting even that bounded should warm
        before sharing, which
        :class:`creek_mcp.tools.reflect.GroundingSession` does.

        **This does slightly more than :meth:`gather` alone would.** ``gather``
        returns early on an empty corpus *before* touching either memo, so a
        vault with no admitted corpus never reads the parquet path today; after
        ``warm`` it does. Benign — ``load_cache_vectors`` is empty for a missing
        path — but it is a real behaviour change, named here rather than
        discovered. No admission decision is involved: ``warm`` reads the
        model-filtered map, which is tier-blind, and takes no override.

        Args:
            vault: The vault whose config, linker and embeddings cache to load.
        """
        self._get_cache(self._get_linker(_load_config(vault)), vault)

    def can_embed(self, vault: Path) -> bool:
        """Return whether this instance's route can embed a query for *vault*.

        Asked before the corpus is read, because ranking needs the query's
        vector and a route that cannot make one ranks nothing. The managed
        vault image ships no local model, so without this question every
        key-powered reflection parsed the whole corpus and then discarded it.
        The model it loads is the one :meth:`gather` reuses.

        Args:
            vault: The vault whose config names the local model.

        Returns:
            ``True`` for a non-local route, whose own gates decide per item,
            and for a local model that loads; ``False`` when it cannot load.
        """
        if self._embedder is not None:
            return True
        try:
            self._get_linker(_load_config(vault)).load_model()
        except EmbeddingModelUnavailableError:
            return False
        return True

    def _bounded_route_cache(
        self,
        live_cache: dict[str, tuple[str, list[float]]] | None,
        max_entries: int | None,
    ) -> tuple[dict[str, tuple[str, list[float]]] | None, int | None]:
        """Return the live cache to use, minting a bounded one for a non-local route.

        The local route keeps whatever the caller passed, exactly as before
        #1904. A non-local route is metered, so it always takes the batched
        refresh path — with the caller's cache when there is one, and
        otherwise with a call-local cache under
        :data:`_POOL_SESSIONLESS_LIVE_EMBEDS`.
        """
        if self._embedder is None or live_cache is not None:
            return live_cache, max_entries
        return {}, self._max_live_embeds or _POOL_SESSIONLESS_LIVE_EMBEDS

    def _refresh(
        self,
        raw_corpus: list[tuple[Fragment, str]],
        linker: EmbeddingLinker,
        cache: CachedVectors,
        live_cache: dict[str, tuple[str, list[float]]] | None,
        max_entries: int | None,
        query: tuple[str, object],
    ) -> tuple[set[str] | None, list[float] | None]:
        """Refresh the bounded live cache when there is one.

        On a non-local route the query rides in the refresh's own batch; the
        local route embeds it separately later, exactly as before #1904.

        Returns:
            The ids embedded live and the query's vector (``None`` when the
            query was not batched), or ``(None, None)`` with no live cache.
        """
        if live_cache is None or max_entries is None:
            return None, None
        return _refresh_live_cache(
            raw_corpus,
            linker,
            cache,
            live_cache,
            max_entries=max_entries,
            max_live_embeds=self._max_live_embeds,
            query=None if self._embedder is None else query,
        )

    def gather(
        self,
        query: str,
        vault: Path,
        *,
        override: PrivacyTierOverride | None = None,
        corpus: Sequence[tuple[Fragment, str]] | None = None,
        live_cache: dict[str, tuple[str, list[float]]] | None = None,
        max_live_cache_entries: int | None = None,
        query_tier: object = None,
    ) -> EvidenceBundle:
        """Return the top-``retrieval_top_k`` fragments most relevant to *query*.

        Degrades to an empty bundle when the corpus is empty or the embedding
        model is unavailable, so the desk never crashes on a thin/offline vault.
        The persisted embeddings cache is loaded once and used to skip
        re-embedding fragments whose text is unchanged. Fragments above
        *override* are excluded from the corpus (#660).

        The raw corpus is loaded on every call. When a bounded *live_cache* is
        supplied, it is refreshed from one deterministic, unfiltered corpus
        prefix before the caller's override is applied. Admission, ranking,
        top-k selection, and the returned bundle remain request locals, so one
        caller's ceiling cannot select shared cache membership or admit content
        for another. ``max_live_embeds`` bounds the refresh's live work.

        Args:
            query: Text whose nearest fragments are requested.
            vault: Vault owning the corpus and persisted embedding cache.
            override: Per-call privacy admission cutoff.
            corpus: Optional already-parsed, unfiltered fragment records.
            live_cache: Optional owner-scoped runtime vector cache.
            max_live_cache_entries: Hard row bound for *live_cache*.
            query_tier: The query's privacy tier. Ignored on the local route.
                On a non-local route (#1904) it is checked at the chokepoint
                **first**: a query the route refuses — INTIMATE, or untiered —
                returns an empty bundle before any corpus vector is embedded,
                so a reflection that cannot be grounded spends no dial at all.
                ``None`` takes the instance's own, which is untiered too
                unless its owner named one.

        Returns:
            The configured top-k evidence bundle, possibly empty.
        """
        query_tier = self._query_tier if query_tier is None else query_tier
        if self._embedder is not None and self._embedder.refuses(query_tier):
            return EvidenceBundle()
        live_cache, max_live_cache_entries = self._bounded_route_cache(
            live_cache, max_live_cache_entries
        )
        raw_corpus = _load_raw_corpus(vault, records=corpus)
        if not raw_corpus:
            return EvidenceBundle()
        admitted = _admit_corpus(raw_corpus, override)
        bounded_live_cache = live_cache if max_live_cache_entries is not None else None
        if bounded_live_cache is None and not admitted:
            return EvidenceBundle()
        config = _load_config(vault)
        linker = self._get_linker(config)
        cache = self._get_cache(linker, vault)
        try:
            live_embedded_ids, query_vec = self._refresh(
                raw_corpus,
                linker,
                cache,
                bounded_live_cache,
                max_live_cache_entries,
                (query, query_tier),
            )
            if not admitted:
                return EvidenceBundle()
            scored = _rank_fragments(
                query,
                admitted,
                linker,
                cache,
                self._max_live_embeds,
                bounded_live_cache,
                live_embedded_ids,
                query_vec=query_vec,
                query_tier=query_tier,
            )
        except EmbeddingModelUnavailableError:
            return EvidenceBundle()
        ranked = _relevance_order(query, scored, admitted)
        return _ranked_bundle(ranked[: config.author.retrieval_top_k], admitted)


def _relevance_order(
    query: str,
    scored: Sequence[tuple[float, Fragment]],
    admitted: Sequence[tuple[Fragment, str]],
) -> list[Fragment]:
    """Order the embedding-scored fragments by fused embedding + lexical relevance.

    On a hosted route, which embeds titles until #2314, the embedding scores a
    fragment by its title alone, so fragments sharing a generic title tie and
    would otherwise be ordered by id, the same few for every query. The local
    route embeds the title and a body excerpt (#2313), so such ties are rare
    there, but a cached title vector still serves until the link pass replaces
    it. A BM25 score over each admitted fragment's title and body
    breaks those ties by what the fragment says (:mod:`creek.author.lexical`).
    Only fragments the embedding pass scored are ranked, so a fragment dropped
    by the live-embed budget stays dropped.
    """
    by_id = {fragment.id: fragment for _score, fragment in scored}
    lexical = bm25_scores(
        query,
        [
            (fragment.id, f"{fragment.title}\n{body}")
            for fragment, body in admitted
            if fragment.id in by_id
        ],
    )
    embedding = {fragment.id: score for score, fragment in scored}
    return [by_id[doc_id] for doc_id in fuse_rankings(embedding, lexical)]


def _ranked_bundle(
    top: Sequence[Fragment], admitted: Sequence[tuple[Fragment, str]]
) -> EvidenceBundle:
    """Return the retrieval bundle for *top*, each claim carrying its excerpt."""
    bodies = {fragment.id: body for fragment, body in admitted}
    return EvidenceBundle(
        claims=[
            _fragment_claim(fragment, bodies.get(fragment.id, "")) for fragment in top
        ]
    )


GRAPH_NO_VECTORS_REASON: Final[str] = (
    "none of these notes has an up-to-date embedding to choose a starting note "
    "by; run `creek link --method embeddings` first"
)
"""Why the link walk had nowhere to start when no admitted note has a vector."""


def _resolve_seed(
    similarities: Mapping[str, CachedSimilarity],
    recipe: ReaderRecipe,
    corpus: list[tuple[Fragment, str]],
) -> str | None:
    """Return the id of the note closest in meaning to the request (#2609).

    Args:
        similarities: Every cached note's closeness to the request.
        recipe: The recipe that says which cached rows are current.
        corpus: The admitted notes; only these can be the seed.

    Returns:
        The closest note, the lower id on a tie. ``None`` when no admitted
        note has a current vector: no title is matched in its place.
    """
    scored = [
        (-score, fragment.id)
        for fragment, body in corpus
        if (score := current_score(similarities, recipe, fragment, body)) is not None
    ]
    return min(scored)[1] if scored else None


def _wikilink_targets(
    body: str,
    by_id: set[str],
    by_title: dict[str, str],
) -> set[str]:
    """Resolve a body's ``[[wikilink]]`` targets to known fragment ids."""
    resolved: set[str] = set()
    for match in _WIKILINK.finditer(body):
        target = match.group(1).strip()
        fid = target if target in by_id else by_title.get(target)
        if fid:
            resolved.add(fid)
    return resolved


def _resolve_titles(corpus: list[tuple[Fragment, str]]) -> dict[str, str]:
    """Map each *unambiguous* title to its fragment id (collisions dropped).

    A title shared by two or more corpus fragments is omitted, so a wikilink to
    it resolves to nothing rather than silently linking the wrong fragment.
    """
    title_counts = Counter(fragment.title for fragment, _ in corpus)
    return {
        fragment.title: fragment.id
        for fragment, _ in corpus
        if title_counts[fragment.title] == 1
    }


def _build_link_graph(corpus: list[tuple[Fragment, str]]) -> dict[str, set[str]]:
    """Build an undirected adjacency map from wikilinks and parent/child edges.

    Wikilink targets are resolved to fragment ids by id or by title; unresolved
    targets are dropped. Edges are bidirectional so the walk follows backlinks.

    Duplicate-title resolution is **skip-on-collision**: when two or more corpus
    fragments share a title, that title is omitted from the ``by_title`` map, so
    a ``[[Shared Title]]`` wikilink resolves to nothing rather than silently
    linking the wrong fragment. Ids are always preferred over titles —
    :func:`_wikilink_targets` checks ``by_id`` first — so an exact-id link still
    resolves even when the fragment's title is ambiguous.
    """
    by_id = {fragment.id for fragment, _ in corpus}
    # Drop ambiguous titles (see _resolve_titles): a shared title resolves to no
    # id, since mis-linking the wrong fragment is worse than dropping the link.
    by_title = _resolve_titles(corpus)
    graph: dict[str, set[str]] = {fragment.id: set() for fragment, _ in corpus}
    for fragment, body in corpus:
        neighbours = {fragment.parent_id, *fragment.child_ids}
        neighbours |= _wikilink_targets(body, by_id, by_title)
        for other in neighbours:
            if other and other in graph and other != fragment.id:
                graph[fragment.id].add(other)
                graph[other].add(fragment.id)
    return graph


def _bounded_walk(
    seed: str,
    graph: dict[str, set[str]],
    breadth: int,
    depth: int,
) -> tuple[list[str], int]:
    """Breadth-first walk from *seed*, capped at *breadth* per level, *depth* deep.

    Returns the ordered visited ids and the deepest hop actually reached.
    """
    visited = [seed]
    seen = {seed}
    frontier = [seed]
    max_depth = 0
    for hop in range(1, depth + 1):
        candidates = sorted(
            {n for node in frontier for n in graph.get(node, set()) if n not in seen}
        )
        if not candidates:
            break
        layer = candidates[:breadth]
        seen.update(layer)
        visited.extend(layer)
        frontier = layer
        max_depth = hop
    return visited, max_depth


class GraphSpecialist:
    """Graph specialist — a bounded backlink walk over the vault's link graph."""

    name = "graph"

    def __init__(self, *, retrieval: RetrievalSpecialist | None = None) -> None:
        """Hold the specialist whose embedding model picks the walk's start.

        Args:
            retrieval: The roster's retrieval specialist, so the desk loads
                one model; ``None`` makes one of its own.
        """
        self._retrieval = retrieval or RetrievalSpecialist()

    def _seed(
        self,
        query: str,
        vault: Path,
        config: CreekConfig,
        corpus: list[tuple[Fragment, str]],
    ) -> tuple[str | None, str | None]:
        """Return the walk's first note, or ``None`` and why there is none."""
        try:
            similarities, recipe = self._retrieval.seed_similarities(
                query, vault, config
            )
        except EmbeddingModelUnavailableError as exc:
            logger.warning("The link walk has no start: %s", type(exc).__name__)
            return None, EMBEDDING_MODEL_UNAVAILABLE_REASON
        seed = _resolve_seed(similarities, recipe, corpus)
        if seed is None:
            logger.warning("The link walk has no start: %s", GRAPH_NO_VECTORS_REASON)
            return None, GRAPH_NO_VECTORS_REASON
        return seed, None

    def gather(
        self,
        query: str,
        vault: Path,
        *,
        override: PrivacyTierOverride | None = None,
    ) -> EvidenceBundle:
        """Walk the link graph from the note closest to *query*, within bounds.

        The walk respects ``author.graph_breadth_bound`` / ``graph_depth_bound``
        and reports its reach in ``walk_stats``. Fragments above *override* are
        excluded from the corpus before the graph is built (#660), so the walk
        never traverses or surfaces above-ceiling content. The walk starts at
        the admitted note whose saved embedding is closest to *query* (#2609).
        With no such embedding, or no model to embed *query*, there is no walk:
        the bundle carries no claim and ``walk_stats.refusal`` says why.
        """
        config = _load_config(vault)
        corpus = _load_corpus(vault, override)
        by_id = {fragment.id: fragment for fragment, _ in corpus}
        bodies = {fragment.id: body for fragment, body in corpus}
        if not by_id:
            return EvidenceBundle(walk_stats=WalkStats())
        seed, refusal = self._seed(query, vault, config, corpus)
        if seed is None:
            return EvidenceBundle(walk_stats=WalkStats(refusal=refusal))
        graph = _build_link_graph(corpus)
        visited, max_depth = _bounded_walk(
            seed,
            graph,
            config.author.graph_breadth_bound,
            config.author.graph_depth_bound,
        )
        claims = [
            _fragment_claim(by_id[fid], bodies[fid]) for fid in visited if fid in by_id
        ]
        return EvidenceBundle(
            claims=claims,
            walk_stats=WalkStats(max_depth=max_depth, fragments_visited=len(visited)),
        )


def _aggregate_dimension(
    picks: list[_DimT],
    unclassified: _DimT | None,
) -> tuple[WeightedDimension[_DimT], ...]:
    """Aggregate per-fragment canonical *picks* into weighted dimensions.

    Counts each canonical value's occurrences across the corpus, drops the
    ``unclassified`` sentinel, normalises counts into weights in ``[0.0, 1.0]``
    (the most frequent value reaching weight 1.0), and sorts weight-descending
    with the canonical value as a stable tie-break.

    Args:
        picks: One canonical enum pick per fragment (may include the
            ``unclassified`` sentinel, which is dropped).
        unclassified: The dimension's ``UNCLASSIFIED`` sentinel, or ``None``
            for dimensions whose enum has no such member (the caller has
            already dropped the absent picks; nothing further is filtered).

    Returns:
        A weight-descending tuple of :class:`WeightedDimension` entries.
    """
    counts = Counter(pick for pick in picks if pick is not unclassified)
    if not counts:
        return ()
    top = max(counts.values())
    entries = [
        WeightedDimension(value=value, weight=count / top)
        for value, count in counts.items()
    ]
    entries.sort(key=lambda wd: (-wd.weight, wd.value.value))
    return tuple(entries)


def _aggregate_optional(
    picks: list[_DimT | None],
) -> tuple[WeightedDimension[_DimT], ...]:
    """Aggregate per-fragment *picks* whose unclassified sentinel is ``None``.

    Sibling of :func:`_aggregate_dimension` for dimensions (e.g. voice register)
    whose enum has no ``UNCLASSIFIED`` member and signals an absent
    classification with ``None``. ``None`` picks are dropped, then the present
    values are aggregated with a ``None`` sentinel (which matches nothing
    real), so the weighting/sorting stay identical to the other axes.

    Args:
        picks: One canonical enum pick per fragment, or ``None`` when the
            fragment carried no classification for this dimension.

    Returns:
        A weight-descending tuple of :class:`WeightedDimension` entries.
    """
    present = [pick for pick in picks if pick is not None]
    return _aggregate_dimension(present, None)


class _FragmentSignal:
    """The canonical ontology signal a single corpus fragment carries."""

    __slots__ = ("dosage", "frequency", "mode", "phase", "voice_register")

    def __init__(self, fragment: Fragment) -> None:
        """Read *fragment*'s own classification, the model's verdict on disk.

        The signal is what ``creek classify`` wrote — the model's verdict, or
        ``unclassified`` where there is none (#2157). The specialist used to
        re-classify every fragment with the keyword ``RuleClassifier`` on the
        fly, which put keyword output into the ontology analysis whatever the
        model had said. ``voice_register`` is ``None`` when the fragment
        carries none.

        Args:
            fragment: The corpus fragment to read.
        """
        self.frequency: Frequency = Frequency(fragment.frequency.primary)
        self.phase: Phase = Phase(fragment.wavelength.phase)
        self.mode: Mode = Mode(fragment.wavelength.mode)
        self.dosage: Dosage = Dosage(fragment.wavelength.dosage)
        register = fragment.voice.voice_register
        # ``use_enum_values=True`` on ``VoiceClassification`` surfaces the
        # register as its plain ``str`` value (or ``None``); rewrap it into the
        # canonical enum so aggregation sorts on ``.value`` like the other axes.
        self.voice_register: VoiceRegister | None = (
            VoiceRegister(register) if register is not None else None
        )


_CONFIDENCE_SENTINELS: tuple[tuple[str, object], ...] = (
    ("frequency", Frequency.UNCLASSIFIED),
    ("phase", Phase.UNCLASSIFIED),
    ("mode", Mode.UNCLASSIFIED),
    ("dosage", Dosage.UNCLASSIFIED),
)
"""The sentinel-bearing axes whose classification rate feeds overall confidence."""


def _overall_confidence(signals: list[tuple[str, _FragmentSignal]]) -> float:
    """Aggregate corpus-wide classification coverage into a 0.0-1.0 confidence.

    The score is the mean, across fragments, of the fraction of
    sentinel-bearing axes (frequency / phase / mode / dosage) that resolved to
    a non-``UNCLASSIFIED`` value. A fully-classified corpus scores 1.0; an
    all-unclassified corpus scores 0.0; partial classification lands in
    between — a real signal the prior ``1.0 if signals else 0.0`` placeholder
    could not express. Voice register is excluded: it has no ``UNCLASSIFIED``
    sentinel, so "did it classify" is not well-defined for that axis.

    Args:
        signals: ``(fragment_id, signal)`` pairs for the classified corpus.

    Returns:
        The mean axis-coverage fraction, rounded to four decimal places, or
        ``0.0`` for an empty corpus.
    """
    if not signals:
        return 0.0
    axis_count = len(_CONFIDENCE_SENTINELS)
    total = 0.0
    for _fid, sig in signals:
        classified = sum(
            1
            for axis, sentinel in _CONFIDENCE_SENTINELS
            if getattr(sig, axis) is not sentinel
        )
        total += classified / axis_count
    return round(total / len(signals), 4)


def _build_analysis(
    signals: list[tuple[str, _FragmentSignal]],
    judgment: _ParadoxJudgment,
) -> OntologyAnalysis:
    """Aggregate classified *signals* into a canonical :class:`OntologyAnalysis`.

    Each axis is aggregated independently: frequency / phase / mode / dosage
    drop their ``UNCLASSIFIED`` sentinel, while voice register (no such
    sentinel) drops the ``None`` picks via :func:`_aggregate_optional`. The
    paradoxes are the model's (*judgment*), surfaced and never resolved, and
    ``overall_confidence`` reflects the corpus-wide classification coverage
    (see :func:`_overall_confidence`).

    Args:
        signals: ``(fragment_id, signal)`` pairs for the classified corpus.
        judgment: The model's paradoxes, or why it could not judge.

    Returns:
        The aggregated analysis with confidence scaled to axis coverage.
    """
    return OntologyAnalysis(
        frequencies=_aggregate_dimension(
            [sig.frequency for _id, sig in signals], Frequency.UNCLASSIFIED
        ),
        phases=_aggregate_dimension(
            [sig.phase for _id, sig in signals], Phase.UNCLASSIFIED
        ),
        modes=_aggregate_dimension(
            [sig.mode for _id, sig in signals], Mode.UNCLASSIFIED
        ),
        dosages=_aggregate_dimension(
            [sig.dosage for _id, sig in signals], Dosage.UNCLASSIFIED
        ),
        voice_registers=_aggregate_optional(
            [sig.voice_register for _id, sig in signals]
        ),
        paradoxes=judgment.paradoxes,
        paradox_refusal=judgment.refusal,
        overall_confidence=_overall_confidence(signals),
    )


@dataclass(frozen=True)
class _ParadoxJudgment:
    """The model's paradoxes for one desk run, or why there are none.

    Attributes:
        paradoxes: The contradictions the model found.
        refusal: The fixed reason no judgment was made, or ``None`` when the
            model was asked (or there was no pair to ask about).
    """

    paradoxes: tuple[OntologyParadox, ...] = ()
    refusal: str | None = None


def _load_passages(vault: Path, override: PrivacyTierOverride | None) -> list[Passage]:
    """Return the admitted corpus as passages carrying their raw tier.

    Admission (#660) reads the validated tier, as every desk specialist does.
    The passage then carries the tier its raw front matter states
    (:func:`~creek.classify.privacy_filter.raw_privacy_tier`; ``personal`` when
    it states none, ADR-0021), because its body may be shown to a model and the
    route gate must see the tier every other reader of the file sees -- the
    screen the paradox report applies (#1431).

    Args:
        vault: The vault to read.
        override: The privacy admission ceiling; ``None`` defaults to OPEN.

    Returns:
        One passage per admitted fragment.
    """
    return [
        Passage(
            fragment=fragment.model_copy(
                update={"privacy_tier": raw_privacy_tier(meta)}
            ),
            body=body,
        )
        for sub in CORPUS_SUBDIRS
        for _path, fragment, body, meta in iter_vault_fragments(vault / sub)
        if tier_within_override(fragment.privacy_tier, override)
    ]


def _cached_vectors(
    vault: Path, config: CreekConfig, embedder: TextEmbedder | None = None
) -> EmbeddingMatrix:
    """Return the vault's cached fragment vectors as one float32 matrix.

    Read through :meth:`EmbeddingLinker.load_cache_vectors` (#2190): the same
    rows :meth:`EmbeddingLinker.load_cache` admits — this config's vector
    space only, the later row winning for a repeated id — and the same
    floats, held as matrix rows rather than a ``list[float]`` per fragment,
    because :class:`_SharedVectors` keeps them for the specialist's lifetime.
    A lookup still returns the row as a ``list[float]``, so the paradox
    candidates are exactly the ones the list map gave.

    **Either recipe during a refill (#2312).** No freshness check is made, so
    while the link pass replaces title vectors with title-and-body ones the
    paradox pairs are drawn from a mix of both, in one vector space.

    Args:
        vault: The vault whose embeddings cache is read.
        config: The vault's configuration.
        embedder: The route whose vectors are read, or ``None`` for the local
            model's (#2633). Nothing is embedded on it.

    Returns:
        Fragment id to vector; empty with no cache.

    Raises:
        ParadoxEmbeddingsUnavailableError: When this host cannot read the
            cache (the ``[embeddings]`` extra is not installed).
    """
    try:
        cache = EmbeddingLinker(
            config.embeddings, embedder=embedder
        ).load_cache_vectors(embeddings_cache_path(vault))
    except ImportError as exc:
        raise ParadoxEmbeddingsUnavailableError(
            PARADOX_EMBEDDINGS_UNAVAILABLE_REASON
        ) from exc
    return cache.vectors


_CacheSignature = tuple[int, int] | None
"""A cache file's ``(mtime_ns, size)``, or ``None`` when there is no file."""


def _cache_signature(path: Path) -> _CacheSignature:
    """Return what tells one written cache file from the next.

    Args:
        path: The embeddings cache path.

    Returns:
        Its ``(mtime_ns, size)``, or ``None`` when the file does not exist.
    """
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_size


class _SharedVectors:
    """The ontology agent's cached-vector map, read once per cache file (#2251).

    :class:`RetrievalSpecialist` memoises its parquet read for the same reason:
    ``/v1`` can run several ``gather()`` calls for one vault at once (#1034),
    and paradox judgment runs on every draft and dry run (#2235). The read
    happens under a lock, so concurrent callers wait for one read and share it
    rather than each reading the parquet.

    **What is shared changes when the parquet is read, never what is read.**
    These vectors are used without a ``content_hash`` check, so unlike the
    retrieval memo a stale map is not harmless here. The memo is therefore
    keyed on the vault, the embeddings config (which decides the admitted
    vector space) and the cache file's ``(mtime_ns, size)``: a rewrite by
    ``creek link`` is read on the next call, exactly as before. The map is
    unfiltered by any caller's ceiling, so sharing it admits nothing.

    The map is an :class:`~creek.link.vector_matrix.EmbeddingMatrix` (#2190):
    about one float32 row per fragment for as long as it is shared, not a
    ``list[float]`` per fragment (~8x that).
    """

    def __init__(self, embedder: TextEmbedder | None = None) -> None:
        """Start empty.

        Args:
            embedder: The route whose vectors are read, or ``None`` for the
                local model's. Fixed here, so the memo holds one vector space.
        """
        self._embedder = embedder
        self._lock = threading.Lock()
        self._key: tuple[Path, EmbeddingsConfig, _CacheSignature] | None = None
        self._vectors: EmbeddingMatrix | None = None

    def get(self, vault: Path, config: CreekConfig) -> EmbeddingMatrix:
        """Return the vault's cached vectors, reading the parquet only on a change.

        Args:
            vault: The vault whose embeddings cache is read.
            config: The vault's configuration.

        Returns:
            Fragment id to vector; empty with no cache. Callers only read it.

        Raises:
            ParadoxEmbeddingsUnavailableError: When this host cannot read the
                cache. A failed read is not remembered.
        """
        signature = _cache_signature(embeddings_cache_path(vault))
        key = (vault, config.embeddings, signature)
        with self._lock:
            if self._vectors is None or self._key != key:
                self._vectors = _cached_vectors(vault, config, self._embedder)
                self._key = key
            return self._vectors


def _closest_pairs(
    vault: Path,
    config: CreekConfig,
    passages: list[Passage],
    vectors: _SharedVectors,
) -> list[tuple[Passage, Passage, float]]:
    """Return the :data:`DESK_PARADOX_PAIRS` closest candidate pairs.

    Candidates are the paradox report's: pairs whose cached vectors clear
    :class:`~creek.generate.paradox.ParadoxDetector`'s threshold. Fewer than
    two passages make no pair, so the cache is not read at all (#2251).

    Args:
        vault: The vault whose embeddings cache is read.
        config: The vault's configuration.
        passages: The admitted corpus.
        vectors: The specialist's shared cached-vector map.

    Returns:
        The closest pairs, most similar first.

    Raises:
        ParadoxEmbeddingsUnavailableError: When there are pairs to make and no
            fragment has a cached vector, or this host cannot read vectors.
    """
    if len(passages) < _MIN_PAIR_PASSAGES:
        return []
    embeddings = vectors.get(vault, config)
    if not any(p.fragment.id in embeddings for p in passages):
        raise ParadoxEmbeddingsUnavailableError(PARADOX_EMBEDDINGS_UNAVAILABLE_REASON)
    candidates = ParadoxDetector().candidate_pairs(
        passages, embeddings, cross_level=config.lint.paradox_cross_level
    )
    candidates.sort(key=lambda c: (-c[2], c[0].fragment.id, c[1].fragment.id))
    return candidates[:DESK_PARADOX_PAIRS]


def _judge_paradoxes(
    vault: Path,
    passages: list[Passage],
    admit: Callable[[LLMProvider], bool] | None,
    vectors: _SharedVectors,
) -> _ParadoxJudgment:
    """Ask the vault's model which of the closest pairs contradict (#2235).

    The judgment is :mod:`creek.generate.liminal_judge`'s, on the paradox
    report's routes, per-tier admission and strict-JSON verdicts. Nothing
    stands in for it: no vector, no model or an unusable answer yields no
    paradox and the fixed reason why.

    Args:
        vault: The vault.
        passages: The admitted corpus.
        admit: An extra test a configured provider must pass, or ``None``.
        vectors: The specialist's shared cached-vector map.

    Returns:
        The model's paradoxes, or the refusal.
    """
    config = _load_config(vault)
    try:
        closest = _closest_pairs(vault, config, passages, vectors)
        found = ParadoxDetector.judge_pairs(
            closest, liminal_judge_from_config(config, admit=admit)
        )
    except ParadoxEmbeddingsUnavailableError as exc:
        logger.warning(
            "The ontology agent cannot judge paradoxes: %s", type(exc).__name__
        )
        return _ParadoxJudgment(refusal=PARADOX_EMBEDDINGS_UNAVAILABLE_REASON)
    except LiminalJudgmentRefusedError as exc:
        logger.warning("The ontology agent cannot judge paradoxes: %s", exc.reason)
        return _ParadoxJudgment(refusal=exc.reason)
    return _ParadoxJudgment(
        paradoxes=tuple(
            OntologyParadox(
                fragment_ids=tuple(paradox.fragment_ids),
                description=paradox.tension,
            )
            for paradox in found
        )
    )


class OntologySpecialist:
    """Ontology specialist — APTITUDE analytics and model-found paradoxes.

    Reads every corpus fragment's own classification — the model's verdict
    ``creek classify`` wrote, never a keyword re-classification (#2157) — and
    aggregates canonical frequencies / phases / modes / dosages / voice
    registers into weighted dimensions. Its paradoxes are a model's judgment
    over the closest cached-vector pairs (#2235), surfaced and never resolved
    (Ontology §10.2; INC-019 canonical taxonomy only); without a model it
    reports that it could not judge rather than guess from labels.

    Attributes:
        admit: An extra test a configured provider must pass before it may
            judge, or ``None``. A pinned surface passes its model pin.
    """

    name = "ontology"

    def __init__(
        self,
        *,
        admit: Callable[[LLMProvider], bool] | None = None,
        embedder: TextEmbedder | None = None,
    ) -> None:
        """Record the provider admission test and the vectors' route.

        Args:
            admit: An extra test a configured provider must pass, or ``None``.
            embedder: The route whose cached vectors are compared (#2633), or
                ``None`` for the local model's. Nothing is embedded on it.
        """
        self.admit = admit
        self._vectors = _SharedVectors(embedder)

    def gather(
        self,
        query: str,
        vault: Path,
        *,
        override: PrivacyTierOverride | None = None,
    ) -> EvidenceBundle:
        """Return canonical ontological analysis grounded in corpus fragments.

        Degrades to an empty bundle when the corpus is empty so the desk never
        crashes on a thin vault. It emits the analysis and **no claims**: a
        corpus-wide statistic is not evidence for the query, and voicing it
        made the draft describe the owner's classification system instead of
        the subject. Fragments above *override* are excluded from the corpus
        (#660), and so from what the model is shown.

        Args:
            query: The user query (unused — analysis is corpus-wide).
            vault: The vault to scan.
            override: The privacy admission ceiling; ``None`` defaults to OPEN.

        Returns:
            An :class:`EvidenceBundle` carrying only the analysis, or an empty
            bundle for an empty corpus.
        """
        passages = _load_passages(vault, override)
        if not passages:
            return EvidenceBundle()
        signals = [
            (passage.fragment.id, _FragmentSignal(passage.fragment))
            for passage in passages
        ]
        # Analysis only, never a claim. The analysis steers which phase and
        # register skills condition the voice; it is not evidence about the
        # query. It used to ride along as one summary claim citing EVERY
        # scanned fragment ("Across these 30404 notes, Purple (F2) is the
        # frequency I keep coming back to"), which put the whole corpus's ids
        # into the voice prompt and the saved draft's ``source_fragments``,
        # and which the model then voiced as the essay's subject.
        judgment = _judge_paradoxes(vault, passages, self.admit, self._vectors)
        return EvidenceBundle(ontology=_build_analysis(signals, judgment))


def default_specialists(
    *,
    paradox_admit: Callable[[LLMProvider], bool] | None = None,
    route: DeskRoute = LOCAL_DESK_ROUTE,
) -> list[Specialist]:
    """Return the ordered default specialist roster (graph, retrieval, ontology).

    Args:
        paradox_admit: The ontology agent's provider admission test (a pinned
            surface's model pin), or ``None``.
        route: Where the graph and retrieval agents embed (#2626), and whose
            saved vectors the ontology agent compares (#2633).

    Returns:
        The three specialists, in order.
    """
    retrieval = RetrievalSpecialist(
        embedder=route.embedder, query_tier=route.query_tier
    )
    return [
        GraphSpecialist(retrieval=retrieval),
        retrieval,
        OntologySpecialist(admit=paradox_admit, embedder=route.embedder),
    ]
