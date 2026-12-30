"""Six MCP tools leave a line in ``audit/privacy.jsonl`` above ``open`` (#2616).

``creek.mine``, ``creek.draft``, ``creek.report``, ``creek.state.render``,
``creek.mission`` and ``creek.author`` accept a raised ceiling, as their
command-line twins accept ``--include-tier``. Each writes one entry with the
ids of the notes it used, and none of their words, also when it fails part way
and also when it runs as a job.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

import httpx
import pytest

from creek.generate.mining import IdeaMiner, IdeaSeed, MiningStrategy
from creek.generate.state import StateReportGenerator
from creek.generate.tags import TagGardenGenerator
from creek.link.embeddings import EmbeddingModelUnavailableError
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.author import author_tool
from creek_mcp.tools.draft import draft_tool
from creek_mcp.tools.mine import mine_tool
from creek_mcp.tools.mission import mission_tool
from creek_mcp.tools.report import report_tool
from creek_mcp.tools.state import state_render_tool
from tests.helpers import (
    MOCK_VECTOR_DIMENSIONS,
    save_note_vectors,
    write_fragment_file,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    _Run = Callable[[Path, TierCeiling], dict[str, Any]]

_CONSUMER: Final[str] = "test-agent"
_WORDS: Final[str] = "The lamp by the harbour window stays lit until the boats are in."
_IDS: Final[list[str]] = ["frag-open", "frag-personal"]
_ELEVATED: Final[tuple[TierCeiling, ...]] = (
    TierCeiling.PERSONAL,
    TierCeiling.INTIMATE,
    TierCeiling.ALL,
)
_MISSION: Final[str] = json.dumps(
    {
        "title": "What I keep",
        "mission": "I keep the lamp lit.",
        "values": [
            {"name": "Care", "statement": "I wait up."},
            {"name": "Patience", "statement": "I let boats come in slowly."},
            {"name": "Honesty", "statement": "I say when the oil is low."},
        ],
    }
)


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A vault with one open and one personal note, and a seed naming both."""
    for fragment_id, tier in zip(
        _IDS, (PrivacyTier.OPEN, PrivacyTier.PERSONAL), strict=True
    ):
        write_fragment_file(
            vault=tmp_path,
            fragment=Fragment(
                id=fragment_id,
                title=f"Harbour lamp {fragment_id}",
                source=FragmentSource(platform=SourcePlatform.JOURNAL),
                privacy_tier=tier,
            ),
            body=_WORDS,
        )
    save_note_vectors(tmp_path, {}, default=MOCK_VECTOR_DIMENSIONS)
    monkeypatch.setattr(IdeaMiner, "mine_all", lambda *_a, **_k: [_seed()])
    return tmp_path


def _seed() -> IdeaSeed:
    """Return a seed drawn from both notes."""
    return IdeaSeed(
        strategy=MiningStrategy.THREAD_TERMINUS,
        title="Harbour lamp",
        source_fragments=tuple(_IDS),
        threads=(),
        eddies=(),
        frequency_affinity=(),
        brief_description="A lamp, and who it is for.",
        score=0.5,
    )


def _entries(vault: Path) -> list[dict[str, Any]]:
    """Read ``privacy.jsonl`` back, or nothing when it was never written."""
    log = vault / "00-Creek-Meta" / "audit" / "privacy.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _no_answer(*_args: object, **_kwargs: object) -> Any:
    """Fail the way a model that cannot be reached does."""
    msg = "no route to model"
    raise httpx.ConnectError(msg)


def _disk_full(*_args: object, **_kwargs: object) -> Any:
    """Fail the way a full disk does."""
    msg = "disk full"
    raise OSError(msg)


def _mine(vault: Path, ceiling: TierCeiling) -> dict[str, Any]:
    return mine_tool(vault_path=vault, privacy_tier_ceiling=ceiling, consumer=_CONSUMER)


def _draft(
    vault: Path, ceiling: TierCeiling, llm: Callable[[str], str] | None = None
) -> dict[str, Any]:
    return draft_tool(
        vault_path=vault,
        llm_factory=lambda _tier: llm or (lambda _prompt: "A drafted body."),
        privacy_tier_ceiling=ceiling,
        consumer=_CONSUMER,
    )


def _report(vault: Path, ceiling: TierCeiling) -> dict[str, Any]:
    return report_tool(
        vault_path=vault,
        report_type="tags",
        privacy_tier_ceiling=ceiling,
        consumer=_CONSUMER,
    )


def _state(vault: Path, ceiling: TierCeiling) -> dict[str, Any]:
    return state_render_tool(
        vault_path=vault, privacy_tier_ceiling=ceiling, consumer=_CONSUMER
    )


def _mission(
    vault: Path, ceiling: TierCeiling, llm: Callable[[str], str] | None = None
) -> dict[str, Any]:
    return mission_tool(
        vault_path=vault,
        llm_factory=lambda _tier, **_kw: llm or (lambda _prompt: _MISSION),
        privacy_tier_ceiling=ceiling,
        consumer=_CONSUMER,
    )


def _author(vault: Path, ceiling: TierCeiling, **kwargs: Any) -> dict[str, Any]:
    return author_tool(
        vault_path=vault,
        query="Who is the harbour lamp for?",
        privacy_tier_ceiling=ceiling,
        consumer=_CONSUMER,
        **kwargs,
    )


_TOOLS: Final[dict[str, tuple[_Run, str, list[str]]]] = {
    "mine": (_mine, "creek.mine", _IDS),
    "draft": (_draft, "creek.draft", _IDS),
    # A report and the state page survey the whole vault: no list describes
    # what they drew on, so theirs is empty, as on the command line (#1281).
    "report": (_report, "creek.report.tags", []),
    "state": (_state, "creek.state.render", []),
    "mission": (_mission, "creek.mission", _IDS),
    "author": (_author, "creek.author", _IDS),
}


@pytest.mark.parametrize("ceiling", _ELEVATED)
@pytest.mark.parametrize("name", _TOOLS)
def test_a_run_above_open_is_recorded_once_with_the_ids_it_used(
    vault: Path, name: str, ceiling: TierCeiling
) -> None:
    """One entry names the tool, the agent, the ceiling and the notes."""
    run, command, ids = _TOOLS[name]

    assert run(vault, ceiling)["status"] == "ok"

    [entry] = _entries(vault)
    assert entry["command"] == command
    assert entry["operator"] == _CONSUMER
    assert entry["include_tier"] == ceiling.value
    assert sorted(entry["fragment_ids"]) == ids
    assert "harbour" not in json.dumps(entry).lower()


@pytest.mark.parametrize("name", _TOOLS)
def test_a_run_at_open_records_nothing(vault: Path, name: str) -> None:
    """The default ceiling is not an override."""
    _TOOLS[name][0](vault, TierCeiling.OPEN)
    assert _entries(vault) == []


@pytest.mark.parametrize(
    ("run", "status"),
    [
        (lambda v, c: _draft(v, c, _no_answer), "refused"),
        (lambda v, c: _mission(v, c, _no_answer), "refused"),
        (lambda v, c: _author(v, c, llm_factory=_no_answer), "error"),
    ],
    ids=["draft", "mission", "author"],
)
def test_a_run_whose_model_fails_still_records_the_notes_it_had_chosen(
    vault: Path, run: _Run, status: str
) -> None:
    """The notes were read and put in a prompt, whatever the model did."""
    assert run(vault, TierCeiling.PERSONAL)["status"] == status
    [entry] = _entries(vault)
    assert sorted(entry["fragment_ids"]) == _IDS


@pytest.mark.parametrize(
    ("run", "owner", "method"),
    [
        (_report, TagGardenGenerator, "generate_garden"),
        (_state, StateReportGenerator, "write"),
    ],
    ids=["report", "state"],
)
def test_a_survey_that_breaks_off_is_recorded(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    run: _Run,
    owner: type,
    method: str,
) -> None:
    """The run is recorded and its own error still reaches the caller."""
    monkeypatch.setattr(owner, method, _disk_full)
    with pytest.raises(OSError, match="disk full"):
        run(vault, TierCeiling.PERSONAL)
    assert len(_entries(vault)) == 1


def test_a_mining_run_that_breaks_off_is_recorded_without_ids(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It chose no note, and the log says that it ran."""

    def _no_model(*_args: object, **_kwargs: object) -> Any:
        raise EmbeddingModelUnavailableError

    monkeypatch.setattr(IdeaMiner, "mine_all", _no_model)
    assert _mine(vault, TierCeiling.PERSONAL)["status"] == "refused"
    [entry] = _entries(vault)
    assert entry["fragment_ids"] == []


def test_an_author_dry_run_is_recorded(vault: Path) -> None:
    """It answers counts only, and it read the same notes."""
    assert _author(vault, TierCeiling.PERSONAL, dry_run=True)["status"] == "ok"
    [entry] = _entries(vault)
    assert sorted(entry["fragment_ids"]) == _IDS


def _voice_report(vault: Path, ceiling: TierCeiling) -> dict[str, Any]:
    return report_tool(
        vault_path=vault, report_type="voice", privacy_tier_ceiling=ceiling
    )


@pytest.mark.parametrize(
    "run",
    [_mine, _draft, _mission, _voice_report, _author],
    ids=lambda r: r.__name__,
)
def test_a_run_refused_before_it_reads_a_note_records_nothing(
    vault: Path, run: _Run
) -> None:
    """A vault config that cannot load stops the run first."""
    config = vault / "00-Creek-Meta" / "creek_config.yaml"
    config.write_text("no_such_setting: 1\n", encoding="utf-8")
    assert run(vault, TierCeiling.PERSONAL)["status"] in {"refused", "error"}
    assert _entries(vault) == []
