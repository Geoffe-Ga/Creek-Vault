"""The pipeline capacity report and the envelope it is checked against.

Content-free by construction: every field is a number, a boolean, an enum
(stage names, the corpus shape) or a pattern-constrained identifier, and every
model forbids extra fields. No fragment text, title or path can be carried.

**The envelope** (:data:`DEFAULT_ENVELOPE`) is issue #2205's v1 target, set
by the owner's decisions of 2026-11-30 (ADR-0019 decision 1): 50,000
fragments at 1,024 dimensions on a 1,024 MB ``shared-cpu-1x`` Machine, every
stage under 800 MB peak RSS, and a whole first pass under 1,800 CPU-seconds
(ten hours at the 5% duty cycle). :func:`envelope_breaches` names each stage
over a bound; a stage stopped at its CPU limit is a breach too, because its
true cost is unknown and at least that limit.
"""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Final, Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveFloat,
    PositiveInt,
)

from creek_mcp.bench import HARNESS_VERSION
from creek_mcp.bench.pipeline import PIPELINE_REPORT_VERSION
from creek_mcp.bench.pipeline.corpus import DEFAULT_WORDS, Shape

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

Stage = Literal["classify", "embeddings", "eddies", "threads"]
"""A measured stage: the model classify pass, then the three link stages."""

STAGES: Final[tuple[Stage, ...]] = get_args(Stage)
"""Every stage, in the order a pass runs them (``temporal`` left in #2159)."""

DEFAULT_CLUSTER_SIZE: Final[int] = 40
"""Fragments per fake-embedding cluster, so clusters grow with the corpus."""

SHA_PATTERN: Final[str] = r"^[0-9a-f]{7,40}$"
"""What a recorded git sha must look like: hex, abbreviated or full."""

_PLATFORM_PATTERN: Final[str] = r"^[a-z0-9]{1,16}$"
_FIRST: Final[str] = "first pass"
_UNCHANGED: Final[str] = "unchanged pass"


class _Frozen(BaseModel):
    """A strict, immutable report model."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class StageSample(_Frozen):
    """What one stage cost in its own fresh process.

    Attributes:
        stage: Which stage.
        cpu_seconds: CPU the stage used, all threads, imports excluded. For a
            stage stopped at its CPU limit, the whole process's CPU: a lower
            bound on what the stage would have cost.
        wall_seconds: Unpaced wall time measured on this host.
        peak_rss_mb: The process's peak resident memory, interpreter and
            imports included.
        model_calls: Classifier completions or vectors the fakes served;
            ``None`` when the stage was stopped before it could say.
        completed: ``False`` when the stage was stopped at its CPU limit.
    """

    stage: Stage
    cpu_seconds: NonNegativeFloat
    wall_seconds: NonNegativeFloat
    peak_rss_mb: NonNegativeFloat
    model_calls: NonNegativeInt | None
    completed: bool = True


class StageMeasurement(StageSample):
    """A stage sample plus the wall time it takes paced to the duty cycle.

    Attributes:
        wall_seconds_at_duty: ``cpu_seconds / duty_cycle``: how long the
            stage runs on the Machine when held to that share of one core.
    """

    wall_seconds_at_duty: NonNegativeFloat


class PassReport(_Frozen):
    """One pass over the vault: every stage, and the pass's totals.

    Attributes:
        stages: One measurement per stage, in :data:`STAGES` order.
        cpu_seconds: The stages' CPU, summed.
        wall_seconds: The stages' measured wall time, summed.
        wall_seconds_at_duty: The stages' paced wall time, summed.
        peak_rss_mb: The largest stage's peak: stages run one at a time.
        completed: Whether every stage finished.
    """

    stages: tuple[StageMeasurement, ...]
    cpu_seconds: NonNegativeFloat
    wall_seconds: NonNegativeFloat
    wall_seconds_at_duty: NonNegativeFloat
    peak_rss_mb: NonNegativeFloat
    completed: bool


class Passes(_Frozen):
    """The two passes a run makes.

    Attributes:
        first: Over a fresh import: every fragment new.
        unchanged: Straight after, over the same vault: nothing changed.
    """

    first: PassReport
    unchanged: PassReport


class Workload(_Frozen):
    """The synthetic vault a run measured.

    Attributes:
        fragments: Fragment count.
        dims: Embedding dimensions.
        shape: ``bunched`` (one ingest instant) or ``spread`` (two years).
        words: Words per fragment body.
        seed: Text and cluster seed.
        cluster_size: Fragments per fake-embedding cluster.
    """

    fragments: PositiveInt
    dims: PositiveInt
    shape: Shape
    words: PositiveInt = DEFAULT_WORDS
    seed: NonNegativeInt = 0
    cluster_size: PositiveInt = DEFAULT_CLUSTER_SIZE


class RunFacts(_Frozen):
    """What a run was asked to measure, and under which conditions.

    Attributes:
        workload: The vault measured.
        duty_cycle: The share of one core ``wall_seconds_at_duty`` assumes.
        stage_cpu_limit_seconds: The CPU a stage was allowed before it was
            stopped, or ``None`` for no limit.
        git_sha: The commit measured, or ``None`` outside a checkout.
    """

    workload: Workload
    duty_cycle: PositiveFloat = Field(le=1)
    stage_cpu_limit_seconds: PositiveInt | None = None
    git_sha: str | None = Field(default=None, pattern=SHA_PATTERN)


class Envelope(_Frozen):
    """The capacity a managed vault must meet.

    Attributes:
        fragments: The corpus size the envelope is stated at.
        dims: The embedding dimensions it is stated at.
        machine_memory_mb: The Machine's memory.
        max_stage_peak_rss_mb: Every stage's peak RSS must stay at or below.
        max_first_pass_cpu_seconds: The whole first pass's CPU must stay at or
            below.
    """

    fragments: PositiveInt = 50_000
    dims: PositiveInt = 1024
    machine_memory_mb: PositiveInt = 1024
    max_stage_peak_rss_mb: PositiveInt = 800
    max_first_pass_cpu_seconds: PositiveInt = 1800


DEFAULT_ENVELOPE: Final[Envelope] = Envelope()
"""Envelope v1 (#2205, ADR-0019 decision 1)."""


class EnvelopeResult(_Frozen):
    """The envelope a report was checked against, and what fell outside it.

    Attributes:
        bounds: The envelope.
        within: Whether nothing breached it.
        breaches: One content-free line per breach, naming the stage.
    """

    bounds: Envelope
    within: bool
    breaches: tuple[str, ...]


class HostFacts(_Frozen):
    """What the measuring host was, as far as a stage could see it.

    Attributes:
        cpu_count: Cores the host reports (each stage is pinned to one).
        platform: ``sys.platform``.
        stage_threads: Numerical-library threads each stage was allowed.
    """

    cpu_count: PositiveInt | None
    platform: str = Field(pattern=_PLATFORM_PATTERN)
    stage_threads: PositiveInt = 1

    @classmethod
    def current(cls) -> HostFacts:
        """Describe this host."""
        return cls(cpu_count=os.cpu_count(), platform=sys.platform)


class PipelineReport(_Frozen):
    """The whole report a ``pipeline`` run writes.

    Attributes:
        kind: Always ``pipeline_capacity``.
        report_version: :data:`PIPELINE_REPORT_VERSION`.
        harness_version: :data:`creek_mcp.bench.HARNESS_VERSION`.
        model_latency: Always ``excluded``: the models are fakes.
        run: What was measured, and under which conditions.
        host: The measuring host.
        passes: The first and the nothing-changed pass.
        envelope: The envelope and the breaches.
    """

    kind: Literal["pipeline_capacity"] = "pipeline_capacity"
    report_version: PositiveInt = PIPELINE_REPORT_VERSION
    harness_version: str = Field(default=HARNESS_VERSION, pattern=r"^\d+\.\d+\.\d+$")
    model_latency: Literal["excluded"] = "excluded"
    run: RunFacts
    host: HostFacts
    passes: Passes
    envelope: EnvelopeResult


def stage_measurement(sample: StageSample, *, duty_cycle: float) -> StageMeasurement:
    """Add the paced wall time to *sample*.

    Args:
        sample: One stage's sample.
        duty_cycle: The share of one core a paced pass may use.

    Returns:
        The sample with ``wall_seconds_at_duty``.
    """
    return StageMeasurement(
        **sample.model_dump(), wall_seconds_at_duty=sample.cpu_seconds / duty_cycle
    )


def pass_report(samples: Sequence[StageSample], *, duty_cycle: float) -> PassReport:
    """Total one pass's samples.

    Args:
        samples: One sample per stage, in :data:`STAGES` order.
        duty_cycle: The share of one core a paced pass may use.

    Returns:
        The pass with its totals.

    Raises:
        ValueError: When the samples are not exactly the stages, in order.
    """
    if tuple(sample.stage for sample in samples) != STAGES:
        msg = "a pass must measure all four stages once each, in order"
        raise ValueError(msg)
    stages = tuple(stage_measurement(s, duty_cycle=duty_cycle) for s in samples)
    return PassReport(
        stages=stages,
        cpu_seconds=sum(s.cpu_seconds for s in stages),
        wall_seconds=sum(s.wall_seconds for s in stages),
        wall_seconds_at_duty=sum(s.wall_seconds_at_duty for s in stages),
        peak_rss_mb=max(s.peak_rss_mb for s in stages),
        completed=all(s.completed for s in stages),
    )


def _number(value: float) -> str:
    """Render *value* with one decimal, dropping a ``.0``: 1065.0 is ``1065``."""
    return f"{value:.1f}".removesuffix(".0")


def _stage_breaches(summary: PassReport, envelope: Envelope, label: str) -> list[str]:
    """Return *summary*'s per-stage breaches: memory, and stages stopped."""
    breaches: list[str] = []
    bound = envelope.max_stage_peak_rss_mb
    for stage in summary.stages:
        if stage.peak_rss_mb > bound:
            breaches.append(
                f"{stage.stage} peak_rss_mb {_number(stage.peak_rss_mb)} > {bound} "
                f"({label})"
            )
        if not stage.completed:
            breaches.append(
                f"{stage.stage} stopped at its cpu limit, cpu_seconds >= "
                f"{_number(stage.cpu_seconds)} ({label})"
            )
    return breaches


def _first_pass_breach(first: PassReport, envelope: Envelope) -> list[str]:
    """Return the first pass's CPU breach, naming its costliest stage."""
    bound = envelope.max_first_pass_cpu_seconds
    if first.cpu_seconds <= bound:
        return []
    largest = max(first.stages, key=lambda stage: stage.cpu_seconds)
    return [
        f"{_FIRST} cpu_seconds {_number(first.cpu_seconds)} > {bound} "
        f"(largest stage: {largest.stage} {_number(largest.cpu_seconds)})"
    ]


def envelope_breaches(report: PipelineReport, envelope: Envelope) -> tuple[str, ...]:
    """Return every way *report* falls outside *envelope*, naming the stage.

    Args:
        report: A pipeline report.
        envelope: The bounds to hold it to.

    Returns:
        One line per breach, empty when the report is within the envelope.
    """
    passes = report.passes
    return (
        *_stage_breaches(passes.first, envelope, _FIRST),
        *_stage_breaches(passes.unchanged, envelope, _UNCHANGED),
        *_first_pass_breach(passes.first, envelope),
    )


def build_report(
    facts: RunFacts,
    *,
    first: Sequence[StageSample],
    unchanged: Sequence[StageSample],
    envelope: Envelope,
) -> PipelineReport:
    """Assemble the report and check it against *envelope*.

    Args:
        facts: What was measured, and under which conditions.
        first: The first pass's samples.
        unchanged: The nothing-changed pass's samples.
        envelope: The bounds to check.

    Returns:
        The report, its envelope result filled in.
    """
    passes = Passes(
        first=pass_report(first, duty_cycle=facts.duty_cycle),
        unchanged=pass_report(unchanged, duty_cycle=facts.duty_cycle),
    )
    draft = PipelineReport(
        run=facts,
        host=HostFacts.current(),
        passes=passes,
        envelope=EnvelopeResult(bounds=envelope, within=True, breaches=()),
    )
    breaches = envelope_breaches(draft, envelope)
    checked = EnvelopeResult(bounds=envelope, within=not breaches, breaches=breaches)
    return draft.model_copy(update={"envelope": checked})


def write_pipeline_report(report: PipelineReport, out: Path) -> None:
    """Write *report* to *out* as indented JSON.

    Args:
        report: The report.
        out: Destination file.
    """
    out.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
