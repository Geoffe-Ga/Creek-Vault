"""The embeddings bulk pass checkpoints its cache as it goes.

On a managed vault of ~13k fragments a cold ``link --method embeddings`` pass
used to persist the parquet only once *every* vector had been generated — on
the local route one ``model.encode`` over the whole corpus — so a job killed,
timed out or restarted part-way saved nothing and every retry started from
zero, never converging. The pass now embeds in bounded batches and rewrites
the cache after each one, so an interrupted pass leaves every finished batch
on disk and the retry embeds only what is left.

Both routes are pinned: the local sentence-transformer (the conftest's mocked
model) and a non-local :class:`~creek.link.embeddings.TextEmbedder`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from unittest.mock import MagicMock, patch

import numpy as np
import pyarrow.parquet as pq
import pytest

from creek.classify.llm.router import refuses_off_device
from creek.config import CreekConfig
from creek.link import link_engine
from creek.link.embeddings import (
    POOL_EMBEDDING_ROUTE,
    EmbeddingLinker,
    EmbeddingSpace,
    embeddings_cache_path,
)
from creek.link.link_engine import run_link
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from tests.helpers import write_fragment_file
from tests.pool_support import (
    PINNED_EMBED_DIMENSIONS,
    PINNED_EMBED_MODEL,
    PINNED_EMBED_THRESHOLD,
    fake_vector,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_BATCH: Final[int] = 2
"""The checkpoint batch the tests shrink the pass to."""

_FRAGMENTS: Final[int] = 5
"""Three batches of two, two and one."""

_DIMS: Final[int] = 8


class _InterruptedError(RuntimeError):
    """Stands in for the kill, timeout or restart that ends a pass."""


def _vault(tmp_path: Path, count: int = _FRAGMENTS) -> Path:
    """Return a vault of *count* OPEN fragments."""
    vault = tmp_path / "vault"
    for index in range(count):
        write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id=f"frag-ckpt-{index:04d}",
                title=f"Checkpoint fragment {index}",
                source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                privacy_tier=PrivacyTier.OPEN,
            ),
            body=f"body {index}",
        )
    return vault


def _cached_ids(vault: Path) -> set[str]:
    """Return the fragment ids the on-disk parquet holds."""
    return set(
        pq.read_table(embeddings_cache_path(vault)).column("fragment_id").to_pylist()
    )


def _link(vault: Path, embedder: _Route | None = None) -> link_engine.LinkSummary:
    """Run the embeddings bulk pass."""
    return run_link(
        vault_path=vault,
        config=CreekConfig(),
        method="embeddings",
        rebuild=False,
        embedder=embedder,
    )


@pytest.fixture
def small_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the checkpoint batch so a five-fragment vault spans three."""
    monkeypatch.setattr(link_engine, "EMBEDDING_CHECKPOINT_BATCH", _BATCH)


class _LocalModel:
    """A sentence-transformer double that dies on its *fail_on*-th encode."""

    def __init__(self, fail_on: int | None = None) -> None:
        self.fail_on = fail_on
        self.encoded: list[list[str]] = []

    def encode(self, sentences: str | list[str], **_kwargs: object) -> np.ndarray:
        batch = [sentences] if isinstance(sentences, str) else list(sentences)
        if self.fail_on is not None and len(self.encoded) + 1 == self.fail_on:
            raise _InterruptedError
        self.encoded.append(batch)
        rows = [fake_vector(text, _DIMS) for text in batch]
        array = np.asarray(rows, dtype=np.float32)
        return array[0] if isinstance(sentences, str) else array


def _patched_model(model: _LocalModel) -> object:
    """Install *model* as the loaded sentence-transformer."""
    return patch(
        "creek.link.embeddings._load_sentence_transformer",
        return_value=MagicMock(encode=model.encode),
    )


@pytest.mark.usefixtures("small_batches")
class TestLocalRoute:
    """The local sentence-transformer pass checkpoints after every batch."""

    def test_an_interrupted_pass_keeps_every_finished_batch(
        self, tmp_path: Path
    ) -> None:
        """Dying on the third encode leaves the first two batches cached."""
        vault = _vault(tmp_path)
        model = _LocalModel(fail_on=3)

        with _patched_model(model), pytest.raises(_InterruptedError):
            _link(vault)

        assert [len(batch) for batch in model.encoded] == [_BATCH, _BATCH]
        assert len(_cached_ids(vault)) == 2 * _BATCH

    def test_the_retry_embeds_only_what_the_interruption_left(
        self, tmp_path: Path
    ) -> None:
        """The resumed pass encodes the one missing fragment, not all five."""
        vault = _vault(tmp_path)
        with _patched_model(_LocalModel(fail_on=3)), pytest.raises(_InterruptedError):
            _link(vault)
        resumed = _LocalModel()

        with _patched_model(resumed):
            summary = _link(vault)

        assert [len(batch) for batch in resumed.encoded] == [1]
        assert summary.fragments_embedded == 1
        assert summary.vectors_persisted == _FRAGMENTS
        assert len(_cached_ids(vault)) == _FRAGMENTS

    def test_no_encode_spans_more_than_one_checkpoint_batch(
        self, tmp_path: Path
    ) -> None:
        """The corpus is never one all-or-nothing ``encode`` call."""
        vault = _vault(tmp_path)
        model = _LocalModel()

        with _patched_model(model):
            summary = _link(vault)

        assert [len(batch) for batch in model.encoded] == [2, 2, 1]
        assert summary.fragments_embedded == _FRAGMENTS
        assert summary.vectors_persisted == _FRAGMENTS


def test_the_shipped_checkpoint_batch_is_bounded() -> None:
    """A real checkpoint is a few hundred fragments, not the whole corpus."""
    assert 1 <= link_engine.EMBEDDING_CHECKPOINT_BATCH <= 1000


class _Route:
    """A non-local embedding route that can die or stop answering mid-pass."""

    def __init__(
        self, *, fail_on: int | None = None, silent_from: int | None = None
    ) -> None:
        self.fail_on = fail_on
        self.silent_from = silent_from
        self.calls: list[int] = []

    @property
    def space(self) -> EmbeddingSpace:
        return EmbeddingSpace(
            route=POOL_EMBEDDING_ROUTE,
            model=PINNED_EMBED_MODEL,
            dimensions=PINNED_EMBED_DIMENSIONS,
            similarity_threshold=PINNED_EMBED_THRESHOLD,
        )

    def refuses(self, tier: object) -> bool:
        return refuses_off_device(tier, "pool")

    def embed(self, items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        call = len(self.calls) + 1
        if self.fail_on is not None and call == self.fail_on:
            raise _InterruptedError
        self.calls.append(len(items))
        if self.silent_from is not None and call >= self.silent_from:
            return [None] * len(items)
        return [
            None if self.refuses(tier) else fake_vector(text) for text, tier in items
        ]


@pytest.mark.usefixtures("small_batches")
class TestRemoteRoute:
    """The non-local route checkpoints the same way, and stops when it stops."""

    def test_an_interrupted_pass_keeps_every_finished_batch(
        self, tmp_path: Path
    ) -> None:
        """A route that dies on its third call leaves two batches cached."""
        vault = _vault(tmp_path)
        route = _Route(fail_on=3)

        with pytest.raises(_InterruptedError):
            _link(vault, route)

        assert route.calls == [_BATCH, _BATCH]
        assert len(_cached_ids(vault)) == 2 * _BATCH

    def test_the_retry_sends_the_route_only_what_is_left(self, tmp_path: Path) -> None:
        """The resumed pass dials the route once, for the last fragment."""
        vault = _vault(tmp_path)
        with pytest.raises(_InterruptedError):
            _link(vault, _Route(fail_on=3))
        resumed = _Route()

        summary = _link(vault, resumed)

        assert resumed.calls == [1]
        assert summary.vectors_persisted == _FRAGMENTS

    def test_a_route_that_stops_answering_is_not_dialled_again(
        self, tmp_path: Path
    ) -> None:
        """A short batch ends the pass, as the route's own first failure does.

        The pool stops at its first failed request and answers ``None`` for the
        rest; batching must not turn that one stop into a dial per remaining
        batch. What it did answer is still persisted for the next pass.
        """
        vault = _vault(tmp_path)
        route = _Route(silent_from=2)

        summary = _link(vault, route)

        assert route.calls == [_BATCH, _BATCH]
        assert summary.fragments_embedded == _BATCH
        assert len(_cached_ids(vault)) == _BATCH


def test_a_batch_of_refused_tiers_does_not_stop_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch the chokepoint refused wholesale is not a route that stopped."""
    monkeypatch.setattr(link_engine, "EMBEDDING_CHECKPOINT_BATCH", 1)
    vault = tmp_path / "vault"
    for index, tier in enumerate(
        (PrivacyTier.INTIMATE, PrivacyTier.OPEN, PrivacyTier.OPEN)
    ):
        write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id=f"frag-tier-{index:04d}",
                title=f"Tier fragment {index}",
                source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                privacy_tier=tier,
            ),
            body=f"body {index}",
        )
    route = _Route()

    summary = _link(vault, route)

    assert summary.fragments_embedded == 2
    assert _cached_ids(vault) == {"frag-tier-0001", "frag-tier-0002"}


def test_admitted_counts_what_the_route_may_answer() -> None:
    """Local admits everything; a route admits only what it does not refuse."""
    fragments = [
        Fragment(
            id=f"frag-adm-{tier.value}",
            title=tier.value,
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            privacy_tier=tier,
        )
        for tier in (PrivacyTier.INTIMATE, PrivacyTier.OPEN)
    ]
    config = CreekConfig().embeddings

    assert EmbeddingLinker(config=config).admitted(fragments) == len(fragments)
    assert EmbeddingLinker(config=config, embedder=_Route()).admitted(fragments) == 1
