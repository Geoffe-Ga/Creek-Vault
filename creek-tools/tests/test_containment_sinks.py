"""A linked-in note's words do not leave the vault (#1797).

Each reader below feeds something that leaves the process: a prompt, a report,
a page or an answer to a caller. Every case runs twice over the same note. As a
real file the reader returns it, which proves the case reaches the walk; as a
link to a file outside the vault it does not.

Readers that only ever *withhold* something keep the note on purpose, because
dropping it would let more out. The last test names them.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, NamedTuple

import frontmatter
import pytest
from rich.console import Console

from creek._containment import vault_markdown
from creek.classify.praxis_writer import derived_fragment_ids
from creek.classify.review_runner import ReviewQueueRunner
from creek.config import AIStyleConfig
from creek.generate.ai_style.fingerprint import VoiceFingerprint, _eligible_texts
from creek.generate.compost import CompostTracker
from creek.generate.compost_scan import _load_threads, load_composted_source_ids
from creek.generate.decisions import _existing_decision_fragment_ids
from creek.generate.synchronicity import _existing_synchronicity_pairs
from creek.generate.tags import TagGardenGenerator
from creek.generate.unnamed import _load_unnamed_with_excerpts
from creek.generate.voice import VoiceExemplarCollector, VoiceProfileGenerator
from creek.link.cluster_names import existing_pages
from creek.lint.checks import compost as compost_check
from creek.lint.checks import draft_grounding, synchronicity, unnamed, voice_fidelity
from creek.models import (
    Eddy,
    Fragment,
    FragmentSource,
    Praxis,
    PrivacyTier,
    SourcePlatform,
    Thread,
    VoiceClassification,
)
from creek_mcp import compiled_pages
from creek_mcp.tier_ceiling import TierCeiling

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pydantic import BaseModel

_CANARY = "canary-from-outside"
_NOW = datetime(2026, 3, 2, tzinfo=UTC)


def _note(model: BaseModel, body: str = _CANARY, **extra: object) -> str:
    """Return *model* as the text of a note."""
    meta = model.model_dump(mode="json") | extra
    return frontmatter.dumps(frontmatter.Post(body, **meta))


def _page(**meta: object) -> str:
    """Return a note from bare front matter."""
    return frontmatter.dumps(frontmatter.Post(_CANARY, **meta))


def _fragment(**fields: Any) -> Fragment:
    """Return an open fragment in the owner's own voice."""
    return Fragment(
        id="frag-canary",
        title=_CANARY,
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        created=_NOW,
        ingested=_NOW,
        privacy_tier=PrivacyTier.OPEN,
        **fields,
    )


_IN_VOICE = _note(
    _fragment(
        voice=VoiceClassification(
            voice_register="confessional", confidence="conviction"
        ),
    ),
    body=f"{_CANARY} " + "I walked down to the creek and sat there for a while. " * 12,
)
_THREAD = _note(
    Thread(id="thread-aaaaaaaa", title=_CANARY, first_seen=date(2026, 3, 1))
)
_EDDY = _note(
    Eddy(id="eddy-aaaaaaaa", title=_CANARY, formed=date(2026, 3, 1), fragment_count=1)
)
_PRAXIS = _note(Praxis(title=_CANARY, derived_from=["frag-real"]))
_COMPOST = _page(type="compost", title=_CANARY, source_fragment="[[frag-canary]]")


class _Reader(NamedTuple):
    """One reader, the note it reads and where that note lives."""

    folder: str
    note: str
    read: Callable[[Path], object]


def _streamed_profiles(vault: Path) -> list[str]:
    """Return what the voice profiles are written from."""
    generator = VoiceProfileGenerator()
    with generator._streaming_accumulator(vault) as paths:
        return [p.read_text(encoding="utf-8") for p in paths.values() if p.exists()]


def _related_praxis(vault: Path) -> object:
    """Return the praxis a reflection on ``frag-real`` would name."""
    real = _fragment().model_copy(update={"id": "frag-real"})
    path = vault / "01-Fragments" / "real.md"
    path.parent.mkdir()
    path.write_text(_note(real, body="Mine."), encoding="utf-8")
    corpus = compiled_pages.read_corpus(vault)
    return compiled_pages._select_praxis(
        {"frag-real"}, corpus, vault, TierCeiling.INTIMATE
    )


_LEAVES: dict[str, _Reader] = {
    "tag-garden": _Reader(
        "02-Threads/Active",
        _page(type="thread", privacy_tier="open", tags=[_CANARY]),
        lambda v: TagGardenGenerator(v).scan_tags().tag_counts,
    ),
    "compost-report": _Reader(
        "10-Liminal/Compost",
        _COMPOST,
        lambda v: CompostTracker.recorded_notes(v / "10-Liminal" / "Compost"),
    ),
    "compost-report-threads": _Reader(
        "02-Threads",
        _THREAD,
        lambda v: CompostTracker._load_active_threads(v / "02-Threads"),
    ),
    "compost-scan-threads": _Reader("02-Threads/Active", _THREAD, _load_threads),
    "unnamed-digest": _Reader(
        "10-Liminal/Unnamed", _note(_fragment()), _load_unnamed_with_excerpts
    ),
    "voice-samples": _Reader(
        "01-Fragments/Journal",
        _IN_VOICE,
        lambda v: VoiceExemplarCollector().collect_exemplars(v),
    ),
    "voice-lexicon": _Reader(
        "01-Fragments/Journal",
        _IN_VOICE,
        lambda v: VoiceExemplarCollector().collect_all_exemplars(v),
    ),
    "voice-profiles": _Reader("01-Fragments/Journal", _IN_VOICE, _streamed_profiles),
    "style-fingerprint": _Reader(
        "01-Fragments/Journal",
        _IN_VOICE,
        lambda v: _eligible_texts(v, AIStyleConfig(), include_intimate=False),
    ),
    "cluster-names": _Reader(
        "03-Eddies", _EDDY, lambda v: list(existing_pages(v, "eddy").values())
    ),
    "review-queue": _Reader(
        "01-Fragments/Journal",
        _note(_fragment()),
        lambda v: ReviewQueueRunner(v, Console()).list_pending(),
    ),
    "reflection-eddies": _Reader("03-Eddies", _EDDY, compiled_pages._eddy_pages),
    "reflection-threads": _Reader(
        "02-Threads/Active", _THREAD, compiled_pages._thread_pages
    ),
    "reflection-praxis": _Reader(
        "04-Praxis",
        _PRAXIS,
        _related_praxis,
    ),
    "lint-compost": _Reader("10-Liminal/Compost", _COMPOST, compost_check.run),
    "lint-synchronicity": _Reader(
        "10-Liminal/Synchronicities",
        _page(type="synchronicity", id=_CANARY),
        synchronicity.run,
    ),
}


def _place(vault: Path, reader: _Reader, *, linked: bool) -> None:
    """Put the reader's note in the vault, as a file or as a link out of it."""
    note = vault / reader.folder / "note.md"
    note.parent.mkdir(parents=True)
    target = vault.parent / "outside.md" if linked else note
    target.write_text(reader.note, encoding="utf-8")
    if linked:
        note.symlink_to(target)


@pytest.mark.parametrize("name", _LEAVES)
def test_a_note_linked_from_outside_reaches_nothing_that_leaves(
    name: str, tmp_path: Path
) -> None:
    """The same note is read as a file and refused as a link."""
    reader = _LEAVES[name]
    for linked in (False, True):
        vault = tmp_path / f"linked-{linked}" / "vault"
        _place(vault, reader, linked=linked)

        assert (_CANARY in repr(reader.read(vault))) is not linked


@pytest.mark.parametrize("check", [draft_grounding, voice_fidelity, unnamed])
def test_the_checks_that_report_paths_do_not_count_a_linked_note(
    check: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """These name a file and a score, so the count is what shows the refusal."""
    monkeypatch.setattr(
        voice_fidelity,
        "load_fingerprint",
        lambda *_: VoiceFingerprint(fragment_count=9),
    )
    folder = "10-Liminal/Unnamed" if check is unnamed else "07-Voice/Drafts"
    reader = _Reader(folder, _note(_fragment()), check.run)
    summaries = []
    for linked in (False, True):
        vault = tmp_path / f"linked-{linked}" / "vault"
        _place(vault, reader, linked=linked)
        summaries.append(check.run(vault).summary)

    assert summaries[0] != summaries[1]


def test_a_linked_folder_is_refused_whole(tmp_path: Path) -> None:
    """The notes inside are ordinary files, so only the folder gives it away."""
    outside = tmp_path / "outside"
    (outside / "Compost").mkdir(parents=True)
    (outside / "Compost" / "note.md").write_text(_COMPOST, encoding="utf-8")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "10-Liminal").symlink_to(outside)

    assert vault_markdown(vault, vault / "10-Liminal" / "Compost") == []


def test_the_walk_keeps_what_stays_inside_and_can_stay_shallow(tmp_path: Path) -> None:
    """On a vault with no link leaving it, the walk is the plain sorted one."""
    folder = tmp_path / "03-Eddies"
    (folder / "sub").mkdir(parents=True)
    for name in ("b.md", "a.md", "sub/c.md", "skip.txt"):
        (folder / name).write_text("x", encoding="utf-8")
    (folder / "alias.md").symlink_to(folder / "a.md")

    assert vault_markdown(tmp_path, folder) == sorted(folder.rglob("*.md"))
    assert vault_markdown(tmp_path, folder, recursive=False) == sorted(
        folder.glob("*.md")
    )
    assert vault_markdown(tmp_path, tmp_path / "absent") == []


_RECORD = frontmatter.dumps(
    frontmatter.Post(
        "## Source Fragments\n\n- frag-canary\n",
        fragments=["[[frag-canary]]", "[[frag-real]]"],
        derived_from=["frag-canary"],
        original_fragment="[[frag-canary]]",
    )
)
"""A note that each reader below takes ``frag-canary`` from."""


@pytest.mark.parametrize(
    ("folder", "kind", "read"),
    [
        ("10-Liminal/Synchronicities", "synchronicity", _existing_synchronicity_pairs),
        ("04-Praxis", "praxis", derived_fragment_ids),
        ("08-Decisions/Active", "decision", _existing_decision_fragment_ids),
        (
            "10-Liminal/Compost",
            "compost",
            lambda v: load_composted_source_ids(
                v, review_queue_relpath="00-Creek-Meta/Review"
            ),
        ),
    ],
    ids=["synchronicity-pairs", "praxis-sources", "decisions", "composted"],
)
def test_a_record_that_only_withholds_is_still_read_through_a_link(
    folder: str, kind: str, read: Callable[[Path], object], tmp_path: Path
) -> None:
    """Each stops Creek writing something again. Refusing it would write more."""
    vault = tmp_path / "vault"
    text = _RECORD.replace("---\n", f"---\ntype: {kind}\n", 1)
    _place(vault, _Reader(folder, text, read), linked=True)

    assert "frag-canary" in repr(read(vault))
