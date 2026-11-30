"""Run yield summary writer (FEAT-005).

After every ``creek process`` run the pipeline reports how many fragments
the model classified, how many the local-model pass (embeddings / OCR)
processed, and how many were left without a verdict. This module owns the
on-disk format: one JSONL line per run, appended to
``<vault>/00-Creek-Meta/Processing-Log/run-summary.jsonl``.

The format is deliberately not chained (unlike :class:`creek.audit.AuditLog`)
because run summaries are operational telemetry, not compliance evidence —
losing or skipping a line is recoverable (just re-run), and a hash chain
would force a global write lock on what is otherwise an append-only
stream that downstream tools want to ``tail``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from pathlib import Path


_LOG_SUBPATH = ("00-Creek-Meta", "Processing-Log", "run-summary.jsonl")


class PreLLMYieldSummary(BaseModel):
    """One pipeline run's model / local-model / unclassified counts.

    The keyword pass that made up "Pass 1" was deleted in #2157 (epic #2155),
    and with it the ``deterministic_classified``, ``residue`` and ``no_llm``
    fields: every fragment is classified by the model or left unclassified.
    A line an older run wrote still carries them; readers must tolerate both.

    Attributes:
        run_id: Stable identifier for the pipeline run; used to correlate
            the summary line with provenance and audit entries.
        model_classified: Fragments the model gave a verdict this run.
        local_model_processed: Fragments that went through Pass 2
            (embeddings / OCR).
        unclassified: Fragments this run left without a verdict: a failed
            model call, no model at all, an INTIMATE fragment with no local
            route, or a ``human_review_sources`` fragment held for review.
        classification_unavailable: Whether the run had no model to classify
            with, so it ingested and stopped before linking.
        timestamp: UTC timestamp of summary emission, populated
            automatically when omitted.
    """

    run_id: str
    model_classified: int
    local_model_processed: int
    unclassified: int
    classification_unavailable: bool
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))


def format_yield_line(summary: PreLLMYieldSummary) -> str:
    """Return the human-readable stdout line for one run's yield.

    Args:
        summary: The yield counts to render.

    Returns:
        A single-line string suitable for ``console.print`` or stdout.
    """
    return (
        f"Model: {summary.model_classified} classified | "
        f"Local-model: {summary.local_model_processed} embedded/OCR'd | "
        f"Unclassified: {summary.unclassified} (no model verdict)"
    )


def yield_summary_path(vault_path: Path) -> Path:
    """Resolve the canonical path for ``run-summary.jsonl`` under *vault_path*.

    Args:
        vault_path: Vault root.

    Returns:
        ``<vault>/00-Creek-Meta/Processing-Log/run-summary.jsonl``.
    """
    return vault_path.joinpath(*_LOG_SUBPATH)


def write_yield_summary(*, vault_path: Path, summary: PreLLMYieldSummary) -> Path:
    """Append *summary* to ``run-summary.jsonl`` under *vault_path*.

    Creates the parent directory tree on demand. Each call appends one
    JSONL line — the file is read by FEAT-006's audit report by streaming
    line-by-line, so callers MUST NOT rewrite or reorder existing lines.

    Args:
        vault_path: Vault root the run was processed into.
        summary: The yield counts to persist.

    Returns:
        The absolute path of the written log file.
    """
    log_path = yield_summary_path(vault_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = summary.model_dump_json()
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return log_path
