"""The pipeline capacity report: content-free numbers, and the envelope check."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from creek_mcp.bench.pipeline.report import (
    DEFAULT_ENVELOPE,
    STAGES,
    Envelope,
    PassReport,
    PipelineReport,
    RunFacts,
    StageSample,
    Workload,
    build_report,
    envelope_breaches,
    pass_report,
    stage_measurement,
    write_pipeline_report,
)

if TYPE_CHECKING:
    from pathlib import Path


def _sample(stage: str, *, cpu: float = 1.0, rss: float = 100.0) -> StageSample:
    """A stage sample with the given CPU seconds and peak RSS."""
    return StageSample(
        stage=stage, cpu_seconds=cpu, peak_rss_mb=rss, wall_seconds=cpu, model_calls=0
    )


def _pass(**overrides: tuple[float, float]) -> list[StageSample]:
    """One sample per stage; *overrides* maps a stage to ``(cpu, rss)``."""
    samples = []
    for stage in STAGES:
        cpu, rss = overrides.get(stage, (1.0, 100.0))
        samples.append(_sample(stage, cpu=cpu, rss=rss))
    return samples


def _report(
    first: list[StageSample], unchanged: list[StageSample] | None = None
) -> PipelineReport:
    """A report over *first* and *unchanged* (default: the same samples)."""
    return build_report(
        RunFacts(
            workload=Workload(fragments=10, dims=8, shape="bunched", words=5),
            duty_cycle=0.05,
            git_sha="a" * 40,
        ),
        first=first,
        unchanged=unchanged if unchanged is not None else first,
        envelope=DEFAULT_ENVELOPE,
    )


def test_stages_are_the_classify_pass_then_the_three_link_stages() -> None:
    """``temporal`` left the linker in #2159; the four live stages remain."""
    assert STAGES == ("classify", "embeddings", "eddies", "threads")


def test_wall_at_duty_is_cpu_spread_over_the_duty_cycle() -> None:
    """A paced pass holds CPU to ``duty`` of a core: wall = cpu / duty."""
    measured = stage_measurement(_sample("eddies", cpu=3.0), duty_cycle=0.05)
    assert measured.wall_seconds_at_duty == pytest.approx(60.0)
    assert measured.cpu_seconds == pytest.approx(3.0)


def test_pass_totals_sum_cpu_and_take_the_peak_memory() -> None:
    """A pass's CPU adds up; its memory is the largest stage's, not a sum."""
    summary = pass_report(
        _pass(classify=(2.0, 300.0), eddies=(5.0, 900.0)), duty_cycle=0.5
    )
    assert isinstance(summary, PassReport)
    assert summary.cpu_seconds == pytest.approx(2.0 + 1.0 + 5.0 + 1.0)
    assert summary.wall_seconds_at_duty == pytest.approx(9.0 / 0.5)
    assert summary.peak_rss_mb == pytest.approx(900.0)
    assert [stage.stage for stage in summary.stages] == list(STAGES)


def test_a_pass_must_measure_every_stage_once_in_order() -> None:
    """A missing or reordered stage would make the totals lie."""
    with pytest.raises(ValueError, match="stages"):
        pass_report(_pass()[:3], duty_cycle=0.05)
    with pytest.raises(ValueError, match="stages"):
        pass_report(list(reversed(_pass())), duty_cycle=0.05)


def test_within_the_envelope_has_no_breaches() -> None:
    """Every stage under 800 MB and a first pass under 1,800 s: within."""
    report = _report(_pass())
    assert envelope_breaches(report, DEFAULT_ENVELOPE) == ()
    assert report.envelope.within is True
    assert report.envelope.breaches == ()


def test_a_stage_over_the_memory_bound_is_named() -> None:
    """The issue's example: eddies at 1,065 MB names eddies and both numbers."""
    report = _report(_pass(eddies=(1.0, 1065.0)), unchanged=_pass())
    breaches = envelope_breaches(report, DEFAULT_ENVELOPE)
    assert breaches == ("eddies peak_rss_mb 1065 > 800 (first pass)",)
    assert report.envelope.within is False


def test_the_unchanged_pass_is_held_to_the_memory_bound_too() -> None:
    """A nothing-changed pass that still loads everything is a breach as well."""
    report = _report(_pass(), unchanged=_pass(threads=(1.0, 801.0)))
    assert envelope_breaches(report, DEFAULT_ENVELOPE) == (
        "threads peak_rss_mb 801 > 800 (unchanged pass)",
    )


def test_a_first_pass_over_the_cpu_bound_is_named_with_its_largest_stage() -> None:
    """The CPU bound is on the whole first pass; the costliest stage is named."""
    report = _report(_pass(threads=(1500.0, 100.0), embeddings=(400.0, 100.0)))
    assert envelope_breaches(report, DEFAULT_ENVELOPE) == (
        "first pass cpu_seconds 1902 > 1800 (largest stage: threads 1500)",
    )


def test_the_default_envelope_is_the_issues_v1_target() -> None:
    """50,000 fragments at 1,024 dimensions on 1,024 MB; 800 MB; 1,800 s."""
    assert (
        Envelope(
            fragments=50_000,
            dims=1024,
            machine_memory_mb=1024,
            max_stage_peak_rss_mb=800,
            max_first_pass_cpu_seconds=1800,
        )
        == DEFAULT_ENVELOPE
    )


def test_the_report_records_the_workload_duty_sha_and_excluded_latency(
    tmp_path: Path,
) -> None:
    """The written report is JSON that round-trips and states what it omits."""
    report = _report(_pass())
    out = tmp_path / "report.json"
    write_pipeline_report(report, out)

    raw = json.loads(out.read_text(encoding="utf-8"))
    assert raw["kind"] == "pipeline_capacity"
    assert raw["model_latency"] == "excluded"
    assert raw["run"]["duty_cycle"] == 0.05
    assert raw["run"]["git_sha"] == "a" * 40
    assert raw["run"]["workload"]["fragments"] == 10
    assert set(raw["passes"]) == {"first", "unchanged"}
    assert PipelineReport.model_validate(raw) == report


def test_the_report_carries_no_free_text_field() -> None:
    """Only numbers, enums and stage names: a stray string field is refused."""
    raw = _report(_pass()).model_dump(mode="json")
    raw["run"]["workload"]["note"] = "bench note 0001"
    with pytest.raises(ValidationError):
        PipelineReport.model_validate(raw)


def test_a_stage_sample_names_a_known_stage_only() -> None:
    """A stage name is an enum, never free text."""
    with pytest.raises(ValidationError):
        _sample("bench note 0001")
