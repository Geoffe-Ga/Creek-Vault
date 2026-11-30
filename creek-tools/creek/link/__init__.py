"""Creek linking pipeline — embedding, thread, and eddy linkers.

This package provides the three linking stages of the Creek pipeline. The
fourth, ``temporal``, scored pairs by a hand-weighted label score and wrote
nothing; it was deleted in #2159 (epic #2155).

Public API:
    - ``EmbeddingLinker`` — generate embeddings and find semantic resonances
    - ``EmbeddingModelUnavailableError`` — typed failure when the
      sentence-transformer model cannot be loaded
    - ``Resonance`` — hierarchy-aware resonance edge (FEAT-024)
    - ``ThreadDetector`` — detect narrative threads
    - ``EddyDetector`` — detect topic cluster eddies

Orchestration lives in :mod:`creek.link.link_engine` — one entry point
(``run_link``) shared by ``creek link``, ``creek fill``, ``creek sync``
and ``creek process``. The former ``LinkingPipeline`` was a second,
count-only orchestrator that persisted nothing; it was deleted in #1303
rather than taught to write, so there is exactly one linking code path.
"""

from creek.link.eddies import EddyDetector
from creek.link.embeddings import (
    EmbeddingLinker,
    EmbeddingModelUnavailableError,
    Resonance,
)
from creek.link.threads import ThreadDetector

__all__ = [
    "EddyDetector",
    "EmbeddingLinker",
    "EmbeddingModelUnavailableError",
    "Resonance",
    "ThreadDetector",
]
