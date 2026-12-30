"""What a blind ``except Exception`` used to hide, and what still must hold (#1406).

Each site here caught everything. The tests of the first group show a failure
that was swallowed whole; the rest pin that a narrowed guard still answers for
every way a file can be broken.
"""

from __future__ import annotations

import logging
import shutil
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.clean.hygiene import DuplicateScanner, OrphanScanner
from creek.cli import app
from creek.ingest.images import PytesseractOcrEngine
from creek.ingest.markdown import MarkdownIngestor
from creek.ingest.refresh import refresh_authored_dates
from creek.models import PrivacyTier
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, PARSER_FAULTS
from creek_mcp.httpapi import letters
from creek_mcp.tier_ceiling import TierCeiling, to_privacy_override
from creek_mcp.tools import reflect

if TYPE_CHECKING:
    from pathlib import Path
    from typing import NoReturn

_BODY = "Invented words about a quiet morning by the harbour."

_BROKEN_HEADERS = {
    "a colon in a title": "title: Monday: the visit",
    "a key that is not text": "2024-05-01: x",
    "a date that does not exist": "created: 2024-13-45",
    "a yes or no that is neither": "draft: !!bool maybe",
    "a number that is empty": "n: !!int ''",
    "a moment that is not one": "at: !!timestamp soon",
}
"""One header for each kind of error a parse can raise."""

_broken = pytest.mark.parametrize(
    "header", _BROKEN_HEADERS.values(), ids=_BROKEN_HEADERS.keys()
)


def _note(path: Path, header: str, body: str = _BODY) -> Path:
    """Write a note whose front matter is *header*, broken or not."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{header}\n---\n{body}\n", encoding="utf-8")
    return path


def _header_of(note: Path) -> dict[str, object]:
    """Ingest *note* and return the front matter Creek gives it."""
    ingestor = MarkdownIngestor()
    [fragment] = ingestor.parse(ingestor.discover(note)[0])
    assert _BODY in fragment.content
    return ingestor.generate_frontmatter(fragment)


def _warnings(caplog: pytest.LogCaptureFixture) -> str:
    """Return the lines logged at warning or above, which a server prints."""
    return "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    )


# --- What was hidden ---------------------------------------------------------


@_broken
def test_a_privacy_mark_survives_a_header_that_cannot_be_read(
    tmp_path: Path, header: str
) -> None:
    """The owner wrote ``intimate``; a slip elsewhere in the header lost it."""
    note = _note(tmp_path / "note.md", f"{header}\nprivacy_tier: intimate")

    assert _header_of(note)["privacy_tier"] == PrivacyTier.INTIMATE.value


def test_the_note_is_filed_as_intimate_in_the_vault(tmp_path: Path) -> None:
    """End to end: it was filed as ``personal``, which a cloud model may read."""
    vault = tmp_path / "vault"
    source = _note(
        tmp_path / "src" / "note.md",
        "title: Monday: the visit\nprivacy_tier: intimate",
    )
    run = CliRunner()
    assert run.invoke(app, ["init", "--vault", str(vault)]).exit_code == 0

    result = run.invoke(
        app,
        f"ingest --type markdown --input {source.parent} --vault {vault} --yes",
    )

    assert result.exit_code == 0, result.output
    [filed] = (vault / "01-Fragments").rglob("*.md")
    assert frontmatter.load(str(filed))["privacy_tier"] == PrivacyTier.INTIMATE.value


def test_a_broken_header_without_a_mark_gets_none(tmp_path: Path) -> None:
    """Words in the body are not a mark, and neither is a slip on its own."""
    note = _note(
        tmp_path / "note.md",
        "title: Monday: the visit",
        f"{_BODY}\n\nprivacy_tier: intimate is how you mark a note.",
    )

    assert "privacy_tier" not in _header_of(note)


def test_the_warning_names_the_file_and_not_its_words(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The old warning named no file. A YAML error quotes the line it broke on."""
    note = _note(tmp_path / "note.md", "title: zz-secret-zz: x\nprivacy_tier: intimate")

    _header_of(note)

    assert str(note) in _warnings(caplog)
    assert "zz-secret-zz" not in caplog.text


def test_a_source_that_cannot_be_opened_is_an_error_not_a_dateless_one(
    tmp_path: Path,
) -> None:
    """``--refresh-dates`` said "no source date" for a file it never read."""
    source = tmp_path / "broken.docx"
    source.write_bytes(b"not a real docx")
    _note(
        tmp_path / "vault" / "01-Fragments" / "Notes" / "a.md",
        f"id: frag-aaaaaaaaaaaa\ntitle: a\ntype: fragment\n"
        f"source:\n  platform: document\n  original_file: {source}",
    )

    result = refresh_authored_dates(tmp_path / "vault")

    assert result.no_date_found == 0
    assert result.scanned == 1
    assert len(result.errors) == 1
    assert "a.md" in result.errors[0]


def test_an_unusable_tesseract_does_not_end_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pytesseract answers a version it can't use with ``SystemExit``.

    That is no ``Exception``, so the blind guard let it through and it would
    have ended ``creek`` itself.
    """
    import pytesseract

    def _too_old() -> object:
        """Refuse the way pytesseract does."""
        message = 'Invalid tesseract version: "2.0"'
        raise SystemExit(message)

    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(pytesseract, "get_tesseract_version", _too_old)

    assert PytesseractOcrEngine().is_available() is False


def test_lost_grounding_is_logged_where_a_server_prints_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The line that makes a grounding failure findable was logged at debug."""
    from creek.author.agents import RetrievalSpecialist

    def _raise(*_args: object, **_kwargs: object) -> NoReturn:
        """Fail as a broken corpus might, quoting it."""
        message = "zz-secret-zz"
        raise RuntimeError(message)

    monkeypatch.setattr(RetrievalSpecialist, "gather", _raise)

    with caplog.at_level(logging.DEBUG):
        reflect._default_retrieve(
            "words", tmp_path, to_privacy_override(TierCeiling.OPEN)
        )
        reflect._related(["a"], tmp_path, TierCeiling.OPEN, _raise)
        letters._related(_raise, tmp_path, "words", TierCeiling.OPEN, PrivacyTier.OPEN)

    assert _warnings(caplog).splitlines() == [
        "Grounding degraded to none (RuntimeError)",
        "Related compiled layer degraded to none (RuntimeError)",
        "Letter related surfaces degraded to none (RuntimeError)",
    ]
    assert "zz-secret-zz" not in caplog.text


# --- What still holds --------------------------------------------------------


@_broken
def test_each_broken_header_raises_what_the_guard_lists(
    tmp_path: Path, header: str
) -> None:
    """The list is real: every member kind here comes out of a parse."""
    note = _note(tmp_path / "note.md", header)

    with pytest.raises((*FRONTMATTER_LOAD_ERRORS, *PARSER_FAULTS)):
        frontmatter.load(str(note))


@_broken
def test_one_broken_note_stops_no_scan(tmp_path: Path, header: str) -> None:
    """The scans go on past a broken note, and still report the sound ones."""
    folder = tmp_path / "01-Fragments" / "Notes"
    created = f"created: '{datetime(2020, 1, 1, tzinfo=UTC).isoformat()}'"
    _note(folder / "a.md", created)
    _note(folder / "b.md", created)
    _note(folder / "broken.md", header)

    duplicates = DuplicateScanner().scan(tmp_path)
    assert duplicates.total_fragments == 3
    assert len(duplicates.candidates) == 1

    orphans = OrphanScanner(age_days=30)
    now = datetime.now(tz=UTC)
    assert orphans._is_old_enough(folder / "a.md", now) is True
    assert orphans._is_old_enough(folder / "broken.md", now) is False


@_broken
def test_a_reflection_skips_a_broken_note(tmp_path: Path, header: str) -> None:
    """Its corpus read keeps its answer for a file it can't parse: none."""
    note = _note(tmp_path / "note.md", header)

    assert reflect._read_document(note, tmp_path) is None


@pytest.mark.parametrize("exhausted", [RecursionError, MemoryError])
def test_a_note_that_exhausts_the_parser_costs_only_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exhausted: type[Exception]
) -> None:
    """How deep is too deep depends on the build, so the parser is stood in for."""

    def _exhaust(*_args: object, **_kwargs: object) -> NoReturn:
        """Run out, as a hostile header makes PyYAML do."""
        raise exhausted

    note = _note(tmp_path / "01-Fragments" / "note.md", "privacy_tier: intimate")
    monkeypatch.setattr(frontmatter, "load", _exhaust)
    monkeypatch.setattr(frontmatter, "loads", _exhaust)

    assert _header_of(note)["privacy_tier"] == PrivacyTier.INTIMATE.value
    assert DuplicateScanner().scan(tmp_path).candidates == []
    assert reflect._read_document(note, tmp_path) is None
