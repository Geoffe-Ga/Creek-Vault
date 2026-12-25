"""The model, not keywords, decides a praxis page's type and folder (#2186).

Until #2186 ``praxis_writer.praxis_type_for`` read the body: any of "daily",
"habit", "morning", "every day" made a page a ``habit`` filed under
``04-Praxis/Daily``, any of "commit", "vow" a ``commitment`` under
``Seasonal``, everything else an ``insight`` under ``Situational``. So "I
committed a fix this morning" was a daily habit. Epic #2155's rule applies:
no keyword stand-in for a judgment the model should make.

The model's ``praxis`` answer now carries ``type`` (``habit``, ``commitment``
or ``insight``), parsed as strictly as ``potential``. An ``explicit`` fragment
the model gave no type gets no page and one error. The model is a
:class:`~tests.canned_model.CannedProvider`, so the real prompt, parser,
merge and writer run and every verdict is fixed by the test.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import frontmatter
import pytest

import creek.classify.praxis_writer as praxis_writer
from creek.classify.classify_engine import run_classify
from creek.classify.llm.orchestrator import LLMClassifier
from creek.classify.llm.prompts import CLASSIFICATION_PROMPT
from creek.config import CreekConfig, LLMConfig, LLMRoutingConfig
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    PraxisType,
    PrivacyTier,
    SourcePlatform,
)
from tests.canned_model import CannedProvider, install_canned_provider
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

_HABIT_WORDS: Final[str] = (
    "Every morning, my habit is a daily routine: I sit each day before work.\n"
)
"""A body the deleted keyword map filed under ``Daily`` on four counts."""

_COMMIT_WORDS: Final[str] = "I committed a fix and vowed to commit more often.\n"
"""A body the deleted keyword map filed under ``Seasonal``."""


def _praxis(potential: str, kind: str | None = None) -> str:
    """The model's ``praxis`` section with *potential* and an optional type."""
    section = f"praxis:\n  potential: {potential}\n"
    return section if kind is None else f"{section}  type: {kind}\n"


def _config() -> CreekConfig:
    """A local-provider config, so no cloud consent is involved."""
    return CreekConfig(
        llm=LLMRoutingConfig(
            default=LLMConfig(provider="ollama", model="qwen3:8b"),
            classification=LLMConfig(provider="ollama", model="qwen3:8b"),
        )
    )


def _fragment(title: str) -> Fragment:
    """An unclassified, owner-authored, ``open`` fragment titled *title*."""
    return Fragment(
        id=f"frag-{title}",
        title=title,
        source=FragmentSource(platform=SourcePlatform.MARKDOWN, author=Authorship.SELF),
        privacy_tier=PrivacyTier.OPEN,
    )


def _seed(vault: Path, title: str, body: str) -> Path:
    """Write a fragment titled *title* into a scaffolded vault."""
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    return write_fragment_file(vault=vault, fragment=_fragment(title), body=body)


def _folders(vault: Path) -> dict[str, str]:
    """``{derived_from id: subfolder}`` for every page under ``04-Praxis``."""
    root = vault / "04-Praxis"
    pages = sorted(root.rglob("*.md")) if root.is_dir() else []
    return {
        str(frontmatter.load(str(page)).metadata["derived_from"][0]): page.parent.name
        for page in pages
    }


def _classify(vault: Path) -> tuple[int, int, tuple[str, ...]]:
    """Run one ``llm`` pass; return ``(praxis_marked, praxis_written, errors)``."""
    summary = run_classify(
        vault_path=vault, config=_config(), method="llm", force=False
    )
    return summary.praxis_marked, summary.praxis_written, summary.errors


# --------------------------------------------------------------------------- #
# The issue's three acceptance cases, through a classify pass
# --------------------------------------------------------------------------- #


def test_habit_words_the_model_types_commitment_file_as_a_commitment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body full of habit words goes where the model says: ``Seasonal``."""
    install_canned_provider(
        monkeypatch, CannedProvider({"sit": _praxis("explicit", "commitment")})
    )
    _seed(tmp_path, "sit", _HABIT_WORDS)

    marked, written, errors = _classify(tmp_path)

    assert (marked, written, errors) == (1, 1, ())
    assert _folders(tmp_path) == {"frag-sit": "Seasonal"}
    page = next((tmp_path / "04-Praxis").rglob("*.md"))
    assert frontmatter.load(str(page)).metadata["praxis_type"] == "commitment"


def test_an_explicit_verdict_without_a_type_writes_no_page_and_one_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No type from the model is no page, never a keyword type."""
    install_canned_provider(monkeypatch, CannedProvider({"sit": _praxis("explicit")}))
    md = _seed(tmp_path, "sit", _HABIT_WORDS)

    marked, written, errors = _classify(tmp_path)

    assert (marked, written) == (1, 0)
    assert _folders(tmp_path) == {}
    assert len(errors) == 1
    assert "frag-sit" in errors[0]
    assert "type" in errors[0]
    # The verdict itself still lands: only the page is withheld.
    assert frontmatter.load(str(md)).metadata["praxis_potential"] == "explicit"


@pytest.mark.parametrize("body", [_HABIT_WORDS, _COMMIT_WORDS, "Read slowly.\n"])
def test_an_insight_files_situational_whatever_the_body_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    """``insight`` is ``Situational`` for habit words, pledge words or neither."""
    install_canned_provider(
        monkeypatch, CannedProvider({"note": _praxis("explicit", "insight")})
    )
    _seed(tmp_path, "note", body)

    _classify(tmp_path)

    assert _folders(tmp_path) == {"frag-note": "Situational"}


def test_a_habit_files_daily_without_any_habit_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pledge words the model types ``habit`` file under ``Daily``."""
    install_canned_provider(
        monkeypatch, CannedProvider({"fix": _praxis("explicit", "habit")})
    )
    _seed(tmp_path, "fix", _COMMIT_WORDS)

    _classify(tmp_path)

    assert _folders(tmp_path) == {"frag-fix": "Daily"}


def test_a_type_without_an_explicit_verdict_writes_no_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``latent`` with a type is recorded, and still is not a page."""
    install_canned_provider(
        monkeypatch, CannedProvider({"hint": _praxis("latent", "habit")})
    )
    md = _seed(tmp_path, "hint", "Something to come back to.\n")

    marked, written, errors = _classify(tmp_path)

    assert (marked, written, errors) == (1, 0, ())
    assert frontmatter.load(str(md)).metadata["praxis_type"] == "habit"


# --------------------------------------------------------------------------- #
# Prompt and parser
# --------------------------------------------------------------------------- #


def test_the_prompt_asks_the_model_for_the_praxis_type() -> None:
    """The schema names ``type`` under ``praxis`` and its three values."""
    assert (
        "praxis:\n  type: <type>\n  potential: <potential>\n" in CLASSIFICATION_PROMPT
    )
    for value in ("event", "feeling", "idea", "habit", "commitment", "insight"):
        assert value in CLASSIFICATION_PROMPT


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("habit", PraxisType.HABIT),
        ("Commitment", PraxisType.COMMITMENT),
        (" insight ", PraxisType.INSIGHT),
        ("practice", None),
        ("daily", None),
        ("[habit]", None),
        ("null", None),
    ],
)
def test_only_the_three_model_types_are_parsed(
    kind: str, expected: PraxisType | None
) -> None:
    """Strict like ``potential``: anything off the vocabulary is no type."""
    provider = CannedProvider({"t": _praxis("explicit", kind)})
    classifier = LLMClassifier(LLMConfig(provider="ollama"), provider=provider)

    result = classifier.classify(_fragment("t"), content="x")

    assert result.praxis_type == (None if expected is None else expected.value)


def test_a_model_silent_about_the_type_keeps_the_recorded_one() -> None:
    """Silence is not a verdict, so it never erases one the model gave."""
    provider = CannedProvider({"t": _praxis("explicit")})
    classifier = LLMClassifier(LLMConfig(provider="ollama"), provider=provider)
    recorded = _fragment("t").model_copy(update={"praxis_type": "commitment"})

    assert classifier.classify(recorded, content="x").praxis_type == "commitment"


def test_a_new_fragment_has_no_praxis_type() -> None:
    """Unset until the model answers it."""
    assert _fragment("x").praxis_type is None


def test_an_unrecognised_recorded_praxis_type_reads_as_unset() -> None:
    """A corrupt value fails closed to no type, so it never files a page."""
    fragment = Fragment.model_validate(
        {**_fragment("x").model_dump(mode="json"), "praxis_type": "weekly"}
    )

    assert fragment.praxis_type is None


def test_no_keyword_type_map_is_left() -> None:
    """``praxis_type_for`` and its two regexes are deleted."""
    for name in ("praxis_type_for", "_HABIT_RE", "_COMMITMENT_RE"):
        assert not hasattr(praxis_writer, name), name


@pytest.mark.parametrize("kind", ["event", " Feeling ", "idea"])
def test_a_note_that_holds_no_practice_files_none(kind: str) -> None:
    """Whatever potential comes with it: the model said what the note is (#2464)."""
    provider = CannedProvider({"t": _praxis("explicit", kind)})
    classifier = LLMClassifier(LLMConfig(provider="ollama"), provider=provider)

    judged = classifier.classify(_fragment("t"), content="x")

    assert judged.praxis_potential == "none"
    assert judged.praxis_type is None
