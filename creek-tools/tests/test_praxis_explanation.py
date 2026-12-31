"""A practice page explains the practice in plain words, written while sorting.

The model already says whether a note states a practice and of what kind. The
same answer now also carries one or two plain sentences on it, so a page says
more than the note's first words, and no second model call is made for it
(adepthood#4210). The provider is a :class:`~tests.canned_model.CannedProvider`:
the real prompt, parser, merge and writer run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import frontmatter
import pytest

from creek.classify.classify_engine import run_classify
from creek.classify.llm.answer_schema import CLASSIFICATION_SCHEMA
from creek.classify.llm.prompts import CLASSIFICATION_PROMPT
from creek.classify.praxis_writer import page_words
from creek.classify.reatomize import _of_its_own
from creek.config import CreekConfig, LLMConfig, LLMRoutingConfig
from creek.ingest.base import IngestedFragment
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    PraxisPotential,
    PraxisType,
    PrivacyTier,
    SourcePlatform,
)
from creek_mcp.compiled_pages import EXCERPT_CHARS
from tests.canned_model import CannedProvider, install_canned_provider
from tests.helpers import write_fragment_file

_BODY: Final[str] = "When I am tired, I mistake fatigue for failure. So I rest first.\n"
_SAID: Final[str] = "When a day feels like failure, rest before you judge it."


def _fragment(**fields: object) -> Fragment:
    """An owner's unsorted journal note, with *fields* set on it."""
    note = Fragment(
        id="frag-rest",
        title="rest",
        source=FragmentSource(platform=SourcePlatform.JOURNAL, author=Authorship.SELF),
        privacy_tier=PrivacyTier.OPEN,
    )
    return note.model_copy(update=fields)


def _answer(explanation: str | None, potential: str = "explicit") -> str:
    """The model's ``praxis`` section, with *explanation* as it wrote it."""
    section = f"praxis:\n  type: insight\n  potential: {potential}\n"
    return section if explanation is None else f"{section}  explanation:{explanation}\n"


def _sort(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    note: Fragment | None = None,
) -> tuple[CannedProvider, dict[str, object], list[str]]:
    """Sort one note; return the model, the note's header and the pages' bodies."""
    model = CannedProvider({"rest": section})
    install_canned_provider(monkeypatch, model)
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    path = write_fragment_file(vault=vault, fragment=note or _fragment(), body=_BODY)
    local = LLMConfig(provider="ollama", model="qwen3:8b")
    config = CreekConfig(llm=LLMRoutingConfig(default=local, classification=local))
    summary = run_classify(vault_path=vault, config=config, method="llm", force=False)
    assert summary.errors == ()
    pages = [
        frontmatter.load(str(page)).content
        for page in sorted((vault / "04-Praxis").rglob("*.md"))
    ]
    return model, frontmatter.load(str(path)).metadata, pages


def test_a_page_opens_with_the_explanation_from_the_one_sorting_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The words are the model's, the link is the note's, and it is one call."""
    model, header, pages = _sort(tmp_path, monkeypatch, _answer(f" >-\n    {_SAID}"))

    assert len(model.prompts) == 1
    assert header["praxis_explanation"] == _SAID
    assert len(pages) == 1
    assert pages[0].startswith(f"{_SAID}\n\nFrom [[")
    assert "mistake fatigue" not in pages[0]


@pytest.mark.parametrize(
    "written",
    [
        None,
        "",
        " ''",
        " none",
        " None.",
        " nothing",
        " Nothing.",
        " n/a",
        " 7",
        " [a, b]",
        " <plain sentences>",
    ],
)
def test_without_an_explanation_the_page_opens_with_the_notes_own_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str | None
) -> None:
    """A model that explains nothing leaves the page as it was, never empty."""
    _, header, pages = _sort(tmp_path, monkeypatch, _answer(written))

    assert header.get("praxis_explanation") is None
    assert pages[0].startswith("When I am tired, I mistake fatigue for failure.")


@pytest.mark.parametrize("potential", ["none", "latent"])
def test_only_a_stated_practice_is_explained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, potential: str
) -> None:
    """A practice nobody stated has no page, so nothing about it is kept."""
    section = _answer(f" {_SAID}", potential)

    _, header, pages = _sort(tmp_path, monkeypatch, section)

    assert header.get("praxis_explanation") is None
    assert pages == []


def test_an_explanation_is_kept_plain_and_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Marks, links and pictures go, and a ramble ends on a word, in an excerpt."""
    ramble = (
        "**Rest** first, as [[secret|you said]]: `now`. ![[scan.png]] " + "so " * 200
    )

    _, header, _ = _sort(tmp_path, monkeypatch, _answer(f" >-\n    {ramble}"))

    kept = str(header["praxis_explanation"])
    assert kept.startswith("Rest first, as you said: now. so so")
    assert len(kept) <= EXCERPT_CHARS
    assert kept.endswith("so…")


def test_an_answer_that_says_nothing_keeps_the_last_explanation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A silent answer erases nothing, like the kind of practice beside it."""
    note = _fragment(praxis_explanation=_SAID)

    _, header, pages = _sort(tmp_path, monkeypatch, _answer(None), note)

    assert header["praxis_explanation"] == _SAID
    assert pages[0].startswith(_SAID)


def test_an_intimate_page_stays_a_link() -> None:
    """The explanation says what the note says, so it stays in the note's file."""
    note = _fragment(praxis_explanation=_SAID, privacy_tier=PrivacyTier.INTIMATE)
    words = page_words(note, _BODY, Path("rest.md"), PrivacyTier.INTIMATE)

    assert words == "From [[rest|rest]].\n"


def test_a_part_does_not_inherit_the_explanation_of_its_note() -> None:
    """The practice is somewhere in the note, and not in every part of it."""
    note = _fragment(
        praxis_potential=PraxisPotential.EXPLICIT.value,
        praxis_type=PraxisType.INSIGHT.value,
        praxis_explanation=_SAID,
    )
    whole = IngestedFragment(fragment=note, body=_BODY)

    part = _of_its_own(IngestedFragment(fragment=note, body="A part."), whole)

    assert part.fragment.praxis_explanation is None


def test_a_header_that_holds_no_words_reads_as_none() -> None:
    """A hand-edited header can't put anything but words on a page."""
    raw = _fragment().model_dump() | {"praxis_explanation": ["a", "b"]}

    assert Fragment.model_validate(raw).praxis_explanation is None


def test_the_prompt_and_the_schema_ask_for_it_after_the_judgment() -> None:
    """The kind and the potential are judged before a word is written on them."""
    praxis = CLASSIFICATION_SCHEMA["properties"]["praxis"]
    assert list(praxis["properties"]) == ["type", "potential", "explanation"]
    asked = CLASSIFICATION_PROMPT.split("```yaml", 2)[2]
    assert asked.index("potential:") < asked.index("explanation:")
