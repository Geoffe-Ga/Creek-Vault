"""The pipeline run: build, two passes of four stages, one report."""

from __future__ import annotations

import signal
import sys
from pathlib import Path

import pytest

from creek_mcp.bench.pipeline import run as run_module
from creek_mcp.bench.pipeline.report import (
    DEFAULT_ENVELOPE,
    STAGES,
    RunFacts,
    StageSample,
    Workload,
    write_pipeline_report,
)
from creek_mcp.bench.pipeline.run import (
    SINGLE_CORE_ENV,
    WORKER_MODULE,
    FreshProcessRunner,
    Reaped,
    clusters_for,
    in_process_runner,
    run_pipeline_bench,
    spawn_and_reap,
    worker_env,
)
from creek_mcp.bench.pipeline.stage import StageSettings

_CANARY_WORDS = ("garden", "river", "lantern")
_SETTINGS = StageSettings(dims=4, clusters=1, seed=0)


def _facts(fragments: int, **workload: object) -> RunFacts:
    """Run facts for a small workload."""
    return RunFacts(
        workload=Workload.model_validate(
            {"fragments": fragments, "dims": 64, "shape": "bunched", **workload}
        ),
        duty_cycle=0.05,
    )


def _sample(stage: str) -> StageSample:
    """A trivial sample for *stage*."""
    return StageSample(
        stage=stage, cpu_seconds=1.0, wall_seconds=2.0, peak_rss_mb=3.0, model_calls=0
    )


def test_clusters_scale_with_the_corpus() -> None:
    """About one cluster per ``cluster_size`` fragments, never zero."""
    assert clusters_for(fragments=1, cluster_size=40) == 1
    assert clusters_for(fragments=400, cluster_size=40) == 10
    assert clusters_for(fragments=401, cluster_size=40) == 11


def test_a_hermetic_run_of_a_few_hundred_fragments(tmp_path: Path) -> None:
    """The whole harness, in-process: both passes, every stage, a report."""
    report = run_pipeline_bench(
        _facts(200, words=30, shape="spread"),
        envelope=DEFAULT_ENVELOPE,
        runner=in_process_runner,
    )

    first = report.passes.first
    unchanged = report.passes.unchanged
    assert [s.stage for s in first.stages] == list(STAGES)
    assert [s.stage for s in unchanged.stages] == list(STAGES)
    calls = {s.stage: s.model_calls for s in first.stages}
    assert calls["classify"] == 200
    assert calls["embeddings"] == 200
    assert all(s.model_calls == 0 for s in unchanged.stages)
    assert report.run.workload.shape == "spread"
    assert report.envelope.within is True

    out = tmp_path / "report.json"
    write_pipeline_report(report, out)
    text = out.read_text(encoding="utf-8")
    for forbidden in (*_CANARY_WORDS, "01-Fragments", str(tmp_path), "/tmp"):
        assert forbidden not in text


def test_the_vault_is_removed_when_the_run_ends() -> None:
    """The synthetic vault lives only as long as the run; one vault, 8 stages."""
    seen: list[Path] = []

    def _record(stage: str, vault: Path, settings: StageSettings) -> StageSample:
        del settings
        seen.append(vault)
        return _sample(stage)

    run_pipeline_bench(_facts(2), envelope=DEFAULT_ENVELOPE, runner=_record)

    assert len(seen) == 2 * len(STAGES)
    assert len(set(seen)) == 1
    assert not seen[0].exists()


def test_the_worker_env_is_single_threaded_and_runs_this_checkout() -> None:
    """Numerics capped at one thread; this source tree first on the path."""
    env = worker_env({"PYTHONPATH": "elsewhere", "OMP_NUM_THREADS": "8"})
    for name, value in SINGLE_CORE_ENV.items():
        assert env[name] == value
    source_root = str(Path(run_module.__file__).resolve().parents[3])
    assert env["PYTHONPATH"].split(":") == [source_root, "elsewhere"]
    assert worker_env({})["PYTHONPATH"] == source_root


def test_spawn_and_reap_measures_the_child_alone() -> None:
    """A real child: its exit code, and a positive peak memory of its own."""
    reaped = spawn_and_reap([sys.executable, "-c", "raise SystemExit(3)"], {})
    assert reaped.exit_code == 3
    assert reaped.peak_rss_mb > 0
    assert reaped.cpu_seconds >= 0
    assert reaped.wall_seconds > 0


def test_the_fresh_process_runner_spawns_one_worker_and_reads_its_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker command names the stage and limit; its sample comes back."""
    spawned: list[list[str]] = []

    def _fake(argv: list[str], env: dict[str, str]) -> Reaped:
        spawned.append(argv)
        assert env["OMP_NUM_THREADS"] == "1"
        result = Path(argv[argv.index("--result") + 1])
        result.write_text(_sample("threads").model_dump_json(), encoding="utf-8")
        return Reaped(exit_code=0, cpu_seconds=9, peak_rss_mb=9, wall_seconds=9)

    monkeypatch.setattr(run_module, "spawn_and_reap", _fake)

    sample = FreshProcessRunner(cpu_limit_seconds=60)("threads", Path("/v"), _SETTINGS)

    assert sample == _sample("threads")
    argv = spawned[0]
    assert argv[:3] == [sys.executable, "-m", WORKER_MODULE]
    assert argv[argv.index("--stage") + 1] == "threads"
    assert argv[argv.index("--cpu-limit") + 1] == "60"


def test_no_limit_means_no_limit_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a limit the worker runs uncapped."""
    spawned: list[list[str]] = []

    def _fake(argv: list[str], env: dict[str, str]) -> Reaped:
        del env
        spawned.append(argv)
        Path(argv[argv.index("--result") + 1]).write_text(
            _sample("classify").model_dump_json(), encoding="utf-8"
        )
        return Reaped(exit_code=0, cpu_seconds=0, peak_rss_mb=0, wall_seconds=0)

    monkeypatch.setattr(run_module, "spawn_and_reap", _fake)
    FreshProcessRunner()("classify", Path("/v"), _SETTINGS)
    assert "--cpu-limit" not in spawned[0]


@pytest.mark.parametrize("signum", [signal.SIGXCPU, signal.SIGKILL])
def test_a_stage_stopped_at_its_limit_is_reported_incomplete(
    monkeypatch: pytest.MonkeyPatch, signum: int
) -> None:
    """The kernel stopped it: its own usage is the (lower-bound) measurement."""
    monkeypatch.setattr(
        run_module,
        "spawn_and_reap",
        lambda argv, env: Reaped(
            exit_code=-signum, cpu_seconds=61.5, peak_rss_mb=700, wall_seconds=80
        ),
    )

    sample = FreshProcessRunner(cpu_limit_seconds=60)("threads", Path("/v"), _SETTINGS)

    assert sample.completed is False
    assert sample.model_calls is None
    assert sample.cpu_seconds == pytest.approx(61.5)
    assert sample.peak_rss_mb == pytest.approx(700)


def test_a_killed_stage_without_a_limit_is_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no limit set, a signal is not ours: the run fails, naming the stage."""
    monkeypatch.setattr(
        run_module,
        "spawn_and_reap",
        lambda argv, env: Reaped(
            exit_code=-signal.SIGKILL, cpu_seconds=1, peak_rss_mb=1, wall_seconds=1
        ),
    )
    with pytest.raises(RuntimeError, match="eddies"):
        FreshProcessRunner()("eddies", Path("/v"), _SETTINGS)


def test_a_failed_worker_fails_the_run_naming_the_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stage that dies is a failure, never a zero measurement."""
    monkeypatch.setattr(
        run_module,
        "spawn_and_reap",
        lambda argv, env: Reaped(
            exit_code=1, cpu_seconds=1, peak_rss_mb=1, wall_seconds=1
        ),
    )
    with pytest.raises(RuntimeError, match="eddies"):
        FreshProcessRunner(cpu_limit_seconds=60)("eddies", Path("/v"), _SETTINGS)


def test_a_sample_for_another_stage_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sample read back must be the stage that was asked for."""

    def _wrong(argv: list[str], env: dict[str, str]) -> Reaped:
        del env
        Path(argv[argv.index("--result") + 1]).write_text(
            _sample("classify").model_dump_json(), encoding="utf-8"
        )
        return Reaped(exit_code=0, cpu_seconds=0, peak_rss_mb=0, wall_seconds=0)

    monkeypatch.setattr(run_module, "spawn_and_reap", _wrong)
    with pytest.raises(RuntimeError, match="eddies"):
        FreshProcessRunner()("eddies", Path("/v"), _SETTINGS)
