"""The four things an owner does with a vault, each from ``creek init`` on (#1029).

* **First run**: import notes, classify them, link them.
* **Write**: author and draft from what the vault holds.
* **Maintain**: scan for lost and abandoned notes, and write the reports.
* **Withdraw**: erase notes, then read every byte left for their words.

Every step is a real ``creek`` command, and every assertion reads the vault it
left. The other lanes prove single stages; these prove the hand-over between
them, so a stage that quietly does nothing fails the journey that needs it.

**Hermetic.** Only what leaves the process is replaced: the model behind each
provider, the embedding weights and the OCR program. Prompts, parsers, privacy
gates and page writers are production code.

**No clock.** Every note is dated years back, so an age only ever grows further
past a threshold. File names that carry today's date are never asserted on.

**Not here.** ``10-Liminal/Unnamed`` (#2369), and what only ``/v1`` writes: staged
uploads (``tests/test_staged_upload_purge.py``) and letters
(``tests/test_v1_api_letters_beside.py``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

import creek.ingest.images as images_module
from creek.classify.llm.completion import Completion
from creek.cli import app
from creek.link import embeddings as embeddings_module
from creek.purge.audit import PurgeAuditLog
from creek.vault.links import extract_wikilinks
from tests.canned_model import (
    CannedNamer,
    CannedProvider,
    install_canned_namer,
    install_canned_provider,
)
from tests.e2e.ontology_corpus import FixedOcrEngine, TopicEncoder, png
from tests.generate.voice_model import EMPTY_EXTRACTION

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

pytestmark = [pytest.mark.e2e]

_TOPIC_NOTES: Final[int] = 5
"""Notes on the topic: ``eddy_min_fragments`` is 5, so just enough for an eddy."""

_TITLE_WORD: Final[str] = "Quillbright"
"""A made-up word that only the withdrawn notes' titles (and file names) hold."""

_BODY_WORD: Final[str] = "Mirrowfen"
"""A made-up word that only the withdrawn notes' bodies hold."""

_MODEL_WORD: Final[str] = "Tanglewick"
"""A made-up word the model puts in every sentence it writes about those notes."""

_PRIVATE_WORDS: Final[tuple[str, ...]] = (_TITLE_WORD, _BODY_WORD, _MODEL_WORD)
"""What a purge has to take off the disk.

Single words, so a line wrap or a slug cannot split one and hide it.
"""

_DRAFT_TEXT: Final[str] = "The plan has flow, and it holds because it moves."
"""What the model answers when it is asked to write."""

_SPARE_TITLE: Final[str] = "Shopping list"
"""The one note no other note is like."""

_VOICE: Final[str] = "voice:\n  voice_register: analytical\n  confidence: settled\n"
_HABIT: Final[str] = "praxis:\n  potential: explicit\n  type: habit\n"


def _private(*texts: str) -> bool:
    """Return whether any of *texts* came from a withdrawn note."""
    return any(word in text for text in texts for word in _PRIVATE_WORDS)


def _says_yes(*notes: str) -> str | None:
    """Judge yes, in the model's own words, when a private note is among *notes*."""
    return f"It turns on the {_MODEL_WORD}." if _private(*notes) else None


def _quote_private_sentence(notes: list[str]) -> dict[str, Any]:
    """Name one metaphor, quoting a private note where the batch holds one."""
    number, note = next(
        ((i, n) for i, n in enumerate(notes, start=1) if _private(n)), (1, notes[0])
    )
    quote = {"note": number, "sentence": f"{note.split('.')[0].strip()}."}
    family = {"domain": "water", "expressions": ["current"], "quotes": [quote]}
    return {**EMPTY_EXTRACTION, "metaphor_families": [family]}


class _Model(CannedProvider):
    """The one provider behind classification, compost and writing."""

    def complete(self, prompt: str, **kwargs: object) -> Completion:
        """Answer by what the prompt asks for.

        Args:
            prompt: The real prompt.
            **kwargs: Provider options, unread.

        Returns:
            Verdict YAML for a classification, a "given up" verdict for the
            compost check, one claim and one contradiction about the note for
            a compile, and :data:`_DRAFT_TEXT` for everything else.
        """
        if "Fragment title: " in prompt:
            return super().complete(prompt, **kwargs)
        self.prompts.append(prompt)
        if "going_back" in prompt:
            about = _MODEL_WORD if _private(prompt) else "plan"
            return Completion(
                text=f'{{"plan": "the {about}", "happened": "the {about} stopped", '
                '"finished": "no", "going_back": "no", "dropped": "yes"}'
            )
        if "You are compiling" in prompt:
            about = _MODEL_WORD if _private(prompt) else "plan"
            cited = {"fragment_ids": re.findall(r"- id: (\S+)", prompt)}
            claim = {"id": "c1", "text": f"It is a {about}.", **cited}
            paradox = {"description": f"The {about} is and is not.", **cited}
            return Completion(
                text=json.dumps({"claims": [claim], "paradoxes": [paradox]})
            )
        return Completion(text=_DRAFT_TEXT)


@dataclass(frozen=True)
class _Owner:
    """An owner's vault, the folder they import from, and their models.

    Attributes:
        vault: The vault ``creek init`` made.
        source: The folder outside it that holds their own notes.
        scaffold: Every folder ``creek init`` made, relative to the vault.
        model: Answers classification, compost and writing prompts.
        namer: Names clusters, and judges voice, decisions and paradoxes.
    """

    vault: Path
    source: Path
    scaffold: frozenset[str]
    model: _Model
    namer: CannedNamer

    def creek(self, *args: str) -> str:
        """Run one command against the vault, require success, return its output."""
        result = CliRunner().invoke(app, [*args, "--vault", str(self.vault)])
        assert result.exit_code == 0, f"creek {args}: {result.output}{result.exception}"
        return result.output

    def write(self, name: str, title: str, day: str, body: str) -> None:
        """Put one dated markdown note in the import folder, at the path *name*."""
        text = f"---\ndate: {day}\n---\n# {title}\n\n{body}\n"
        page = self.source / name
        page.parent.mkdir(exist_ok=True)
        page.write_text(text, encoding="utf-8")

    def write_topic(self) -> None:
        """Write the plain notes on the topic, and one note about nothing else."""
        for index in range(_TOPIC_NOTES):
            self.write(
                f"session-{index}.md",
                f"Strategy session {index}",
                f"2022-02-{22 + index}",
                "The plan has flow, like a current in a stream. It is growing.",
            )
        self.write("list.md", _SPARE_TITLE, "2020-03-01", "Eggs, bread, milk.")

    def fill(self, *ingest: str) -> None:
        """Import the folder, classify every note and link them."""
        self.creek(
            *("ingest", "--type", "markdown", "--input", str(self.source), "--yes"),
            *ingest,
        )
        self.creek("classify")
        self.creek("link", "--method", "eddies")
        self.creek("link", "--method", "threads")

    def notes(self, folder: str) -> dict[Path, dict[str, Any]]:
        """Return the front matter of each note below *folder*, by path.

        Requires each to sit in a folder ``creek init`` made: every writer
        makes its own folder when it is missing, so one that files somewhere
        unknown would otherwise go unseen (#1025).
        """
        pages = sorted((self.vault / folder).rglob("*.md"))
        strays = [p for p in pages if self._home(p) not in self.scaffold]
        assert not strays, f"written outside the scaffold: {strays}"
        return {page: dict(frontmatter.load(str(page)).metadata) for page in pages}

    def _home(self, page: Path) -> str:
        """Return the vault-relative folder *page* sits in."""
        return page.parent.relative_to(self.vault).as_posix()

    def only_note(self, folder: str) -> tuple[Path, dict[str, Any]]:
        """Return the one note *folder* holds, and require that there is one."""
        notes = self.notes(folder)
        assert len(notes) == 1, f"{folder} holds {len(notes)} notes: {list(notes)}"
        return next(iter(notes.items()))

    def note_ids(self) -> dict[str, str]:
        """Return each imported note's id by title."""
        return {m["title"]: m["id"] for m in self.notes("01-Fragments").values()}


@pytest.fixture
def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Owner:
    """Run ``creek init`` for a new owner whose models answer from this file."""
    model = _Model(
        {f"{_TITLE_WORD} strategy": f"{_VOICE}{_HABIT}"}, default_section=_VOICE
    )
    install_canned_provider(monkeypatch, model)
    for seam in ("creek.classify.llm", "creek.author.client"):
        monkeypatch.setattr(f"{seam}.build_provider", lambda _cfg: model)
    namer = install_canned_namer(monkeypatch)
    namer.voice.decide = _says_yes
    namer.voice.contradict = _says_yes
    namer.voice.coincide = _says_yes
    namer.voice.extract = _quote_private_sentence
    monkeypatch.setattr(
        embeddings_module, "_load_sentence_transformer", lambda *_a: TopicEncoder()
    )
    monkeypatch.setitem(images_module.OCR_ENGINES, "pytesseract", FixedOcrEngine)

    vault, source = tmp_path / "vault", tmp_path / "source"
    source.mkdir()
    made = CliRunner().invoke(app, ["init", "--vault", str(vault)])
    assert made.exit_code == 0, made.output
    folders = {p.relative_to(vault).as_posix() for p in vault.rglob("*") if p.is_dir()}
    return _Owner(vault, source, frozenset(folders), model, namer)


def _embedded_ids(vault: Path) -> set[str]:
    """Return the id of every note with a vector in the embedding cache."""
    table = pq.read_table(vault / "00-Creek-Meta" / "embeddings.parquet")
    return set(table.column("fragment_id").to_pylist())


def _targets(links: Iterable[str]) -> set[str]:
    """Return the page names a list of front matter wiki-links points at."""
    return {target for link in links for target in extract_wikilinks(link)}


_ERASED: Final[tuple[str, ...]] = (
    "01-Fragments/Notes/*.md",
    "01-Fragments/Images/*.md",
    "01-Fragments/Images/Originals/*.png",
    "01-Fragments/Notes/.id-index.jsonl",
    "00-Creek-Meta/index.sqlite3",
    "00-Creek-Meta/Processing-Log/lint-*.md",
    "00-Creek-Meta/Processing-Log/paradoxes-during-compile.jsonl",
    "00-Creek-Meta/Processing-Log/provenance.jsonl",
    "00-Creek-Meta/State/*-W*.md",
    "00-Creek-Meta/State/latest.md",
    "04-Praxis/Daily/*.md",
    "05-Wavelength/Phase-Maps/2022-W09-*.md",
    "06-Frequencies/F3.md",
    "07-Voice/analytical-profile.md",
    "07-Voice/Register-Samples/analytical/_Summary.md",
    "07-Voice/Register-Samples/analytical/frag-*.md",
    "07-Voice/Lexicon/glossary.md",
    "07-Voice/Lexicon/Metaphors/*.md",
    "08-Decisions/Active/*.md",
    "10-Liminal/Compost/*.md",
    "10-Liminal/Paradoxes/*.md",
    "10-Liminal/Synchronicities/*.md",
    "10-Liminal/Compost/intimate-stubs/*.md",
    "creek-skills/*/*.md",
)
"""Where the withdrawn words stand before the purge, and must not after it."""

_MAY_NAME_THE_ERASED: Final[tuple[str, ...]] = (
    "00-Creek-Meta/audit/*.jsonl",
    "00-Creek-Meta/Processing-Log/llm-progress.jsonl",
)
"""The logs that name an erased note by its id: what was erased, whose private
text a command read, and which notes a model classified. None holds its words."""


def _holding(vault: Path, words: Iterable[str]) -> set[Path]:
    """Return every file whose name or bytes hold one of *words*, in any case."""
    sought = [word.lower().encode() for word in words]
    held = set()
    for path in vault.rglob("*"):
        if path.is_file():
            name = path.relative_to(vault)
            seen = str(name).lower().encode() + b"\0" + path.read_bytes().lower()
            if any(word in seen for word in sought):
                held.add(name)
    return held


def _unmatched(paths: set[Path], places: Iterable[str]) -> tuple[set[Path], set[str]]:
    """Return the paths in none of *places*, and the places holding no path."""
    known = {place: {p for p in paths if p.match(place)} for place in places}
    empty = {place for place, held in known.items() if not held}
    return paths - set().union(*known.values()), empty


def test_first_run_leaves_every_note_classified_and_linked(owner: _Owner) -> None:
    """Import, classify and link; every note carries what each stage adds."""
    owner.write_topic()
    owner.fill("--tier", "personal")

    notes = owner.notes("01-Fragments")
    pages = owner.notes("03-Eddies") | owner.notes("02-Threads")
    names = {page.stem for page in pages}
    assert len(notes) == _TOPIC_NOTES + 1
    for path, meta in notes.items():
        # The tier is the owner's word, and classifying leaves it alone.
        assert meta["privacy_tier"] == "personal", path
        assert meta["frequency"]["primary"] == "F3", path
        assert meta["wavelength"]["phase"] == "rising", path
        assert meta["classification_method"] == "llm", path
        links = _targets(meta["eddies"]), _targets(meta["threads"])
        if meta["title"] == _SPARE_TITLE:
            assert links == (set(), set()), "an unrelated note was clustered"
        else:
            assert all(links), f"{path} is in no eddy or in no thread"
            assert set.union(*links) <= names, "a link names a page nobody wrote"
    assert _embedded_ids(owner.vault) == set(owner.note_ids().values())
    assert owner.namer.prompts, "no model named the eddy or the thread"


def test_write_saves_a_draft_that_names_its_sources(owner: _Owner) -> None:
    """The desk and ``creek draft`` both write from the vault's own notes."""
    owner.write_topic()
    owner.fill("--tier", "open")
    ids = owner.note_ids()
    topic_ids = {ids[f"Strategy session {i}"] for i in range(_TOPIC_NOTES)}
    asked = len(owner.model.prompts)

    authored = owner.creek("author", "--query", "strategy")
    shown = "\n".join(owner.model.prompts[asked:])
    assert _DRAFT_TEXT in authored, "the model's words never reached the owner"
    assert "The plan has flow, like a current" in shown, "the desk saw no evidence"

    owner.creek("draft", "--seed-topic", "strategy", "--seed-frequency", "F3")
    path, meta = owner.only_note("07-Voice/Drafts")
    assert frontmatter.load(str(path)).content.strip() == _DRAFT_TEXT
    assert set(meta["source_fragments"]) == topic_ids
    (eddy,) = [m for m in owner.notes("03-Eddies").values() if m["type"] == "eddy"]
    assert any(eddy["title"] in link for link in meta["eddies"])


def test_maintain_finds_lost_notes_and_files_the_reports(owner: _Owner) -> None:
    """The scans name the right notes, and each report cites real ones."""
    owner.write_topic()
    owner.write(
        "sit.md", f"{_TITLE_WORD} strategy", "2022-03-02", f"The {_BODY_WORD} moves."
    )
    owner.fill("--tier", "personal")
    ids = owner.note_ids()
    private_id = ids[f"{_TITLE_WORD} strategy"]

    orphans = owner.creek("clean", "orphans")
    assert "Orphans found: 1" in orphans
    assert _SPARE_TITLE.replace(" ", "-") in orphans

    owner.creek("compost", "scan", "--yes")
    owner.creek("report", "--type", "decisions")
    owner.creek("report", "--type", "wavelength", "--period", "2022-W08")
    owner.creek("report", "--type", "voice")

    composted = {
        m.get("original_fragment") for m in owner.notes("10-Liminal/Compost").values()
    }
    assert set(ids.values()) <= composted
    decision, meta = owner.only_note("08-Decisions/Active")
    assert (meta["status"], meta["detection_method"]) == ("sensing", "model")
    assert private_id in decision.read_text(encoding="utf-8")
    phase_map, _ = owner.only_note("05-Wavelength/Phase-Maps")
    linked = set(extract_wikilinks(phase_map.read_text(encoding="utf-8")))
    assert linked
    assert linked <= {path.stem for path in owner.notes("01-Fragments")}
    assert [p.name for p in (owner.vault / "07-Voice").glob("*-profile.md")] == [
        "analytical-profile.md"
    ]
    assert re.search(r"Broken links\D+0\b", owner.creek("clean", "report"))


def test_withdraw_leaves_no_words_anywhere(owner: _Owner) -> None:
    """Purge three notes from a full vault, then read every byte that is left.

    One note is personal, one intimate and one a picture, because each is
    copied to places the others are not.
    """
    owner.write_topic()
    # An essay, because of its folder: a synchronicity takes two kinds of source.
    owner.write(
        "essay/strategy.md", "Strategy essay", "2019-03-01", "A plan is a current."
    )
    owner.write(
        "own.md",
        f"{_TITLE_WORD} strategy",
        "2022-03-02",
        f"The {_BODY_WORD} keeps me honest when the plan is loud and the day is "
        "short. I will sit with it each morning, before the phone and before the "
        "news, until I can hear what it is asking of me.",
    )
    owner.write(
        "secret.md",
        f"{_TITLE_WORD} strategy again",
        "2022-03-09\nprivacy_tier: intimate",
        f"The {_BODY_WORD} is what I never say.",
    )
    owner.fill("--tier", "personal")
    pictures = owner.source.with_name("pictures")
    pictures.mkdir()
    (pictures / f"{_TITLE_WORD}.png").write_bytes(png())
    owner.creek("ingest", "--type", "image", "--input", str(pictures), "--yes")

    for kind in ("decisions", "paradox", "synchronicity", "voice", "lexicon"):
        owner.creek("report", "--type", kind)
    for week in ("2022-W09", "2022-W10"):
        owner.creek("report", "--type", "wavelength", "--period", week)
    owner.creek("skills", "generate", "--generate", "--include-tier", "all")
    owner.creek("draft", "--seed-topic", "strategy", "--include-tier", "all")
    owner.creek("compost", "scan", "--yes")

    withdrawn = [i for title, i in owner.note_ids().items() if _private(title)]
    assert len(withdrawn) == 3
    page = ("--target-kind", "frequency_index", "--target-id", "F3")
    personal = owner.note_ids()[f"{_TITLE_WORD} strategy"]
    owner.creek("compile", personal, *page, "--target-title", "F3")
    owner.creek("lint")
    owner.creek("state")
    assert set(withdrawn) & _embedded_ids(owner.vault)
    _, never_written = _unmatched(_holding(owner.vault, _PRIVATE_WORDS), _ERASED)
    assert not never_written, f"no stage put the words in {never_written}"
    drafts = [*(owner.vault / "07-Voice/Drafts").glob("*.md")]
    assert drafts
    assert not any(_private(draft.read_text("utf-8")) for draft in drafts)
    phase_map = owner.vault / "05-Wavelength/Phase-Maps/2022-W10-wavelength.md"
    assert "Fragments observed: 1" in phase_map.read_text("utf-8")
    assert not _private(phase_map.read_text("utf-8")), "it names an intimate note"

    for fragment_id in withdrawn:
        owner.creek("purge", "fragment", fragment_id, "--yes")

    left = _holding(owner.vault, _PRIVATE_WORDS)
    assert not left, f"the withdrawn words are still in {sorted(map(str, left))}"
    assert all(draft.is_file() for draft in drafts), "a draft is the owner's"
    assert not set(withdrawn) & _embedded_ids(owner.vault)
    named, _ = _unmatched(_holding(owner.vault, withdrawn), _MAY_NAME_THE_ERASED)
    assert not named, f"an erased note's id is still in {sorted(map(str, named))}"

    log = PurgeAuditLog(owner.vault)
    log.verify()
    entries = log.read()
    assert [e.phase for e in entries] == ["intent", "outcome"] * len(withdrawn)
    outcomes = entries[1::2]
    assert [e.criteria for e in outcomes] == [{"fragment_id": i} for i in withdrawn]
    assert [e.affected_fragments for e in outcomes] == [[i] for i in withdrawn]
    assert {e.status for e in outcomes} == {"complete"}
