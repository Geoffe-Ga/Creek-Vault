"""One stage, run and measured: the plumbing each fresh process executes."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import frontmatter
import pyarrow.parquet as pq
import pytest

from creek.embedding_text import EmbeddingRecipe, embedding_hash, embedding_text
from creek.link.embeddings import LOCAL_EMBEDDING_ROUTE, embeddings_cache_path
from creek_mcp.bench.pipeline import stage as stage_module
from creek_mcp.bench.pipeline.corpus import PipelineCorpusSpec, build_pipeline_vault
from creek_mcp.bench.pipeline.report import StageSample
from creek_mcp.bench.pipeline.stage import (
    StageSettings,
    measure_stage,
    peak_rss_mb,
    pin_to_one_core,
    run_stage,
    worker_main,
)

if TYPE_CHECKING:
    from pathlib import Path

_FRAGMENTS = 24


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A small synthetic vault, built fresh for each test."""
    return build_pipeline_vault(
        tmp_path / "vault", PipelineCorpusSpec(fragments=_FRAGMENTS, words=12)
    )


def _settings() -> StageSettings:
    """Small, clustered vectors: a few clusters of a few fragments each."""
    return StageSettings(dims=32, clusters=3, seed=0)


def test_classify_calls_the_fake_model_once_per_fragment_then_never(
    vault: Path,
) -> None:
    """First pass: one call each. Nothing changed: no call at all (#2201)."""
    assert run_stage("classify", vault, _settings()) == _FRAGMENTS
    stamped = {
        frontmatter.load(path).metadata.get("classification_method")
        for path in (vault / "01-Fragments").rglob("*.md")
    }
    assert stamped == {"llm"}
    assert run_stage("classify", vault, _settings()) == 0


def test_the_link_stages_embed_once_and_write_clusters(vault: Path) -> None:
    """Embeddings computes every vector once; eddies and threads reuse them."""
    run_stage("classify", vault, _settings())
    assert run_stage("embeddings", vault, _settings()) == _FRAGMENTS
    assert run_stage("embeddings", vault, _settings()) == 0
    assert run_stage("eddies", vault, _settings()) == 0
    assert run_stage("threads", vault, _settings()) == 0
    assert any((vault / "03-Eddies").rglob("*.md"))


def test_the_embeddings_stage_embeds_titles_and_bodies_as_the_local_route(
    vault: Path,
) -> None:
    """Every row holds the hash of the title and the body excerpt (#2313).

    So the stage's numbers include the body reads the local recipe costs.
    """
    run_stage("embeddings", vault, _settings())

    expected = {}
    for path in (vault / "01-Fragments").rglob("*.md"):
        post = frontmatter.load(path)
        expected[str(post["id"])] = embedding_hash(
            embedding_text(
                str(post["title"]), post.content, EmbeddingRecipe.TITLE_AND_BODY
            )
        )
    table = pq.read_table(embeddings_cache_path(vault))
    rows = dict(
        zip(
            table.column("fragment_id").to_pylist(),
            table.column("content_hash").to_pylist(),
            strict=True,
        )
    )
    assert rows == expected
    assert set(table.column("route").to_pylist()) == {LOCAL_EMBEDDING_ROUTE}


def test_an_unknown_stage_is_refused(vault: Path) -> None:
    """A typo never runs some other stage under its name."""
    with pytest.raises(ValueError, match="stage"):
        run_stage("temporal", vault, _settings())


def test_measure_reports_the_stage_cpu_wall_and_process_peak() -> None:
    """CPU and wall are the stage's own; memory is the process's peak."""
    cpu_ticks = iter([10.0, 12.5])
    wall_ticks = iter([100.0, 104.0])

    sample = measure_stage(
        "eddies",
        lambda: 7,
        cpu_clock=lambda: next(cpu_ticks),
        wall_clock=lambda: next(wall_ticks),
        peak_rss=lambda: 321.5,
    )

    assert sample == StageSample(
        stage="eddies",
        cpu_seconds=2.5,
        wall_seconds=4.0,
        peak_rss_mb=321.5,
        model_calls=7,
    )


@pytest.mark.parametrize(
    ("platform", "maxrss", "expected"),
    [("linux", 2048, 2.0), ("darwin", 3 * 1024 * 1024, 3.0)],
)
def test_peak_rss_reads_the_platforms_unit(
    platform: str, maxrss: int, expected: float
) -> None:
    """``ru_maxrss`` is KiB on Linux and bytes on macOS."""
    assert peak_rss_mb(maxrss, platform) == pytest.approx(expected)


def test_pin_to_one_core_keeps_one_allowed_core_picked_by_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Machine is ``shared-cpu-1x``: one core, chosen by process id."""
    pinned: list[set[int]] = []
    monkeypatch.setattr(
        stage_module.os, "sched_getaffinity", lambda _pid: {3, 1, 2}, raising=False
    )
    monkeypatch.setattr(
        stage_module.os,
        "sched_setaffinity",
        lambda _pid, cores: pinned.append(set(cores)),
        raising=False,
    )
    monkeypatch.setattr(stage_module.os, "getpid", lambda: 4)
    assert pin_to_one_core() is True
    assert pinned == [{2}]


def test_pin_to_one_core_is_a_no_op_without_affinity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform without affinity calls runs unpinned and says so."""
    monkeypatch.delattr(stage_module.os, "sched_setaffinity", raising=False)
    assert pin_to_one_core() is False


def test_worker_main_runs_one_stage_and_writes_its_sample(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fresh-process entry: pin, run, measure, write the sample as JSON."""
    monkeypatch.setattr(stage_module, "pin_to_one_core", lambda: True)
    result = tmp_path / "sample.json"

    code = worker_main(
        [
            "--stage",
            "classify",
            "--vault",
            str(vault),
            "--dims",
            "32",
            "--clusters",
            "3",
            "--seed",
            "0",
            "--result",
            str(result),
        ]
    )

    assert code == 0
    sample = StageSample.model_validate(json.loads(result.read_text("utf-8")))
    assert sample.stage == "classify"
    assert sample.model_calls == _FRAGMENTS
    assert sample.cpu_seconds >= 0
    assert sample.peak_rss_mb > 0


def test_worker_main_caps_its_own_cpu_when_asked(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--cpu-limit`` sets the soft limit, with a grace before SIGKILL."""
    limits: list[tuple[int, tuple[int, int]]] = []
    monkeypatch.setattr(stage_module, "pin_to_one_core", lambda: True)
    monkeypatch.setattr(
        stage_module.resource,
        "setrlimit",
        lambda which, pair: limits.append((which, pair)),
    )

    worker_main(
        [
            "--stage",
            "embeddings",
            "--vault",
            str(vault),
            "--dims",
            "8",
            "--clusters",
            "1",
            "--seed",
            "0",
            "--result",
            str(tmp_path / "sample.json"),
            "--cpu-limit",
            "90",
        ]
    )

    assert limits == [
        (
            stage_module.resource.RLIMIT_CPU,
            (90, 90 + stage_module.CPU_LIMIT_GRACE_SECONDS),
        )
    ]
