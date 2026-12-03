"""Pipeline capacity harness: CPU and peak memory per stage at a corpus size (#2205).

``python -m creek_mcp.bench pipeline --fragments N`` (``scripts/bench.sh
pipeline``) builds a synthetic vault of *N* fragments in a fresh temporary
directory and runs the background passes a managed vault runs over it: the
model classify pass, then the ``embeddings``, ``eddies`` and ``threads`` link
stages. Each stage runs in a **fresh process**, so its peak resident memory is
its own and not a high-water mark left by an earlier stage, and the whole
sequence runs twice: a first pass over a new import, and a nothing-changed
pass over the same vault.

What it measures and what it leaves out:

- **CPU seconds** of each stage, single-threaded and pinned to one core where
  the platform allows, as on a ``shared-cpu-1x`` Machine. **Wall time at the
  duty cycle** is those seconds divided by ``--duty`` (default 5%, the managed
  vault's pacing, :data:`creek._pacing.MANAGED_VAULT_CPU_DUTY_CYCLE`): what a
  paced pass takes on the Machine. The unpaced wall time measured here is
  reported too, and on a shared host it is only indicative.
- **Peak RSS** of the stage's process, interpreter and imports included:
  that process is what a 1 GB Machine has to hold.
- **No model latency.** The classifier and the embedder are deterministic
  fakes (:mod:`creek_mcp.bench.pipeline.fakes`), so no model, key or network
  is involved; the report says ``model_latency: excluded``. They count their
  calls, which is how a nothing-changed pass shows it asked a model nothing.

The report is content-free: stage names and numbers only. The vault is
confined exactly as the reflect harness's corpus is
(:func:`creek_mcp.bench.corpus.confined_root`) and is deleted when the run
ends. The harness never changes a runtime default; it calls the passes with
their production defaults and the managed vault's injection seams.
"""

from __future__ import annotations

from typing import Final

PIPELINE_REPORT_VERSION: Final[int] = 1
"""Bumped whenever a field of the pipeline report changes meaning or goes."""
