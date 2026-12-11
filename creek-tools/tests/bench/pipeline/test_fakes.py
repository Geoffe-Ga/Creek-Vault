"""The pipeline harness's model stand-ins: deterministic, local, countable."""

from __future__ import annotations

import math

import pytest

from creek.classify.llm.orchestrator import LLMClassifier
from creek.config import LLMConfig
from creek.link.embeddings import LOCAL_EMBEDDING_ROUTE, POOL_EMBEDDING_ROUTE
from creek.models import PrivacyTier
from creek_mcp.bench.pipeline.fakes import (
    FAKE_EMBEDDING_MODEL,
    ClusteredEmbedder,
    FakeClassifierProvider,
)


def _cosine(left: list[float], right: list[float]) -> float:
    """Return the cosine similarity of two vectors."""
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    return dot / (math.hypot(*left) * math.hypot(*right))


def test_classifier_answers_a_verdict_the_real_parser_accepts() -> None:
    """The fake's answer passes the production schema, so the pass writes it."""
    provider = FakeClassifierProvider()
    parsed = LLMClassifier(config=LLMConfig()).validate_response(
        provider.complete("any prompt").text
    )
    assert set(parsed) >= {"frequency", "wavelength", "voice"}


def test_classifier_is_local_deterministic_and_counts_calls() -> None:
    """Same prompt, same answer; every call is counted; nothing leaves."""
    provider = FakeClassifierProvider()
    assert provider.is_cloud is False
    assert provider.available is True
    assert provider.model == "bench-fake-classifier"
    first = provider.complete("prompt one", max_tokens=8, system="s").text
    assert provider.complete("prompt one").text == first
    provider.complete("prompt two")
    assert provider.calls == 3


def test_classifier_varies_its_verdict_by_prompt_not_by_keyword() -> None:
    """Verdicts spread over frequencies by hash, so no keyword drives them."""
    provider = FakeClassifierProvider()
    classifier = LLMClassifier(config=LLMConfig())
    primaries: set[object] = set()
    for index in range(60):
        parsed = classifier.validate_response(provider.complete(f"p {index}").text)
        frequency = parsed["frequency"]
        assert isinstance(frequency, dict)
        primaries.add(frequency["primary"])
    assert len(primaries) > 1


def test_embedder_pins_a_pool_shaped_space_of_the_requested_size() -> None:
    """The managed vault embeds off-device, so the fake takes that route."""
    embedder = ClusteredEmbedder(dimensions=16, clusters=3, seed=0)
    space = embedder.space
    assert space.route == POOL_EMBEDDING_ROUTE
    assert space.model == FAKE_EMBEDDING_MODEL
    assert space.dimensions == 16
    vectors = embedder.embed([("a", PrivacyTier.OPEN), ("b", PrivacyTier.OPEN)])
    assert [len(vector or []) for vector in vectors] == [16, 16]
    assert embedder.calls == 2


def test_embedder_can_stand_in_for_the_local_model() -> None:
    """The harness runs it as the local route, whose recipe reads bodies."""
    embedder = ClusteredEmbedder(
        dimensions=8, clusters=2, seed=0, route=LOCAL_EMBEDDING_ROUTE
    )
    assert embedder.space.route == LOCAL_EMBEDDING_ROUTE
    assert embedder.space.model == FAKE_EMBEDDING_MODEL


def test_embedder_refuses_intimate_only() -> None:
    """The pool route's tier rule: INTIMATE is never embedded."""
    embedder = ClusteredEmbedder(dimensions=4, clusters=1, seed=0)
    assert embedder.refuses(PrivacyTier.INTIMATE) is True
    assert embedder.refuses(PrivacyTier.OPEN) is False
    assert embedder.embed([("text", PrivacyTier.INTIMATE)]) == [None]
    assert embedder.calls == 0


def test_embedder_is_deterministic_and_clustered() -> None:
    """Same text, same vector; members of a cluster resonate, others do not."""
    embedder = ClusteredEmbedder(dimensions=256, clusters=4, seed=1)
    texts = [f"note {index}" for index in range(40)]
    vectors = [
        vector
        for vector in embedder.embed([(text, PrivacyTier.OPEN) for text in texts])
        if vector is not None
    ]
    again = ClusteredEmbedder(dimensions=256, clusters=4, seed=1).embed(
        [(texts[0], PrivacyTier.OPEN)]
    )
    assert again == [vectors[0]]
    by_cluster: dict[int, list[list[float]]] = {}
    for text, vector in zip(texts, vectors, strict=True):
        by_cluster.setdefault(embedder.cluster_of(text), []).append(vector)
    assert len(by_cluster) > 1
    members = next(group for group in by_cluster.values() if len(group) > 1)
    assert _cosine(members[0], members[1]) > 0.8
    others = [group[0] for group in by_cluster.values()]
    assert abs(_cosine(others[0], others[1])) < 0.3


@pytest.mark.parametrize(
    ("dimensions", "clusters"),
    [(0, 1), (4, 0)],
)
def test_embedder_refuses_an_empty_space(dimensions: int, clusters: int) -> None:
    """A zero-sized space or no clusters cannot stand in for a model."""
    with pytest.raises(ValueError, match="must be positive"):
        ClusteredEmbedder(dimensions=dimensions, clusters=clusters, seed=0)
