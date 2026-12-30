"""Embedding similarity for the idea miner (#2162).

Two mining strategies ask whether two texts say the same thing: the thread
terminus strategy asks whether a thread's title echoes a published essay's,
and the liminal x eddy strategy asks whether an unnamed fragment orbits an
established eddy. Until #2162 a Jaccard overlap of stopword-stripped tokens
answered both, with thresholds (0.5 and 0.35) tuned to that overlap. Whether
two texts mean the same thing is a judgment, and under epic #2155 a judgment
runs on a model or refuses: the overlap, its stopword list and its
``mining.similarity_liminal`` config key are deleted.

What replaced them is the vault's own embedding space. :class:`MiningSimilarity`
carries the space's embedder and its **calibrated** cosine threshold
(``embeddings.similarity_threshold`` locally, the pin on a pooled route), so
one number means "these say the same thing" everywhere the vault embeds.
Cosine is computed here in pure Python with :func:`math.fsum`, so a score
never depends on a BLAS kernel's summation order or on how many vectors were
compared at once.

Refusal
-------

A strategy with something to compare and no embedder raises
:class:`MiningEmbeddingsUnavailableError`, a subclass of
:class:`~creek.link.embeddings.EmbeddingModelUnavailableError`, so every
surface already answering ``embedding model unavailable`` (#2065, #2152)
answers it here too. A local model that cannot load raises that parent
directly. A route that refuses one text's tier (#2016) leaves that candidate
unscored: it is never seeded on a guess, and the strategy's diagnostic says
how many went unscored.

Tiers
-----

Each text is sent with the tier of what it is made of. A liminal fragment
carries its own. A published essay's title carries its file's raw tier
(missing is ``intimate``, because an essay is no fragment). A thread or eddy
carries no tier, so its compiled page's provenance is surveyed through
:func:`~creek.generate.compile_routing.compiled_source_ids` and
:func:`~creek.classify.privacy_filter.resolved_source_tiers`; an opaque page,
an uncompiled one, or a provenance id that does not resolve is ``intimate``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from creek.classify.privacy_filter import max_source_tier, resolved_source_tiers
from creek.generate.compile_routing import compiled_source_ids
from creek.link.embeddings import EmbeddingModelUnavailableError
from creek.models import PrivacyTier

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from pathlib import Path

    from creek.generate.compile_routing import CompiledPageIndex, CompiledSources
    from creek.link.embeddings import EmbeddingLinker

Vector = list[float]
"""One embedding vector."""

MINING_EMBEDDINGS_UNAVAILABLE_MESSAGE: Final[str] = (
    "idea mining compares texts by embedding similarity and no embedder is configured"
)
"""The fixed, content-free message of :class:`MiningEmbeddingsUnavailableError`."""

UNSCORED_REASON: Final[str] = (
    "{count} candidate(s) not scored: the embedding route may not see their text"
)
"""A strategy diagnostic's reason when the route refused some candidates' tiers."""


class MiningEmbeddingsUnavailableError(EmbeddingModelUnavailableError):
    """A mining strategy has texts to compare and no embedder to compare them."""

    def __init__(self) -> None:
        """Carry the fixed message."""
        super().__init__(MINING_EMBEDDINGS_UNAVAILABLE_MESSAGE)


@dataclass(frozen=True)
class MiningSimilarity:
    """An embedding space the miner compares texts in.

    Attributes:
        embed: Embeds ``(text, tier)`` items, one vector or ``None`` each.
        threshold: The space's calibrated cosine threshold: two texts at or
            above it say the same thing.
    """

    embed: Callable[[Sequence[tuple[str, object]]], list[Vector | None]]
    threshold: float

    @classmethod
    def of_linker(cls, linker: EmbeddingLinker) -> MiningSimilarity:
        """Return the similarity of *linker*'s space, at its threshold.

        Args:
            linker: The vault's embedding linker, local or on a pinned route.

        Returns:
            Its embedder and its (possibly pinned) similarity threshold.
        """
        return cls(
            embed=linker.embed_texts, threshold=linker.config.similarity_threshold
        )

    def vectors(self, items: Sequence[tuple[str, object]]) -> list[Vector | None]:
        """Embed *items* in one call; nothing is sent when there are none.

        Args:
            items: ``(text, tier)`` pairs.

        Returns:
            One vector or ``None`` per item, aligned with *items*.
        """
        return self.embed(items) if items else []


def require(similarity: MiningSimilarity | None) -> MiningSimilarity:
    """Return *similarity*, or refuse because there is none.

    Args:
        similarity: The miner's embedding space, or ``None``.

    Returns:
        *similarity*.

    Raises:
        MiningEmbeddingsUnavailableError: When *similarity* is ``None``.
    """
    if similarity is None:
        raise MiningEmbeddingsUnavailableError
    return similarity


def cosine(left: Vector, right: Vector) -> float:
    """Return the cosine of two vectors, summed exactly.

    Args:
        left: One vector.
        right: Another, of the same length.

    Returns:
        Their cosine; ``0.0`` when either is all zeros.
    """
    dot = math.fsum(a * b for a, b in zip(left, right, strict=True))
    norms = math.sqrt(math.fsum(a * a for a in left)) * math.sqrt(
        math.fsum(b * b for b in right)
    )
    return dot / norms if norms else 0.0


def compiled_tiers(
    vault_path: Path,
    compiled: CompiledPageIndex,
    *,
    thread_ids: Iterable[str] = (),
    eddy_ids: Iterable[str] = (),
) -> dict[str, PrivacyTier]:
    """Return the tier each thread's or eddy's compared text stands on.

    One vault walk resolves every provenance id at once.

    Args:
        vault_path: The vault root.
        compiled: The compiled-page index the texts are read from.
        thread_ids: Threads whose text is compared.
        eddy_ids: Eddies whose text is compared.

    Returns:
        Each id's most sensitive source tier, ``intimate`` where the sources
        cannot all be named.
    """
    surveys = _surveys(compiled, thread_ids, thread=True) | _surveys(
        compiled, eddy_ids, thread=False
    )
    wanted = {fid for survey in surveys.values() for fid in survey.fragment_ids}
    resolved = resolved_source_tiers(vault_path, wanted) if wanted else {}
    return {
        target: _survey_tier(survey, resolved) for target, survey in surveys.items()
    }


def _surveys(
    compiled: CompiledPageIndex, targets: Iterable[str], *, thread: bool
) -> dict[str, CompiledSources]:
    """Return each thread's (or, when not *thread*, each eddy's) source survey."""
    return {
        target: compiled_source_ids(
            compiled,
            thread_ids=(target,) if thread else (),
            eddy_ids=() if thread else (target,),
        )
        for target in targets
    }


def _survey_tier(
    survey: CompiledSources, resolved: Mapping[str, PrivacyTier]
) -> PrivacyTier:
    """Return *survey*'s most sensitive tier, ``intimate`` if any source is unnamed."""
    named = [resolved.get(fid) for fid in survey.fragment_ids]
    known = [tier for tier in named if tier is not None]
    if survey.opaque or len(known) < len(named):
        return PrivacyTier.INTIMATE
    return max_source_tier(known)
