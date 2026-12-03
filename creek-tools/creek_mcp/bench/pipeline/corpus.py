"""The pipeline harness's synthetic vault: N unclassified fragments, two shapes.

Unlike the reflect corpus (:mod:`creek_mcp.bench.corpus`), whose notes are
already classified, every note here is a freshly ingested fragment with no
``classification_method``, so the first classify pass owes it a model call
exactly as it owes an import. The canonical vault scaffold is copied first so
the link stages have their ``02-Threads`` and ``03-Eddies`` folders to write
into.

**Shapes.** ``threads`` joins fragments inside a sliding time window, so its
cost depends on how the corpus is spread in time:

- ``bunched``: one import instant and no source timestamp, so every fragment
  shares one window. The worst case, and what an import without dates is.
- ``spread``: ``authored_at`` evenly across :data:`SPREAD_SPAN` (two years),
  oldest first, as an export that keeps its message dates would be.

Text is :func:`creek_mcp.bench.corpus.entry_text`: seeded, neutral, byte-stable.
Front matter is written as JSON values (valid YAML flow syntax) for the same
byte-stability reason the reflect corpus gives. The root must pass
:func:`creek_mcp.bench.corpus.confined_root` before anything is written.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Literal, get_args

from creek._containment import escaping_child
from creek.scaffold import scaffold_vault
from creek_mcp.bench.corpus import (
    FRAGMENTS_DIR,
    CorpusConfinementError,
    confined_root,
    entry_text,
)

if TYPE_CHECKING:
    from pathlib import Path

Shape = Literal["spread", "bunched"]
"""How the corpus is laid out in time; see the module docstring."""

SHAPES: Final[tuple[str, ...]] = get_args(Shape)
"""Every shape, for the command line's choices."""

BUNCHED_INSTANT: Final[datetime] = datetime(2026, 1, 1, tzinfo=UTC)
"""The one ingest instant every fragment carries (and ``spread``'s newest)."""

SPREAD_SPAN: Final[timedelta] = timedelta(days=730)
"""How far back ``spread`` authors its oldest fragment: two years."""

DEFAULT_WORDS: Final[int] = 150
"""Words per fragment body, as in the 2026-11-30 baseline."""

_FENCE: Final[str] = "---"
_NOT_POSITIVE: Final[str] = "fragments and words must be positive"
_UNKNOWN_SHAPE: Final[str] = "shape must be one of: spread, bunched"
_ESCAPED: Final[str] = "fragment directory resolves outside the vault"


@dataclass(frozen=True, slots=True)
class PipelineCorpusSpec:
    """What to build.

    Attributes:
        fragments: How many fragment notes.
        words: Words in each body.
        shape: ``bunched`` or ``spread``.
        seed: Selects the text; equal specs give byte-identical vaults.
    """

    fragments: int
    words: int = DEFAULT_WORDS
    shape: Shape = "bunched"
    seed: int = 0

    def __post_init__(self) -> None:
        """Refuse an empty workload or an unknown shape.

        Raises:
            ValueError: When a size is not positive or the shape is unknown.
        """
        if self.fragments < 1 or self.words < 1:
            raise ValueError(_NOT_POSITIVE)
        if self.shape not in SHAPES:
            raise ValueError(_UNKNOWN_SHAPE)


def _authored_at(spec: PipelineCorpusSpec, index: int) -> datetime | None:
    """Return fragment *index*'s source timestamp, or ``None`` when bunched."""
    if spec.shape == "bunched":
        return None
    oldest = BUNCHED_INSTANT - SPREAD_SPAN
    return oldest + SPREAD_SPAN * index / spec.fragments


def _note(spec: PipelineCorpusSpec, index: int) -> str:
    """Render fragment *index* as a freshly ingested, unclassified note."""
    stamp = BUNCHED_INSTANT.isoformat()
    metadata: dict[str, object] = {
        "type": "fragment",
        "id": f"pipeline-{index:06d}",
        "title": f"pipeline note {index:06d}",
        "created": stamp,
        "ingested": stamp,
        "source": {"platform": "journal", "author": "self"},
        "privacy_tier": "open",
    }
    authored = _authored_at(spec, index)
    if authored is not None:
        metadata["authored_at"] = authored.isoformat()
    header = "\n".join(f"{key}: {json.dumps(value)}" for key, value in metadata.items())
    body = entry_text(seed=spec.seed, index=index, words=spec.words)
    return f"{_FENCE}\n{header}\n{_FENCE}\n{body}\n"


def build_pipeline_vault(root: Path, spec: PipelineCorpusSpec) -> Path:
    """Scaffold a vault under *root* and write *spec*'s fragments into it.

    Args:
        root: Absent or empty directory strictly under the system temp dir.
        spec: What to build.

    Returns:
        The resolved vault root.

    Raises:
        CorpusConfinementError: When *root* is not admissible; nothing is
            written.
    """
    vault = confined_root(root)
    vault.mkdir(parents=True, exist_ok=True)
    scaffold_vault(vault)
    notes = vault / FRAGMENTS_DIR
    notes.mkdir(parents=True, exist_ok=True)
    if escaping_child(notes, vault):
        raise CorpusConfinementError(_ESCAPED)
    for index in range(spec.fragments):
        (notes / f"pipeline-{index:06d}.md").write_text(
            _note(spec, index), encoding="utf-8"
        )
    return vault
