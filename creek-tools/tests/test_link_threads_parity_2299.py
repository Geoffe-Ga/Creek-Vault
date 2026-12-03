"""Thread output is pinned to the pairwise scan it replaced (#2299).

Until #2299 :meth:`ThreadDetector._cluster` compared every in-window pair one
at a time: :meth:`EmbeddingMatrix.__getitem__` turned each row into a Python
list and :func:`creek.link.naming.cosine` measured the pair, about 76 µs a
pair. The vectorised scan must give the same threads, member for member, on
every corpus shape, including pairs whose cosine sits within a few float32
ulps of the threshold.

The oracle below is that pairwise scan, copied verbatim apart from progress
reporting and pacing. :class:`_PairwiseDetector` swaps it in for
:meth:`ThreadDetector._cluster`, so the rest of detection (partitioning,
splitting, materialisation) is shared and only the clustering is compared.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from creek.link import naming, thread_windows
from creek.link.cluster_limits import SplitPolicy
from creek.link.threads import ThreadDetector, _UnionFind
from creek.link.vector_matrix import EmbeddingMatrix
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.time import effective_authored_at

if TYPE_CHECKING:
    from collections.abc import Mapping

    from numpy.typing import NDArray

    from creek.models import Thread

_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
_BASE = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
_LA = ZoneInfo("America/Los_Angeles")
_DIMS = 64
_THRESHOLD = 0.6
#: Offsets from the threshold the borderline pairs are built at: inside a
#: float32 matmul's rounding, so a scan that trusted it would flip some.
_BORDER_DELTAS = (-3e-6, -1e-6, -3e-7, -1e-7, 0.0, 1e-7, 3e-7, 1e-6, 3e-6)


class _PairwiseDetector(ThreadDetector):
    """The detector with the pre-#2299 pairwise scan as its clustering."""

    def _cluster(
        self,
        sorted_frags: list[Fragment],
        *,
        similarity_threshold: float | None = None,
    ) -> _UnionFind:
        """Union every in-window pair whose cosine exceeds the threshold."""
        threshold = (
            self.similarity_threshold
            if similarity_threshold is None
            else similarity_threshold
        )
        uf = _UnionFind()
        for frag in sorted_frags:
            uf.add(frag.id)
        window = timedelta(days=self.window_days)
        for i, frag_a in enumerate(sorted_frags):
            anchor_at = effective_authored_at(frag_a)
            for frag_b in sorted_frags[i + 1 :]:
                if effective_authored_at(frag_b) - anchor_at > window:
                    break
                emb_a = self.embeddings.get(frag_a.id)
                emb_b = self.embeddings.get(frag_b.id)
                if emb_a is None or emb_b is None:
                    continue
                if naming.cosine(emb_a, emb_b) > threshold:
                    uf.union(frag_a.id, frag_b.id)
        return uf


@dataclass(frozen=True)
class _Corpus:
    """Fragments and their vectors, as one matrix and as plain lists."""

    fragments: list[Fragment]
    ids: tuple[str, ...]
    matrix: NDArray[np.float32]

    def as_matrix(self) -> EmbeddingMatrix:
        """Return the vectors the way the link pass holds them."""
        return EmbeddingMatrix(ids=self.ids, matrix=self.matrix.copy())

    def as_lists(self) -> dict[str, list[float]]:
        """Return the vectors as a plain mapping of float64 lists."""
        return {
            fid: [float(x) for x in row]
            for fid, row in zip(self.ids, self.matrix, strict=True)
        }


def _fragment(index: int, at: datetime) -> Fragment:
    """Return one in-memory fragment authored at *at*."""
    return Fragment(
        id=f"frag-2299-{index:05d}",
        title=f"Parity fragment {index}",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        authored_at=at,
    )


def _unit(rng: np.random.Generator, count: int) -> NDArray[np.float64]:
    """Return *count* random unit vectors."""
    raw = rng.standard_normal((count, _DIMS))
    return raw / np.linalg.norm(raw, axis=1, keepdims=True)


def _clustered(rng: np.random.Generator, count: int) -> NDArray[np.float64]:
    """Return *count* vectors in clusters of about five, at assorted scales."""
    centres = _unit(rng, max(1, count // 5))
    noise = _unit(rng, count) * rng.uniform(0.3, 1.1, (count, 1))
    scale = rng.uniform(0.01, 100.0, (count, 1))
    return (centres[np.arange(count) % len(centres)] + noise) * scale


def _borderline(rng: np.random.Generator) -> NDArray[np.float64]:
    """Return pairs whose cosine is the threshold plus each border delta."""
    rows: list[NDArray[np.float64]] = []
    for delta in _BORDER_DELTAS:
        a, other = _unit(rng, 2)
        orth = other - a * float(a @ other)
        orth /= np.linalg.norm(orth)
        cos = _THRESHOLD + delta
        rows.extend((a, a * cos + orth * np.sqrt(1.0 - cos * cos)))
    return np.array(rows)


def _times(rng: np.random.Generator, count: int, shape: str) -> list[datetime]:
    """Return *count* authored instants for a corpus *shape*."""
    if shape == "bunched":
        return [_BASE] * count
    if shape == "spread":
        span = timedelta(days=400).total_seconds()
        offsets = sorted(rng.uniform(0, span, count))
        return [_BASE + timedelta(seconds=float(s)) for s in offsets]
    # "edges": exact window boundaries, ties and DST-crossing local times.
    window = timedelta(days=30)
    edges = [
        _BASE,
        _BASE + window,
        _BASE + window + timedelta(microseconds=1),
        _BASE + 2 * window,
        datetime(2024, 3, 1, 12, 0, tzinfo=_LA),
        datetime(2024, 3, 31, 12, 0, tzinfo=_LA),
        datetime(2024, 3, 31, 11, 0, tzinfo=_LA),
        datetime(2024, 3, 31, 13, 0, tzinfo=_LA),
    ]
    return [edges[i % len(edges)] for i in range(count)]


def _corpus(seed: int, *, count: int, shape: str) -> _Corpus:
    """Return a seeded corpus mixing clusters, borderline pairs and oddities.

    Borderline pairs share one instant so they always meet inside a window.
    Some fragments have no vector, one has a zero vector, and one a vector
    whose float32 norm overflows.
    """
    rng = np.random.default_rng(seed)
    vectors = np.vstack([_clustered(rng, count), _borderline(rng)])
    vectors[3] = 0.0
    vectors[5] = 1e30
    times = _times(rng, count, shape) + [_BASE] * (len(vectors) - count)
    fragments = [_fragment(i, at) for i, at in enumerate(times)]
    withheld = {7, 11}
    kept = [i for i in range(len(fragments)) if i not in withheld]
    return _Corpus(
        fragments=fragments,
        ids=tuple(fragments[i].id for i in kept),
        matrix=vectors[kept].astype(np.float32),
    )


def _detect(
    cls: type[ThreadDetector],
    vectors: Mapping[str, list[float]],
    fragments: list[Fragment],
    *,
    split_policy: SplitPolicy | None = None,
) -> list[tuple[str, str, list[str]]]:
    """Return each detected thread's id, title and ordered membership."""
    detector = cls(
        vectors,
        now=_NOW,
        similarity_threshold=_THRESHOLD,
        split_policy=split_policy,
    )
    threads: list[Thread] = detector.detect_threads(fragments, min_fragments=2)
    members = detector.thread_members
    return [(t.id, t.title, members[t.id]) for t in threads]


@pytest.mark.parametrize("shape", ["bunched", "spread", "edges"])
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_threads_match_the_pairwise_scan(shape: str, seed: int) -> None:
    """Every shape and seed gives the pairwise scan's threads exactly."""
    corpus = _corpus(seed, count=160, shape=shape)

    expected = _detect(_PairwiseDetector, corpus.as_matrix(), corpus.fragments)
    actual = _detect(ThreadDetector, corpus.as_matrix(), corpus.fragments)

    assert expected
    assert actual == expected


def test_plain_list_vectors_match_the_pairwise_scan() -> None:
    """A caller's dict of float64 lists clusters as the pairwise scan does."""
    corpus = _corpus(3, count=120, shape="spread")

    expected = _detect(_PairwiseDetector, corpus.as_lists(), corpus.fragments)
    actual = _detect(ThreadDetector, corpus.as_lists(), corpus.fragments)

    assert actual == expected


def test_borderline_pairs_keep_their_strict_threshold_side() -> None:
    """Pairs a hair either side of the threshold join exactly as before."""
    corpus = _corpus(4, count=10, shape="bunched")

    expected = _detect(_PairwiseDetector, corpus.as_matrix(), corpus.fragments)
    actual = _detect(ThreadDetector, corpus.as_matrix(), corpus.fragments)

    assert actual == expected


def test_reclustered_components_match_the_pairwise_scan() -> None:
    """The splitter's tightened rounds go through the same scan and agree."""
    corpus = _corpus(5, count=200, shape="bunched")
    policy = SplitPolicy(size_ceiling=4, max_fraction=0.01, max_depth=3)

    expected = _detect(
        _PairwiseDetector, corpus.as_matrix(), corpus.fragments, split_policy=policy
    )
    actual = _detect(
        ThreadDetector, corpus.as_matrix(), corpus.fragments, split_policy=policy
    )

    assert actual == expected


def _knife_edge(pairs: int, dims: int) -> _Corpus:
    """Return *pairs* pairs at the threshold to within 3e-7, in one instant.

    At *dims* dimensions float32 rounding is of that order, so the pairwise
    cosine and a matrix product disagree about the side of some pairs.
    """
    rng = np.random.default_rng(2299)
    rows: list[NDArray[np.float64]] = []
    for delta in rng.uniform(-3e-7, 3e-7, pairs):
        a, other = rng.standard_normal((2, dims))
        a /= np.linalg.norm(a)
        orth = other - a * float(a @ other)
        orth /= np.linalg.norm(orth)
        cos = _THRESHOLD + float(delta)
        rows.extend((a, a * cos + orth * np.sqrt(1.0 - cos * cos)))
    fragments = [_fragment(i, _BASE) for i in range(len(rows))]
    return _Corpus(
        fragments=fragments,
        ids=tuple(f.id for f in fragments),
        matrix=np.array(rows).astype(np.float32),
    )


_Detected = list[tuple[str, str, list[str]]]


@pytest.fixture(scope="module")
def knife_edge() -> tuple[_Corpus, _Detected]:
    """The knife-edge corpus and the pairwise scan's threads over it."""
    corpus = _knife_edge(150, 1024)
    return corpus, _detect(_PairwiseDetector, corpus.as_matrix(), corpus.fragments)


def test_knife_edge_pairs_keep_the_pairwise_side(
    knife_edge: tuple[_Corpus, _Detected],
) -> None:
    """A hundred and fifty pairs within 3e-7 of the threshold join as before."""
    corpus, expected = knife_edge

    actual = _detect(ThreadDetector, corpus.as_matrix(), corpus.fragments)

    assert expected
    assert actual == expected


def test_without_the_border_band_a_borderline_pair_flips(
    knife_edge: tuple[_Corpus, _Detected], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The band is load-bearing: trusting the tile outright changes threads.

    This is the float tolerance the exact recheck exists for. With the band
    at zero, some pair a few ulps from the threshold lands on the other side
    of it in the float32 matrix product, and the threads differ.
    """
    corpus, expected = knife_edge
    monkeypatch.setattr(thread_windows, "border_band", lambda _dimensions: 0.0)

    trusted = _detect(ThreadDetector, corpus.as_matrix(), corpus.fragments)

    assert trusted != expected
