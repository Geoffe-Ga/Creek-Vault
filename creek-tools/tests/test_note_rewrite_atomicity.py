"""An interrupted purge or report leaves the note it was rewriting whole (#2276).

#2191 moved classify's and link's fragment rewrites onto the staged writer in
``creek/_fsio.py``. Purge, the voice generators and the wavelength reports still
truncated an existing note before writing it, so a managed vault's Machine
stopped at the wrong moment left the note empty.

Each scenario writes its note once, then rewrites it with a kill at one of the
two places a kill can land. The note must be byte-identical afterwards, still
parse, and have no stage file beside it.

``creek/generate/drafts.py`` is absent on purpose: both of its writes go to a
path :func:`~creek.generate.drafts.reserve_draft_path` has just picked because
nothing exists there, so there is no earlier note to lose.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.generate.voice import (
    VoiceExemplarCollector,
    VoicePatternExtractor,
    VoiceProfile,
    VoiceProfileGenerator,
)
from creek.generate.voice_judge import VoiceExtraction
from creek.generate.wavelength import ModeProfileGenerator, WavelengthTracker
from creek.models import (
    Fragment,
    FragmentSource,
    Mode,
    Phase,
    SourcePlatform,
    WavelengthClassification,
)
from creek.purge.engine import PurgeEngine
from tests.helpers import write_fragment_file
from tests.kill_points import KILLS, SimulatedKill

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_REGISTER = "analytical"
_DAY = date(2026, 1, 5)
_PURGED = "frag-purged"


def _fragment(frag_id: str = "frag-kept") -> Fragment:
    """Build one classified fragment."""
    created = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
    return Fragment(
        id=frag_id,
        title=f"Title of {frag_id}",
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        created=created,
        ingested=created,
        wavelength=WavelengthClassification(phase=Phase.RISING, mode=Mode.INHABIT),
    )


@dataclass(frozen=True)
class _Scenario:
    """One rewrite of an existing note.

    Attributes:
        note: The note being rewritten.
        rewrite: Rewrites it.
    """

    note: Path
    rewrite: Callable[[], object]


def _written_by(write: Callable[[], Path]) -> _Scenario:
    """Return the scenario of a generator overwriting its own earlier note."""
    return _Scenario(note=write(), rewrite=write)


def _voice_sample(vault: Path) -> _Scenario:
    """A register sample serialised from memory."""
    folder = vault / "07-Voice" / "Register-Samples" / _REGISTER
    folder.mkdir(parents=True)
    collector = VoiceExemplarCollector()

    def _write() -> Path:
        """Persist the sample."""
        written = collector._persist_fragment(_fragment(), folder)
        assert written is not None
        return written

    return _written_by(_write)


def _voice_summary(vault: Path) -> _Scenario:
    """A register's ``_Summary.md``, which carries the prune's manifest."""
    folder = vault / "07-Voice" / "Register-Samples" / _REGISTER
    folder.mkdir(parents=True)
    collector = VoiceExemplarCollector()
    return _written_by(
        lambda: collector._write_summary(_REGISTER, [_fragment()], folder)
    )


def _voice_profile(vault: Path) -> _Scenario:
    """A ``<register>-profile.md`` note."""
    generator = VoiceProfileGenerator()
    profile = VoiceProfile(
        register=_REGISTER,
        exemplars=("A passage.",),
        patterns=VoicePatternExtractor().extract_patterns(["A passage."]),
        voice_prompt="Write plainly.",
        anti_patterns=(),
        generated_at=datetime(2026, 1, 5, tzinfo=UTC),
    )
    return _written_by(lambda: generator.write_profile(profile, vault))


def _voice_rhetoric(vault: Path) -> _Scenario:
    """A ``Rhetorical-Patterns/<register>.md`` note."""
    generator = VoiceProfileGenerator()
    return _written_by(
        lambda: generator._write_rhetorical_note(_REGISTER, VoiceExtraction(), vault)
    )


def _wavelength_report(vault: Path) -> _Scenario:
    """The windowed wavelength report."""
    tracker = WavelengthTracker()
    return _written_by(
        lambda: tracker.generate_report(
            vault, "weekly", [_fragment()], report_date=_DAY
        )
    )


def _wavelength_weekly(vault: Path) -> _Scenario:
    """The ISO-week wavelength report."""
    tracker = WavelengthTracker()
    return _written_by(
        lambda: tracker.generate_weekly_report(vault, _DAY, [_fragment()])
    )


def _wavelength_monthly(vault: Path) -> _Scenario:
    """The calendar-month wavelength report."""
    tracker = WavelengthTracker()
    return _written_by(
        lambda: tracker.generate_monthly_report(vault, _DAY, [_fragment()])
    )


def _mode_profile(vault: Path) -> _Scenario:
    """A ``Mode-Profiles/<mode>.md`` note."""
    return _written_by(
        lambda: ModeProfileGenerator._write_mode_profile(
            Mode.INHABIT.value, [_fragment()], vault
        )
    )


def _purge_vault(vault: Path) -> None:
    """Seed the fragment every purge scenario erases."""
    (vault / "00-Creek-Meta").mkdir(parents=True)
    write_fragment_file(
        vault=vault,
        fragment=_fragment(_PURGED),
        body="Erase me.",
        extras={"threads": ["thread-one"]},
    )


def _purge_scrub(vault: Path) -> _Scenario:
    """A surviving note whose reference to the purged fragment is scrubbed."""
    _purge_vault(vault)
    note = vault / "07-Voice" / "Drafts" / "essay.md"
    note.parent.mkdir(parents=True)
    note.write_text(
        f"---\ntype: draft\n---\n\nThe owner's essay, citing {_PURGED}.\n",
        encoding="utf-8",
    )
    return _Scenario(note, lambda: PurgeEngine(vault).purge_fragment(_PURGED))


def _purge_count(count_line: str) -> Callable[[Path], _Scenario]:
    """Return a scenario rewriting a thread whose header holds *count_line*."""

    def _build(vault: Path) -> _Scenario:
        """A thread the purged fragment belonged to."""
        _purge_vault(vault)
        note = vault / "02-Threads" / "one.md"
        note.parent.mkdir(parents=True)
        note.write_text(
            f"---\ntype: thread\nid: thread-one\n{count_line}\n---\n\nNotes.\n",
            encoding="utf-8",
        )
        return _Scenario(note, lambda: PurgeEngine(vault).purge_fragment(_PURGED))

    return _build


def _purge_classifications(vault: Path) -> _Scenario:
    """A fragment whose classification is reset."""
    _purge_vault(vault)
    note = vault / "01-Fragments" / "Notes" / f"{_PURGED}.md"
    return _Scenario(note, PurgeEngine(vault).purge_classifications)


_SCENARIOS: dict[str, Callable[[Path], _Scenario]] = {
    "mode_profile": _mode_profile,
    "purge_classifications": _purge_classifications,
    "purge_count_reserialised": _purge_count("fragment_count: null"),
    "purge_count_spliced": _purge_count("fragment_count: 3"),
    "purge_scrub": _purge_scrub,
    "voice_profile": _voice_profile,
    "voice_rhetoric": _voice_rhetoric,
    "voice_sample": _voice_sample,
    "voice_summary": _voice_summary,
    "wavelength_monthly": _wavelength_monthly,
    "wavelength_report": _wavelength_report,
    "wavelength_weekly": _wavelength_weekly,
}


@pytest.mark.parametrize("kill", sorted(KILLS))
@pytest.mark.parametrize("name", sorted(_SCENARIOS))
def test_a_killed_rewrite_leaves_the_note_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, kill: str
) -> None:
    """The earlier bytes survive, readable, with nothing beside them."""
    scenario = _SCENARIOS[name](tmp_path)
    original = scenario.note.read_bytes()
    beside = sorted(p.name for p in scenario.note.parent.iterdir())

    with monkeypatch.context() as patch:
        # The audit log appends through a file object; only the rewrite dies.
        KILLS[kill](patch)
        with pytest.raises(SimulatedKill):
            scenario.rewrite()

    assert scenario.note.read_bytes() == original
    assert frontmatter.load(str(scenario.note)).metadata
    assert sorted(p.name for p in scenario.note.parent.iterdir()) == beside


@pytest.mark.parametrize("mode", [0o644, 0o640])
@pytest.mark.parametrize("name", sorted(_SCENARIOS))
def test_a_rewrite_keeps_the_note_mode_and_owner(
    tmp_path: Path, name: str, mode: int
) -> None:
    """A rewritten note is not narrowed to the stage file's owner-only mode."""
    scenario = _SCENARIOS[name](tmp_path)
    scenario.note.chmod(mode)
    before = scenario.note.stat()

    scenario.rewrite()

    after = scenario.note.stat()
    assert after.st_mode & 0o777 == mode
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)


def test_a_purge_killed_in_the_scrub_can_be_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fragment outlives its interrupted scrub, so a retry still finds it.

    The ordering the scrub depends on: references go first and the fragment
    last, so the id a retry looks for is still on disk.
    """
    scenario = _purge_scrub(tmp_path)
    with monkeypatch.context() as patch:
        KILLS["before_commit"](patch)
        with pytest.raises(SimulatedKill):
            scenario.rewrite()

    result = PurgeEngine(tmp_path).purge_fragment(_PURGED)

    assert result.fragments_affected == 1
    assert _PURGED not in scenario.note.read_text(encoding="utf-8")
    assert not list((tmp_path / "01-Fragments").rglob("*.md"))
