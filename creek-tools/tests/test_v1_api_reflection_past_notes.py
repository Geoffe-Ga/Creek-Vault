"""``POST /v1/reflections`` names the past notes it draws on (contract 0.63).

The lookup itself is pinned in :mod:`tests.test_past_notes` and
:mod:`tests.test_reflect_past_notes`. This is the wire: which entry the caller
says it is sending, what comes back, and who is not sent it.
"""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest
from starlette.testclient import TestClient

from creek.vault.index import open_index
from creek.vault.past_notes import Relation
from creek_mcp import past_grounding
from creek_mcp.api.models import PAST_NOTES_SINCE_MINOR, PastNoteRelation
from creek_mcp.index_warmer import IndexWarmer
from tests.test_past_notes import _write
from tests.v1_api_support import REFLECTIONS_PATH, build_app, headers, seed_vault

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from creek.models import PrivacyTier

_OK: Final[int] = 200
_INVALID: Final[int] = 422
_BEFORE: Final[str] = "0.62"

ENTRY_ID: Final[str] = "entry-77"
ENTRY: Final[str] = "I said yes to three more things today and I am so tired."
PASSAGE: Final[str] = "I went quiet for a week. The world kept its shape without me."
WORDS: Final[str] = "The world kept its shape without me."


class _Model:
    """Places every entry at one spot, and draws on past note 1 when there is one."""

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.prompts: list[str] = []
        self.meanwhile: Callable[[], object] = lambda: None

    def __call__(self, _tier: PrivacyTier, *, max_tokens: int) -> Callable[[str], str]:
        """Return the model, whatever the tier."""
        del max_tokens
        return self._answer

    def _answer(self, prompt: str) -> str:
        """Record *prompt* and answer both of a reflection's questions at once."""
        self.prompts.append(prompt)
        self.meanwhile()
        note = {"quote": "I am so tired", "kind": "pattern", "note": "Rest is allowed."}
        return json.dumps(
            {
                "frequency": "F9",
                "phase": "peaking",
                "dosage": "medicine",
                "notes": [{**note, "past": 1, "past_words": WORDS}],
            }
        )


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a vault holding one past note at F3, rising, toxic."""
    root = seed_vault(tmp_path / "vault")
    _write(root, "river", body=PASSAGE, day=4)
    return root


@pytest.fixture
def model() -> _Model:
    """Return the scripted model."""
    return _Model()


@pytest.fixture
def api(vault: Path, model: _Model) -> Iterator[TestClient]:
    """Serve *vault* with *model* behind it, and no background index work."""
    app = build_app(vault_path=vault, reflect_llm_factory=lambda: model)
    app.state.index_warmer = IndexWarmer(run=lambda _work: None)
    with TestClient(app) as http:
        yield http


def _reflect(
    api: TestClient, vault: Path, *, minor: str = PAST_NOTES_SINCE_MINOR, **body: Any
) -> Any:
    """POST one reflection over an index that is ready."""
    with open_index(vault) as index:
        index.refresh()
    return api.post(
        REFLECTIONS_PATH,
        json={"content": ENTRY, **body},
        headers=headers(ceiling="personal", minor=minor),
    )


def _save_page(api: TestClient, vault: Path, external_id: str, text: str) -> Path:
    """Write a page through ``/v1``, label it F3, rising, toxic; return its file."""
    saved = api.put(
        f"/v1/journal-entries/{external_id}",
        json={
            "content": text,
            "timestamp": "2026-05-01T09:00:00Z",
            "tier": "personal",
        },
        headers=headers(ceiling="personal"),
    )
    assert saved.status_code == _OK, saved.text
    fragment_id = saved.json()["fragment_id"]
    (path,) = (
        path
        for path in (vault / "01-Fragments").rglob("*.md")
        if frontmatter.load(path).metadata.get("id") == fragment_id
    )
    _relabel(path)
    return path


def _relabel(path: Path, *, tier: str | None = None) -> None:
    """Label the fragment at *path* F3, rising, toxic, and *tier* when given."""
    post = frontmatter.load(path)
    post.metadata["frequency"] = {"primary": "F3", "secondary": []}
    post.metadata["wavelength"] = {"phase": "rising", "dosage": "toxic"}
    if tier is not None:
        post.metadata["privacy_tier"] = tier
    path.write_text(frontmatter.dumps(post), encoding="utf-8")


def _save_entry(api: TestClient, vault: Path, *, tier: str | None = None) -> None:
    """Write the entry through ``/v1`` and label it F3, rising, toxic."""
    _relabel(_save_page(api, vault, ENTRY_ID, ENTRY), tier=tier)


def test_a_note_names_the_past_note_it_draws_on(api: TestClient, vault: Path) -> None:
    """Everything a client needs to show it, and to find it again."""
    _save_entry(api, vault)

    response = _reflect(api, vault, journal_external_id=ENTRY_ID)

    assert response.status_code == _OK, response.text
    body = response.json()
    assert body["notes"][0]["past_note"] == {
        "fragment_id": "frag-river",
        "external_id": None,
        "title": "Note river",
        "written_on": "2026-03-04",
        "relation": "same_place",
        "quote": WORDS,
    }
    assert "past_notes_unavailable" not in body


def _past_page_of_ours(api: TestClient, vault: Path) -> Path:
    """Replace the past note with one the caller wrote through ``/v1``."""
    (old,) = (vault / "01-Fragments").rglob("*river*.md")
    old.unlink()
    return _save_page(api, vault, "entry-41", PASSAGE)


def test_a_past_note_the_caller_wrote_carries_the_callers_own_id(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """So the caller can hold its own page to its own rules."""
    _past_page_of_ours(api, vault)
    _save_entry(api, vault)

    note = _reflect(api, vault, journal_external_id=ENTRY_ID).json()["notes"][0]

    assert note["past_note"]["external_id"] == "entry-41"
    assert note["past_note"]["title"] is None, "a made-up name is no title"
    assert "Untitled (2026-05-01" in model.prompts[-1]
    assert note["past_note"]["quote"] == WORDS


@pytest.mark.parametrize("change", ["deleted", "closed"])
def test_a_past_note_gone_while_the_model_wrote_is_left_out(
    api: TestClient, vault: Path, model: _Model, change: str
) -> None:
    """The margin note is still served; the words that went away are not."""
    page = _past_page_of_ours(api, vault)
    _save_entry(api, vault)

    def meanwhile() -> None:
        if change == "deleted":
            page.unlink()
        else:
            _relabel(page, tier="intimate")

    model.meanwhile = meanwhile

    note = _reflect(api, vault, journal_external_id=ENTRY_ID).json()["notes"][0]

    assert PASSAGE in model.prompts[-1]
    assert note == {
        "quote": "I am so tired",
        "kind": "pattern",
        "note": "Rest is allowed.",
    }


def _no_index(_vault: Path) -> None:
    """Answer as an index that is not ready does."""


def _broken_index(_vault: Path) -> None:
    """Fail as an index that cannot be read does."""
    raise sqlite3.DatabaseError


@pytest.mark.parametrize("index", [_no_index, _broken_index])
def test_a_past_note_that_cannot_be_checked_again_is_left_out(
    api: TestClient,
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    index: Callable[[Path], None],
) -> None:
    """Not knowing whether the page still stands is answered like knowing it is gone."""
    _save_entry(api, vault)
    monkeypatch.setattr(past_grounding, "open_ready_index", index)

    response = _reflect(api, vault, journal_external_id=ENTRY_ID)

    assert response.status_code == _OK, response.text
    assert set(response.json()["notes"][0]) == {"quote", "kind", "note"}


def test_the_entrys_saved_labels_place_it_and_it_is_not_read_beside_itself(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """No call is spent on placing it, though the text was edited since."""
    _save_entry(api, vault)

    _reflect(api, vault, content=f"{ENTRY} More.", journal_external_id=ENTRY_ID)

    (prompt,) = model.prompts
    assert "Note river (2026-03-04, from the same place as this entry)" in prompt
    assert prompt.count(ENTRY) == 1


@pytest.mark.parametrize("saved_tier", [None, "intimate"])
def test_an_id_that_is_unknown_or_above_the_ceiling_changes_nothing(
    api: TestClient, vault: Path, model: _Model, saved_tier: str | None
) -> None:
    """The two are answered alike, and like a request without the id."""
    without = _reflect(api, vault).json()
    if saved_tier is not None:
        _save_entry(api, vault, tier=saved_tier)
    before = list(model.prompts)
    model.prompts.clear()

    answer = _reflect(api, vault, journal_external_id=ENTRY_ID).json()

    assert answer == without
    assert model.prompts == before
    assert len(before) == 2, "the entry was not placed by the model"


def test_an_open_entry_is_read_beside_open_notes_only(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """Its saved level caps its past notes, whatever the caller may read."""
    _save_entry(api, vault, tier="open")

    response = _reflect(api, vault, journal_external_id=ENTRY_ID)

    assert "past_note" not in response.json()["notes"][0]
    assert PASSAGE not in model.prompts[-1]


def test_a_caller_below_the_minor_is_not_sent_the_reference(
    api: TestClient, vault: Path
) -> None:
    """Its vendored schema is closed, so an unknown key would fail the answer."""
    response = _reflect(api, vault, minor=_BEFORE)

    assert response.status_code == _OK, response.text
    assert set(response.json()["notes"][0]) == {"quote", "kind", "note"}


@pytest.mark.parametrize(
    ("minor", "body"),
    [
        (_BEFORE, {"journal_external_id": ENTRY_ID}),
        (PAST_NOTES_SINCE_MINOR, {"journal_external_id": " "}),
        (PAST_NOTES_SINCE_MINOR, {"journal_external_id": "a\nb"}),
        (
            PAST_NOTES_SINCE_MINOR,
            {"content": None, "entry_ref": "frag-river", "journal_external_id": "e"},
        ),
    ],
)
def test_an_id_that_cannot_be_served_is_an_invalid_request(
    api: TestClient, vault: Path, model: _Model, minor: str, body: dict[str, Any]
) -> None:
    """Refused before the model, never quietly ignored."""
    response = _reflect(api, vault, minor=minor, **body)

    assert response.status_code == _INVALID
    assert response.json()["code"] == "invalid_request"
    assert model.prompts == []


@pytest.mark.parametrize(
    ("minor", "expected"), [(PAST_NOTES_SINCE_MINOR, True), (_BEFORE, None)]
)
def test_a_lookup_that_could_not_run_is_said_to_those_who_can_read_it(
    api: TestClient, vault: Path, minor: str, expected: bool | None
) -> None:
    """With no index yet the reflection still answers, and says what is missing."""
    index = vault / "00-Creek-Meta" / "index.sqlite3"
    index.unlink(missing_ok=True)
    response = api.post(
        REFLECTIONS_PATH,
        json={"content": ENTRY},
        headers=headers(ceiling="personal", minor=minor),
    )

    assert response.status_code == _OK, response.text
    assert response.json().get("past_notes_unavailable") is expected


def test_the_wire_names_every_relation_the_lookup_can() -> None:
    """A relation the wire cannot name would fail a whole reflection."""
    assert {r.value for r in PastNoteRelation} == {r.value for r in Relation}


def test_index_upkeep_starts_only_once_the_reflection_is_answered(
    vault: Path, model: _Model
) -> None:
    """The person's own reflection is never slowed by the upkeep it asked for."""
    order: list[str] = []
    model.meanwhile = lambda: order.append("asked the model")
    app = build_app(vault_path=vault, reflect_llm_factory=lambda: model)
    app.state.index_warmer = IndexWarmer(run=lambda _work: order.append("upkeep"))

    with TestClient(app) as http:
        assert _reflect(http, vault).status_code == _OK

    assert order == ["asked the model", "asked the model", "upkeep"]
