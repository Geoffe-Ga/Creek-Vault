"""``run_voice_pass``: the one body of the voice report, for every surface (#2153).

``creek report --type voice`` and the ``/v1`` voice-profiles job run the same
two halves over the same corpus: the per-register profiles under ``07-Voice/``
and the ranked exemplar copies under ``07-Voice/Register-Samples/``, including
the deletion of copies whose fragment left the corpus. These tests drive real
fixture vaults through it; nothing is patched.

What they pin is what a counts-only caller needs: how many profiles were
written, how many copies were written and how many were removed, and that every
privacy gate the CLI's behaviour rests on still holds on this one body.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from creek.classify.privacy_filter import PrivacyTierOverride
from creek.config import VoiceAudienceWeightingConfig
from creek.generate.voice import VoicePassSummary, run_voice_pass

if TYPE_CHECKING:
    from pathlib import Path

_SAMPLES: Final[tuple[str, ...]] = ("07-Voice", "Register-Samples")
"""Vault-relative location of the persisted register samples."""

_WEIGHTING: Final[VoiceAudienceWeightingConfig] = VoiceAudienceWeightingConfig()
"""The default weighting, stated as every production caller must (#1313)."""


def _body(marker: str) -> str:
    """Return a distinctive multi-sentence exemplar body carrying *marker*."""
    return (
        f"{marker} the creek of thought flows gently downstream. "
        "It gathers what it passes and it carries the sediment on. "
    ) * 20


def _fragment(
    vault: Path,
    frag_id: str,
    *,
    tier: str = "personal",
    register: str = "confessional",
    folder: str = "Journal",
) -> Path:
    """Write one exemplar-eligible fragment and return its path."""
    target_dir = vault / "01-Fragments" / folder
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{frag_id}.md"
    target.write_text(
        f'---\ntype: fragment\nid: "{frag_id}"\ntitle: "Title {frag_id}"\n'
        "source:\n  platform: journal\n  author: self\n"
        "frequency:\n  primary: F5\n"
        "wavelength:\n  phase: rising\n  mode: express\n"
        f"voice:\n  voice_register: {register}\n  confidence: conviction\n"
        f"privacy_tier: {tier}\n---\n{_body(frag_id)}\n",
        encoding="utf-8",
    )
    return target


def _vault(tmp_path: Path) -> Path:
    """Return a scaffolded, empty vault root."""
    vault = tmp_path / "vault"
    (vault / "00-Creek-Meta").mkdir(parents=True)
    (vault / "01-Fragments").mkdir(parents=True)
    return vault


def _copies(vault: Path, register: str = "confessional") -> list[str]:
    """Return the sorted sample filenames in *register*, minus the summary."""
    folder = vault.joinpath(*_SAMPLES, register)
    if not folder.is_dir():
        return []
    return sorted(p.name for p in folder.glob("*.md") if p.name != "_Summary.md")


def _run(
    vault: Path, override: PrivacyTierOverride = PrivacyTierOverride.ALL
) -> VoicePassSummary:
    """Run the pass with the default weighting."""
    return run_voice_pass(vault, override=override, audience_weighting=_WEIGHTING)


def test_both_halves_run_and_are_counted(tmp_path: Path) -> None:
    """One profile per register with exemplars; one count per copy written."""
    vault = _vault(tmp_path)
    for index in range(3):
        _fragment(vault, f"conf-{index}")
    for index in range(2):
        _fragment(vault, f"ref-{index}", register="analytical")

    summary = _run(vault)

    assert sorted(path.name for path in summary.profile_paths) == [
        "analytical-profile.md",
        "confessional-profile.md",
    ]
    assert all(path.is_file() for path in summary.profile_paths)
    assert len(summary.samples_written) == 5
    assert all(path.is_file() for path in summary.samples_written)
    assert summary.samples_removed == ()
    assert sorted(summary.sample_summaries) == ["analytical", "confessional"]
    assert _copies(vault) == ["conf-0.md", "conf-1.md", "conf-2.md"]


def test_a_copy_whose_fragment_left_the_corpus_is_removed_and_counted(
    tmp_path: Path,
) -> None:
    """The deleting half runs, and its deletions are reported, not silent."""
    vault = _vault(tmp_path)
    _fragment(vault, "keep")
    dropped = _fragment(vault, "drop")
    _run(vault)
    dropped.unlink()

    summary = _run(vault)

    assert [path.name for path in summary.samples_removed] == ["drop.md"]
    assert [path.name for path in summary.samples_written] == ["keep.md"]
    assert _copies(vault) == ["keep.md"]


def test_an_emptied_corpus_still_prunes(tmp_path: Path) -> None:
    """No profile is left to write, but the stale copy still goes."""
    vault = _vault(tmp_path)
    only = _fragment(vault, "only")
    _run(vault)
    only.unlink()

    summary = _run(vault)

    assert summary.profile_paths == ()
    assert summary.samples_written == ()
    assert [path.name for path in summary.samples_removed] == ["only.md"]


def test_an_intimate_fragment_never_becomes_a_sample_even_unfiltered(
    tmp_path: Path,
) -> None:
    """The collector's ``allow_intimate`` consent gate holds at ceiling ``all``."""
    vault = _vault(tmp_path)
    _fragment(vault, "open-ctl", tier="open")
    _fragment(vault, "secret", tier="intimate")

    summary = _run(vault)

    assert _copies(vault) == ["open-ctl.md"]
    written = "\n".join(
        path.read_text(encoding="utf-8")
        for path in vault.joinpath("07-Voice").rglob("*.md")
    )
    assert "secret" not in written
    assert [path.name for path in summary.samples_written] == ["open-ctl.md"]


def test_the_tier_ceiling_narrows_the_corpus(tmp_path: Path) -> None:
    """At ceiling ``open`` a ``personal`` fragment is neither profiled nor copied."""
    vault = _vault(tmp_path)
    _fragment(vault, "open-one", tier="open")
    _fragment(vault, "personal-one", tier="personal")

    summary = _run(vault, PrivacyTierOverride.OPEN)

    assert _copies(vault) == ["open-one.md"]
    assert len(summary.samples_written) == 1


def test_other_authors_never_seed_the_samples(tmp_path: Path) -> None:
    """Borrowed content under ``11-Other-Authors`` is excluded by path (#466)."""
    vault = _vault(tmp_path)
    _fragment(vault, "mine")
    _fragment(vault, "borrowed", folder="11-Other-Authors")

    summary = _run(vault)

    assert _copies(vault) == ["mine.md"]
    assert len(summary.samples_written) == 1


def test_an_unsafe_id_is_neither_written_nor_counted(tmp_path: Path) -> None:
    """``_is_safe_sample_stem`` still refuses a summary-colliding id."""
    vault = _vault(tmp_path)
    _fragment(vault, "fine")
    _fragment(vault, "_Summary")

    summary = _run(vault)

    assert _copies(vault) == ["fine.md"]
    assert [path.name for path in summary.samples_written] == ["fine.md"]
