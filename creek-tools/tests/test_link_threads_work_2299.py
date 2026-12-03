"""The threads scan does no per-pair Python work, and reuses unchanged windows (#2299).

The #2205 harness measured the threads stage at about 76 µs per in-window
pair: every pair went through :func:`creek.link.naming.cosine` on two
freshly listed rows. These tests count the work instead of timing it:

- a corpus with no pair near the threshold makes **no** per-pair cosine call;
- a pair near the threshold is the only kind that is measured one at a time;
- a nothing-changed pass computes no window at all, and a one-fragment change
  recomputes only the windows that fragment falls in.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import numpy as np
import pytest

from creek.config import CreekConfig
from creek.link import link_engine, naming
from creek.link.embeddings import embeddings_cache_path
from creek.link.link_engine import run_link
from creek.link.thread_windows import (
    ScanRows,
    ScanSettings,
    WindowMemo,
    read_window_memo,
    scan_windows,
    threads_memo_path,
    write_window_memo,
)
from creek.link.threads import ThreadDetector
from creek.link.vector_matrix import EmbeddingMatrix
from creek.models import Fragment, FragmentSource, SourcePlatform
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from numpy.typing import NDArray

    from creek.models import Thread

_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
_BASE = datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
_DIMS = 64
_CLUSTER = 5


def _fragments(count: int, *, days_apart: float) -> list[Fragment]:
    """Return *count* fragments, *days_apart* days apart, oldest first."""
    return [
        Fragment(
            id=f"frag-work-2299-{index:04d}",
            title=f"Work fragment {index}",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            authored_at=_BASE + timedelta(days=index * days_apart),
        )
        for index in range(count)
    ]


def _separated(count: int, seed: int = 0) -> NDArray[np.float32]:
    """Return vectors in clusters at cosine ~0.99, clusters orthogonal.

    Clusters reuse the basis directions only past ``_DIMS`` clusters, which
    every caller here stays under, so no pair lands near the 0.6 threshold.
    """
    clusters = (count + _CLUSTER - 1) // _CLUSTER
    rng = np.random.default_rng(seed)
    centres = np.eye(_DIMS)[np.arange(clusters) % _DIMS]
    noise = rng.standard_normal((count, _DIMS)) * 0.02
    return (centres[np.arange(count) // _CLUSTER] + noise).astype(np.float32)


def _matrix(
    fragments: Sequence[Fragment], vectors: NDArray[np.float32]
) -> EmbeddingMatrix:
    """Return *vectors* as the link pass holds them, one row per fragment."""
    return EmbeddingMatrix(ids=tuple(f.id for f in fragments), matrix=vectors)


@pytest.fixture
def cosine_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count every per-pair cosine the detector asks for."""
    calls = [0]
    real: Callable[..., float] = naming.cosine

    def counting(a: Sequence[float], b: Sequence[float]) -> float:
        calls[0] += 1
        return real(a, b)

    monkeypatch.setattr(naming, "cosine", counting)
    return calls


def _members(detector: ThreadDetector, fragments: list[Fragment]) -> list[list[str]]:
    """Detect and return each thread's ordered membership."""
    threads = detector.detect_threads(fragments, min_fragments=2)
    members = detector.thread_members
    return [members[t.id] for t in threads]


def test_a_bunched_window_measures_no_pair_one_at_a_time(
    cosine_calls: list[int],
) -> None:
    """300 fragments in one window are 44,850 pairs, and none is a Python cosine."""
    fragments = _fragments(300, days_apart=0)
    detector = ThreadDetector(_matrix(fragments, _separated(300)), now=_NOW)

    members = _members(detector, fragments)

    assert len(members) == 300 // _CLUSTER
    assert cosine_calls[0] == 0


def test_only_pairs_at_the_threshold_are_measured_one_at_a_time(
    cosine_calls: list[int],
) -> None:
    """One pair a hair above the threshold is the one exact comparison made."""
    fragments = _fragments(40, days_apart=0)
    vectors = _separated(40)
    border = np.zeros((2, _DIMS), dtype=np.float32)
    border[0, 0] = 1.0
    border[1, 0] = np.float32(0.6 + 1e-7)
    border[1, 1] = np.sqrt(np.float32(1.0) - border[1, 0] ** 2)
    vectors[[0, 39]] = border
    detector = ThreadDetector(_matrix(fragments, vectors), now=_NOW)

    detector.detect_threads(fragments, min_fragments=2)

    assert cosine_calls[0] == 1


def test_a_nothing_changed_pass_computes_no_window(cosine_calls: list[int]) -> None:
    """The second pass reuses every window the first one computed."""
    fragments = _fragments(200, days_apart=2.5)
    vectors = _matrix(fragments, _separated(200))
    first = ThreadDetector(vectors, now=_NOW, window_memo=WindowMemo())
    expected = _members(first, fragments)
    memo = first.window_memo
    assert first.windows_computed > 1
    assert first.windows_reused == 0

    second = ThreadDetector(vectors, now=_NOW, window_memo=memo)
    actual = _members(second, fragments)

    assert actual == expected
    assert second.windows_computed == 0
    assert second.windows_reused == first.windows_computed
    assert cosine_calls[0] == 0


def test_one_changed_fragment_recomputes_only_its_windows() -> None:
    """A changed vector reruns the windows that hold it, and no others."""
    fragments = _fragments(200, days_apart=2.5)
    vectors = _separated(200)
    first = ThreadDetector(
        _matrix(fragments, vectors), now=_NOW, window_memo=WindowMemo()
    )
    _members(first, fragments)
    changed = vectors.copy()
    changed[100] = -changed[100]

    second = ThreadDetector(
        _matrix(fragments, changed), now=_NOW, window_memo=first.window_memo
    )
    fresh = ThreadDetector(_matrix(fragments, changed), now=_NOW)

    assert _members(second, fragments) == _members(fresh, fragments)
    assert 1 <= second.windows_computed <= 2
    assert second.windows_reused == first.windows_computed - second.windows_computed


def test_the_memo_forgets_windows_no_longer_in_the_corpus() -> None:
    """A pass's memo holds only the windows that pass used."""
    fragments = _fragments(200, days_apart=2.5)
    vectors = _separated(200)
    first = ThreadDetector(
        _matrix(fragments, vectors), now=_NOW, window_memo=WindowMemo()
    )
    _members(first, fragments)
    kept = fragments[:100]

    second = ThreadDetector(
        _matrix(kept, vectors[:100]), now=_NOW, window_memo=first.window_memo
    )
    _members(second, kept)

    used = second.windows_computed + second.windows_reused
    assert len(second.window_memo) == used < len(first.window_memo)


def test_the_memo_round_trips_through_its_file(tmp_path: Path) -> None:
    """What a pass writes, the next pass reads back whole."""
    fragments = _fragments(60, days_apart=3)
    detector = ThreadDetector(
        _matrix(fragments, _separated(60)), now=_NOW, window_memo=WindowMemo()
    )
    _members(detector, fragments)
    path = tmp_path / "embeddings.parquet.threads.json"

    write_window_memo(path, detector.window_memo)

    assert read_window_memo(path) == detector.window_memo


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '{"version": 0, "windows": {}}',
        '{"version": 1, "windows": []}',
        '{"version": 1, "windows": {"k": [[0]]}}',
        '{"version": 1, "windows": {"k": [[0, "1"]]}}',
        '{"version": 1, "windows": {"k": [[0, -1]]}}',
        '{"version": 1, "windows": {"k": 3}}',
    ],
)
def test_a_damaged_memo_is_not_trusted(tmp_path: Path, text: str) -> None:
    """A memo the pass cannot vouch for reads as empty, so every window runs."""
    path = tmp_path / "memo.json"
    path.write_text(text, encoding="utf-8")

    assert len(read_window_memo(path)) == 0


def test_a_missing_memo_reads_as_empty(tmp_path: Path) -> None:
    """No memo yet is the first pass: nothing to reuse."""
    assert len(read_window_memo(tmp_path / "absent.json")) == 0


def test_the_memo_file_holds_no_fragment_id(tmp_path: Path) -> None:
    """Window keys are digests and members are local offsets: no id leaks."""
    fragments = _fragments(30, days_apart=0)
    detector = ThreadDetector(
        _matrix(fragments, _separated(30)), now=_NOW, window_memo=WindowMemo()
    )
    _members(detector, fragments)
    path = tmp_path / "memo.json"

    write_window_memo(path, detector.window_memo)

    assert "frag-work" not in path.read_text(encoding="utf-8")


def _vault(tmp_path: Path, count: int) -> Path:
    """Write *count* fragment files spread a few days apart."""
    vault = tmp_path / "vault"
    (vault / "00-Creek-Meta").mkdir(parents=True)
    for fragment in _fragments(count, days_apart=4):
        write_fragment_file(vault=vault, fragment=fragment, body=fragment.title)
    return vault


def test_a_nothing_changed_link_pass_reuses_every_thread_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run_link`` persists the memo, and the next pass computes no window."""
    vault = _vault(tmp_path, 40)
    vectors = _separated(40)

    def fixed(
        *, fragments: list[Fragment], **_kwargs: object
    ) -> link_engine.EmbeddingPass:
        by_id = {f.id: i for i, f in enumerate(_fragments(40, days_apart=4))}
        ordered = sorted(fragments, key=lambda f: by_id[f.id])
        return link_engine.EmbeddingPass(
            vectors=_matrix(ordered, vectors[[by_id[f.id] for f in ordered]]),
            computed=0,
            reused=len(fragments),
            persisted=0,
        )

    detectors: list[ThreadDetector] = []
    real_detect = ThreadDetector.detect_threads

    def spy(
        self: ThreadDetector, fragments: list[Fragment], min_fragments: int = 3
    ) -> list[Thread]:
        detectors.append(self)
        return real_detect(self, fragments, min_fragments)

    monkeypatch.setattr(link_engine, "_load_or_compute_embeddings", fixed)
    monkeypatch.setattr(ThreadDetector, "detect_threads", spy)

    first = run_link(
        vault_path=vault, config=CreekConfig(), method="threads", rebuild=False
    )
    second = run_link(
        vault_path=vault, config=CreekConfig(), method="threads", rebuild=False
    )

    assert threads_memo_path(embeddings_cache_path(vault)).exists()
    assert first.threads_detected == second.threads_detected > 0
    assert detectors[0].windows_computed > 0
    assert detectors[1].windows_computed == 0
    assert detectors[1].windows_reused == detectors[0].windows_computed


def test_a_failed_memo_write_is_logged_and_dropped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A memo that cannot be written costs the next pass its reuse, no more."""
    path = tmp_path / "absent-dir" / "memo.json"

    write_window_memo(path, WindowMemo(windows={"k": ((1, 0),)}))

    assert not path.exists()
    assert "Failed to persist the thread window memo" in caplog.text


def test_a_scan_without_a_memo_or_progress_still_joins() -> None:
    """Called bare, the scan computes every window and remembers nothing."""
    vectors = _separated(10)
    rows = ScanRows(
        ids=[f"r{i}" for i in range(10)],
        micros=[0] * 10,
        gather=lambda ids: vectors[[int(fid[1:]) for fid in ids]],
        exact=lambda _i, _j: pytest.fail("no pair is near the threshold"),
    )

    result = scan_windows(
        rows, ScanSettings(threshold=0.6, width=1), previous=None, memo_out=None
    )
    empty = scan_windows(
        ScanRows(ids=[], micros=[], gather=rows.gather, exact=rows.exact),
        ScanSettings(threshold=0.6, width=1),
        previous=None,
        memo_out=None,
    )

    assert (result.computed, result.reused) == (1, 0)
    assert sorted(result.forests[0][1]) == [
        (1, 0),
        (2, 0),
        (3, 0),
        (4, 0),
        (6, 5),
        (7, 5),
        (8, 5),
        (9, 5),
    ]
    assert (empty.computed, empty.forests) == (0, [])
