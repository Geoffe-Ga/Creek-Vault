"""The threads stage's in-window similarity scan, vectorised and memoised (#2299).

:class:`~creek.link.threads.ThreadDetector` joins two fragments when both lie
inside one sliding time window and their cosine similarity strictly exceeds a
threshold. Until #2299 it measured every such pair in Python — a row turned
into a list by :meth:`EmbeddingMatrix.__getitem__`, then
:func:`creek.link.naming.cosine` — at about 76 µs a pair, so an undated
13,000-fragment import (one window, 84 million pairs) never finished.

This module computes the same joins a block at a time:

**Similarity tiles.** Anchors are taken in blocks, and each block is compared
with its in-window candidates in chunks: one float32 matrix product per tile,
scaled by each row's inverse norm. The window is the exact predicate the
pairwise scan used (``t_b - t_a > window`` ends a row), evaluated on integer
microseconds, so no timezone or DST arithmetic can move a boundary.

**Exact borderline pairs.** A float32 matrix product does not round the way
the pairwise scan's per-pair ``np.dot`` and norms did, so a tile can put a pair
a few ulps on the other side of the threshold. Both computations are within
``(2d + 6)`` float32 rounding units of the true cosine for well-scaled rows of
``d`` dimensions, so a tile value more than :func:`border_band` from the
threshold — twice the sum of both bounds — is on the same side as the pairwise
scan's. Every pair inside the band, and every pair involving a row whose norm
is zero, non-finite or outside ``[2**-40, 2**40]`` (where float32 could
underflow or overflow), is measured by the caller's own exact comparison: the
pairwise scan itself. So a borderline pair cannot flip; only pairs a model
would place at the threshold to within ~5e-4 pay the old per-pair cost.

**Component forests.** The joins only feed a union-find, so a tile's joins are
folded into connected components with numpy label propagation, and what is
kept is one spanning forest per window: at most one edge per member.

**Window memo.** A window's forest is a pure function of its members — their
ids, authored instants and float32 vectors — plus the threshold and the window
width. :func:`window_key` digests exactly those, and :class:`WindowMemo` maps a
key to its forest. A pass hands the previous pass's memo in; a window whose key
is there is reused without a single product, and the memo the pass hands on
holds only the windows it used. Windows are anchored on fixed time buckets one
window wide, so a new or changed fragment invalidates only the buckets it
falls in or is a candidate for. The file holds digests and member offsets,
never a fragment id, title or vector.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from creek._fsio import atomic_write_text

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    import numpy as np
    from numpy.typing import NDArray

    from creek._pacing import CpuPacer

logger = logging.getLogger(__name__)

THREADS_MEMO_SUFFIX: Final[str] = ".threads.json"
"""Suffix of the window memo written beside the embeddings cache."""

WINDOW_MEMO_VERSION: Final[int] = 1
"""Bumped whenever a window's forest would change meaning, retiring old memos."""

ANCHOR_BLOCK_ROWS: Final[int] = 512
"""Anchors compared per tile; a tile is at most this many rows tall."""

CANDIDATE_CHUNK_ROWS: Final[int] = 2048
"""Candidates compared per tile; with the block, bounds a tile at 4 MB."""

_DIGEST_CHUNK_ROWS: Final[int] = 1024
"""Rows gathered at once while digesting vectors and measuring norms."""

_MIN_NORM: Final[float] = 2.0**-40
"""Below this norm a row is measured exactly: float32 products may underflow."""

_MAX_NORM: Final[float] = 2.0**40
"""Above this norm a row is measured exactly: float32 products may overflow."""

_FLOAT32_UNIT: Final[float] = 2.0**-24
"""Unit roundoff of float32."""

_PAIR: Final[int] = 2
"""Entries in one memoised forest edge: ``[member, root]``."""

_EPOCH: Final[datetime] = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND: Final[timedelta] = timedelta(microseconds=1)

Forest = tuple[tuple[int, int], ...]
"""A window's spanning forest: ``(member, root)`` offsets from its first member."""


def threads_memo_path(cache_path: Path) -> Path:
    """Return the window memo's path beside *cache_path*.

    Args:
        cache_path: The embeddings cache parquet.

    Returns:
        ``<cache_path>.threads.json``.
    """
    return cache_path.with_name(cache_path.name + THREADS_MEMO_SUFFIX)


def epoch_micros(moment: datetime) -> int:
    """Return *moment* as whole microseconds since the Unix epoch, exactly.

    Integer arithmetic on the UTC instant, so ``micros(b) - micros(a) >
    micros(window)`` decides exactly what ``b - a > window`` decides for two
    aware datetimes.

    Args:
        moment: An aware datetime.

    Returns:
        The instant in microseconds.
    """
    return (moment - _EPOCH) // _MICROSECOND


def window_micros(days: int) -> int:
    """Return a window of *days* days in microseconds."""
    return timedelta(days=days) // _MICROSECOND


def border_band(dimensions: int) -> float:
    """Return how far from the threshold a tile value must be to be trusted.

    Both the pairwise cosine and a tile's are within ``(2d + 6)`` float32
    rounding units of the true cosine for well-scaled rows (a ``d``-term dot
    product, two square roots of ``d``-term sums, a division or two scalings).
    The band is twice their sum, ``(8d + 24)`` units, so a tile value outside
    it lies on the pairwise scan's side of the threshold.

    Args:
        dimensions: The vectors' length.

    Returns:
        The half-width of the band around the threshold.
    """
    return (8 * dimensions + 24) * _FLOAT32_UNIT


def window_ends(micros: Sequence[int], width: int) -> list[int]:
    """Return, per row, the first later row outside its window.

    Row ``i``'s candidates are rows ``i + 1`` up to (not including)
    ``ends[i]`` — the rows the pairwise scan visited before its ``break``.

    Args:
        micros: Each row's instant, ascending.
        width: The window in microseconds.

    Returns:
        One end per row, each at least ``i + 1`` and non-decreasing.
    """
    ends: list[int] = []
    end = 0
    for i, start in enumerate(micros):
        end = max(end, i + 1)
        while end < len(micros) and micros[end] - start <= width:
            end += 1
        ends.append(end)
    return ends


def anchor_buckets(micros: Sequence[int], width: int) -> list[tuple[int, int]]:
    """Return the ``[start, stop)`` runs of rows sharing one time bucket.

    Buckets are fixed spans of one window width, so a bucket's candidates lie
    in it and the next bucket only, and a change elsewhere leaves it alone.

    Args:
        micros: Each row's instant, ascending.
        width: The window in microseconds.

    Returns:
        Contiguous, non-empty runs covering every row in order.
    """
    span = max(width, 1)
    runs: list[tuple[int, int]] = []
    start = 0
    for i in range(1, len(micros) + 1):
        if i == len(micros) or micros[i] // span != micros[start] // span:
            runs.append((start, i))
            start = i
    return runs


@dataclass
class WindowMemo:
    """Window key to spanning forest, as one pass found them.

    Attributes:
        windows: Each remembered window's forest, by window key.
    """

    windows: dict[str, Forest] = field(default_factory=dict)

    def get(self, key: str) -> Forest | None:
        """Return the forest remembered under *key*, or ``None``."""
        return self.windows.get(key)

    def put(self, key: str, forest: Forest) -> None:
        """Remember *forest* under *key*."""
        self.windows[key] = forest

    def __len__(self) -> int:
        """Return the number of remembered windows."""
        return len(self.windows)


def _is_offset(value: object) -> bool:
    """Return whether *value* is a non-negative int (a bool is not one)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _forest_of(value: object) -> Forest | None:
    """Return *value* as a forest when it is a list of non-negative int pairs."""
    if not isinstance(value, list):
        return None
    pairs: list[tuple[int, int]] = []
    for pair in value:
        if not isinstance(pair, list) or len(pair) != _PAIR:
            return None
        if not all(_is_offset(x) for x in pair):
            return None
        pairs.append((pair[0], pair[1]))
    return tuple(pairs)


def read_window_memo(path: Path) -> WindowMemo:
    """Return the memo at *path*, or an empty one when it cannot be trusted.

    Args:
        path: The memo file.

    Returns:
        The remembered windows; empty when the file is missing, unreadable,
        of another version, or malformed anywhere.
    """
    try:
        memo = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return WindowMemo()
    if not isinstance(memo, dict) or memo.get("version") != WINDOW_MEMO_VERSION:
        return WindowMemo()
    windows = memo.get("windows")
    if not isinstance(windows, dict):
        return WindowMemo()
    out: dict[str, Forest] = {}
    for key, value in windows.items():
        forest = _forest_of(value)
        if forest is None:
            return WindowMemo()
        out[str(key)] = forest
    return WindowMemo(windows=out)


def write_window_memo(path: Path, memo: WindowMemo) -> None:
    """Persist *memo* at *path*; a failed write is logged and dropped.

    Args:
        path: The memo file; its parent directory must exist.
        memo: The windows the pass used.
    """
    payload = {
        "version": WINDOW_MEMO_VERSION,
        "windows": {
            key: [list(pair) for pair in forest] for key, forest in memo.windows.items()
        },
    }
    try:
        atomic_write_text(
            path, json.dumps(payload, sort_keys=True, separators=(",", ":"))
        )
    except OSError as exc:
        logger.warning(
            "Failed to persist the thread window memo to %s: %s",
            path,
            type(exc).__name__,
        )


@dataclass(frozen=True)
class ScanRows:
    """One domain's vector-bearing rows, in time order, ready to scan.

    Attributes:
        ids: Fragment IDs, ascending by authored instant.
        micros: Each row's instant in epoch microseconds.
        gather: Returns the float32 rows of the given IDs, in order.
        exact: The pairwise scan's own test for rows ``i`` and ``j``.
    """

    ids: Sequence[str]
    micros: Sequence[int]
    gather: Callable[[Sequence[str]], NDArray[np.float32]]
    exact: Callable[[int, int], bool]


@dataclass(frozen=True)
class _Prepared:
    """Per-row facts measured once per scan."""

    inverse_norms: NDArray[np.float32]
    digests: list[bytes]
    dimensions: int


def _prepare(rows: ScanRows, *, digest: bool) -> _Prepared:
    """Measure every row's inverse norm (NaN when ill-scaled) and digest.

    Args:
        rows: The scan's rows.
        digest: Whether the memo needs each row's vector digest.

    Returns:
        The per-row facts.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    count = len(rows.ids)
    inverse = np.empty(count, dtype=np.float32)
    digests: list[bytes] = []
    dimensions = 0
    for start in range(0, count, _DIGEST_CHUNK_ROWS):
        block = rows.gather(rows.ids[start : start + _DIGEST_CHUNK_ROWS])
        dimensions = int(block.shape[1])
        with np.errstate(all="ignore"):
            norms = np.linalg.norm(block.astype(np.float64), axis=1)
            scaled = (norms >= _MIN_NORM) & (norms <= _MAX_NORM)
            inverse[start : start + len(block)] = np.where(scaled, 1.0 / norms, np.nan)
        if digest:
            digests.extend(hashlib.sha256(row.tobytes()).digest() for row in block)
    return _Prepared(inverse_norms=inverse, digests=digests, dimensions=dimensions)


def window_key(
    rows: ScanRows,
    digests: Sequence[bytes],
    bounds: tuple[int, int, int],
    settings: tuple[float, int],
) -> str:
    """Digest everything one window's forest depends on.

    Args:
        rows: The scan's rows.
        digests: Each row's vector digest.
        bounds: ``(start, stop, end)``: the window's anchors are rows
            ``[start, stop)`` and its members rows ``[start, end)``.
        settings: ``(threshold, width)``.

    Returns:
        A hex SHA-256 digest.
    """
    start, stop, end = bounds
    threshold, width = settings
    hasher = hashlib.sha256()
    header = f"{WINDOW_MEMO_VERSION}|{threshold!r}|{width}|{stop - start}|{end - start}"
    hasher.update(header.encode("utf-8"))
    for i in range(start, end):
        hasher.update(f"|{rows.ids[i]}|{rows.micros[i]}|".encode())
        hasher.update(digests[i])
    return hasher.hexdigest()


def _hook(
    labels: NDArray[np.intp], left: NDArray[np.intp], right: NDArray[np.intp]
) -> None:
    """Fold the edges ``left[k] -- right[k]`` into *labels*, in place.

    Label propagation: every label points at a smaller member of its own
    component; hooking a root under the smaller root of an edge's other end,
    then jumping every pointer to its root, repeats until each edge's ends
    share one root.

    Args:
        labels: Each member's root, every root its own label.
        left: Edge ends.
        right: The other ends.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    while True:
        roots_l, roots_r = labels[left], labels[right]
        split = roots_l != roots_r
        if not split.any():
            return
        low = np.minimum(roots_l[split], roots_r[split])
        high = np.maximum(roots_l[split], roots_r[split])
        np.minimum.at(labels, high, low)
        while True:
            jumped = labels[labels]
            if np.array_equal(jumped, labels):
                break
            labels[:] = jumped


@dataclass(frozen=True)
class _Tile:
    """One anchor block against one candidate chunk."""

    anchors: tuple[int, int]
    candidates: tuple[int, int]


def _tile_sims(
    rows: ScanRows,
    prepared: _Prepared,
    tile: _Tile,
    ends: Sequence[int],
) -> tuple[NDArray[np.float32], NDArray[np.bool_]]:
    """Return *tile*'s cosines and which of its pairs share a window.

    Args:
        rows: The scan's rows.
        prepared: Their inverse norms.
        tile: Which anchors and candidates.
        ends: Each row's window end.

    Returns:
        ``(sims, in_window)``, both anchors by candidates. A pair with an
        ill-scaled row has a NaN cosine.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    (a0, a1), (c0, c1) = tile.anchors, tile.candidates
    inverse = prepared.inverse_norms
    with np.errstate(all="ignore"):
        products = rows.gather(rows.ids[a0:a1]) @ rows.gather(rows.ids[c0:c1]).T
        sims = products * inverse[a0:a1, None] * inverse[None, c0:c1]
    candidates = np.arange(c0, c1)[None, :]
    in_window = (candidates > np.arange(a0, a1)[:, None]) & (
        candidates < np.asarray(ends[a0:a1], dtype=np.intp)[:, None]
    )
    return sims, in_window


def _tile_edges(
    rows: ScanRows,
    prepared: _Prepared,
    tile: _Tile,
    ends: Sequence[int],
    threshold: float,
) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
    """Return the in-window pairs of *tile* whose cosine exceeds *threshold*.

    A tile cosine more than :func:`border_band` above the threshold joins and
    one more than it below does not; every other in-window pair — NaN ones
    included — is decided by :attr:`ScanRows.exact`, the pairwise scan.

    Args:
        rows: The scan's rows.
        prepared: Their inverse norms.
        tile: Which anchors and candidates.
        ends: Each row's window end.
        threshold: The strict cosine floor.

    Returns:
        ``(anchors, candidates)``: the joined pairs' row numbers.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    sims, in_window = _tile_sims(rows, prepared, tile, ends)
    band = border_band(prepared.dimensions)
    # float64 bounds, so the comparison is not rounded to float32 first.
    above = sims > np.float64(threshold + band)
    below = sims < np.float64(threshold - band)
    sure_i, sure_j = np.nonzero(in_window & above)
    open_i, open_j = np.nonzero(in_window & ~above & ~below)
    a0, c0 = tile.anchors[0], tile.candidates[0]
    confirmed = [
        k
        for k in range(len(open_i))
        if rows.exact(a0 + int(open_i[k]), c0 + int(open_j[k]))
    ]
    left = np.concatenate([sure_i, open_i[confirmed]]) + a0
    right = np.concatenate([sure_j, open_j[confirmed]]) + c0
    return left, right


def _tiles(start: int, stop: int, ends: Sequence[int]) -> Iterator[_Tile]:
    """Yield the tiles covering anchors ``[start, stop)`` and their windows."""
    for a0 in range(start, stop, ANCHOR_BLOCK_ROWS):
        a1 = min(a0 + ANCHOR_BLOCK_ROWS, stop)
        for c0 in range(a0 + 1, ends[a1 - 1], CANDIDATE_CHUNK_ROWS):
            yield _Tile((a0, a1), (c0, min(c0 + CANDIDATE_CHUNK_ROWS, ends[a1 - 1])))


@dataclass(frozen=True)
class ScanSettings:
    """How one scan compares rows.

    Attributes:
        threshold: The strict cosine floor.
        width: The window in microseconds.
        pacer: Consulted after every tile, or ``None``.
        progress: Called with the anchors each finished block covered.
    """

    threshold: float
    width: int
    pacer: CpuPacer | None = None
    progress: Callable[[int], object] | None = None


def _window_forest(
    rows: ScanRows,
    prepared: _Prepared,
    bounds: tuple[int, int, int],
    ends: Sequence[int],
    settings: ScanSettings,
) -> Forest:
    """Compute one window's spanning forest from its tiles.

    Args:
        rows: The scan's rows.
        prepared: Their inverse norms.
        bounds: ``(start, stop, end)`` of the window.
        ends: Each row's window end.
        settings: The scan's settings.

    Returns:
        ``(member, root)`` offsets from ``start``.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    start, stop, end = bounds
    labels = np.arange(end - start, dtype=np.intp)
    for tile in _tiles(start, stop, ends):
        left, right = _tile_edges(rows, prepared, tile, ends, settings.threshold)
        _hook(labels, left - start, right - start)
        if settings.pacer is not None:
            settings.pacer.pace()
    members = np.nonzero(labels != np.arange(end - start))[0]
    return tuple((int(m), int(labels[m])) for m in members)


@dataclass
class ScanResult:
    """What one scan joined, and how much of it was reused.

    Attributes:
        forests: Each window's ``(start, forest)``, offsets from ``start``.
        computed: Windows whose tiles were computed.
        reused: Windows taken from the previous memo.
    """

    forests: list[tuple[int, Forest]]
    computed: int = 0
    reused: int = 0


def scan_windows(
    rows: ScanRows,
    settings: ScanSettings,
    *,
    previous: WindowMemo | None,
    memo_out: WindowMemo | None,
) -> ScanResult:
    """Return every window's forest, reusing what *previous* remembers.

    Args:
        rows: The scan's rows, ascending by instant.
        settings: The threshold, window and pacing.
        previous: The last pass's memo, or ``None`` to memoise nothing.
        memo_out: Receives every window this scan used, or ``None``.

    Returns:
        The windows' forests and the computed/reused counts.
    """
    result = ScanResult(forests=[])
    if not rows.ids:
        return result
    memoised = previous is not None and memo_out is not None
    prepared = _prepare(rows, digest=memoised)
    ends = window_ends(rows.micros, settings.width)
    for start, stop in anchor_buckets(rows.micros, settings.width):
        bounds = (start, stop, ends[stop - 1])
        if settings.progress is not None:
            settings.progress(stop - start)
        key = ""
        if previous is not None and memo_out is not None:
            key = window_key(
                rows, prepared.digests, bounds, (settings.threshold, settings.width)
            )
            forest = previous.get(key)
            if forest is not None:
                memo_out.put(key, forest)
                result.forests.append((start, forest))
                result.reused += 1
                continue
        forest = _window_forest(rows, prepared, bounds, ends, settings)
        if memo_out is not None and key:
            memo_out.put(key, forest)
        result.forests.append((start, forest))
        result.computed += 1
    return result
