"""An erasure must reach the notes written from two fragments (#2366).

``creek report --type paradox`` and ``--type synchronicity`` put both
fragments' titles, and a model's sentence about them, into a ``10-Liminal``
note. The reference scrub took the erased id and links out and left the words.
Every note here is written by its own generator, and the assertions are on the
bytes left on disk.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.generate import paradox as paradox_module
from creek.generate import synchronicity as synchronicity_module
from creek.generate.paradox import Paradox, ParadoxDetector
from creek.generate.synchronicity import SynchronicityDetector
from creek.models import (
    Fragment,
    FragmentSource,
    PrivacyTier,
    SourcePlatform,
    Synchronicity,
)
from creek.purge.audit import PurgeAuditLog
from creek.purge.engine import PURGED_MARKER, PurgeEngine
from creek.purge.pair_notes import ERASED_LINE, GENERATED_CLOSINGS
from creek.save._constants import INTIMATE_STUB_RELPATH
from creek.scaffold import scaffold_vault
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.purge.engine import PurgeResult

ERASED = "frag-pair-erased"
OTHER = "frag-pair-other"
TITLE = "QZVKX-TITLE-2366"
"""The erased fragment's title."""
SENTENCE = "QZVKX-SENTENCE-2366 pulls against rest."
"""What the model said about the pair."""
REFLECTION = "I think both are true on different days."
"""The owner's own words, which name neither fragment."""


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Scaffold a vault holding the two fragments."""
    root = tmp_path / "vault"
    scaffold_vault(root)
    for fragment in _fragments().values():
        write_fragment_file(vault=root, fragment=fragment, body="A body.")
    return root


def _fragments() -> dict[str, Fragment]:
    """Return the two fragments, by id."""
    titles = {ERASED: TITLE, OTHER: "Harbour"}
    platforms = {ERASED: SourcePlatform.JOURNAL, OTHER: SourcePlatform.DISCORD}
    return {
        fid: Fragment(
            id=fid,
            title=title,
            source=FragmentSource(platform=platforms[fid]),
            privacy_tier=PrivacyTier.PERSONAL,
        )
        for fid, title in titles.items()
    }


def _paradox(vault: Path, tier: PrivacyTier = PrivacyTier.PERSONAL) -> Path:
    """Write the pair's paradox note."""
    return ParadoxDetector().create_paradox_note(
        Paradox(
            fragment_ids=[ERASED, OTHER],
            tension=SENTENCE,
            privacy_tier=tier.value,
            frequencies=["F3"],
            excerpts=[TITLE, "Harbour"],
            detected_date=date(2026, 1, 1),
        ),
        vault,
    )


def _synchronicity(vault: Path) -> Path:
    """Write the pair's synchronicity note."""
    return SynchronicityDetector().create_synchronicity_note(
        Synchronicity(
            id="sync-2366",
            fragment_a_id=ERASED,
            fragment_b_id=OTHER,
            similarity=0.95,
            time_gap_days=40,
            source_a="journal",
            source_b="discord",
            meaning=SENTENCE,
        ),
        _fragments(),
        vault,
    )


def _notes_holding(vault: Path, *needles: str) -> list[Path]:
    """Return every note whose bytes contain any of *needles*."""
    probes = [needle.encode() for needle in needles]
    return [
        path
        for path in vault.rglob("*.md")
        if any(probe in path.read_bytes() for probe in probes)
    ]


WRITERS = pytest.mark.parametrize("write", [_paradox, _synchronicity])


@WRITERS
@pytest.mark.parametrize("target", [ERASED, OTHER])
def test_purging_either_fragment_deletes_the_note(
    vault: Path, write: Callable[[Path], Path], target: str
) -> None:
    """The note says nothing once one of its two fragments is gone."""
    note = write(vault)

    result = PurgeEngine(vault).purge_fragment(target)

    assert not note.exists()
    assert result.pair_notes_erased == 1
    assert str(note) not in result.deleted_files
    assert _notes_holding(vault, SENTENCE) == []


@WRITERS
def test_nothing_of_the_erased_fragment_is_left(
    vault: Path, write: Callable[[Path], Path]
) -> None:
    """Neither the title nor the model's sentence survives in any note."""
    write(vault)

    PurgeEngine(vault).purge_fragment(ERASED)

    assert _notes_holding(vault, TITLE, SENTENCE) == []


def test_an_intimate_paradox_takes_its_stub_with_it(vault: Path) -> None:
    """The stub holds the words the note was kept free of."""
    _paradox(vault, PrivacyTier.INTIMATE)
    assert _notes_holding(vault / INTIMATE_STUB_RELPATH, SENTENCE)

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert (result.pair_notes_erased, result.intimate_stubs_removed) == (1, 1)
    assert _notes_holding(vault, TITLE, SENTENCE) == []


def test_a_stub_whose_note_is_already_gone_is_still_erased(vault: Path) -> None:
    """Deleting the note by hand must not strand the words it pointed at."""
    _paradox(vault, PrivacyTier.INTIMATE).unlink()

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert (result.pair_notes_erased, result.intimate_stubs_removed) == (0, 1)
    assert _notes_holding(vault, TITLE, SENTENCE) == []


@pytest.mark.parametrize(
    "purge",
    [
        lambda engine: engine.purge_source("journal"),
        lambda engine: engine.purge_daterange(date(2000, 1, 1), date(2100, 1, 1)),
    ],
    ids=["source", "daterange"],
)
def test_the_wider_scopes_erase_it_too(
    vault: Path, purge: Callable[[PurgeEngine], PurgeResult]
) -> None:
    """They purge through a second entry point with its own list of passes."""
    _paradox(vault)
    _synchronicity(vault)

    result = purge(PurgeEngine(vault))

    assert result.pair_notes_erased == 2
    assert _notes_holding(vault, TITLE, SENTENCE) == []


@WRITERS
def test_the_owners_reflection_is_kept_and_nothing_else(
    vault: Path, write: Callable[[Path], Path]
) -> None:
    """What is written under the prompt is theirs; the rest is derived."""
    note = write(vault)
    note.write_text(f"{note.read_text()}\n\n{REFLECTION}\n", encoding="utf-8")

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert result.pair_notes_erased == 1
    left = note.read_text(encoding="utf-8")
    assert REFLECTION in left
    assert ERASED_LINE in left
    assert _notes_holding(vault, TITLE, SENTENCE) == []
    meta = frontmatter.loads(left).metadata
    assert meta["fragments"] in ([OTHER], [f"[[{OTHER}]]"])
    assert not {"meaning", "sources", "similarity", "frequencies"} & meta.keys()
    assert "f3" not in meta["tags"]


def test_a_stripped_note_is_not_counted_again(vault: Path) -> None:
    """Purging the second fragment finds only the owner's words, and an id."""
    note = _paradox(vault)
    note.write_text(f"{note.read_text()}\n\n{REFLECTION}\n", encoding="utf-8")
    PurgeEngine(vault).purge_fragment(ERASED)

    result = PurgeEngine(vault).purge_fragment(OTHER)

    assert result.pair_notes_erased == 0
    assert REFLECTION in note.read_text(encoding="utf-8")
    assert _notes_holding(vault, OTHER) == []


def test_writing_above_the_prompt_goes_with_the_rest(vault: Path) -> None:
    """Nothing there tells it from the model's sentence, so erasure wins."""
    note = _paradox(vault)
    text = note.read_text(encoding="utf-8")
    note.write_text(text.replace(SENTENCE, f"{SENTENCE}\n\nMine."), encoding="utf-8")

    PurgeEngine(vault).purge_fragment(ERASED)

    assert not note.exists()


def test_a_note_without_its_prompt_heading_is_deleted(vault: Path) -> None:
    """With no divider left, no part can be shown to be the owner's."""
    note = _paradox(vault)
    text = note.read_text(encoding="utf-8")
    note.write_text(text.replace("## Reflection Prompt", REFLECTION), encoding="utf-8")

    PurgeEngine(vault).purge_fragment(ERASED)

    assert not note.exists()


def test_the_last_prompt_heading_divides_the_note(vault: Path) -> None:
    """A heading quoted higher up must not carry the sentence across."""
    note = _paradox(vault)
    text = note.read_text(encoding="utf-8")
    note.write_text(
        text.replace(SENTENCE, f"## Reflection Prompt\n\n{SENTENCE}")
        + f"\n\n{REFLECTION}\n",
        encoding="utf-8",
    )

    PurgeEngine(vault).purge_fragment(ERASED)

    assert REFLECTION in note.read_text(encoding="utf-8")
    assert _notes_holding(vault, SENTENCE) == []


@pytest.mark.parametrize("reflected", [False, True], ids=["bare", "reflected"])
@pytest.mark.parametrize("tier", [PrivacyTier.PERSONAL, PrivacyTier.INTIMATE])
def test_a_dry_run_counts_the_same_and_changes_nothing(
    vault: Path, tier: PrivacyTier, reflected: bool
) -> None:
    """Both fragments go in one operation, so each note is met twice."""
    note = _paradox(vault, tier)
    _synchronicity(vault)
    if reflected:
        note.write_text(f"{note.read_text()}\n\n{REFLECTION}\n", encoding="utf-8")
    before = {path: path.read_bytes() for path in vault.rglob("*.md")}
    window = (date(2000, 1, 1), date(2100, 1, 1))

    preview = PurgeEngine(vault, dry_run=True).purge_daterange(*window)

    assert {path: path.read_bytes() for path in vault.rglob("*.md")} == before
    applied = PurgeEngine(vault).purge_daterange(*window)
    ignored = {"dry_run", "deleted_files"}
    assert preview.model_dump(exclude=ignored) == applied.model_dump(exclude=ignored)
    assert applied.pair_notes_erased == 2


@WRITERS
def test_a_note_an_earlier_purge_left_behind_is_cleared(
    vault: Path, write: Callable[[Path], Path]
) -> None:
    """Before #2366 the words stayed under a scrubbed id."""
    note = write(vault)
    text = note.read_text(encoding="utf-8")
    note.write_text(text.replace(ERASED, PURGED_MARKER), encoding="utf-8")
    unrelated = Fragment(
        id="frag-unrelated",
        title="Kettle",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    write_fragment_file(vault=vault, fragment=unrelated, body="b")

    result = PurgeEngine(vault).purge_fragment("frag-unrelated")

    assert not note.exists()
    assert result.pair_notes_erased == 1


def test_a_saved_paradox_and_unrelated_notes_are_left_alone(vault: Path) -> None:
    """``creek save --target paradox`` is the owner's note and names no pair."""
    folder = vault / "10-Liminal" / "Paradoxes"
    keep = {
        "saved.md": "---\ntype: paradox\nsaved_from:\n  contributing_fragments:\n"
        f"  - {ERASED}\n---\n\nOwner prose.\n",
        "other-pair.md": "---\ntype: paradox\nfragments: [frag-x, frag-y]\n---\n\nx\n",
        "other-type.md": f"---\ntype: note\nfragments: [{ERASED}, z]\n---\n\nx\n",
        "malformed.md": f"---\ntype: [paradox\nfragments: {ERASED}\n---\n\nx\n",
    }
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in keep.items():
        (folder / name).write_text(text, encoding="utf-8")

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert result.pair_notes_erased == 0
    assert {path.name for path in folder.glob("*.md")} == set(keep)


def test_an_aliased_link_in_a_non_utf8_note_is_still_matched(vault: Path) -> None:
    """A hand edit must not shelter the note, nor garble what is kept of it."""
    note = _paradox(vault)
    data = note.read_bytes().replace(
        f"- {ERASED}".encode(), f"- '[[{ERASED}|then]]'".encode()
    )
    note.write_bytes(data + b"\n\nMine \xe9.\n")

    PurgeEngine(vault).purge_fragment(ERASED)

    assert b"Mine \xe9." in note.read_bytes()
    assert _notes_holding(vault, TITLE, SENTENCE) == []


def test_the_generators_own_closings_are_the_ones_recognised() -> None:
    """A reworded prompt would make every untouched note look written in."""
    assert paradox_module.REFLECTION_PROMPT in GENERATED_CLOSINGS
    assert synchronicity_module._REFLECTION_PROMPT in GENERATED_CLOSINGS


def test_the_cli_and_the_audit_log_report_it(vault: Path) -> None:
    """The operator and the append-only record both learn a note went."""
    _paradox(vault)

    result = CliRunner().invoke(
        app, ["purge", "fragment", ERASED, "--vault", str(vault), "--yes"]
    )

    assert result.exit_code == 0, result.output
    assert "Paradox and synchronicity notes erased: 1" in result.output
    outcome = [e for e in PurgeAuditLog(vault).read() if e.phase == "outcome"]
    assert outcome[-1].pair_notes_erased == 1
