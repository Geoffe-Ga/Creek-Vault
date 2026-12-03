"""A pipeline run: build the vault, two passes of four stages, one report.

The run builds the synthetic vault in a fresh temporary directory (removed
when the run ends), then runs every stage of :data:`STAGES` in order, twice:
the first pass over the new import, then the nothing-changed pass. A
:data:`StageRunner` runs each stage; :class:`FreshProcessRunner` — what the
command line uses — spawns a new interpreter per stage, so each stage's peak
memory is its own.

**One core.** Each worker runs with :data:`SINGLE_CORE_ENV` (numerical
libraries single-threaded) and pins itself to one core, as a
``shared-cpu-1x`` Machine would run it.

**A stage too costly to finish.** With a CPU limit, the kernel stops a stage
that exceeds it. The worker writes no sample then, so the parent reads the
stopped process's own resource usage instead (:func:`spawn_and_reap`): its
CPU, a lower bound on what the stage would have cost, and its peak memory.
The stage is reported ``completed: false`` and the envelope counts it as a
breach. That is how a 50,000-fragment run answers "does it fit" in bounded
time when one stage would take a day.
"""

from __future__ import annotations

import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, TypeAlias

import creek_mcp
from creek_mcp.bench.pipeline.corpus import PipelineCorpusSpec, build_pipeline_vault
from creek_mcp.bench.pipeline.report import (
    STAGES,
    Envelope,
    PipelineReport,
    RunFacts,
    StageSample,
    build_report,
)
from creek_mcp.bench.pipeline.stage import (
    StageSettings,
    measure_stage,
    peak_rss_mb,
    run_stage,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from creek_mcp.bench.pipeline.report import Stage

    StageRunner: TypeAlias = Callable[[Stage, Path, StageSettings], StageSample]
    """Runs one stage over the vault and returns its sample."""

SINGLE_CORE_ENV: Final[dict[str, str]] = {
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
}
"""Numerical-library thread caps every stage process runs under."""

WORKER_MODULE: Final[str] = "creek_mcp.bench.pipeline"
"""The module each stage process runs (``python -m``)."""

_RESULT_FILE: Final[str] = "sample.json"
_VAULT_DIR: Final[str] = "vault"
_STOPPED_BY_LIMIT: Final[frozenset[int]] = frozenset({-signal.SIGXCPU, -signal.SIGKILL})
"""Exit codes of a process the kernel stopped at its CPU limit."""


@dataclass(frozen=True)
class Reaped:
    """How a spawned process ended, and what it cost.

    Attributes:
        exit_code: Its exit code; negative for the signal that stopped it.
        cpu_seconds: User plus system CPU, all threads.
        peak_rss_mb: Its peak resident memory in MiB.
        wall_seconds: Wall time from spawn to reap.
    """

    exit_code: int
    cpu_seconds: float
    peak_rss_mb: float
    wall_seconds: float


def spawn_and_reap(argv: Sequence[str], env: Mapping[str, str]) -> Reaped:
    """Run *argv* to completion and read its own resource usage.

    ``os.wait4`` reports the usage of that one child, so a process stopped
    before it could report on itself is still measured.

    Args:
        argv: The command.
        env: Its environment.

    Returns:
        How it ended and what it cost.
    """
    start = time.perf_counter()
    process = subprocess.Popen(argv, env=dict(env))
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
    return Reaped(
        exit_code=process.returncode,
        cpu_seconds=usage.ru_utime + usage.ru_stime,
        peak_rss_mb=peak_rss_mb(usage.ru_maxrss, sys.platform),
        wall_seconds=time.perf_counter() - start,
    )


def worker_env(base: Mapping[str, str]) -> dict[str, str]:
    """Return the environment a stage process runs with.

    Single-threaded numerics, and this checkout's packages first on the path,
    so the stage measured is the code that spawned it.

    Args:
        base: The parent's environment.

    Returns:
        The worker's environment.
    """
    source_root = str(Path(creek_mcp.__file__).resolve().parents[1])
    inherited = base.get("PYTHONPATH")
    path = source_root if not inherited else f"{source_root}{os.pathsep}{inherited}"
    return {**base, **SINGLE_CORE_ENV, "PYTHONPATH": path}


@dataclass(frozen=True)
class FreshProcessRunner:
    """Run each stage in a new interpreter and read its sample back.

    Attributes:
        cpu_limit_seconds: CPU a stage process may use before the kernel
            stops it, or ``None`` for no limit.
        python: The interpreter to spawn.
    """

    cpu_limit_seconds: int | None = None
    python: str = sys.executable

    def __call__(
        self, stage: Stage, vault: Path, settings: StageSettings
    ) -> StageSample:
        """Run *stage* in a fresh process and return its sample.

        Args:
            stage: The stage.
            vault: The synthetic vault.
            settings: The fake embedder's settings.

        Returns:
            The worker's sample, or a stopped-at-limit sample.

        Raises:
            RuntimeError: When the worker failed, or reported another stage.
        """
        with tempfile.TemporaryDirectory(prefix="creek-pipeline-stage-") as scratch:
            result = Path(scratch) / _RESULT_FILE
            reaped = spawn_and_reap(
                self._argv(stage, vault, settings, result), worker_env(os.environ)
            )
            if reaped.exit_code == 0:
                sample = StageSample.model_validate_json(
                    result.read_text(encoding="utf-8")
                )
                if sample.stage != stage:
                    msg = f"stage {stage} reported another stage"
                    raise RuntimeError(msg)
                return sample
        if self.cpu_limit_seconds is not None and (
            reaped.exit_code in _STOPPED_BY_LIMIT
        ):
            return StageSample(
                stage=stage,
                cpu_seconds=reaped.cpu_seconds,
                wall_seconds=reaped.wall_seconds,
                peak_rss_mb=reaped.peak_rss_mb,
                model_calls=None,
                completed=False,
            )
        msg = f"stage {stage} failed"
        raise RuntimeError(msg)

    def _argv(
        self, stage: Stage, vault: Path, settings: StageSettings, result: Path
    ) -> list[str]:
        """Return the worker's command line."""
        argv = [
            self.python,
            "-m",
            WORKER_MODULE,
            "--stage",
            stage,
            "--vault",
            str(vault),
            "--dims",
            str(settings.dims),
            "--clusters",
            str(settings.clusters),
            "--seed",
            str(settings.seed),
            "--result",
            str(result),
        ]
        if self.cpu_limit_seconds is not None:
            argv += ["--cpu-limit", str(self.cpu_limit_seconds)]
        return argv


def in_process_runner(
    stage: Stage, vault: Path, settings: StageSettings
) -> StageSample:
    """Run *stage* in this process: for tests, where a spawn is not the point.

    Args:
        stage: The stage.
        vault: The synthetic vault.
        settings: The fake embedder's settings.

    Returns:
        The stage's sample (its peak RSS is this process's, not the stage's).
    """
    return measure_stage(stage, lambda: run_stage(stage, vault, settings))


def clusters_for(*, fragments: int, cluster_size: int) -> int:
    """Return how many fake-embedding clusters a corpus of *fragments* gets.

    Args:
        fragments: The corpus size.
        cluster_size: Fragments per cluster.

    Returns:
        ``ceil(fragments / cluster_size)``, at least one.
    """
    return max(1, math.ceil(fragments / cluster_size))


def run_pipeline_bench(
    facts: RunFacts,
    *,
    envelope: Envelope,
    runner: StageRunner,
) -> PipelineReport:
    """Build the vault, run both passes, and report.

    Args:
        facts: What to measure, and under which conditions.
        envelope: The bounds the report is checked against.
        runner: Runs one stage and returns its sample.

    Returns:
        The report.
    """
    workload = facts.workload
    spec = PipelineCorpusSpec(
        fragments=workload.fragments,
        words=workload.words,
        shape=workload.shape,
        seed=workload.seed,
    )
    settings = StageSettings(
        dims=workload.dims,
        clusters=clusters_for(
            fragments=workload.fragments, cluster_size=workload.cluster_size
        ),
        seed=workload.seed,
    )
    with tempfile.TemporaryDirectory(prefix="creek-pipeline-bench-") as scratch:
        vault = build_pipeline_vault(Path(scratch) / _VAULT_DIR, spec)
        first = [runner(stage, vault, settings) for stage in STAGES]
        unchanged = [runner(stage, vault, settings) for stage in STAGES]
    return build_report(facts, first=first, unchanged=unchanged, envelope=envelope)
