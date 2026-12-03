"""``python -m creek_mcp.bench pipeline``: flags, refusals and the envelope."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from creek_mcp.bench import cli
from creek_mcp.bench.pipeline.report import StageSample
from creek_mcp.bench.pipeline.run import FreshProcessRunner, in_process_runner

if TYPE_CHECKING:
    from pathlib import Path

    from creek_mcp.bench.pipeline.stage import StageSettings

_DEFAULT_RUNNER = cli.pipeline_stage_runner
"""The unpatched runner factory, captured before any fixture replaces it."""


@pytest.fixture(autouse=True)
def _in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run stages in this process: the spawn itself is tested in test_run."""
    monkeypatch.setattr(cli, "pipeline_stage_runner", lambda _limit: in_process_runner)


def _heavy_eddies(stage: str, vault: Path, settings: StageSettings) -> StageSample:
    """A runner whose eddies stage reports the issue's measured 1,065 MB."""
    del vault, settings
    return StageSample(
        stage=stage,
        cpu_seconds=1.0,
        wall_seconds=1.0,
        peak_rss_mb=1065.0 if stage == "eddies" else 200.0,
        model_calls=0,
    )


def _argv(out: Path, *extra: str) -> list[str]:
    """A small pipeline run writing to *out*."""
    return ["pipeline", "--fragments", "30", "--dims", "16", "--out", str(out), *extra]


def test_writes_the_report_and_prints_a_summary_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 0, a JSON report at --out, and a one-line summary on stdout."""
    out = tmp_path / "report.json"

    code = cli.main(_argv(out, "--shape", "spread", "--words", "9", "--duty", "0.1"))

    assert code == cli.EXIT_OK
    raw = json.loads(out.read_text(encoding="utf-8"))
    assert raw["run"]["workload"] == {
        "fragments": 30,
        "dims": 16,
        "shape": "spread",
        "words": 9,
        "seed": 0,
        "cluster_size": 40,
    }
    assert raw["run"]["duty_cycle"] == 0.1
    line = capsys.readouterr().out
    assert "first_pass_cpu_s=" in line
    assert f"report={out}" in line


def test_the_defaults_are_the_managed_vaults(tmp_path: Path) -> None:
    """1,024 dimensions, bunched, 150 words, the 5% duty cycle."""
    out = tmp_path / "report.json"
    assert cli.main(["pipeline", "--fragments", "3", "--out", str(out)]) == 0
    raw = json.loads(out.read_text(encoding="utf-8"))
    assert raw["run"]["workload"]["dims"] == 1024
    assert raw["run"]["workload"]["shape"] == "bunched"
    assert raw["run"]["workload"]["words"] == 150
    assert raw["run"]["duty_cycle"] == 0.05


def test_envelope_exits_non_zero_naming_the_stage(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The issue's example: ``eddies peak_rss_mb 1065 > 800``, still reported."""
    monkeypatch.setattr(cli, "pipeline_stage_runner", lambda _limit: _heavy_eddies)
    out = tmp_path / "report.json"

    code = cli.main(_argv(out, "--envelope"))

    assert code == cli.EXIT_OUTSIDE_ENVELOPE
    assert "eddies peak_rss_mb 1065 > 800" in capsys.readouterr().err
    assert json.loads(out.read_text(encoding="utf-8"))["envelope"]["within"] is False


def test_without_envelope_a_breach_is_recorded_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measuring is not judging: exit 0 unless --envelope asks for a verdict."""
    monkeypatch.setattr(cli, "pipeline_stage_runner", lambda _limit: _heavy_eddies)
    out = tmp_path / "report.json"
    assert cli.main(_argv(out)) == cli.EXIT_OK


def test_the_bounds_can_be_set_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raised memory bound admits the same run; the report records it."""
    monkeypatch.setattr(cli, "pipeline_stage_runner", lambda _limit: _heavy_eddies)
    out = tmp_path / "report.json"

    code = cli.main(_argv(out, "--envelope", "--max-stage-rss-mb", "1100"))

    assert code == cli.EXIT_OK
    raw = json.loads(out.read_text(encoding="utf-8"))
    assert raw["envelope"]["bounds"]["max_stage_peak_rss_mb"] == 1100


def test_git_sha_is_recorded(tmp_path: Path) -> None:
    """``scripts/bench.sh`` passes the checkout's sha; the report keeps it."""
    out = tmp_path / "report.json"
    assert cli.main(_argv(out, "--git-sha", "b" * 40)) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["run"]["git_sha"] == "b" * 40


@pytest.mark.parametrize(
    ("extra", "field"),
    [
        (("--fragments", "0"), "fragments"),
        (("--words", "0"), "words"),
        (("--duty", "0"), "duty"),
        (("--duty", "1.5"), "duty"),
        (("--dims", "0"), "dims"),
        (("--cluster-size", "0"), "cluster_size"),
        (("--git-sha", "not-a-sha"), "git_sha"),
    ],
)
def test_refuses_bad_values_naming_the_field_never_the_value(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
    field: str,
) -> None:
    """Exit 2 before any vault is written, naming what is wrong."""
    out = tmp_path / "report.json"

    code = cli.main(_argv(out, *extra))

    assert code == cli.EXIT_REFUSED
    err = capsys.readouterr().err
    assert field in err
    assert not out.exists()


def test_a_failed_stage_exits_one_by_type(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stage that died is a failure, named by type, and no report is written."""

    def _dies(stage: str, vault: Path, settings: StageSettings) -> StageSample:
        del vault, settings
        msg = f"stage {stage} failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(cli, "pipeline_stage_runner", lambda _limit: _dies)
    out = tmp_path / "report.json"

    assert cli.main(_argv(out)) == cli.EXIT_FAILED
    assert "RuntimeError" in capsys.readouterr().err
    assert not out.exists()


def test_the_default_runner_spawns_fresh_processes() -> None:
    """Outside tests every stage gets its own interpreter."""
    assert _DEFAULT_RUNNER(30) == FreshProcessRunner(cpu_limit_seconds=30)


def test_the_stage_cpu_limit_reaches_the_runner_and_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--stage-cpu-limit`` caps each stage process and is recorded."""
    limits: list[int | None] = []

    def _factory(limit: int | None) -> object:
        limits.append(limit)
        return in_process_runner

    monkeypatch.setattr(cli, "pipeline_stage_runner", _factory)
    out = tmp_path / "report.json"

    assert cli.main(_argv(out, "--stage-cpu-limit", "1800")) == cli.EXIT_OK
    assert limits == [1800]
    raw = json.loads(out.read_text(encoding="utf-8"))
    assert raw["run"]["stage_cpu_limit_seconds"] == 1800
