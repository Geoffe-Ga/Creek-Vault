"""An erasure must reach the words other pages hold of a note (#2614).

Every page here is written by its own generator, from made-up notes, and the
assertions are on the bytes left on disk. ``tests/e2e/test_owner_journeys_e2e.py``
runs the same erasure over a vault that every command has written to.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import frontmatter
import pytest

from creek.audit.log import AuditLog
from creek.classify.privacy_filter import PrivacyTierOverride
from creek.compile.engine import PARADOX_LOG_RELPATH, compile_to_vault
from creek.generate.compost import CompostCandidate, CompostTracker
from creek.generate.decisions import DecisionCandidate, DecisionDetector
from creek.generate.drafts import Draft, DraftGenerator
from creek.generate.skills import SkillTreeGenerator
from creek.generate.state import StateReportGenerator
from creek.generate.voice import VoiceExemplarCollector
from creek.generate.wavelength import generate_phase_map
from creek.lint import LintRunner
from creek.models import (
    Confidence,
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    Phase,
    PrivacyTier,
    SourcePlatform,
    VoiceClassification,
    VoiceRegister,
    WavelengthClassification,
)
from creek.purge.derived_pages import without_the_erased
from creek.purge.engine import PurgeEngine
from creek.scaffold import scaffold_vault
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.purge.engine import PurgeResult

ERASED = "frag-2614e0"
KEPT = "frag-2614f1"
TITLE = "Quillbright [draft]"
"""The erased note's title, with brackets that a link would end at."""
KEPT_TITLE = "Harbour lights"
WORD = "Mirrowfen"
"""A made-up word that only the erased note's body holds."""
MODEL_WORD = "Tanglewick"
"""A made-up word a model writes only about the erased note."""
WORDS = ("Quillbright", WORD, MODEL_WORD)
WEEK = date(2026, 2, 9)
NOON = datetime(2026, 2, 9, 12, tzinfo=UTC)
ORIGINAL = "/exports/2614.md"
_LONG = (
    "keeps me honest when the plan is loud and the day is short, and I will sit "
    "with it each morning before the phone and before the news until I can hear "
    "what it is asking of me."
)


def _note(fragment_id: str, title: str, **changes: Any) -> Fragment:
    """Return a self-authored note both skills and voice samples would quote."""
    erased = fragment_id == ERASED
    day = WEEK if erased else WEEK + timedelta(days=70)
    when = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    fields: dict[str, Any] = {
        "source": FragmentSource(
            platform=SourcePlatform.JOURNAL if erased else SourcePlatform.MARKDOWN,
            original_file=ORIGINAL if erased else None,
        ),
        "created": when,
        "ingested": when,
        "privacy_tier": PrivacyTier.OPEN,
        "frequency": FrequencyClassification(primary=Frequency.F3),
        "voice": VoiceClassification(
            voice_register=VoiceRegister.ANALYTICAL, confidence=Confidence.CONVICTION
        ),
    }
    return Fragment(id=fragment_id, title=title, **(fields | changes))


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault with the note to erase and one to keep."""
    root = tmp_path / "vault"
    scaffold_vault(root)
    for fragment_id, title, body in (
        (ERASED, TITLE, f"The {WORD} {_LONG}"),
        (KEPT, KEPT_TITLE, f"The harbour {_LONG}"),
    ):
        path = write_fragment_file(
            vault=root, fragment=_note(fragment_id, title), body=body
        )
        path.rename(path.with_name(f"2026-02-09-{title.split()[0]}.md"))
    return root


def _holding(vault: Path) -> list[str]:
    """Return every file whose name or bytes hold the erased note's words."""
    return sorted(
        str(path.relative_to(vault))
        for path in vault.rglob("*")
        if path.is_file()
        and any(w in path.name or w.encode() in path.read_bytes() for w in WORDS)
    )


def _snapshot(vault: Path) -> dict[Path, bytes]:
    """Return every page of the vault with its bytes."""
    return {path: path.read_bytes() for path in vault.rglob("*.md")}


def _older_draft(vault: Path) -> Path:
    """Save a draft as Creek did before #2614, with its prompt in it."""
    prompt = (
        "## Activated skills\n\n### F3.SKILL.md\n---\ntitle: a skill\n---\n\n"
        f"## Source fragments\n\n### {ERASED}: {TITLE}\nprompt: the {WORD}\n\n"
        f"title: {WORD}\n\"quoted\" 'and' \u2014 \x07 {_LONG}\n---\n{WORD}\n"
    )
    draft = Draft(
        title="On harbours",
        body="My own essay.\n\nprompt: a line of mine.",
        idea_strategy="seed",
        source_fragments=(ERASED, KEPT),
        threads=(),
        eddies=(),
        skill_stack=(),
        prompt=prompt,
        generated_date=datetime(2026, 4, 20, tzinfo=UTC),
    )
    saver = DraftGenerator(llm=str, skills_root=vault, voice_core="")
    path = saver.save_draft(draft, vault)
    post = frontmatter.load(str(path))
    assert WORD not in path.read_text("utf-8"), "a new draft keeps only a hash"
    assert post.metadata.pop("prompt_sha256")
    post["prompt"] = prompt
    path.write_text(frontmatter.dumps(post), encoding="utf-8")
    assert frontmatter.load(str(path))["prompt"] == prompt
    return path


def _skills(vault: Path) -> Path:
    """Generate the skill tree and return a skill that quotes both notes."""
    SkillTreeGenerator().generate_all_skills(vault, vault / "creek-skills")
    return next((vault / "creek-skills/frequencies").glob("F3*.SKILL.md"))


def _samples(vault: Path) -> Path:
    """Save the voice samples and return the register's summary."""
    collector = VoiceExemplarCollector()
    register = VoiceRegister.ANALYTICAL.value
    notes = [_note(ERASED, TITLE), _note(KEPT, KEPT_TITLE)]
    folder = vault / "07-Voice/Register-Samples" / register
    folder.mkdir(parents=True, exist_ok=True)
    return collector._write_summary(register, notes, folder)


def _decision(vault: Path, fragment_id: str = ERASED, title: str = TITLE) -> Path:
    """Write the decision a model saw in a note."""
    word = MODEL_WORD if fragment_id == ERASED else "boat"
    return DecisionDetector().create_decision_note(
        DecisionCandidate(
            fragment_id=fragment_id,
            fragment_title=title,
            detection_method="model",
            judged_by="a model",
            reason=f"Whether to keep the {word}.",
        ),
        vault,
    )


def _compost(vault: Path, kind: str, *notes: tuple[str, str], **fields: Any) -> Path:
    """Write a compost note about one note, or about a thread of several."""
    about = notes[0] if kind == "fragment" else (f"{kind}-1", f"A quiet {kind}")
    candidate = CompostCandidate(
        source_type=kind,
        source_id=about[0],
        title=about[1],
        reason=f"The {MODEL_WORD} stopped" if about[0] == ERASED else "Dormant",
        fragment_ids=[note for note, _title in notes],
        energy_fragment_ids=[note for note, _title in notes],
        energy_excerpts=[title for _note_id, title in notes],
        **fields,
    )
    tracker = CompostTracker(now=datetime(2026, 9, 1, tzinfo=UTC))
    return tracker.create_compost_note(candidate, vault)


BOTH = ((ERASED, TITLE), (KEPT, KEPT_TITLE))

_CLAIMS = [
    {
        "id": "own",
        "text": f"First {MODEL_WORD}.\n\nIts second {MODEL_WORD}.",
        "fragment_ids": [ERASED],
    },
    {"id": "other", "text": "The lights stay on.", "fragment_ids": [KEPT]},
    {
        "id": "both",
        "text": f"A {MODEL_WORD} by the sea.",
        "fragment_ids": [KEPT, ERASED],
    },
]


def _compiled(
    vault: Path, claims: list[dict[str, Any]] = _CLAIMS, target: str = "F3"
) -> Path:
    """Compile a page, and log one contradiction in each note."""
    paradoxes = [
        {"description": f"A {MODEL_WORD} that isn't", "fragment_ids": [KEPT, ERASED]},
        {"description": "Lights in the dark", "fragment_ids": [KEPT]},
    ]
    answer = json.dumps({"claims": claims, "paradoxes": paradoxes})
    return compile_to_vault(
        fragment_ids=[ERASED, KEPT],
        vault_path=vault,
        target_kind="frequency_index",
        target_id=target,
        target_title="Agency",
        llm_factory=lambda _tier: lambda _prompt: answer,
    )


def _older_phase_map(vault: Path) -> Path:
    """Write a phase map as Creek did before #2615, naming an intimate note."""
    page = vault / "05-Wavelength/Phase-Maps/2026-W07-wavelength.md"
    page.write_text(
        "---\ntype: wavelength_report\nperiod: weekly\n---\n"
        "## Phase Summary\n\n- Fragments observed: 3\n\n## Notable Fragments\n\n"
        "- Quillbright draft (phase: rising)\n"
        f"- [[2026-02-09-Harbour|{KEPT_TITLE}]] (phase: peaking)\n"
        f"- {KEPT} (phase: rising)\n\n## Transition Watch\n\n- No phase.\n",
        encoding="utf-8",
    )
    return page


def _reports(vault: Path) -> list[Path]:
    """Run ``creek lint`` and ``creek state`` in two different weeks."""
    written: list[Path] = []
    for day in (WEEK, WEEK + timedelta(days=100)):
        runner = LintRunner(vault, today=day)
        written.append(runner.write(runner.run()))
        written.append(StateReportGenerator(vault, today=day).write())
    return [*written, vault / "00-Creek-Meta/State/latest.md"]


def _write_every_page(vault: Path) -> None:
    """Have each generator write about the note."""
    _older_draft(vault)
    _skills(vault)
    _samples(vault)
    decision = _decision(vault)
    _compost(vault, "fragment", *BOTH[:1])
    _compost(vault, "thread", *BOTH)
    _compost(vault, "project", *BOTH[:1])
    CompostTracker().generate_compost_report(vault)
    _compiled(vault)
    _older_phase_map(vault)
    (vault / "09-Reference" / "mine.md").write_text(
        f"See [[{decision.stem}|this]] and [that]({decision.name}).\n", encoding="utf-8"
    )
    _reports(vault)


SCOPES: dict[str, Callable[[PurgeEngine], PurgeResult]] = {
    "fragment": lambda engine: engine.purge_fragment(ERASED),
    "source": lambda engine: engine.purge_source("journal"),
    "source-path": lambda engine: engine.purge_source_path(ORIGINAL),
    "daterange": lambda engine: engine.purge_daterange(WEEK, WEEK),
}
"""Every purge of less than the whole vault."""


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("notes", [1, 3])
def test_no_page_keeps_the_words_and_a_dry_run_says_the_same(
    vault: Path, scope: str, notes: int
) -> None:
    """Whether the note goes alone or with others of its kind."""
    for number in range(1, notes):
        fragment_id = f"frag-2614a{number}"
        sibling = _note(ERASED, f"Sibling {number}").model_copy(
            update={"id": fragment_id}
        )
        write_fragment_file(vault=vault, fragment=sibling, body="x")
        _decision(vault, fragment_id, f"Sibling {number}")
    _write_every_page(vault)
    before = _snapshot(vault)
    assert len(_holding(vault)) > 10

    preview = SCOPES[scope](PurgeEngine(vault, dry_run=True))
    assert _snapshot(vault) == before
    applied = SCOPES[scope](PurgeEngine(vault))

    assert _holding(vault) == []
    assert preview.model_dump(exclude={"dry_run"}) == applied.model_dump(
        exclude={"dry_run"}
    )
    assert applied.outcome_status == "complete"
    gone = {str(path) for path in before if not path.exists()}
    assert gone == set(applied.deleted_files)
    assert len(applied.deleted_files) == len(gone)


def test_a_draft_loses_its_prompt_and_nothing_else(vault: Path) -> None:
    """It may be the owner's own work by now."""
    path = _older_draft(vault)
    before = frontmatter.load(str(path))

    PurgeEngine(vault).purge_fragment(ERASED)

    after = frontmatter.load(str(path))
    assert after.content == before.content
    expected = before.metadata | {"source_fragments": [["purged"], KEPT]}
    del expected["prompt"]
    assert after.metadata == expected


def test_a_draft_of_the_owners_own_keeps_every_key(vault: Path) -> None:
    """Creek didn't write this one, so its ``prompt`` is no prompt of Creek's."""
    path = vault / "07-Voice/Drafts/mine.md"
    path.write_text("---\ntype: draft\nprompt: a question\n---\nHi.\n", "utf-8")
    before = path.read_bytes()

    PurgeEngine(vault).purge_fragment(ERASED)

    assert path.read_bytes() == before


def test_a_skill_still_quotes_the_other_note(vault: Path) -> None:
    """Only the erased note's passage goes."""
    skill = _skills(vault)
    assert WORD in skill.read_text("utf-8")

    PurgeEngine(vault).purge_fragment(ERASED)

    text = skill.read_text("utf-8")
    assert f"> **{KEPT_TITLE}** (`{KEPT}`)\n>\n> The harbour {_LONG}" in text
    assert "## Writing Instructions" in text


def test_a_summary_keeps_the_other_title(vault: Path) -> None:
    """The erased note's line keeps neither its id nor its title."""
    summary = _samples(vault)

    PurgeEngine(vault).purge_fragment(ERASED)

    lines = [line for line in summary.read_text("utf-8").split("\n") if "[[" in line]
    assert lines == ["- [[[purged]]]", f"- [[{KEPT}|{KEPT_TITLE}]]"]


def test_a_decision_of_another_note_or_of_the_owners_stays(vault: Path) -> None:
    """A page the owner wrote gets the ordinary scrub."""
    other = _decision(vault, KEPT, KEPT_TITLE)
    before = other.read_bytes()
    mine = vault / "08-Decisions/Active/mine.md"
    mine.write_text(
        f"---\ntype: decision\ntitle: Mine\n---\n## Source Fragments\n\n- {ERASED}\n",
        encoding="utf-8",
    )

    PurgeEngine(vault).purge_fragment(ERASED)

    assert other.read_bytes() == before
    assert mine.read_text("utf-8").endswith("- [purged]\n")


@pytest.mark.parametrize("kind", ["thread", "project"])
def test_a_compost_note_about_several_loses_one(vault: Path, kind: str) -> None:
    """The others keep their links and the titles quoted beneath them."""
    note = _compost(vault, kind, *BOTH)

    PurgeEngine(vault).purge_fragment(ERASED)

    post = frontmatter.load(str(note))
    assert post["fragments"] == [KEPT]
    assert post.content.count("\n- ") == 2
    assert post.content.count(f"\n> {KEPT_TITLE}") == 1
    assert "## Related Fragments" in post.content


def test_a_compost_title_that_cannot_be_told_apart_goes(vault: Path) -> None:
    """One quoted title and two notes: nothing says whose it is."""
    note = _compost(vault, "thread", *BOTH)
    text = note.read_text("utf-8").replace(f"> {KEPT_TITLE}\n", "")
    note.write_text(text, encoding="utf-8")

    PurgeEngine(vault).purge_fragment(ERASED)

    assert "Quillbright" not in note.read_text("utf-8")


def test_a_compost_note_with_no_energy_says_so_still(vault: Path) -> None:
    """The section that never named the note is left as it is."""
    candidate = CompostCandidate(
        source_type="thread",
        source_id="thread-1",
        title="A quiet thread",
        reason="Dormant",
        fragment_ids=[ERASED, KEPT],
    )
    note = CompostTracker().create_compost_note(candidate, vault)

    PurgeEngine(vault).purge_fragment(ERASED)

    assert "_No crystallised insights" in note.read_text("utf-8")


def test_a_note_without_an_id_takes_no_page_with_it(vault: Path) -> None:
    """A compost note that names no note isn't about the one that has no id."""
    note = _compost(vault, "thread", (KEPT, KEPT_TITLE))
    before = note.read_bytes()
    lost = vault / "01-Fragments/Notes/lost.md"
    lost.write_text(
        "---\ntype: fragment\ntitle: Lost\nsource:\n  platform: journal\n---\nx\n",
        encoding="utf-8",
    )

    PurgeEngine(vault).purge_source("journal")

    assert not lost.exists()
    assert note.read_bytes() == before


def test_a_compiled_page_loses_the_claims_that_cite_the_note(vault: Path) -> None:
    """A claim made from both goes, and so does what the log says of both."""
    page = _compiled(vault)

    PurgeEngine(vault).purge_fragment(ERASED)

    post = frontmatter.load(str(page))
    assert post.content == (
        "# Agency\n\nThe lights stay on. [^other]\n\n"
        f"[^other]: [[2026-02-09-Harbour|{KEPT_TITLE}]]"
    )
    assert [entry["claim_id"] for entry in post["provenance"]] == ["other"]
    log = AuditLog(vault / PARADOX_LOG_RELPATH)
    log.verify()
    (row,) = (vault / PARADOX_LOG_RELPATH).read_text("utf-8").splitlines()
    assert json.loads(row)["description"] == "Lights in the dark"


def test_a_compiled_page_with_no_other_claim_goes(vault: Path) -> None:
    """It was made from the erased note alone."""
    page = _compiled(vault, _CLAIMS[:1])

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert not page.exists()
    assert str(page) in result.deleted_files


def test_a_compiled_page_that_marks_no_claims_goes(vault: Path) -> None:
    """Nothing says where the erased note's claim ends."""
    page = _compiled(vault)
    text = page.read_text("utf-8")
    page.write_text(text.replace(" [^both]\n", "\n"), encoding="utf-8")

    PurgeEngine(vault).purge_fragment(ERASED)

    assert not page.exists()


@pytest.mark.parametrize("override", PrivacyTierOverride)
@pytest.mark.parametrize("mode", ["weekly", "monthly"])
def test_a_phase_map_counts_an_intimate_note_and_never_names_it(
    vault: Path, mode: str, override: PrivacyTierOverride
) -> None:
    """The map can be read where the note can't, whoever asked for it (#2615)."""
    rising = WavelengthClassification(phase=Phase.RISING)
    page = next((vault / "01-Fragments").rglob("*Quillbright*"))
    post = frontmatter.load(str(page))
    post["wavelength"] = rising.model_dump(mode="json")
    page.write_text(frontmatter.dumps(post), encoding="utf-8")
    changes = {"privacy_tier": PrivacyTier.INTIMATE, "wavelength": rising}
    secret = _note(
        "frag-2614s1", f"{MODEL_WORD} dinner", created=NOON, ingested=NOON, **changes
    )
    write_fragment_file(vault=vault, fragment=secret, body="x")

    path = generate_phase_map(vault, mode=mode, anchor=WEEK, override=override)

    assert path is not None
    admitted = override in {PrivacyTierOverride.INTIMATE, PrivacyTierOverride.ALL}
    data = path.read_bytes()
    assert MODEL_WORD.encode() not in data
    assert f"- Fragments observed: {2 if admitted else 1}\n".encode() in data
    assert (b"- frag-2614s1 (phase: rising)" in data) is admitted
    assert b"|Quillbright draft]] (phase: rising)" in data


def test_an_older_phase_map_names_only_what_it_links(vault: Path) -> None:
    """A title alone was an intimate note's; its line is still counted."""
    page = _older_phase_map(vault)

    PurgeEngine(vault).purge_fragment(ERASED)

    assert (
        "- Fragments observed: 3\n\n## Notable Fragments\n\n- (phase: rising)\n"
        f"- [[2026-02-09-Harbour|{KEPT_TITLE}]] (phase: peaking)\n"
        f"- {KEPT} (phase: rising)\n\n## Transition Watch\n\n- No phase.\n"
    ) in page.read_text("utf-8")


def test_an_older_compost_report_loses_a_title_with_brackets(vault: Path) -> None:
    """The link to the note's page was saved with them, and ended early."""
    note = _compost(vault, "fragment", *BOTH[:1])
    report = CompostTracker().generate_compost_report(vault)
    link = f"- [[{note.stem}|"
    text = report.read_text("utf-8").replace(f"{link}Quillbright draft", link + TITLE)
    assert f"{link}{TITLE}]]" in text
    report.write_text(text, encoding="utf-8")

    PurgeEngine(vault).purge_fragment(ERASED)

    assert _holding(vault) == []


def test_what_an_earlier_purge_left_is_cleared(vault: Path) -> None:
    """It took the ids out of these pages and left the words."""
    _write_every_page(vault)
    for page in vault.rglob("*.md"):
        text = page.read_bytes().replace(ERASED.encode(), b"[purged]")
        page.write_bytes(text)
    next((vault / "01-Fragments").rglob("*Quillbright*")).unlink()
    folders = ("creek-skills", "08-Decisions", "10-Liminal", "06-Frequencies")
    assert any(path.startswith(folders) for path in _holding(vault))

    PurgeEngine(vault).purge_fragment(KEPT)

    left = [path for path in _holding(vault) if path.endswith(".md")]
    assert left == []


def test_a_page_with_windows_line_ends_is_cleaned_too(vault: Path) -> None:
    """An editor may have saved it with them."""
    _write_every_page(vault)
    for page in vault.rglob("*.md"):
        page.write_bytes(page.read_bytes().replace(b"\n", b"\r\n"))

    PurgeEngine(vault).purge_fragment(ERASED)

    assert _holding(vault) == []


@pytest.mark.parametrize(
    "page",
    [
        b"No front matter, and \xff\n",
        b"---\ntitle: no type\n---\n",
        b"---\ntype: praxis\n---\nfrag-2614e0\n",
        b"---\ntype: compost\nfragments: [frag-2614e0\n---\n",
        b"---\ntype: compost\nfragments: [frag-2614e0]\n---\nThe owner's.\n",
        b"---\ntype: compost\noriginal_thread: x\nfragments: frag-2614e0\n---\n",
        b"---\ntype: compiled_page\nprovenance: none\n---\n",
        b"---\ntype: compiled_page\nprovenance: [1]\n---\n# T\n",
    ],
)
def test_a_page_it_does_not_know_keeps_every_byte(page: bytes) -> None:
    """The reference scrub still sees to the id in it."""
    assert without_the_erased(page, frozenset({ERASED})) == page


def test_every_earlier_report_goes_and_a_dry_run_lists_it(vault: Path) -> None:
    """A report says which notes it names nowhere, so none of them can stay."""
    _compost(vault, "fragment", *BOTH[:1])
    reports = _reports(vault)
    assert {str(path.relative_to(vault)) for path in reports} <= set(_holding(vault))

    preview = PurgeEngine(vault, dry_run=True).purge_fragment(ERASED)
    assert all(path.is_file() for path in reports)
    applied = PurgeEngine(vault).purge_fragment(ERASED)

    last = preview.deleted_files[-len(reports) :]
    assert set(last) == {str(path) for path in reports}, "they crowd out the notes"
    assert preview.deleted_files == applied.deleted_files
    assert not any(path.exists() or path.is_symlink() for path in reports)
    assert _holding(vault) == []


def test_a_latest_report_that_is_a_copy_goes_too(vault: Path) -> None:
    """Some file systems take no symlink, and Creek writes a copy there."""
    latest = _reports(vault)[-1]
    text = latest.read_bytes()
    latest.unlink()
    latest.write_bytes(text)

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert not latest.exists()
    assert str(latest) in result.deleted_files


def test_only_creeks_own_reports_go(vault: Path) -> None:
    """A page of the owner's stays, and so does a link that names a week."""
    _reports(vault)
    mine = [
        vault / "00-Creek-Meta/State/my-review.md",
        vault / "00-Creek-Meta/Processing-Log/my-lint-plans.md",
        vault / "09-Reference/2026-W07.md",
        vault / "09-Reference/lint-2026-02-09.md",
    ]
    for page in mine:
        page.write_text("My week: [[2026-W07]], [[2026-W99]].\n", encoding="utf-8")
    before = [page.read_bytes() for page in mine]

    PurgeEngine(vault).purge_fragment(ERASED)

    assert [page.read_bytes() for page in mine] == before


def test_a_purge_that_finds_no_note_leaves_the_reports(vault: Path) -> None:
    """Nothing was erased, so nothing in them has to go."""
    reports = _reports(vault)

    result = PurgeEngine(vault).purge_fragment("frag-nosuch")

    assert result.deleted_files == []
    assert all(path.is_file() for path in reports)
