"""One stage, run and measured, in the process that executes it.

``python -m creek_mcp.bench.pipeline`` runs :func:`worker_main`: it pins
itself to one core, optionally caps its own CPU, runs one stage over the
vault it is handed and writes a :class:`~creek_mcp.bench.pipeline.report.StageSample`
as JSON to the file it is handed. :mod:`creek_mcp.bench.pipeline.run` spawns
one such process per stage, so each sample's peak memory is that stage's own.

Each stage is called the way a managed vault calls it, with production
defaults (``CreekConfig()``) and no pacer, through the seams a managed vault
already uses:

- ``classify``: :func:`creek.classify.classify_engine.run_classify` with the
  fake as the request-scoped provider (ADR-0015), method ``llm`` — the only
  method there is (#2157). The INTIMATE route is marked unavailable up front,
  so nothing is ever dialled; the synthetic corpus holds no INTIMATE fragment.
- ``embeddings``, ``eddies``, ``threads``: :func:`creek.link.link_engine.run_link`
  with the clustered fake as the embedding route (#1904), and no namer, so
  every page keeps its structural placeholder and no model is asked for a
  name (``names_pending``). The fake reports the local route
  (:data:`EMBEDDING_ROUTE`, #2313), so the pass embeds each fragment's title
  and body excerpt and the stage pays for reading the bodies.

The stage's CPU and wall time are measured around the call alone; its peak
RSS is the process's (``ru_maxrss``), because that is what the Machine holds.
"""

from __future__ import annotations

import argparse
import logging
import os
import resource
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from creek.classify.classify_engine import RequestScopedClassifier, run_classify
from creek.config import CreekConfig, LLMConfig
from creek.link.embeddings import LOCAL_EMBEDDING_ROUTE
from creek.link.link_engine import run_link
from creek_mcp.bench.pipeline.fakes import ClusteredEmbedder, FakeClassifierProvider
from creek_mcp.bench.pipeline.report import STAGES, StageSample

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from creek_mcp.bench.pipeline.report import Stage

CLASSIFY: Final[str] = "classify"
"""The model classify pass; every other stage is a link stage."""

EMBEDDING_ROUTE: Final[str] = LOCAL_EMBEDDING_ROUTE
"""The route the fake embedder reports: the local one, which embeds bodies (#2313)."""

CPU_LIMIT_GRACE_SECONDS: Final[int] = 5
"""Seconds between the soft CPU limit (SIGXCPU) and the hard one (SIGKILL)."""

_KIB: Final[int] = 1024
_MIB: Final[int] = 1024 * 1024
_UNKNOWN_STAGE: Final[str] = "unknown stage"


@dataclass(frozen=True)
class StageSettings:
    """What the fake embedder needs to know about the run.

    Attributes:
        dims: Vector length.
        clusters: How many groups the vectors fall into.
        seed: Selects the cluster centres.
    """

    dims: int
    clusters: int
    seed: int


def run_stage(stage: str, vault: Path, settings: StageSettings) -> int:
    """Run *stage* over *vault* once and return how many model calls it made.

    Args:
        stage: One of :data:`~creek_mcp.bench.pipeline.report.STAGES`.
        vault: The synthetic vault.
        settings: The fake embedder's settings.

    Returns:
        Classifier completions (``classify``) or vectors embedded (link).

    Raises:
        ValueError: When *stage* is not a stage.
    """
    if stage not in STAGES:
        raise ValueError(_UNKNOWN_STAGE)
    config = CreekConfig()
    if stage == CLASSIFY:
        provider = FakeClassifierProvider()
        run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
            request_scoped=RequestScopedClassifier(
                provider=provider, config=LLMConfig(), intimate_route_serves=False
            ),
        )
        return provider.calls
    embedder = ClusteredEmbedder(
        dimensions=settings.dims,
        clusters=settings.clusters,
        seed=settings.seed,
        route=EMBEDDING_ROUTE,
    )
    run_link(
        vault_path=vault, config=config, method=stage, rebuild=False, embedder=embedder
    )
    return embedder.calls


def peak_rss_mb(maxrss: int, platform: str) -> float:
    """Convert ``ru_maxrss`` to MiB: it is KiB on Linux and bytes on macOS.

    Args:
        maxrss: The ``ru_maxrss`` field.
        platform: ``sys.platform``.

    Returns:
        The peak in MiB.
    """
    if platform == "darwin":
        return maxrss / _MIB
    return maxrss / _KIB


def _own_peak_rss_mb() -> float:
    """Return this process's peak resident memory in MiB."""
    return peak_rss_mb(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, sys.platform)


def measure_stage(
    stage: Stage,
    run: Callable[[], int],
    *,
    cpu_clock: Callable[[], float] = time.process_time,
    wall_clock: Callable[[], float] = time.perf_counter,
    peak_rss: Callable[[], float] = _own_peak_rss_mb,
) -> StageSample:
    """Run *run* and measure it.

    Args:
        stage: The stage *run* is.
        run: Runs the stage and returns its model calls.
        cpu_clock: Process CPU seconds, all threads (injectable for tests).
        wall_clock: Monotonic wall seconds (injectable for tests).
        peak_rss: The process's peak RSS in MiB (injectable for tests).

    Returns:
        The stage's sample.
    """
    cpu_start = cpu_clock()
    wall_start = wall_clock()
    calls = run()
    cpu = cpu_clock() - cpu_start
    wall = wall_clock() - wall_start
    return StageSample(
        stage=stage,
        cpu_seconds=cpu,
        wall_seconds=wall,
        peak_rss_mb=peak_rss(),
        model_calls=calls,
    )


def pin_to_one_core() -> bool:
    """Pin this process to one of the cores it may run on.

    A ``shared-cpu-1x`` Machine has one core; pinning keeps a stage's threads
    from spreading over a larger host. The core is picked by process id, so
    concurrent runs on one host do not all queue on the same core. Call it
    before any thread starts.

    Returns:
        Whether the platform could pin (Linux can; macOS cannot).
    """
    if not hasattr(os, "sched_setaffinity"):
        return False
    allowed = sorted(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {allowed[os.getpid() % len(allowed)]})
    return True


def _parser() -> argparse.ArgumentParser:
    """Build the worker's argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m creek_mcp.bench.pipeline",
        description="Run and measure one pipeline stage (spawned by the harness).",
    )
    parser.add_argument("--stage", choices=STAGES, required=True)
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument("--dims", type=int, required=True)
    parser.add_argument("--clusters", type=int, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--cpu-limit", type=int, default=None)
    return parser


def _limit_cpu(seconds: int | None) -> None:
    """Have the kernel stop this process after *seconds* of CPU, if given."""
    if seconds is None:
        return
    resource.setrlimit(
        resource.RLIMIT_CPU, (seconds, seconds + CPU_LIMIT_GRACE_SECONDS)
    )


def worker_main(argv: Sequence[str] | None = None) -> int:
    """Run one stage in this process and write its sample.

    Args:
        argv: The worker's arguments; ``None`` reads ``sys.argv``.

    Returns:
        ``0``; a failure propagates, so the parent sees a non-zero exit.
    """
    args = _parser().parse_args(argv)
    _limit_cpu(args.cpu_limit)
    pin_to_one_core()
    logging.basicConfig(level=logging.WARNING)
    settings = StageSettings(dims=args.dims, clusters=args.clusters, seed=args.seed)
    sample = measure_stage(
        args.stage, lambda: run_stage(args.stage, args.vault, settings)
    )
    args.result.write_text(sample.model_dump_json(), encoding="utf-8")
    return 0
