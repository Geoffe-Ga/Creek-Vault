"""Regenerating the voice-skill tree: what it removes, reports and records.

Three halves of one promise. ``creek lint`` tells an owner that a skill tree
predates its privacy gate and names a command (#1280), that command really does
clear what the gate would refuse, and an elevated run records which fragments
it quoted, from the command line (#1281) and over MCP (#2377).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.generate.skills import (
    DEFAULT_MIN_THREAD_FRAGMENTS,
    SkillTreeGenerator,
    generated_skill_files,
)
from creek.lint.checks.stale_skills import CEILING_GATE, MEMBER_TIER_GATE, run
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.skills import skills_refresh_tool
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

    from click.testing import Result

runner = CliRunner()

PRIVATE_THREAD = "Affair recovery"
PRIVATE_SLUG = "affair-recovery"


def _write_fragment(
    vault: Path,
    fragment_id: str,
    tier: PrivacyTier,
    *,
    threads: tuple[str, ...] = (),
) -> None:
    """Write a fragment long enough to be quoted, linked to *threads*."""
    write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=fragment_id,
            title=f"Title of {fragment_id}",
            source=FragmentSource(platform=SourcePlatform.JOURNAL),
            created=datetime(2026, 5, 1, tzinfo=UTC),
            privacy_tier=tier,
            frequency={"primary": "F3"},
            threads=[f"[[{title}]]" for title in threads],
        ),
        body=f"This passage of {fragment_id} " + "keeps on going " * 12 + "here.",
    )


def _write_thread(vault: Path, title: str) -> None:
    """Write a thread large enough to earn a skill of its own."""
    folder = vault / "02-Threads"
    folder.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(
        content="",
        type="thread",
        id=f"thread-{title.lower().replace(' ', '-')}",
        title=title,
        status="active",
        first_seen="2026-01-01",
        last_seen="2026-05-01",
        fragment_count=DEFAULT_MIN_THREAD_FRAGMENTS + 1,
        description="",
    )
    (folder / f"{title}.md").write_text(frontmatter.dumps(post), encoding="utf-8")


def _generate(vault: Path, *args: str) -> Result:
    """Run ``creek skills generate`` over *vault*."""
    result = runner.invoke(
        app, ["skills", "generate", "--generate", "--vault", str(vault), *args]
    )
    assert result.exit_code == 0, result.output
    return result


def _privacy_audit(vault: Path) -> list[dict[str, object]]:
    """Read ``privacy.jsonl`` back, or nothing when it was never written."""
    log = vault / "00-Creek-Meta" / "audit" / "privacy.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _fail_at_threads(*_args: object) -> list[Path]:
    """Stand in for the thread step, which runs after passages are quoted."""
    msg = "disk full"
    raise OSError(msg)


def _redate(path: Path, when: datetime | None) -> None:
    """Restamp a generated skill as written at *when*, or drop its stamp."""
    post = frontmatter.load(str(path))
    if when is None:
        del post.metadata["generated_date"]
    else:
        post["generated_date"] = when.isoformat()
    path.write_text(frontmatter.dumps(post), encoding="utf-8")


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault whose one thread is named by a personal fragment."""
    _write_fragment(tmp_path, "frag-open", PrivacyTier.OPEN)
    _write_fragment(
        tmp_path, "frag-personal", PrivacyTier.PERSONAL, threads=(PRIVATE_THREAD,)
    )
    _write_thread(tmp_path, PRIVATE_THREAD)
    return tmp_path


class TestRegenerationReplacesTheTree:
    """#1280: overwriting alone left the withheld thread's file behind."""

    def test_a_thread_now_above_the_ceiling_loses_its_file(self, vault: Path) -> None:
        """An elevated run writes it; the default run after it removes it."""
        skill = vault / "creek-skills" / "threads" / f"{PRIVATE_SLUG}.SKILL.md"
        _generate(vault, "--include-tier", "personal")
        assert skill.exists()

        _generate(vault)

        assert not skill.exists()
        names = [path.name for path in (vault / "creek-skills").rglob("*")]
        assert not [name for name in names if PRIVATE_SLUG in name]
        assert (vault / "creek-skills" / "frequencies" / "F3.SKILL.md").exists()

    def test_a_renamed_thread_leaves_no_file_under_its_old_name(
        self, tmp_path: Path
    ) -> None:
        """The slug follows the title, so a retitled thread used to have two."""
        _write_fragment(tmp_path, "frag-a", PrivacyTier.OPEN, threads=("Old", "New"))
        _write_thread(tmp_path, "Old")
        _generate(tmp_path)
        (tmp_path / "02-Threads" / "Old.md").unlink()
        _write_thread(tmp_path, "New")

        _generate(tmp_path)

        threads = tmp_path / "creek-skills" / "threads"
        assert [path.name for path in threads.iterdir()] == ["new.SKILL.md"]

    def test_the_other_variant_is_left_alone(self, vault: Path) -> None:
        """The two variants share a folder by design (#353)."""
        _generate(vault, "--include-tier", "personal")

        _generate(vault, "--signature-only")

        threads = vault / "creek-skills" / "threads"
        assert [path.name for path in threads.iterdir()] == [f"{PRIVATE_SLUG}.SKILL.md"]

    def test_a_skill_somebody_wrote_is_kept(self, vault: Path) -> None:
        """Only a file that says Creek generated it is Creek's to remove."""
        threads = vault / "creek-skills" / "threads"
        threads.mkdir(parents=True)
        mine = threads / "mine.SKILL.md"
        mine.write_text("---\ntype: skill\n---\nMy own.\n", encoding="utf-8")
        elsewhere = vault / "creek-skills" / "drafts" / "x.SKILL.md"
        elsewhere.parent.mkdir()
        elsewhere.write_text(
            "---\ntype: skill\ncategory: thread\n---\n", encoding="utf-8"
        )

        _generate(vault)

        assert mine.exists()
        assert elsewhere.exists()

    def test_a_linked_folder_is_not_reached_through(
        self, vault: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """A generated skill outside the tree is not this run's to remove."""
        outside = tmp_path_factory.mktemp("outside")
        kept = outside / "old.SKILL.md"
        kept.write_text("---\ntype: skill\ncategory: eddy\n---\n", encoding="utf-8")
        tree = vault / "creek-skills"
        tree.mkdir()
        (tree / "eddies").symlink_to(outside, target_is_directory=True)

        _generate(vault)

        assert kept.exists()
        assert generated_skill_files(tree, ".SKILL.md")


class TestStaleSkillsCheck:
    """#1280: a tree written before the gate is reported, and a fresh one is not."""

    def test_a_fresh_tree_and_an_absent_one_are_clean(self, vault: Path) -> None:
        """Neither a run made today nor a vault with no tree reports anything."""
        assert run(vault).findings == []

        _generate(vault)
        _generate(vault, "--signature-only")

        assert run(vault).findings == []

    def test_an_old_tree_is_reported_and_the_named_command_clears_it(
        self, vault: Path
    ) -> None:
        """The remedy is true, thread files included, and names no thread."""
        _generate(vault, "--include-tier", "personal")
        for path in (vault / "creek-skills").rglob("*.SKILL.md"):
            _redate(path, CEILING_GATE - timedelta(days=30))

        result = run(vault)

        text = "\n".join([result.summary, *result.findings])
        assert "- `creek-skills/threads/`: 1 `*.SKILL.md` file(s)" in text
        assert "`creek skills generate --generate`" in text
        assert PRIVATE_THREAD not in text
        assert PRIVATE_SLUG not in text
        assert "frag-" not in text

        _generate(vault)

        assert run(vault).findings == []

    def test_each_variant_is_given_its_own_command(self, vault: Path) -> None:
        """A plain run does not touch signature files, so naming it would be wrong."""
        _generate(vault, "--signature-only")
        for path in (vault / "creek-skills").rglob("*.SIGNATURE.md"):
            _redate(path, None)

        findings = run(vault).findings

        assert findings
        assert all("--generate --signature-only`" in line for line in findings)

    @pytest.mark.parametrize(
        ("folder", "category", "gate"),
        [
            ("frequencies", "frequency", CEILING_GATE),
            ("threads", "thread", MEMBER_TIER_GATE),
            ("eddies", "eddy", MEMBER_TIER_GATE),
        ],
    )
    def test_the_gate_is_the_one_that_covers_the_folder(
        self, tmp_path: Path, folder: str, category: str, gate: datetime
    ) -> None:
        """Threads and eddies were gated a day later than passages were."""
        target = tmp_path / "creek-skills" / folder / "x.SKILL.md"
        target.parent.mkdir(parents=True)
        target.write_text(
            f"---\ntype: skill\ncategory: {category}\n---\n", encoding="utf-8"
        )
        _redate(target, gate)
        assert run(tmp_path).findings == []

        _redate(target, gate - timedelta(seconds=1))
        assert len(run(tmp_path).findings) == 1

    @pytest.mark.parametrize(
        ("stamp", "stale"),
        [
            ("2026-06-03", True),
            ("2026-06-03 10:00:00", True),
            ("2027-01-01 10:00:00", False),
            ("not a date", True),
        ],
    )
    def test_a_stamp_yaml_reads_differently_is_still_judged(
        self, tmp_path: Path, stamp: str, stale: bool
    ) -> None:
        """An unquoted stamp arrives as a date object, and junk counts as none."""
        target = tmp_path / "creek-skills" / "phases" / "rising.SKILL.md"
        target.parent.mkdir(parents=True)
        target.write_text(
            f"---\ntype: skill\ncategory: phase\ngenerated_date: {stamp}\n---\n",
            encoding="utf-8",
        )

        assert bool(run(tmp_path).findings) is stale


class TestElevatedRunIsAuditedWithItsScope:
    """#1281: the entry used to say "elevated" over an empty list, always."""

    def test_the_entry_lists_the_fragments_that_were_quoted(self, vault: Path) -> None:
        """Both, because both reached the tree. The verb and tier are unchanged."""
        _generate(vault, "--include-tier", "personal")

        (entry,) = _privacy_audit(vault)

        assert entry["command"] == "skills"
        assert entry["include_tier"] == "personal"
        assert entry["fragment_ids"] == ["frag-open", "frag-personal"]

    def test_an_admitted_fragment_that_was_not_quoted_is_not_listed(
        self, vault: Path
    ) -> None:
        """A signature-only run quotes nothing, whatever its ceiling admits."""
        _generate(vault, "--include-tier", "personal", "--signature-only")

        (entry,) = _privacy_audit(vault)

        assert entry["fragment_ids"] == []

    def test_a_run_at_the_default_ceiling_writes_no_entry(self, vault: Path) -> None:
        """Nothing was elevated, so there is nothing to record."""
        _generate(vault)
        _generate(vault, "--include-tier", "open")

        assert _privacy_audit(vault) == []

    def test_raising_the_ceiling_without_generating_is_still_recorded(
        self, vault: Path
    ) -> None:
        """Nothing was read, and the empty list says so."""
        result = runner.invoke(
            app, ["skills", "generate", "--vault", str(vault), "--include-tier", "all"]
        )
        assert result.exit_code == 0, result.output

        (entry,) = _privacy_audit(vault)

        assert entry["fragment_ids"] == []
        assert not (vault / "creek-skills").exists()

    def test_a_run_that_fails_partway_records_what_it_had_quoted(
        self, vault: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The frequency skills were on disk when the thread step failed."""
        monkeypatch.setattr(
            SkillTreeGenerator, "_generate_thread_skills", _fail_at_threads
        )

        result = runner.invoke(
            app,
            [
                "skills",
                "generate",
                "--generate",
                "--vault",
                str(vault),
                "--include-tier",
                "personal",
            ],
        )

        assert isinstance(result.exception, OSError)
        (entry,) = _privacy_audit(vault)
        assert entry["fragment_ids"] == ["frag-open", "frag-personal"]


class TestRefreshOverMcpIsAuditedWithItsScope:
    """#2377: a tree regenerated over MCP left no line in ``privacy.jsonl``."""

    @pytest.mark.parametrize(
        "ceiling", [TierCeiling.PERSONAL, TierCeiling.INTIMATE, TierCeiling.ALL]
    )
    def test_a_refresh_above_open_lists_the_fragments_that_were_quoted(
        self, vault: Path, ceiling: TierCeiling
    ) -> None:
        """One entry, naming the tool, who asked, and both quoted fragments.

        The intimate fragment is never quoted over MCP, so it is not listed
        even where the ceiling would admit it.
        """
        _write_fragment(vault, "frag-intimate", PrivacyTier.INTIMATE)

        skills_refresh_tool(
            vault_path=vault, privacy_tier_ceiling=ceiling, consumer="crawdad"
        )

        (entry,) = _privacy_audit(vault)
        assert entry["command"] == "creek.skills.refresh"
        assert entry["operator"] == "crawdad"
        assert entry["include_tier"] == ceiling.value
        assert entry["fragment_ids"] == ["frag-open", "frag-personal"]

    def test_a_refresh_at_open_writes_no_entry(self, vault: Path) -> None:
        """The tree is written, and nothing was elevated to record."""
        result = skills_refresh_tool(
            vault_path=vault, privacy_tier_ceiling=TierCeiling.OPEN
        )

        assert result["skill_count"] > 0
        assert _privacy_audit(vault) == []

    def test_a_refresh_that_fails_partway_records_what_it_had_quoted(
        self, vault: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The frequency skills were on disk when the thread step failed."""
        monkeypatch.setattr(
            SkillTreeGenerator, "_generate_thread_skills", _fail_at_threads
        )

        with pytest.raises(OSError, match="disk full"):
            skills_refresh_tool(
                vault_path=vault, privacy_tier_ceiling=TierCeiling.PERSONAL
            )

        (entry,) = _privacy_audit(vault)
        assert entry["fragment_ids"] == ["frag-open", "frag-personal"]
        assert (vault / "creek-skills" / "frequencies" / "F3.SKILL.md").exists()
