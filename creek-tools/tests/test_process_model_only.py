"""``creek process`` classifies with the model or not at all (#2157).

Epic #2155: "I'd rather fail than pass on keywords and rules". The keyword
pass that ran first and decided, from its own confidence, which fragments the
model saw is deleted, and so is ``--no-llm``, which kept it as the only pass.
These tests pin what replaced them, with a canned provider standing in for
the network call only:

* every eligible fragment reaches the model, whatever its body says;
* a ``human_review_sources`` fragment and an INTIMATE fragment with no local
  route are left unclassified, never sent;
* with no reachable model the run writes the fragments tiered and
  unclassified, stops before linking, records it, and the CLI exits ``1``
  saying classification needs a model;
* the run summary carries the model / unclassified counts.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING
from unittest.mock import patch

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import CreekConfig
from creek.ingest.base import IngestedFragment, IngestResult, ParsedFragment
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek.pipeline import Pipeline, PipelineResult
from tests.canned_model import CannedProvider, install_canned_provider

if TYPE_CHECKING:
    from pathlib import Path

_VAULT_DIRS: tuple[str, ...] = (
    "00-Creek-Meta/Processing-Log",
    "01-Fragments/Unsorted",
    "02-Threads/Active",
    "03-Eddies",
)


@pytest.fixture
def vault_path(tmp_path: Path) -> Path:
    """A minimal vault scaffold."""
    vault = tmp_path / "vault"
    for folder in _VAULT_DIRS:
        (vault / folder).mkdir(parents=True, exist_ok=True)
    return vault


@pytest.fixture
def source_path(tmp_path: Path) -> Path:
    """A source tree with one markdown note."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "note1.md").write_text("# A note\n\nSome content.", encoding="utf-8")
    return source


def _item(
    title: str, *, platform: str = "markdown", tier: PrivacyTier | None = None
) -> IngestedFragment:
    """Return one ingested fragment for the classification stage."""
    fragment = Fragment(
        id=f"frag-{title:>014}"[-19:],
        title=title,
        source=FragmentSource(platform=SourcePlatform(platform)),
        **({"privacy_tier": tier} if tier is not None else {}),
    )
    return IngestedFragment(fragment=fragment, body="An ordinary afternoon.")


def _unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the canned provider unreachable."""
    monkeypatch.setattr(CannedProvider, "available", False)


def test_every_eligible_fragment_reaches_the_model(
    monkeypatch: pytest.MonkeyPatch, vault_path: Path
) -> None:
    """No keyword confidence decides that a call can be skipped."""
    provider = install_canned_provider(monkeypatch, CannedProvider())
    result = PipelineResult()

    classified = Pipeline(config=CreekConfig())._run_classification(
        [_item("first"), _item("second")], vault_path, result
    )

    assert len(provider.prompts) == 2
    assert (result.model_classified, result.unclassified) == (2, 0)
    assert {item.fragment.frequency.primary for item in classified} == {"F3"}


def test_a_review_source_is_held_for_a_person_and_never_sent(
    monkeypatch: pytest.MonkeyPatch, vault_path: Path
) -> None:
    """``human_review_sources`` fragments go to the review queue unclassified."""
    provider = install_canned_provider(monkeypatch, CannedProvider())
    result = PipelineResult()

    Pipeline(config=CreekConfig())._run_classification(
        [_item("diary", platform="journal")], vault_path, result
    )

    assert provider.prompts == []
    assert (result.model_classified, result.unclassified) == (0, 1)


def test_an_intimate_fragment_with_no_local_route_is_never_sent(
    monkeypatch: pytest.MonkeyPatch, vault_path: Path
) -> None:
    """A cloud-only routing has nowhere to send INTIMATE content: unclassified."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("CREEK_CLOUD_CONSENT", "1")
    provider = install_canned_provider(monkeypatch, CannedProvider())
    config = CreekConfig(
        llm={"default": {"provider": "anthropic"}},
    )
    result = PipelineResult()

    Pipeline(config=config)._run_classification(
        [_item("secret", tier=PrivacyTier.INTIMATE), _item("open")],
        vault_path,
        result,
    )

    assert len(provider.prompts) == 1
    assert "secret" not in provider.prompts[0]
    assert (result.model_classified, result.unclassified) == (1, 1)


def test_a_failed_call_leaves_the_fragment_unclassified(
    monkeypatch: pytest.MonkeyPatch, vault_path: Path
) -> None:
    """A model answer that cannot be parsed is no verdict, not a keyword guess."""
    install_canned_provider(monkeypatch, CannedProvider(base="not: [yaml"))
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    result = PipelineResult()

    classified = Pipeline(config=CreekConfig())._run_classification(
        [_item("garbled")], vault_path, result
    )

    assert (result.model_classified, result.unclassified) == (0, 1)
    assert classified[0].fragment.frequency.primary == "unclassified"


def _registry(source_path: Path) -> dict[str, type]:
    """An ingestor registry yielding one parsed fragment for the source."""
    fragment = ParsedFragment(
        content="An ordinary afternoon at the kiln.",
        metadata={
            "markdown": "An ordinary afternoon at the kiln.",
            "frontmatter": {
                "type": "fragment",
                "title": "Mock note",
                "source": {"platform": "markdown"},
            },
        },
        source_path=str(source_path / "note1.md"),
        timestamp=datetime(2026, 11, 1, 12, 0, 0),
    )
    result = IngestResult(fragments=[fragment])

    class _Ingestor:
        """Stub ingestor returning one canned result."""

        def ingest(self, source_path: Path) -> IngestResult:
            """Return the canned result, ignoring *source_path*."""
            del source_path
            return result

    return {"mock": _Ingestor}


def test_with_no_model_the_run_writes_unclassified_and_stops(
    monkeypatch: pytest.MonkeyPatch, vault_path: Path, source_path: Path
) -> None:
    """Fragments land tiered and unclassified; linking never runs."""
    install_canned_provider(monkeypatch, CannedProvider())
    _unavailable(monkeypatch)
    linked: list[str] = []
    monkeypatch.setattr(
        "creek.pipeline.run_link", lambda **kwargs: linked.append(kwargs["method"])
    )

    with patch("creek.pipeline.INGESTOR_REGISTRY", _registry(source_path)):
        result = Pipeline(config=CreekConfig()).run(
            source_path=source_path, vault_path=vault_path
        )

    assert result.classification_unavailable is True
    assert (result.model_classified, result.unclassified) == (0, 1)
    assert linked == []
    [written] = list((vault_path / "01-Fragments").rglob("*.md"))
    meta = frontmatter.load(str(written)).metadata
    assert meta["frequency"]["primary"] == "unclassified"
    assert meta["privacy_tier"] != "unclassified"
    summary = vault_path / "00-Creek-Meta" / "Processing-Log" / "run-summary.jsonl"
    entry = json.loads(summary.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["classification_unavailable"] is True
    assert (entry["model_classified"], entry["unclassified"]) == (0, 1)
    assert "deterministic_classified" not in entry
    assert "no_llm" not in entry


def test_the_cli_says_classification_needs_a_model_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, vault_path: Path, source_path: Path
) -> None:
    """A model-less ``creek process`` is a refusal, not a clean run."""
    install_canned_provider(monkeypatch, CannedProvider())
    _unavailable(monkeypatch)

    with patch("creek.pipeline.INGESTOR_REGISTRY", _registry(source_path)):
        result = CliRunner().invoke(
            app,
            [
                "process",
                "--source",
                str(source_path),
                "--vault",
                str(vault_path),
                "--yes",
            ],
        )

    normalized = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert "Classification needs a model" in normalized
    assert "Unclassified: 1" in normalized


def test_no_llm_is_gone(vault_path: Path, source_path: Path) -> None:
    """``--no-llm`` kept the keyword pass as the only pass; it is refused."""
    result = CliRunner().invoke(
        app,
        [
            "process",
            "--source",
            str(source_path),
            "--vault",
            str(vault_path),
            "--yes",
            "--no-llm",
        ],
    )

    assert result.exit_code == 2
