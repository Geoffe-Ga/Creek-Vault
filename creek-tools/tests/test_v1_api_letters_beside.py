"""``POST /v1/letters`` reads a page beside past notes and the course (0.67).

How past notes are found is pinned in :mod:`tests.test_past_notes`. This is what
a letter does with them: what reaches the writer, what the caller is told, and
who gets none of it (#2530, #2531). Every page here is made up.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest
from starlette.testclient import TestClient

from creek._fslock import VaultLockTimeoutError
from creek.classify.llm.pool_boundary import (
    POOL_PROMPT_CHARS_PER_TOKEN,
    POOL_PROMPT_TOKEN_CAP,
)
from creek.classify.llm.providers import (
    ProviderRateLimitError,
    RequestKeyRejectedError,
)
from creek.models import Frequency, Phase, PrivacyTier
from creek.purge.engine import PurgeEngine
from creek.purge.letters import LETTER_RELDIR
from creek.reply_voice import ReplyStyle, ReplyVoice
from creek.vault.index import open_index
from creek.vault.past_notes import Position
from creek.voice_drafts import (
    VoiceDraftDocument,
    create_voice_draft_if_absent,
    newest_voice_drafts,
    read_voice_draft,
)
from creek_mcp.api.models import LETTER_BESIDE_SINCE_MINOR
from creek_mcp.index_warmer import IndexWarmer
from creek_mcp.tools import letter
from creek_mcp.tools.letter import EARLIER_LETTERS
from creek_mcp.tools.letter_prompt import (
    CAREFUL_LETTER,
    CourseNote,
    LetterBeside,
    LetterSource,
    build_letter_prompt,
    fitted,
)
from tests.test_past_notes import _find, _write
from tests.v1_api_support import build_app, headers, seed_vault

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

_OK: Final[int] = 200
_INVALID: Final[int] = 422
_UNAVAILABLE: Final[int] = 503
_BEFORE: Final[str] = "0.66"

ENTRY: Final[str] = "I said yes to three more things today and I am so tired."
PASSAGE: Final[str] = "I went quiet for a week. The world kept its shape without me."
LETTER: Final[str] = "We were here once before, by the river."

PIECES: Final[list[dict[str, str]]] = [
    {"frequency": "F3", "phase": "rising", "title": "Here", "text": "zz-here"},
    {"frequency": "F3", "title": "Any phase", "text": "zz-any-phase"},
    {"frequency": "F3", "phase": "peaking", "title": "Later", "text": "zz-later"},
    {"frequency": "F7", "phase": "rising", "title": "Other", "text": "zz-other"},
]


class _Model:
    """Places a page at F3, rising, toxic, and writes one letter."""

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.placing: list[str] = []
        self.letters: list[str] = []
        self.place: dict[str, str] = {
            "frequency": "F3",
            "phase": "rising",
            "dosage": "toxic",
        }
        self.placing_error: Exception | None = None
        self.meanwhile: Callable[[], object] = lambda: None

    def __call__(self, _tier: PrivacyTier, *, max_tokens: int) -> Callable[[str], str]:
        """Return the model, whatever the tier."""
        del max_tokens
        return self._answer

    def _answer(self, prompt: str) -> str:
        """Record *prompt* and answer the question it asks."""
        if "<note>" not in prompt:
            self.placing.append(prompt)
            if self.placing_error is not None:
                raise self.placing_error
            return json.dumps(self.place)
        self.letters.append(prompt)
        self.meanwhile()
        return LETTER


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
    app = build_app(vault_path=vault, letter_llm_factory=lambda: model)
    app.state.index_warmer = IndexWarmer(run=lambda _work: None)
    with TestClient(app) as http:
        yield http


def _ask(
    api: TestClient,
    vault: Path,
    *,
    external_id: str = "letter-1",
    minor: str = LETTER_BESIDE_SINCE_MINOR,
    **body: Any,
) -> Any:
    """POST one letter request over an index that is ready."""
    with open_index(vault) as index:
        index.refresh()
    note = {"kind": "pattern", "anchor_text": "so tired", "note": "You said yes."}
    return api.post(
        f"/v1/letters/{external_id}",
        json={"content": ENTRY, "note": note, "tier": "personal", **body},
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
    (path,) = (
        page
        for page in (vault / "01-Fragments").rglob("*.md")
        if frontmatter.load(page).metadata.get("id") == saved.json()["fragment_id"]
    )
    post = frontmatter.load(path)
    post.metadata["frequency"] = {"primary": "F3", "secondary": []}
    post.metadata["wavelength"] = {"phase": "rising", "dosage": "toxic"}
    path.write_text(frontmatter.dumps(post), encoding="utf-8")
    return path


def _drafts(vault: Path) -> list[Path]:
    """Return the letters the vault holds."""
    return sorted((vault / "11-Other-Authors" / "ai-as-user").glob("*.md"))


# --------------------------------------------------------------------------- #
# What reaches the writer, and what the caller is told
# --------------------------------------------------------------------------- #


def test_a_letter_teaches_the_place_with_a_past_note_and_the_course_about_it(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """One short call places the page; the letter gets what is about that place."""
    response = _ask(api, vault, course=PIECES)

    assert response.status_code == _OK, response.text
    assert len(model.placing) == 1
    (prompt,) = model.letters
    assert "Red" in prompt[prompt.index("<place>") : prompt.index("</place>")]
    assert PASSAGE in prompt[prompt.index("<past>") : prompt.index("</past>")]
    course = prompt[prompt.index("<course>") : prompt.index("</course>")]
    assert "zz-here" in course
    assert "zz-any-phase" in course
    assert "zz-later" not in prompt
    assert "zz-other" not in prompt


def test_the_caller_is_told_every_past_note_the_letter_was_shown(
    api: TestClient, vault: Path
) -> None:
    """Its own page by its own id, and the same list on a repeat."""
    _save_page(api, vault, "page-41", "I carried the whole table home by myself.")

    first = _ask(api, vault).json()
    again = _ask(api, vault).json()

    by_fragment = {note["fragment_id"]: note for note in first["past_notes"]}
    assert by_fragment["frag-river"]["external_id"] is None
    assert "page-41" in {note["external_id"] for note in first["past_notes"]}
    assert again["action"] == "unchanged"
    assert again["past_notes"] == first["past_notes"]


def test_the_entrys_saved_labels_place_it_and_it_is_not_its_own_past(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """With the entry's own id, no call is spent on placing it."""
    _save_page(api, vault, "page-77", ENTRY)

    answer = _ask(api, vault, journal_external_id="page-77").json()

    assert model.placing == []
    assert [note["fragment_id"] for note in answer["past_notes"]] == ["frag-river"]


def test_a_place_is_taught_even_when_the_vault_holds_no_past_writing(
    tmp_path: Path, model: _Model
) -> None:
    """The first letter a writer ever gets can still say where they stand."""
    vault = seed_vault(tmp_path / "empty")
    app = build_app(vault_path=vault, letter_llm_factory=lambda: model)
    with TestClient(app) as api:
        response = _ask(api, vault, course=PIECES)

    assert "past_notes" not in response.json()
    (prompt,) = model.letters
    assert "<place>" in prompt
    assert "<past>" not in prompt
    assert "Remember with them" not in prompt


def test_a_page_nobody_can_place_is_written_to_without_a_place(
    tmp_path: Path, model: _Model
) -> None:
    """No rule stands in for the model's answer: the letter says nothing of it."""
    vault = seed_vault(tmp_path / "empty")
    model.place = {"frequency": "unclassified", "phase": "unclassified"}
    app = build_app(vault_path=vault, letter_llm_factory=lambda: model)
    with TestClient(app) as api:
        assert _ask(api, vault, course=PIECES).status_code == _OK

    (prompt,) = model.letters
    assert "<place>" not in prompt
    assert "<course>" not in prompt
    assert "teach them where they are writing from" not in prompt


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ProviderRateLimitError("capped"), 429),
        (RequestKeyRejectedError("refused"), 424),
        (RuntimeError("down"), _OK),
    ],
)
def test_a_placing_call_that_fails(
    api: TestClient, vault: Path, model: _Model, error: Exception, status: int
) -> None:
    """A cap or a refused key ends the request; an outage costs only the place."""
    model.placing_error = error

    response = _ask(api, vault)

    assert response.status_code == status, response.text
    assert len(model.letters) == int(status == _OK)


def test_the_newest_letters_are_shown_so_that_this_one_is_new(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """Up to :data:`EARLIER_LETTERS`, and none before there is one."""
    for number in range(EARLIER_LETTERS + 2):
        _ask(api, vault, external_id=f"letter-{number}")

    shown = [prompt.count(LETTER) for prompt in model.letters]
    assert shown == [0, 1, EARLIER_LETTERS, EARLIER_LETTERS]


# --------------------------------------------------------------------------- #
# Care comes first
# --------------------------------------------------------------------------- #


def test_a_page_the_caller_flagged_gets_a_careful_letter_and_nothing_else(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """No place, no course, no past note, no lesson, and no call to place it."""
    response = _ask(api, vault, course=PIECES, care=True)

    assert response.status_code == _OK, response.text
    assert "past_notes" not in response.json()
    assert model.placing == []
    (prompt,) = model.letters
    assert CAREFUL_LETTER in prompt
    for taught in ("<place>", "<course>", "<past>", "<earlier_letters>", "teach them"):
        assert taught not in prompt


def test_the_vaults_own_care_guard_still_runs(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """A caller's flag adds care; leaving it out takes none away."""
    response = _ask(api, vault, content="I am going to kill myself tonight.")

    assert response.json()["status"] != "ok"
    assert model.placing == model.letters == []


# --------------------------------------------------------------------------- #
# A past note that goes
# --------------------------------------------------------------------------- #


def test_a_letter_goes_with_a_past_note_it_was_shown(
    api: TestClient, vault: Path
) -> None:
    """Erasing the note erases the letter, counted as the fragment it is."""
    assert _ask(api, vault).status_code == _OK
    (draft,) = _drafts(vault)

    preview = PurgeEngine(vault, dry_run=True).purge_fragment("frag-river")
    applied = PurgeEngine(vault).purge_fragment("frag-river")

    assert _drafts(vault) == []
    assert str(draft) in applied.deleted_files
    assert applied.fragments_affected == 2
    for counted in ("fragments_affected", "affected_fragment_ids", "deleted_files"):
        assert getattr(preview, counted) == getattr(applied, counted)


def test_a_letter_goes_with_a_past_note_erased_among_many(
    api: TestClient, vault: Path
) -> None:
    """The scoped purges reach it too."""
    _write(vault, "hill", body="I climbed until the noise stopped.", day=5)
    assert _ask(api, vault).status_code == _OK

    PurgeEngine(vault).purge_source("journal")

    assert _drafts(vault) == []


def test_a_letter_that_was_not_shown_the_note_stays(
    api: TestClient, vault: Path
) -> None:
    """Only the letters that could speak of it go."""
    _write(vault, "far", body="Nothing alike.", frequency="F8", phase="restoration")
    assert _ask(api, vault).status_code == _OK

    PurgeEngine(vault).purge_fragment("frag-far")

    assert len(_drafts(vault)) == 1


@pytest.mark.parametrize(
    "header",
    [
        {"saved_from": {"contributing_fragments": ["frag-river"]}},
        {"voice_draft": {"external_id": "x"}},
        {"voice_draft": {}, "saved_from": {"contributing_fragments": "frag-river"}},
    ],
    ids=["the-owners-own-keeping", "says-nothing", "damaged"],
)
def test_only_a_letter_that_lists_the_note_goes(
    vault: Path, header: dict[str, Any]
) -> None:
    """A page the owner filed beside the letters, or one that says less, stays."""
    folder = vault / LETTER_RELDIR
    folder.mkdir(parents=True, exist_ok=True)
    page = folder / "kept.md"
    page.write_text(
        frontmatter.dumps(frontmatter.Post("About frag-river.", id="kept", **header)),
        encoding="utf-8",
    )

    PurgeEngine(vault).purge_fragment("frag-river")

    assert page.exists()


def test_the_purge_looks_where_letters_are_written(vault: Path) -> None:
    """The purge names the folder itself, since it must not import the writer."""
    assert _hold(vault, "one", PrivacyTier.PERSONAL).parent == vault / LETTER_RELDIR


def test_a_note_erased_while_the_letter_was_written_stops_the_letter(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """Nothing is stored or returned; asking again writes another."""
    model.meanwhile = lambda: PurgeEngine(vault).purge_fragment("frag-river")

    refused = _ask(api, vault)

    assert refused.status_code == _UNAVAILABLE
    assert LETTER not in refused.text
    assert _drafts(vault) == []
    model.meanwhile = lambda: None
    assert _ask(api, vault).json()["action"] == "created"


def test_a_letter_that_cannot_be_taken_back_is_refused_all_the_same(
    api: TestClient, vault: Path, model: _Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller never receives it, and its own delete finishes the work."""

    def _held_elsewhere(**_kwargs: object) -> None:
        raise VaultLockTimeoutError

    monkeypatch.setattr(letter, "delete_voice_draft", _held_elsewhere)
    model.meanwhile = lambda: PurgeEngine(vault).purge_fragment("frag-river")

    refused = _ask(api, vault)

    assert refused.status_code == _UNAVAILABLE
    assert LETTER not in refused.text


# --------------------------------------------------------------------------- #
# Callers that cannot be told
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "field", [{"course": PIECES}, {"journal_external_id": "page-1"}, {"care": True}]
)
def test_an_older_caller_that_sends_a_new_field_is_refused(
    api: TestClient, vault: Path, model: _Model, field: dict[str, Any]
) -> None:
    """Its contract never published the field, so it is not quietly ignored."""
    assert _ask(api, vault, minor=_BEFORE, **field).status_code == _INVALID
    assert model.placing == model.letters == []


def test_an_older_caller_is_shown_no_past_note_and_costs_one_call(
    api: TestClient, vault: Path, model: _Model
) -> None:
    """It could not be told, so it could not delete the letter with the note."""
    response = _ask(api, vault, minor=_BEFORE)

    assert response.status_code == _OK, response.text
    assert "past_notes" not in response.json()
    assert model.placing == []
    assert PASSAGE not in model.letters[0]


@pytest.mark.parametrize(
    "body",
    [
        {"course": []},
        {"course": [{**PIECES[0], "frequency": "F11"}]},
        {"course": [{**PIECES[0], "phase": "soon"}]},
        {"course": [{**PIECES[0], "text": "x" * 1_201}]},
        {"course": PIECES * 21},
        {"journal_external_id": ""},
    ],
)
def test_a_malformed_new_field_is_invalid(
    api: TestClient, vault: Path, body: dict[str, Any]
) -> None:
    """Off the map, too long, too many, or an id no page could have."""
    assert _ask(api, vault, **body).status_code == _INVALID


# --------------------------------------------------------------------------- #
# The prompt
# --------------------------------------------------------------------------- #


def _source(**given: Any) -> LetterSource:
    """Return one letter source."""
    return LetterSource(
        content=ENTRY,
        note="You said yes.",
        anchor_text="so tired",
        kind="pattern",
        tier=PrivacyTier.PERSONAL,
        title=None,
        **given,
    )


def test_a_course_piece_is_used_only_where_it_belongs() -> None:
    """At its Frequency, and at its Phase or every Phase."""
    here, anywhere, elsewhere = (CourseNote(name, name) for name in "abc")
    source = _source(
        course=(
            (Frequency.F3, Phase.RISING, here),
            (Frequency.F3, None, anywhere),
            (Frequency.F4, None, elsewhere),
        )
    )

    assert source.course_at(Position("F3", "rising")) == (here, anywhere)
    assert source.course_at(Position("F3", "peaking")) == (anywhere,)
    assert source.course_at(Position()) == ()


@pytest.mark.parametrize(
    ("dosage", "said"),
    [
        ("medicine", "They are in the medicine."),
        ("toxic", "They are in the overdose."),
        ("ambiguous", "the page has to say"),
    ],
)
def test_the_place_names_both_doses_and_the_one_they_are_in(
    dosage: str, said: str
) -> None:
    """An unsure dosage is left for the page to say."""
    prompt = build_letter_prompt(
        _source(), LetterBeside(position=Position("F3", "bottoming_out", dosage))
    )

    place = prompt[prompt.index("<place>") : prompt.index("</place>")]
    assert "Phase: bottoming out." in place
    assert "Medicine: " in place
    assert "Overdose: " in place
    assert said in place


def test_a_place_with_no_doses_is_named_without_them() -> None:
    """Clear Light holds every Mode, so its place has no medicine or overdose."""
    prompt = build_letter_prompt(
        _source(), LetterBeside(position=Position("F10", "peaking", "medicine"))
    )

    place = prompt[prompt.index("<place>") : prompt.index("</place>")]
    assert "Phase: peaking." in place
    assert "Medicine: " not in place


def _beside(vault: Path) -> LetterBeside:
    """Return a letter read beside one of everything."""
    _write(vault, "river", body=PASSAGE)
    return LetterBeside(
        position=Position("F3", "rising", "toxic"),
        past=tuple(_find(vault)),
        earlier=("zz-newer", "zz-older"),
        course=(CourseNote("Here", "zz-here"),),
        style=ReplyStyle(ReplyVoice.OWNER, ("zz-style",)),
    )


def test_what_a_letter_misses_least_is_given_up_first(tmp_path: Path) -> None:
    """Earlier letters, then past notes, then the course, then the style."""
    beside = _beside(seed_vault(tmp_path / "vault"))
    cap = POOL_PROMPT_TOKEN_CAP * POOL_PROMPT_CHARS_PER_TOKEN
    pieces = ("zz-older", "zz-newer", PASSAGE, "zz-here", "zz-style")
    empty = len(build_letter_prompt(_source(), beside)) - len(ENTRY)
    survivors = []
    for over in range(0, empty, 5):
        source = _source()
        padding = max(0, cap - empty + over - len(ENTRY))
        long = LetterSource(
            content=ENTRY + "x" * padding,
            note=source.note,
            anchor_text=source.anchor_text,
            kind=source.kind,
            tier=source.tier,
            title=None,
        )
        prompt = build_letter_prompt(long, fitted(long, beside, capped=True))
        kept = tuple(piece for piece in pieces if piece in prompt)
        if not survivors or survivors[-1] != kept:
            survivors.append(kept)

    assert survivors == [pieces[given_up:] for given_up in range(len(survivors))]
    assert survivors[-1] == ()


def test_a_letter_the_writers_own_key_pays_for_is_never_trimmed(
    tmp_path: Path,
) -> None:
    """The cap is the shared pool's, and this call never reaches it."""
    beside = _beside(seed_vault(tmp_path / "vault"))
    source = _source(careful=False)

    assert fitted(source, beside, capped=False) is beside


# --------------------------------------------------------------------------- #
# The letters a vault already holds
# --------------------------------------------------------------------------- #


def _hold(vault: Path, external_id: str, tier: PrivacyTier) -> Path:
    """Store one letter and return its file."""
    stored = create_voice_draft_if_absent(
        vault_path=vault,
        external_id=external_id,
        document=VoiceDraftDocument(content=external_id, title=None, tier=tier),
        existing_is_admitted=lambda _tier: True,
    )
    return stored.record.path


def test_the_newest_drafts_pass_over_what_may_not_be_read(vault: Path) -> None:
    """One above the caller's level, a broken file and a link are left out."""
    for name in ("one", "two"):
        _hold(vault, name, PrivacyTier.PERSONAL)
    _hold(vault, "closed", PrivacyTier.INTIMATE)
    folder = _drafts(vault)[0].parent
    (folder / "broken.md").write_text("---\nid: [\n---\n", encoding="utf-8")
    (folder / "plain.md").write_text("No header.", encoding="utf-8")
    (folder / "link.md").symlink_to(_drafts(vault)[0])

    found = newest_voice_drafts(
        vault, admits=lambda tier: tier is not PrivacyTier.INTIMATE, limit=5
    )

    assert {draft.external_id for draft in found} == {"one", "two"}


def test_a_vault_with_no_drafts_folder_has_none(tmp_path: Path) -> None:
    """Asking is not an error."""
    assert newest_voice_drafts(tmp_path, admits=lambda _tier: True, limit=2) == ()


def test_a_damaged_list_of_past_notes_reads_as_the_rows_that_hold(
    vault: Path,
) -> None:
    """A row without an id names nothing, and is left out."""
    path = _hold(vault, "one", PrivacyTier.PERSONAL)
    post = frontmatter.load(path)
    post.metadata["voice_draft"]["past_notes"] = [
        {"fragment_id": "frag-a", "origin": 7},
        {"origin": "x"},
        "frag-b",
    ]
    path.write_text(frontmatter.dumps(post), encoding="utf-8")

    record = read_voice_draft(vault_path=vault, external_id="one")

    assert record is not None
    assert [tuple(note) for note in record.past_notes] == [("frag-a", None)]


def test_a_vault_without_background_upkeep_still_writes(
    vault: Path, model: _Model
) -> None:
    """A server that keeps no index warm answers all the same."""
    app = build_app(vault_path=vault, letter_llm_factory=lambda: model)
    app.state.index_warmer = None
    with TestClient(app) as http:
        assert _ask(http, vault).status_code == _OK
