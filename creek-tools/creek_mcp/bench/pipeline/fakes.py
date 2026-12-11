"""Deterministic stand-ins for the classifier and the embedder.

They stand in for a *model*, never for a rule: production has no keyword or
rule fallback for classification (#2157) and none for embeddings (#2159), and
these fakes are not one either. They live only in the harness, are injected
only through the seams a managed vault already uses — a request-scoped
provider for classify (ADR-0015) and a non-local embedding route for link
(#1904) — and answer from a hash of their input, so no word in a fragment
decides a verdict.

**Classifier.** :class:`FakeClassifierProvider` returns a schema-valid
classification whose primary frequency is picked by hashing the prompt. The
answer is fixed-size, so the pass's own parsing and writing is what gets
measured.

**Embedder.** :class:`ClusteredEmbedder` returns vectors that fall into
``clusters`` groups: a fixed unit centre per group, plus fixed-length noise
seeded by the text. Two members of one group sit at a cosine of about
``1 / (1 + NOISE**2)`` (0.85), above the default resonance threshold; two
groups' centres are near-orthogonal in a high-dimensional space. So eddies and
threads find real clusters, as they would in a real corpus, instead of the
all-noise or all-one-cluster degenerate cases.

Its ``route`` is the pool's by default. The harness runs it as the local route
instead (:data:`creek_mcp.bench.pipeline.stage.EMBEDDING_ROUTE`, #2313), whose
recipe embeds each fragment's title and body excerpt, so the measured stage
pays for reading the bodies.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from creek.classify.llm.completion import Completion
from creek.link.embeddings import POOL_EMBEDDING_ROUTE, EmbeddingSpace
from creek.models import PrivacyTier

if TYPE_CHECKING:
    from collections.abc import Sequence

FAKE_CLASSIFIER_MODEL: Final[str] = "bench-fake-classifier"
"""The model id the fake classifier reports."""

FAKE_EMBEDDING_MODEL: Final[str] = "bench-fake-clustered"
"""The model id of the fake embedder's vector space."""

NOISE: Final[float] = 0.42
"""Length of each vector's noise relative to its unit cluster centre."""

_FREQUENCIES: Final[int] = 10
"""APTITUDE frequencies F1..F10."""

_DIGEST_BYTES: Final[int] = 8
"""Digest bytes read for a choice or a seed."""

_VERDICT: Final[str] = """\
frequency:
  primary: F{primary}
  secondary: []
wavelength:
  phase: rising
  mode: express
  orientation: do
  dosage: medicine
voice:
  voice_register: analytical
  confidence: forming
"""
"""A schema-valid classification; only the primary frequency varies."""

_NOT_POSITIVE: Final[str] = "dimensions and clusters must be positive"


def _digest(text: str) -> bytes:
    """Return a process-stable digest of *text* (``hash()`` is salted)."""
    return hashlib.sha256(text.encode("utf-8")).digest()


@dataclass
class FakeClassifierProvider:
    """A local, deterministic classifier provider that counts its calls.

    Satisfies :class:`creek.classify.llm.base.LLMProvider`.

    Attributes:
        calls: Completions served so far.
    """

    is_cloud: bool = field(default=False, init=False)
    calls: int = 0

    @property
    def model(self) -> str:
        """The fake's model id."""
        return FAKE_CLASSIFIER_MODEL

    @property
    def available(self) -> bool:
        """Always available: there is nothing to reach."""
        return True

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        """Return the verdict this prompt hashes to.

        Args:
            prompt: The classification prompt.
            max_tokens: Ignored; the verdict is fixed-size.
            system: Ignored.

        Returns:
            A schema-valid classification.
        """
        del max_tokens, system
        self.calls += 1
        primary = int.from_bytes(_digest(prompt)[:_DIGEST_BYTES], "big")
        return Completion(text=_VERDICT.format(primary=primary % _FREQUENCIES + 1))


@dataclass
class ClusteredEmbedder:
    """A pool-shaped embedding route returning clustered, seeded vectors.

    Satisfies :class:`creek.link.embeddings.TextEmbedder`.

    Attributes:
        dimensions: Vector length.
        clusters: How many groups the vectors fall into.
        seed: Selects the cluster centres.
        route: The route label its space reports: the pool's, or the local
            one when it stands in for the local model.
        calls: Vectors returned so far (refused items are not counted).
    """

    dimensions: int
    clusters: int
    seed: int
    route: str = POOL_EMBEDDING_ROUTE
    calls: int = 0

    def __post_init__(self) -> None:
        """Refuse an empty space.

        Raises:
            ValueError: When *dimensions* or *clusters* is not positive.
        """
        if self.dimensions < 1 or self.clusters < 1:
            raise ValueError(_NOT_POSITIVE)

    @property
    def space(self) -> EmbeddingSpace:
        """The pinned space: the fake's route and model."""
        return EmbeddingSpace(
            route=self.route,
            model=FAKE_EMBEDDING_MODEL,
            dimensions=self.dimensions,
        )

    def refuses(self, tier: object) -> bool:
        """Return whether *tier* may not be embedded: INTIMATE, as on the pool."""
        return tier is PrivacyTier.INTIMATE

    def cluster_of(self, text: str) -> int:
        """Return the group *text* belongs to."""
        return int.from_bytes(_digest(text)[:_DIGEST_BYTES], "big") % self.clusters

    def embed(self, items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        """Return one vector per item, ``None`` for a refused tier.

        Args:
            items: ``(text, tier)`` pairs.

        Returns:
            One entry per item, aligned with *items*.
        """
        vectors: list[list[float] | None] = []
        for text, tier in items:
            if self.refuses(tier):
                vectors.append(None)
                continue
            self.calls += 1
            vectors.append(self._vector(text))
        return vectors

    def _vector(self, text: str) -> list[float]:
        """Return *text*'s vector: its cluster's centre plus seeded noise."""
        import numpy as np  # lazy: numpy lives in the [embeddings] extra

        centre_seed = [self.seed, self.cluster_of(text)]
        raw_direction = np.random.default_rng(centre_seed).standard_normal(
            self.dimensions
        )
        direction = raw_direction / np.linalg.norm(raw_direction)
        noise_seed = int.from_bytes(_digest(text)[_DIGEST_BYTES:], "big")
        raw_noise = np.random.default_rng(noise_seed).standard_normal(self.dimensions)
        noise = raw_noise * (NOISE / np.linalg.norm(raw_noise))
        vector: list[float] = (direction + noise).astype(np.float32).tolist()
        return vector
