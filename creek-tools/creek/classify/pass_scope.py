"""Which files a whole-corpus classify pass opens (#2201).

Before #2201 every whole-corpus pass listed ``01-Fragments`` and opened every
file in it, so a second pass over an unchanged 13,000-fragment vault cost more
CPU than the first. The pass now asks the sidecar index (#2199), refreshed by
a ``stat``-only walk, and opens:

* every fragment without a settled stamp (``classification_method`` neither
  ``llm`` nor ``manual``): the work the pass exists to do;
* every fragment whose file changed since the last *completed* whole-corpus
  pass (the watermark): a settled fragment still owes its free passes (the
  tier, the hashtag backfill, the praxis page) whenever its file changes;
* every indexed file that holds no fragment, so an unreadable file is still
  reported on every pass, as before; those are notes, and rare.

``force`` widens the selection to every indexed fragment; it
re-derives settled answers, so nothing can be skipped. A fragment left closed
is counted exactly as a full pass would have counted it: it is a fragment, and
it is preserved under its stamp, which the index holds.

The watermark is the pass's start, read from the filesystem's own clock (the
modification time of a probe file written as the scope is taken), so it has
the same granularity as every fragment's ``mtime_ns``: a file written after
the scope has an ``mtime_ns`` no smaller than it, and is selected (a file
written in the same clock tick just before is selected too, harmlessly). It
is recorded only after a whole-corpus pass none of whose writes failed, and a
pass re-opens its own writes once, on the next pass. A pass that did not complete
leaves the previous watermark, so the next pass re-opens everything changed
since then. Deleting the watermark (or the index) costs one full pass, never a
missed fragment. Two gaps are inherent and deliberate: a settled fragment
restored with an *old* modification time is not revisited, and a praxis page
deleted by hand is re-created only when its fragment's file next changes (or
by a ``force`` pass).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from creek._fsio import atomic_rewrite_text
from creek.classify.constants import LLM_METHOD, MANUAL_METHOD
from creek.vault.index import open_index

if TYPE_CHECKING:
    from pathlib import Path

FRAGMENTS_SUBTREE: Final[str] = "01-Fragments"
"""The corpus subtree a classify pass covers."""

WATERMARK_RELPATH: Final[tuple[str, ...]] = (
    "00-Creek-Meta",
    "Processing-Log",
    "classify-watermark.json",
)
"""Where the last completed whole-corpus pass records its watermark."""

_PROBE_SUFFIX: Final[str] = ".probe"
"""Suffix of the probe file whose modification time starts a pass."""

_WATERMARK_KEY: Final[str] = "modified_after_ns"


@dataclass(frozen=True)
class PassScope:
    """The files one classify pass opens, and the fragments it leaves closed.

    Attributes:
        files: The files to open, in path order.
        settled_llm: Fragments left closed under an ``llm`` stamp.
        settled_manual: Fragments left closed under a ``manual`` stamp.
        started_ns: When the scope was taken: the next watermark, once the
            pass completes.
        whole_corpus: Whether the pass covers the whole corpus, and so may
            record a watermark; ``False`` for a pass scoped to named ids.
    """

    files: list[Path]
    settled_llm: int = 0
    settled_manual: int = 0
    started_ns: int = 0
    whole_corpus: bool = False


def watermark_path(vault_path: Path) -> Path:
    """Return the file holding the last completed pass's watermark.

    Args:
        vault_path: Vault root.

    Returns:
        ``<vault>/00-Creek-Meta/Processing-Log/classify-watermark.json``.
    """
    return vault_path.joinpath(*WATERMARK_RELPATH)


def read_watermark(vault_path: Path) -> int | None:
    """Return the recorded watermark, or ``None`` when there is none to trust.

    Args:
        vault_path: Vault root.

    Returns:
        Nanoseconds since the epoch, or ``None`` for a missing, unreadable or
        malformed record (the next pass is then a full one).
    """
    try:
        recorded = json.loads(watermark_path(vault_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = recorded.get(_WATERMARK_KEY) if isinstance(recorded, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def record_completed_pass(vault_path: Path, scope: PassScope) -> None:
    """Record *scope*'s start as the watermark the next pass selects from.

    Args:
        vault_path: Vault root.
        scope: The scope of the pass that just completed.
    """
    path = watermark_path(vault_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = json.dumps({_WATERMARK_KEY: scope.started_ns})
    atomic_rewrite_text(path, record + "\n")


def _filesystem_now(vault_path: Path) -> int:
    """Return the vault filesystem's current time, as it would stamp a write.

    Args:
        vault_path: Vault root.

    Returns:
        The ``mtime_ns`` of a probe file written (and removed) just now.
    """
    probe = watermark_path(vault_path).with_suffix(_PROBE_SUFFIX)
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_bytes(b"")
    try:
        return probe.stat().st_mtime_ns
    finally:
        probe.unlink(missing_ok=True)


def corpus_scope(vault_path: Path, *, widen: bool) -> PassScope:
    """Return what a whole-corpus pass opens, from the refreshed index.

    Call it with the content lock held: the paths are resolved under it.

    Args:
        vault_path: Vault root.
        widen: ``force``: select every fragment.

    Returns:
        The pass's scope.
    """
    started_ns = _filesystem_now(vault_path)
    watermark = None if widen else read_watermark(vault_path)
    selected: list[str] = []
    settled_parts: dict[str, list[tuple[str, str, str]]] = {}
    reopened: list[str] = []
    settled = {LLM_METHOD: 0, MANUAL_METHOD: 0}
    with open_index(vault_path) as index:
        index.refresh()
        for row in index.iter(subtree=FRAGMENTS_SUBTREE):
            method = row.classification_method
            if watermark is None or method not in settled or row.mtime_ns >= watermark:
                selected.append(row.path)
                reopened.append(row.id)
            else:
                settled[method] += 1
                if row.parent_id is not None:
                    settled_parts.setdefault(row.parent_id, []).append(
                        (row.id, row.path, method)
                    )
        # The parts of a note that changed are looked at too: its mark may have,
        # and theirs follows it (#2620).
        while reopened:
            for part_id, path, method in settled_parts.pop(reopened.pop(), ()):
                selected.append(path)
                reopened.append(part_id)
                settled[method] -= 1
        relpaths = selected
        relpaths.extend(index.non_fragment_paths(FRAGMENTS_SUBTREE))
    relpaths.sort(key=PurePosixPath)
    return PassScope(
        files=[vault_path / relpath for relpath in relpaths],
        settled_llm=settled[LLM_METHOD],
        settled_manual=settled[MANUAL_METHOD],
        started_ns=started_ns,
        whole_corpus=True,
    )
