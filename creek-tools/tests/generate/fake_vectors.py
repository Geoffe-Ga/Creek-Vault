"""Deterministic stand-in vectors for the idea miner's embedding space (#2162).

The miner compares texts by embedding cosine. Tests need vectors that are
stable across processes and hosts, so :func:`word_vector` counts each
lower-case word into one of :data:`DIMENSIONS` buckets chosen by CRC-32 (not
:func:`hash`, which is salted per process). Two texts that share words score
high, disjoint texts score zero: enough to stand for "these say the same
thing" in a test, with no model.

:class:`FakeEmbedder` records every call and can refuse chosen texts the way
a pooled route refuses a tier, answering ``None`` for them.
"""

from __future__ import annotations

import re
import zlib
from typing import TYPE_CHECKING, Final

from creek.generate.mining_similarity import MiningSimilarity

if TYPE_CHECKING:
    from collections.abc import Sequence

DIMENSIONS: Final[int] = 512
"""Buckets a fake vector spreads its words over."""

THRESHOLD: Final[float] = 0.4
"""The fake space's calibrated threshold."""

_WORD = re.compile(r"[a-z]+")
_FILLER: Final[frozenset[str]] = frozenset(
    {"a", "an", "and", "at", "for", "in", "is", "of", "on", "the", "to"}
)


def word_vector(text: str) -> list[float]:
    """Return *text*'s word-count vector over :data:`DIMENSIONS` buckets."""
    vector = [0.0] * DIMENSIONS
    for word in _WORD.findall(text.lower()):
        if word not in _FILLER:
            vector[zlib.crc32(word.encode()) % DIMENSIONS] += 1.0
    return vector


class FakeEmbedder:
    """Embeds with :func:`word_vector`; records each call; refuses on request."""

    def __init__(self, *, refuse: Sequence[str] = ()) -> None:
        """Script the fake.

        Args:
            refuse: Substrings; a text containing any is answered ``None``.
        """
        self.refuse = tuple(refuse)
        self.calls: list[list[tuple[str, object]]] = []

    def __call__(self, items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        """Embed *items*, one vector or ``None`` each."""
        self.calls.append(list(items))
        return [
            None if any(part in text for part in self.refuse) else word_vector(text)
            for text, _tier in items
        ]

    @property
    def tiers(self) -> dict[str, object]:
        """Each embedded text's tier, across every call."""
        return {text: tier for call in self.calls for text, tier in call}


def fake_similarity(
    embedder: FakeEmbedder | None = None, threshold: float = THRESHOLD
) -> MiningSimilarity:
    """Return a mining similarity over *embedder* (a fresh one by default)."""
    return MiningSimilarity(embed=embedder or FakeEmbedder(), threshold=threshold)
