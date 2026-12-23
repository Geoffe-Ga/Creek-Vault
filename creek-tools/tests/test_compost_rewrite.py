"""``creek compost rewrite`` (#1403): cleaning notes older scans wrote.

Every leaked note here is written by the real detector with its screen turned
off, which is what a scan before #1311 was. Assertions are made on filenames
and file bytes, because those are where the tag and the titles leaked.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek import cli
from creek.cli import app
from creek.config import CompostConfig
from creek.generate.compost import CompostCandidate, CompostTracker
from creek.generate.compost_rewrite import (
    CompostRewritePlan,
    apply_compost_rewrite,
    plan_compost_rewrite,
)
from creek.generate.compost_scan import load_composted_source_ids
from creek.models import (
    Fragment,
    FragmentSource,
    PraxisPotential,
    PrivacyTier,
    SourcePlatform,
)
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from click.testing import Result

runner = CliRunner()

NOW = datetime(2026, 4, 1, 12, tzinfo=UTC)
LONG_AGO = datetime(2024, 5, 1, 12, tzinfo=UTC)
TAG = "affair-recovery"
PRIVATE_TITLE = "The night I told them"
COMPOST = "10-Liminal/Compost"
REVIEW = f"{COMPOST}/Review"


def _fragment(
    vault: Path,
    fragment_id: str,
    *,
    title: str = "An ordinary note",
    tier: PrivacyTier = PrivacyTier.OPEN,
    tags: tuple[str, ...] = (),
    threads: tuple[str, ...] = (),
    texture: tuple[str, ...] = (),
    created: datetime = LONG_AGO,
) -> Fragment:
    """Write a fragment whose title would be quoted as surviving energy."""
    fragment = Fragment(
        id=fragment_id,
        title=title,
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        created=created,
        ingested=created,
        privacy_tier=tier,
        praxis_potential=PraxisPotential.EXPLICIT,
        tags=list(tags),
        threads=[f"[[{name}]]" for name in threads],
        emotional_texture=list(texture),
    )
    write_fragment_file(vault=vault, fragment=fragment, body="Body.")
    return fragment


def _thread(vault: Path, title: str, thread_id: str = "thread-1") -> None:
    """Write a long-dormant thread."""
    folder = vault / "02-Threads"
    folder.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(
        content="",
        type="thread",
        id=thread_id,
        title=title,
        status="dormant",
        first_seen="2024-01-01",
        last_seen="2025-01-01",
        fragment_count=2,
        description="",
    )
    (folder / f"{thread_id}.md").write_text(frontmatter.dumps(post), encoding="utf-8")


def _scan_as_before_1311(vault: Path, *, review: bool = False) -> list[Path]:
    """Write the notes and report an unscreened scan would have written."""
    from creek.generate.compost_scan import _load_fragments, _load_threads

    tracker = CompostTracker(now=NOW, skip_intimate=False, skip_paradox=False)
    fragments, _bodies = _load_fragments(vault)
    candidates = tracker.detect_compost_candidates(_load_threads(vault), fragments)
    for candidate in candidates:
        candidate.for_review = review
    notes = [tracker.create_compost_note(item, vault) for item in candidates]
    tracker.generate_compost_report(vault)
    return notes


def _fragment_note(vault: Path, fragment: Fragment, title: str | None = None) -> Path:
    """Write the note a verified fragment gets."""
    return CompostTracker(now=NOW).create_compost_note(
        CompostCandidate(
            source_type="fragment",
            source_id=fragment.id,
            title=title or fragment.title,
            reason="It says the plan is over. (similarity 0.91)",
            fragment_ids=[fragment.id],
            energy_fragment_ids=[fragment.id],
            energy_excerpts=[title or fragment.title],
            similarity=0.9123,
            verifier_reasoning="It says the plan is over.",
        ),
        vault,
    )


def _rewrite(vault: Path, *args: str) -> Result:
    """Run the command, applying it unless *args* says otherwise."""
    result = runner.invoke(
        app,
        ["compost", "rewrite", "--vault", str(vault), *(args or ("--apply", "--yes"))],
    )
    assert result.exit_code == 0, result.output
    return result


def _plan(vault: Path) -> CompostRewritePlan:
    """Plan the rewrite with default settings."""
    return plan_compost_rewrite(vault, config=CompostConfig())


def _tree(vault: Path) -> dict[str, bytes]:
    """Return every compost file's vault-relative name and bytes."""
    return {
        str(path.relative_to(vault)): path.read_bytes()
        for path in sorted((vault / COMPOST).rglob("*.md"))
    }


def _spelled(vault: Path) -> str:
    """Return every filename and every byte of the compost tree, as text."""
    return "\n".join(
        f"{name}\n{data.decode('utf-8')}" for name, data in _tree(vault).items()
    )


class TestALeakedNoteIsCleaned:
    """The acceptance case, on both folders."""

    @pytest.mark.parametrize("review", [False, True])
    def test_an_intimate_only_tag_is_gone_from_names_and_bytes(
        self, tmp_path: Path, review: bool
    ) -> None:
        """The note, its filename and its line in the report all go."""
        for number in range(2):
            _fragment(
                tmp_path, f"frag-int{number}", tier=PrivacyTier.INTIMATE, tags=(TAG,)
            )
        (note,) = _scan_as_before_1311(tmp_path, review=review)
        assert TAG in note.name
        assert TAG in load_composted_source_ids(tmp_path, review_queue_relpath=REVIEW)

        _rewrite(tmp_path)

        assert TAG not in _spelled(tmp_path)
        assert not load_composted_source_ids(tmp_path, review_queue_relpath=REVIEW)

    def test_a_tag_only_paradox_fragments_carry_goes_too(self, tmp_path: Path) -> None:
        """The screen withholds two kinds of fragment, and so does this."""
        for number in range(2):
            _fragment(
                tmp_path, f"frag-par{number}", tags=("both-ways",), texture=("paradox",)
            )
        _scan_as_before_1311(tmp_path)

        _rewrite(tmp_path)

        assert "both-ways" not in _spelled(tmp_path)

    def test_a_project_only_intimate_fragments_made_big_enough_goes(
        self, tmp_path: Path
    ) -> None:
        """One admitted carrier is not a project, so the note exists by leaking."""
        _fragment(tmp_path, "frag-open", tags=("zine",))
        _fragment(tmp_path, "frag-int", tier=PrivacyTier.INTIMATE, tags=("zine",))
        _scan_as_before_1311(tmp_path)

        assert len(_plan(tmp_path).removals) == 1

    def test_a_note_for_a_now_intimate_fragment_goes(self, tmp_path: Path) -> None:
        """A tier raised after the scan is a leak the scan could not foresee."""
        fragment = _fragment(tmp_path, "frag-1", title=PRIVATE_TITLE)
        _fragment_note(tmp_path, fragment)
        _fragment(tmp_path, "frag-1", title=PRIVATE_TITLE, tier=PrivacyTier.INTIMATE)

        _rewrite(tmp_path)

        assert _tree(tmp_path) == {}

    def test_a_thread_only_intimate_fragments_name_goes(self, tmp_path: Path) -> None:
        """Saying nothing about it is what the scan does today."""
        _thread(tmp_path, "Recovery")
        _fragment(
            tmp_path, "frag-int", tier=PrivacyTier.INTIMATE, threads=("Recovery",)
        )
        _scan_as_before_1311(tmp_path)

        _rewrite(tmp_path)

        assert "Recovery" not in _spelled(tmp_path)

    def test_a_second_run_finds_nothing(self, tmp_path: Path) -> None:
        """Cleaning is idempotent, report included."""
        for number in range(2):
            _fragment(
                tmp_path, f"frag-int{number}", tier=PrivacyTier.INTIMATE, tags=(TAG,)
            )
            _fragment(tmp_path, f"frag-open{number}", tags=("zine",))
        _fragment(tmp_path, "frag-both", tier=PrivacyTier.INTIMATE, tags=("zine",))
        _scan_as_before_1311(tmp_path)
        _rewrite(tmp_path)
        cleaned = _tree(tmp_path)

        result = _rewrite(tmp_path)

        assert "No compost note needs changing" in result.output
        assert _tree(tmp_path) == cleaned


class TestAMixedNoteIsRebuilt:
    """A valid source keeps its note, less the fragments it may not name."""

    def test_a_project_loses_the_intimate_fragment_and_keeps_the_rest(
        self, tmp_path: Path
    ) -> None:
        """Its id, its title and its date all go; the note stays in place."""
        _fragment(tmp_path, "frag-a", title="Zine layout", tags=("zine",))
        _fragment(tmp_path, "frag-b", title="Zine paper", tags=("zine",))
        _fragment(
            tmp_path,
            "frag-int",
            title=PRIVATE_TITLE,
            tier=PrivacyTier.INTIMATE,
            tags=("zine",),
            created=datetime(2025, 1, 1, 12, tzinfo=UTC),
        )
        (note,) = _scan_as_before_1311(tmp_path)
        assert PRIVATE_TITLE in note.read_text(encoding="utf-8")

        _rewrite(tmp_path)

        text = _spelled(tmp_path)
        assert PRIVATE_TITLE not in text
        assert "frag-int" not in text
        post = frontmatter.load(str(note))
        assert post["fragments"] == ["[[frag-a]]", "[[frag-b]]"]
        assert post["composted_date"] == "2026-04-01"
        silent = (date(2026, 4, 1) - LONG_AGO.date()).days
        assert post["reason"] == f"Project silent for {silent} days"
        assert "> Zine layout" in post.content

    def test_a_retitled_thread_takes_its_new_name(self, tmp_path: Path) -> None:
        """The filename held the old title, so rewriting in place would leak it."""
        _thread(tmp_path, "The affair")
        (note,) = _scan_as_before_1311(tmp_path)
        _thread(tmp_path, "Leaving well")

        _rewrite(tmp_path)

        assert not note.exists()
        renamed = tmp_path / COMPOST / "2026-04-01-Leaving-well.md"
        assert frontmatter.load(str(renamed))["reason"] == "Dormant for 455 days"
        assert "The affair" not in _spelled(tmp_path)
        assert "The-affair" not in _spelled(tmp_path)

    def test_a_new_name_never_lands_on_another_note(self, tmp_path: Path) -> None:
        """A second source may already hold the filename (#1334)."""
        other = _fragment(tmp_path, "frag-other", title="Leaving well")
        kept = _fragment_note(tmp_path, other)
        before = kept.read_bytes()
        retitled = _fragment(tmp_path, "frag-1", title="Leaving well")
        _fragment_note(tmp_path, retitled, title="The affair")

        _rewrite(tmp_path)

        assert kept.read_bytes() == before
        moved = tmp_path / COMPOST / "2026-04-01-Leaving-well-1.md"
        post = frontmatter.load(str(moved))
        assert post["original_fragment"] == "[[frag-1]]"
        assert post["verifier_reasoning"] == "It says the plan is over."
        assert len(_tree(tmp_path)) == 2

    def test_a_note_in_the_review_queue_stays_there(self, tmp_path: Path) -> None:
        """Rebuilding a note does not triage it."""
        for name in ("frag-a", "frag-b"):
            _fragment(tmp_path, name, tags=("zine",))
        _fragment(tmp_path, "frag-int", tier=PrivacyTier.INTIMATE, tags=("zine",))
        (note,) = _scan_as_before_1311(tmp_path, review=True)

        _rewrite(tmp_path)

        assert note.parent == tmp_path / REVIEW
        assert frontmatter.load(str(note))["tags"] == ["compost", "compost-review"]

    def test_a_silence_only_withheld_dates_explain_is_not_restated(
        self, tmp_path: Path
    ) -> None:
        """With no admitted fragment that old, there is no count to give."""
        later = datetime(2026, 6, 1, 12, tzinfo=UTC)
        for name in ("frag-a", "frag-b"):
            _fragment(tmp_path, name, tags=("zine",))
        _fragment(tmp_path, "frag-int", tier=PrivacyTier.INTIMATE, tags=("zine",))
        (note,) = _scan_as_before_1311(tmp_path)
        for name in ("frag-a", "frag-b"):
            _fragment(tmp_path, name, tags=("zine",), created=later)

        _rewrite(tmp_path)

        post = frontmatter.load(str(note))
        assert post["reason"] == ""
        assert "## Why it composted\n\nunknown\n" in post.content


class TestWhatIsLeftAlone:
    """Nothing the owner might miss is changed without being asked about."""

    def test_a_clean_vault_is_untouched(self, tmp_path: Path) -> None:
        """Valid notes survive byte for byte, and no change is offered."""
        _thread(tmp_path, "Letterpress")
        _fragment(tmp_path, "frag-t", threads=("Letterpress",))
        for name in ("frag-a", "frag-b"):
            _fragment(tmp_path, name, tags=("zine",))
        _fragment_note(tmp_path, _fragment(tmp_path, "frag-1", title="Letting go"))
        _scan_as_before_1311(tmp_path)
        before = _tree(tmp_path)
        assert len(before) == 4

        result = _rewrite(tmp_path)

        assert "No compost note needs changing" in result.output
        assert _tree(tmp_path) == before

    @pytest.mark.parametrize(
        "edit",
        [
            lambda text: text + "\nI still think about this.\n",
            lambda text: text.replace("tags:\n", "tags:\n- mine\n"),
            lambda text: text.replace("title: ", "mood: sad\ntitle: "),
            lambda text: text.replace(
                "## What energy remains\n", "## What energy remains\n\n> My words\n"
            ),
            lambda text: text.replace("'2026-04-01'", "last spring"),
        ],
    )
    def test_a_note_the_owner_edited_is_listed_and_not_changed(
        self, tmp_path: Path, edit: Callable[[str], str]
    ) -> None:
        """Their words would be lost, so they are asked to fix it."""
        for number in range(2):
            _fragment(
                tmp_path, f"frag-int{number}", tier=PrivacyTier.INTIMATE, tags=(TAG,)
            )
        (note,) = _scan_as_before_1311(tmp_path)
        original = note.read_text(encoding="utf-8")
        edited = edit(original)
        assert edited != original
        note.write_text(edited, encoding="utf-8")

        result = _rewrite(tmp_path)

        assert note.read_text(encoding="utf-8") == edited
        assert "Edited by hand" in result.output
        assert note.name in result.output

    def test_a_note_from_the_retired_keyword_detector_is_not_an_edit(
        self, tmp_path: Path
    ) -> None:
        """``matched_keywords`` was Creek's own key before FEAT-018."""
        fragment = _fragment(tmp_path, "frag-1", tier=PrivacyTier.INTIMATE)
        note = _fragment_note(tmp_path, fragment)
        post = frontmatter.load(str(note))
        post["matched_keywords"] = ["gave up"]
        note.write_text(frontmatter.dumps(post), encoding="utf-8")

        assert _plan(tmp_path).removals == (note,)

    @pytest.mark.parametrize("kind", ["fragment", "thread", "project"])
    def test_a_source_the_vault_does_not_hold_is_reported(
        self, tmp_path: Path, kind: str
    ) -> None:
        """Nothing says whether it was private, so neither guess is made."""
        note = CompostTracker(now=NOW).create_compost_note(
            CompostCandidate(source_type=kind, source_id="gone", title="G", reason="r"),
            tmp_path,
        )

        plan = _plan(tmp_path)

        assert plan.unverified == (note,)
        assert not plan.changes_anything

    def test_a_listed_fragment_the_vault_does_not_hold_is_reported(
        self, tmp_path: Path
    ) -> None:
        """The source is fine, but one of its fragments cannot be judged."""
        for name in ("frag-a", "frag-b", "frag-c"):
            _fragment(tmp_path, name, tags=("zine",))
        (note,) = _scan_as_before_1311(tmp_path)
        (tmp_path / "01-Fragments" / "Notes" / "frag-c.md").unlink()

        plan = _plan(tmp_path)

        assert plan.unverified == (note,)
        assert not plan.changes_anything

    def test_files_that_record_no_source_are_passed_over(self, tmp_path: Path) -> None:
        """An intimate-body stub and a damaged note are not compost notes."""
        stubs = tmp_path / COMPOST / "intimate-stubs"
        stubs.mkdir(parents=True)
        (stubs / "stub.md").write_text("---\ntype: stub\n---\nx\n", encoding="utf-8")
        (stubs / "bad.md").write_text("---\na: [\n---\nx\n", encoding="utf-8")

        assert _plan(tmp_path) == CompostRewritePlan((), (), (), (), False)


class TestTheReport:
    """``_Compost-Report.md`` spells every note's filename and title."""

    def test_a_line_for_a_note_somebody_deleted_is_cleared(
        self, tmp_path: Path
    ) -> None:
        """Deleting the note by hand left its name in the report."""
        for number in range(2):
            _fragment(
                tmp_path, f"frag-int{number}", tier=PrivacyTier.INTIMATE, tags=(TAG,)
            )
        (note,) = _scan_as_before_1311(tmp_path)
        note.unlink()
        assert _plan(tmp_path).report_stale

        _rewrite(tmp_path)

        assert TAG not in _spelled(tmp_path)

    def test_a_report_with_no_snapshot_is_not_judged(self, tmp_path: Path) -> None:
        """A file the owner rewrote lists nothing this can compare."""
        report = tmp_path / COMPOST / "_Compost-Report.md"
        report.parent.mkdir(parents=True)
        report.write_text("Mine.\n", encoding="utf-8")

        assert not _plan(tmp_path).report_stale


class TestTheCommand:
    """It lists before it changes anything."""

    @pytest.fixture
    def leaked(self, tmp_path: Path) -> Path:
        """A vault with one note to remove."""
        for number in range(2):
            _fragment(
                tmp_path, f"frag-int{number}", tier=PrivacyTier.INTIMATE, tags=(TAG,)
            )
        _scan_as_before_1311(tmp_path)
        return tmp_path

    def test_without_apply_it_lists_the_same_changes_and_writes_nothing(
        self, leaked: Path
    ) -> None:
        """The preview names what a real run removes, and creates no lock file."""
        before = _tree(leaked)

        preview = _rewrite(leaked, "--yes")

        assert _tree(leaked) == before
        assert not (leaked / "00-Creek-Meta").exists()
        assert f"{COMPOST}/2026-04-01-{TAG}.md" in preview.output
        assert "Pass --apply" in preview.output
        applied = _rewrite(leaked)
        listed = preview.output.split("Nothing written")[0]
        assert applied.output.startswith(listed)

    def test_answering_no_writes_nothing(self, leaked: Path) -> None:
        """The confirmation is a real choice."""
        before = _tree(leaked)

        result = runner.invoke(
            app, ["compost", "rewrite", "--vault", str(leaked), "--apply"], input="n\n"
        )

        assert result.exit_code == 0, result.output
        assert "Aborted" in result.output
        assert _tree(leaked) == before

    def test_a_vault_that_changed_since_the_list_was_shown_is_refused(
        self, leaked: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the plan that was agreed to is carried out."""

        def _change_then_agree(*_args: object, **_kwargs: object) -> bool:
            for number in range(2):
                _fragment(leaked, f"frag-int{number}", tags=(TAG,))
            return True

        monkeypatch.setattr(cli, "_confirm", _change_then_agree)
        before = _tree(leaked)

        result = runner.invoke(
            app, ["compost", "rewrite", "--vault", str(leaked), "--apply"]
        )

        assert result.exit_code == 1
        assert "The vault changed" in result.output
        assert _tree(leaked) == before


def test_applying_uses_the_clock_it_is_given(tmp_path: Path) -> None:
    """The report is dated by the caller's clock, as the scan's is."""
    for number in range(2):
        _fragment(tmp_path, f"frag-int{number}", tier=PrivacyTier.INTIMATE, tags=(TAG,))
    _scan_as_before_1311(tmp_path)

    apply_compost_rewrite(
        tmp_path, _plan(tmp_path), now=datetime(2027, 2, 3, 12, tzinfo=UTC)
    )

    report = tmp_path / COMPOST / "_Compost-Report.md"
    assert "generated: 2027-02-03" in report.read_text(encoding="utf-8")
