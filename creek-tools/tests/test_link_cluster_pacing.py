"""The ``eddies`` and ``threads`` stages consult their pacer inside the stage (#2192).

Until #2192 the pacer a managed-vault link job carries reached only the embed
batches: the clustering (DBSCAN's blocked similarity matmul, the threads pair
scan) and the member rewrites ran flat out, so a warm-cache ``threads`` pass of
150 CPU-seconds was unpaced from end to end. Now the pacer is consulted per
similarity block, per row of the threads pair scan and between rewrite
batches, and never while the content lock is held: a sleep there would hold
every journal save behind it.

The pacer here is a counting stand-in that never sleeps, so every assertion is
on an exact, deterministic call sequence.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import numpy as np

import creek.link.link_engine as link_module
from creek._pacing import CpuPacer
from creek.config import CreekConfig
from creek.link import thread_windows
from creek.link.eddies import EddyDetector
from creek.link.link_engine import run_link
from creek.link.neighbours import cosine_neighbour_graph
from creek.link.threads import ThreadDetector
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.vault.mutations import ContentMutationHold
from tests.test_link_engine import _embedded_eddy_fragments
from tests.test_link_threads_pages import _one_topic, _thread_corpus

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


class _CountingPacer(CpuPacer):
    """A pacer that records each consultation and never sleeps."""

    def __init__(self, events: list[str], label: list[str]) -> None:
        """Record into *events*, tagging each call with ``label[0]``."""
        super().__init__(1.0)
        self.events = events
        self.label = label
        self.calls = 0

    def pace(self) -> float:
        """Record the call under the current label; owe nothing."""
        self.calls += 1
        self.events.append(f"pace:{self.label[0]}")
        return 0.0


def _pacer() -> _CountingPacer:
    """Return a counting pacer with its own event list."""
    return _CountingPacer([], ["-"])


def _fragments(count: int, *, days_apart: int = 1) -> list[Fragment]:
    """Return *count* in-memory fragments, *days_apart* days apart."""
    base = datetime(2026, 11, 1, 12, 0)
    return [
        Fragment(
            id=f"frag-pace-2192-{index:03d}",
            title=f"Paced fragment {index}",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            authored_at=base - timedelta(days=index * days_apart),
        )
        for index in range(count)
    ]


def test_the_neighbour_graph_paces_once_per_similarity_block() -> None:
    """Five rows in blocks of two are three blocks, so three consultations."""
    pacer = _pacer()
    matrix = np.ones((5, 3), dtype=np.float32)

    graph = cosine_neighbour_graph(matrix, 0.5, block_rows=2, pacer=pacer)

    assert pacer.calls == 3
    assert len(graph) == 5


def test_the_neighbour_graph_without_a_pacer_is_unchanged() -> None:
    """No pacer, the same graph: pacing never moves a neighbour."""
    paced = cosine_neighbour_graph(
        np.eye(4, dtype=np.float32), 0.5, block_rows=1, pacer=_pacer()
    )
    unpaced = cosine_neighbour_graph(np.eye(4, dtype=np.float32), 0.5, block_rows=1)

    assert paced.indptr.tolist() == unpaced.indptr.tolist()
    assert paced.indices.tolist() == unpaced.indices.tolist()


def test_the_eddy_detector_paces_its_clustering() -> None:
    """Each DBSCAN run's similarity blocks consult the detector's pacer."""
    fragments = _fragments(6, days_apart=90)
    pacer = _pacer()
    detector = EddyDetector(
        {fragment.id: [1.0, 0.0, 0.0] for fragment in fragments},
        min_samples=2,
        pacer=pacer,
    )

    detector.detect_eddies(fragments, min_fragments=2)

    assert pacer.calls == 1


def test_the_thread_detector_paces_every_similarity_tile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One-row tiles over three fragments are three tiles: three consultations.

    Since #2299 the pair scan is a matrix product per tile (anchor block by
    candidate chunk), so the pacer is consulted after every tile, as the
    eddies' similarity blocks are, rather than after every anchor row.
    """
    monkeypatch.setattr(thread_windows, "ANCHOR_BLOCK_ROWS", 1)
    monkeypatch.setattr(thread_windows, "CANDIDATE_CHUNK_ROWS", 1)
    fragments = _fragments(3)
    pacer = _pacer()
    detector = ThreadDetector(
        {fragment.id: [1.0, 0.0, 0.0] for fragment in fragments}, pacer=pacer
    )

    threads = detector.detect_threads(fragments, min_fragments=3)

    assert len(threads) == 1
    assert pacer.calls == 3


def test_a_small_window_is_one_tile_and_one_consultation() -> None:
    """At the default tile size three fragments are one tile."""
    fragments = _fragments(3)
    pacer = _pacer()
    detector = ThreadDetector(
        {fragment.id: [1.0, 0.0, 0.0] for fragment in fragments}, pacer=pacer
    )

    detector.detect_threads(fragments, min_fragments=3)

    assert pacer.calls == 1


def test_both_detectors_take_the_pacer_from_the_linking_config_path() -> None:
    """The single construction path carries the pacer through."""
    pacer = _pacer()
    config = CreekConfig().linking

    assert EddyDetector.from_linking_config({}, config, pacer=pacer).pacer is pacer
    assert ThreadDetector.from_linking_config({}, config, pacer=pacer).pacer is pacer


def _track_lock(monkeypatch: pytest.MonkeyPatch, pacer: _CountingPacer) -> list[bool]:
    """Record, at every consultation, whether the pass held the content lock.

    Returns:
        One flag per consultation, ``True`` when the lock was held.
    """
    held_at_pace: list[bool] = []
    state = {"holds": 0}
    real_take = ContentMutationHold.take
    real_let_go = ContentMutationHold.let_go

    def take(hold: ContentMutationHold) -> None:
        real_take(hold)
        state["holds"] += 1

    def let_go(hold: ContentMutationHold) -> None:
        if hold.held:
            state["holds"] -= 1
        real_let_go(hold)

    monkeypatch.setattr(ContentMutationHold, "take", take)
    monkeypatch.setattr(ContentMutationHold, "let_go", let_go)
    real_pace = pacer.pace

    def pace() -> float:
        held_at_pace.append(state["holds"] > 0)
        return real_pace()

    monkeypatch.setattr(pacer, "pace", pace)
    return held_at_pace


def _record_phase(
    monkeypatch: pytest.MonkeyPatch, pacer: _CountingPacer, detect: tuple[Any, str]
) -> None:
    """Label the pacer's calls ``cluster`` inside *detect* and log each rewrite."""
    owner, name = detect
    real_detect = getattr(owner, name)

    def _detect(self: object, *args: Any, **kwargs: Any) -> Any:
        pacer.label[0] = "cluster"
        try:
            return real_detect(self, *args, **kwargs)
        finally:
            pacer.label[0] = "-"

    monkeypatch.setattr(owner, name, _detect)
    real_rewrite = link_module.atomic_rewrite_text

    def _rewrite(path: Path, content: str) -> None:
        pacer.events.append("write")
        real_rewrite(path, content)

    monkeypatch.setattr(link_module, "atomic_rewrite_text", _rewrite)


def _after_first_write(events: list[str]) -> list[str]:
    """Return *events* from the first member rewrite on."""
    return events[events.index("write") :]


def test_an_eddies_pass_paces_its_clustering_and_each_rewrite_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clustering paces, every batch boundary paces, and never under the lock."""
    vault = tmp_path / "vault"
    _embedded_eddy_fragments(vault)
    monkeypatch.setattr(link_module, "LINK_REWRITE_BATCH_SIZE", 2)
    pacer = _pacer()
    held_at_pace = _track_lock(monkeypatch, pacer)
    _record_phase(monkeypatch, pacer, (EddyDetector, "detect_eddies"))

    summary = run_link(
        vault_path=vault,
        config=CreekConfig(),
        method="eddies",
        rebuild=False,
        pacer=pacer,
    )

    assert summary.member_fragments_updated == 6
    assert "pace:cluster" in pacer.events
    assert _after_first_write(pacer.events) == [
        "write",
        "write",
        "pace:-",
        "write",
        "write",
        "pace:-",
        "write",
        "write",
    ]
    assert held_at_pace
    assert not any(held_at_pace)


def test_a_threads_pass_paces_its_pair_scan_and_each_rewrite_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pair scan paces per tile and the rewrites per batch, lock let go."""
    monkeypatch.setattr(thread_windows, "ANCHOR_BLOCK_ROWS", 1)
    monkeypatch.setattr(thread_windows, "CANDIDATE_CHUNK_ROWS", 1)
    vault = tmp_path / "vault"
    _thread_corpus(vault)
    monkeypatch.setattr(link_module, "_load_or_compute_embeddings", _one_topic)
    monkeypatch.setattr(link_module, "LINK_REWRITE_BATCH_SIZE", 1)
    pacer = _pacer()
    held_at_pace = _track_lock(monkeypatch, pacer)
    _record_phase(monkeypatch, pacer, (ThreadDetector, "detect_threads"))

    summary = run_link(
        vault_path=vault,
        config=CreekConfig(),
        method="threads",
        rebuild=False,
        pacer=pacer,
    )

    assert summary.member_fragments_updated == 3
    assert pacer.events.count("pace:cluster") == 3
    assert _after_first_write(pacer.events) == [
        "write",
        "pace:-",
        "write",
        "pace:-",
        "write",
    ]
    assert not any(held_at_pace)
