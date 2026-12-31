"""An older praxis page reads in its source's words, and a listing reads few notes.

Pages written before #2549 hold one sentence made from their own header. They
stay as they are on disk; every reader is served what a page would say today.
A listing looks up only its pages' own sources (adepthood#4209).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from creek.classify.praxis_writer import write_praxis_pages
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    PraxisPotential,
    PraxisType,
    PrivacyTier,
    SourcePlatform,
)
from creek.vault.index import VaultIndex, open_index
from creek_mcp import praxis_pages
from creek_mcp.compiled_pages import related_compiled
from creek_mcp.praxis_words import says_nothing, without_source_line
from creek_mcp.tier_ceiling import TierCeiling
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

_WORDS = "When I am tired, I mistake fatigue for failure. So I rest first."
_OLD_BODY = "Praxis `Rest first` is a insight (proposed); review as_needed."


def _note(
    vault: Path,
    frag_id: str = "frag-rest",
    *,
    body: str = _WORDS,
    tier: PrivacyTier = PrivacyTier.PERSONAL,
    parent: str | None = None,
) -> Path:
    """Write one note the model called an explicit practice."""
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    fragment = Fragment(
        id=frag_id,
        title="A tired evening",
        source=FragmentSource(platform=SourcePlatform.JOURNAL, author=Authorship.SELF),
        praxis_potential=PraxisPotential.EXPLICIT,
        praxis_type=PraxisType.INSIGHT,
        privacy_tier=tier,
        parent_id=parent,
    )
    return write_fragment_file(vault=vault, fragment=fragment, body=body)


def _old_page(
    vault: Path,
    *,
    body: str = _OLD_BODY,
    source: str = "frag-rest",
    tier: str = "personal",
) -> Path:
    """Write a page as Creek 0.67 did."""
    page = vault / "04-Praxis" / "Situational" / f"{source}.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "type: praxis",
        f"id: praxis-{source}",
        "title: Rest first",
        "praxis_type: insight",
        "status: proposed",
        f"derived_from: [{source}]",
        f"privacy_tier: {tier}",
    ]
    page.write_text("\n".join(["---", *header, "---", body, ""]), encoding="utf-8")
    return page


def _listed(vault: Path, ceiling: TierCeiling = TierCeiling.PERSONAL) -> Any:
    """Return the one page the vault lists."""
    [page] = praxis_pages.list_admitted(vault, ceiling)
    return page


def test_an_old_page_is_served_in_its_sources_words_and_left_on_disk(
    tmp_path: Path,
) -> None:
    """Listed or opened, by path or by id, it says what the writing said."""
    note = _note(tmp_path)
    file = _old_page(tmp_path)
    before = file.read_bytes()

    listed = _listed(tmp_path)
    by_id = praxis_pages.read_admitted_id(
        tmp_path, "praxis-frag-rest", TierCeiling.PERSONAL
    )
    by_path = praxis_pages.read_admitted_path(
        tmp_path, listed.path, TierCeiling.PERSONAL
    )

    assert listed.excerpt == _WORDS
    assert listed.body == f"{_WORDS}\n\nFrom [[{note.stem}|A tired evening]]."
    assert by_id == by_path == listed
    assert file.read_bytes() == before


def test_an_old_page_reads_exactly_as_a_new_one_would(tmp_path: Path) -> None:
    """The same body and excerpt the writer gives a page written today."""
    _note(tmp_path)
    old = _old_page(tmp_path)
    served = _listed(tmp_path)
    old.unlink()
    assert write_praxis_pages(tmp_path).written == 1
    written = _listed(tmp_path)

    assert (served.body, served.excerpt) == (written.body, written.excerpt)


@pytest.mark.parametrize(
    "body",
    ["I keep this one.", f"{_OLD_BODY} I keep this one.", f"{_OLD_BODY}\n\nMine."],
)
def test_a_page_the_owner_wrote_in_is_left_alone(tmp_path: Path, body: str) -> None:
    """Only the exact old sentence is replaced."""
    _note(tmp_path)
    _old_page(tmp_path, body=body)

    assert _listed(tmp_path).body == body


def test_an_intimate_source_is_only_linked(tmp_path: Path) -> None:
    """Its words stay in its own file, as when a page is written."""
    note = _note(tmp_path, tier=PrivacyTier.INTIMATE)
    _old_page(tmp_path, tier="intimate")

    page = _listed(tmp_path, TierCeiling.ALL)

    assert page.body == f"From [[{note.stem}|A tired evening]]."
    assert page.excerpt == ""
    assert praxis_pages.list_admitted(tmp_path, TierCeiling.PERSONAL) == []


def test_a_reflection_names_an_old_page_in_its_sources_words(tmp_path: Path) -> None:
    """What an entry is shown right after writing carries the words too."""
    _note(tmp_path)
    _old_page(tmp_path)
    with open_index(tmp_path) as index:
        index.refresh()

    related = related_compiled(["frag-rest"], tmp_path, TierCeiling.PERSONAL)

    assert [page["excerpt"] for page in related.praxis] == [_WORDS]


def test_a_vault_whose_index_cannot_answer_is_walked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The words come from the files when there is no index to ask."""
    _note(tmp_path)
    _note(tmp_path, "frag-other", body="Something else entirely.")
    _old_page(tmp_path)

    def _refuse(_index: VaultIndex, _fragment_id: str) -> list[Any]:
        raise OSError

    monkeypatch.setattr(VaultIndex, "find", _refuse)

    assert _listed(tmp_path).excerpt == _WORDS


def test_a_listing_loads_only_its_pages_own_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the index knows the sources, neither a refresh nor a full read happens."""
    _note(tmp_path)
    for number in range(5):
        _note(tmp_path, f"frag-{number}", body=f"Note {number}.")
    _old_page(tmp_path)
    assert len(praxis_pages.list_admitted(tmp_path, TierCeiling.PERSONAL)) == 1

    def _unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the whole index was read")

    monkeypatch.setattr(VaultIndex, "refresh", _unexpected)
    monkeypatch.setattr(VaultIndex, "iter", _unexpected)

    assert _listed(tmp_path).excerpt == _WORDS


def test_a_source_made_stricter_outside_creek_withholds_its_page_at_once(
    tmp_path: Path,
) -> None:
    """Each source is checked against its own file, so no refresh has to come first."""
    note = _note(tmp_path)
    _old_page(tmp_path)
    assert _listed(tmp_path).excerpt == _WORDS

    text = note.read_text(encoding="utf-8")
    note.write_text(
        text.replace("privacy_tier: personal", "privacy_tier: intimate"),
        encoding="utf-8",
    )

    assert praxis_pages.list_admitted(tmp_path, TierCeiling.PERSONAL) == []


def test_a_part_is_as_private_as_the_note_it_was_cut_from(tmp_path: Path) -> None:
    """Marking the whole note withholds the part's page on the next listing (#2620)."""
    whole = _note(tmp_path, "frag-whole", body="The whole evening.")
    _note(tmp_path, parent="frag-whole")
    _old_page(tmp_path)
    assert _listed(tmp_path).excerpt == _WORDS

    whole.write_text(
        whole.read_text(encoding="utf-8").replace(
            "privacy_tier: personal", "privacy_tier: intimate"
        ),
        encoding="utf-8",
    )

    assert praxis_pages.list_admitted(tmp_path, TierCeiling.PERSONAL) == []


@pytest.mark.parametrize(
    ("body", "nothing"),
    [
        (_OLD_BODY, True),
        ("Praxis `Sit` is a habit (proposed).\n", True),
        ("Praxis `a `b` c` is an insight (active); review weekly.", True),
        ("Praxis is what I do.", False),
        ("", False),
    ],
)
def test_the_old_sentence_is_told_from_writing(body: str, *, nothing: bool) -> None:
    """Every shape Creek wrote is known, and nothing a person would write."""
    assert says_nothing(body) is nothing


def test_only_the_closing_source_line_is_left_out() -> None:
    """A sentence that starts the same way is the owner's and stays."""
    assert without_source_line("Rest.\n\nFrom [[note|Title]].\n") == "Rest."
    assert without_source_line("From here on, I rest.") == "From here on, I rest."
