"""The pipeline harness's synthetic vault: confined, deterministic, two shapes."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import cast

import frontmatter
import pytest

from creek.models import Fragment
from creek_mcp.bench.corpus import CorpusConfinementError
from creek_mcp.bench.pipeline.corpus import (
    BUNCHED_INSTANT,
    SPREAD_SPAN,
    PipelineCorpusSpec,
    Shape,
    build_pipeline_vault,
)


def _fragments(vault: Path) -> list[Fragment]:
    """Load every fragment note the builder wrote, in path order."""
    notes = sorted((vault / "01-Fragments").rglob("*.md"))
    return [Fragment.model_validate(frontmatter.load(path).metadata) for path in notes]


def test_writes_one_unclassified_fragment_per_requested_entry(
    tmp_path: Path,
) -> None:
    """Every note is a model-valid fragment the classify pass still owes."""
    vault = build_pipeline_vault(
        tmp_path / "vault", PipelineCorpusSpec(fragments=12, words=20)
    )

    fragments = _fragments(vault)
    assert len(fragments) == 12
    assert len({fragment.id for fragment in fragments}) == 12
    for path in (vault / "01-Fragments").rglob("*.md"):
        post = frontmatter.load(path)
        assert "classification_method" not in post.metadata
        assert len(post.content.split()) == 20


def test_scaffolds_the_directories_the_linker_writes_into(tmp_path: Path) -> None:
    """Eddy and thread pages need the canonical folders, or nothing is written."""
    vault = build_pipeline_vault(
        tmp_path / "vault", PipelineCorpusSpec(fragments=1, words=1)
    )

    assert (vault / "02-Threads").is_dir()
    assert (vault / "03-Eddies").is_dir()


def test_bunched_shares_one_ingest_instant_and_no_authored_time(
    tmp_path: Path,
) -> None:
    """The bunched shape is one import: every fragment at the same instant."""
    vault = build_pipeline_vault(
        tmp_path / "vault",
        PipelineCorpusSpec(fragments=5, words=3, shape="bunched"),
    )

    fragments = _fragments(vault)
    assert {fragment.ingested for fragment in fragments} == {BUNCHED_INSTANT}
    assert all(fragment.authored_at is None for fragment in fragments)


def test_spread_authors_across_two_years(tmp_path: Path) -> None:
    """The spread shape dates fragments across the whole span, oldest first."""
    vault = build_pipeline_vault(
        tmp_path / "vault",
        PipelineCorpusSpec(fragments=5, words=3, shape="spread"),
    )

    stamps = [fragment.authored_at for fragment in _fragments(vault)]
    assert all(stamp is not None for stamp in stamps)
    dated = [stamp for stamp in stamps if stamp is not None]
    assert dated == sorted(dated)
    assert dated[-1] - dated[0] == SPREAD_SPAN * 4 / 5
    assert timedelta(days=730) == SPREAD_SPAN


def test_equal_specs_give_byte_identical_vaults(tmp_path: Path) -> None:
    """Seeded text and fixed stamps: two builds of one spec are the same bytes."""
    spec = PipelineCorpusSpec(fragments=4, words=8, seed=3)
    first = build_pipeline_vault(tmp_path / "a", spec)
    second = build_pipeline_vault(tmp_path / "b", spec)

    def _bytes(vault: Path) -> list[bytes]:
        return [p.read_bytes() for p in sorted((vault / "01-Fragments").rglob("*.md"))]

    assert _bytes(first) == _bytes(second)


def test_refuses_a_root_outside_the_temp_dir() -> None:
    """The reflect harness's confinement rule applies unchanged."""
    outside = Path.home() / "creek-pipeline-bench-must-not-exist"
    with pytest.raises(CorpusConfinementError):
        build_pipeline_vault(outside, PipelineCorpusSpec(fragments=1, words=1))
    assert not outside.exists()


def test_refuses_a_populated_directory_untouched(tmp_path: Path) -> None:
    """A directory with anything in it could be a vault: refused, unmodified."""
    root = tmp_path / "populated"
    root.mkdir()
    (root / "keep.md").write_text("mine", encoding="utf-8")

    with pytest.raises(CorpusConfinementError):
        build_pipeline_vault(root, PipelineCorpusSpec(fragments=1, words=1))
    assert [p.name for p in root.iterdir()] == ["keep.md"]


@pytest.mark.parametrize(
    ("fragments", "words"),
    [(0, 1), (1, 0), (-1, 5)],
)
def test_refuses_an_empty_workload(fragments: int, words: int) -> None:
    """A pass over nothing measures nothing; refused before any write."""
    with pytest.raises(ValueError, match="must be positive"):
        PipelineCorpusSpec(fragments=fragments, words=words)


def test_refuses_an_unknown_shape() -> None:
    """Only the two shapes the issue names exist."""
    with pytest.raises(ValueError, match="shape"):
        PipelineCorpusSpec(fragments=1, words=1, shape=cast("Shape", "clumped"))


def test_every_fragment_has_its_own_body(tmp_path: Path) -> None:
    """Bodies differ per fragment, so a body recipe embeds them apart (#2313)."""
    vault = build_pipeline_vault(
        tmp_path / "vault", PipelineCorpusSpec(fragments=50, words=20)
    )

    bodies = [
        frontmatter.load(path).content
        for path in (vault / "01-Fragments").rglob("*.md")
    ]

    assert len(bodies) == 50
    assert len(set(bodies)) == 50
