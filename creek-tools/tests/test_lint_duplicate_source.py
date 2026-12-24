"""``creek lint --check duplicate-source`` (#1384).

Before #1304 two ingestors could both keep a fragment for one source file. The
check has to find those and leave alone the many ingestors that correctly write
several fragments for one file.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from creek.ingest.pipeline import derive_source_key
from creek.lint.checks.duplicate_source import run
from creek.models import Fragment, FragmentSource, SourcePlatform
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

LOG = "/home/me/notes/log.txt"


def _write(
    vault: Path,
    fragment_id: str,
    platform: SourcePlatform,
    *,
    source: str | None = LOG,
    authored_at: datetime | None = None,
    body: str = "Hello.",
) -> Path:
    """Write one fragment recorded as coming from *source*."""
    return write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=fragment_id,
            title=f"SECRET title of {fragment_id}",
            source=FragmentSource(platform=platform, original_file=source),
            created=datetime(2026, 5, 1, tzinfo=UTC),
            authored_at=authored_at,
        ),
        body=body,
    )


def test_a_vault_with_one_fragment_per_file_is_clean(tmp_path: Path) -> None:
    """The ordinary case reports nothing."""
    _write(tmp_path, "frag-a", SourcePlatform.MARKDOWN, source="/n/a.md")
    _write(tmp_path, "frag-b", SourcePlatform.MARKDOWN, source="/n/b.md")

    result = run(tmp_path)

    assert result.findings == []
    assert result.summary.startswith("0 ")


def test_a_pair_from_two_ingestors_is_reported_with_enough_to_act_on(
    tmp_path: Path,
) -> None:
    """Exactly that pair, each with its id, path, platform and body length."""
    _write(tmp_path, "frag-code", SourcePlatform.CODE, body="x" * 40)
    _write(tmp_path, "frag-md", SourcePlatform.MARKDOWN, body="x" * 31)
    _write(tmp_path, "frag-other", SourcePlatform.MARKDOWN, source="/n/else.md")

    result = run(tmp_path)

    key = derive_source_key(LOG, tmp_path)
    assert result.findings == [
        f"- `{key}` — `frag-code` (`01-Fragments/Notes/frag-code.md`, "
        "platform code, 40 characters)",
        f"- `{key}` — `frag-md` (`01-Fragments/Notes/frag-md.md`, "
        "platform markdown, 31 characters)",
    ]
    assert result.summary.startswith("1 ")


def test_many_fragments_from_one_ingestor_are_not_duplication(tmp_path: Path) -> None:
    """A workbook's sheets, or a module's functions, share one platform."""
    for sheet in range(4):
        _write(tmp_path, f"frag-sheet{sheet}", SourcePlatform.SPREADSHEET)

    assert run(tmp_path).findings == []


def test_the_document_and_generic_pair_is_told_apart_by_its_date(
    tmp_path: Path,
) -> None:
    """Both wrote ``other`` for a ``.txt`` file, and only one dated it (#1304)."""
    _write(tmp_path, "frag-document", SourcePlatform.OTHER)
    _write(
        tmp_path,
        "frag-generic",
        SourcePlatform.OTHER,
        authored_at=datetime(2026, 4, 1, tzinfo=UTC),
    )

    assert len(run(tmp_path).findings) == 2


def test_a_date_on_some_pieces_means_nothing_for_other_platforms(
    tmp_path: Path,
) -> None:
    """A dated and an undated turn of one conversation have one writer."""
    _write(tmp_path, "frag-turn1", SourcePlatform.CLAUDE)
    _write(
        tmp_path,
        "frag-turn2",
        SourcePlatform.CLAUDE,
        authored_at=datetime(2026, 4, 1, tzinfo=UTC),
    )

    assert run(tmp_path).findings == []


def test_old_and_new_spellings_of_one_path_are_one_file(tmp_path: Path) -> None:
    """A stray keeps the host path its winner's key was derived from (#1575)."""
    key = derive_source_key(LOG, tmp_path)
    _write(tmp_path, "frag-stray", SourcePlatform.CODE)
    _write(tmp_path, "frag-winner", SourcePlatform.MARKDOWN, source=key)

    assert len(run(tmp_path).findings) == 2


def test_the_report_holds_no_host_path_and_no_title(tmp_path: Path) -> None:
    """``creek state`` appends it verbatim, so it names neither."""
    _write(tmp_path, "frag-code", SourcePlatform.CODE)
    _write(tmp_path, "frag-md", SourcePlatform.MARKDOWN)

    text = "\n".join(run(tmp_path).findings)

    assert text
    assert "/home/me" not in text
    assert str(tmp_path) not in text
    assert "SECRET" not in text


def test_fragments_without_a_source_file_are_not_grouped(tmp_path: Path) -> None:
    """Nothing says two notes with no recorded file came from the same one."""
    _write(tmp_path, "frag-a", SourcePlatform.CODE, source=None)
    _write(tmp_path, "frag-b", SourcePlatform.MARKDOWN, source=None)
    notes = tmp_path / "01-Fragments" / "Notes"
    (notes / "plain.md").write_text("no header\n", encoding="utf-8")

    assert run(tmp_path).findings == []


def test_the_check_changes_nothing(tmp_path: Path) -> None:
    """Which copy to keep is the owner's call."""
    paths = [
        _write(tmp_path, "frag-code", SourcePlatform.CODE),
        _write(tmp_path, "frag-md", SourcePlatform.MARKDOWN),
    ]
    before = [path.read_bytes() for path in paths]

    assert run(tmp_path).findings

    assert [path.read_bytes() for path in paths] == before
