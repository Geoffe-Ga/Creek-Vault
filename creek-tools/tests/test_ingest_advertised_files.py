"""Every kind of file the docs name is read, however it arrives (#2398, #2400, #2401).

Each ingestor kept its own list of endings, and an upload kept a third. They had
drifted: ``.markdown`` was read as an upload and skipped in a folder, ``.tif``
was known nowhere, and ``--type code`` read one language of the several the docs
name.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from creek.ingest import INGESTOR_REGISTRY
from creek.ingest.base import assemble_ingested_fragment
from creek.ingest.documents import (
    SUPPORTED_EXTENSIONS,
    _detect_scanned_pdf,
)
from creek.ingest.gdrive import _EXTENSION_ROUTES
from creek.ingest.generic import SOURCE_CODE_EXTENSIONS, GenericIngestor
from creek.ingest.images import IMAGE_EXTENSIONS
from creek.ingest.markdown import MARKDOWN_EXTENSIONS
from creek.vault.writer import _PLATFORM_SUBFOLDER

if TYPE_CHECKING:
    from pathlib import Path

    from creek.ingest.base import IngestedFragment


@pytest.mark.parametrize(
    ("source_type", "extensions"),
    [
        ("markdown", MARKDOWN_EXTENSIONS),
        ("image", IMAGE_EXTENSIONS),
        ("document", SUPPORTED_EXTENSIONS),
    ],
)
def test_a_folder_and_an_upload_know_the_same_endings(
    source_type: str, extensions: frozenset[str]
) -> None:
    """The routing table and each ingestor's own list cannot drift again."""
    routed = {ext for ext, route in _EXTENSION_ROUTES.items() if route == source_type}
    assert routed == set(extensions)


@pytest.mark.parametrize("name", ["page.markdown", "page.md"])
def test_markdown_is_found_in_a_folder_by_any_ending(tmp_path: Path, name: str) -> None:
    """A folder is searched for the endings an upload accepts."""
    (tmp_path / name).write_text("# Page\n\nWords.", encoding="utf-8")

    (raw,) = INGESTOR_REGISTRY["markdown"]().discover(tmp_path)

    assert raw.path.name == name


@pytest.mark.parametrize(
    ("text", "pages", "scanned"),
    [
        ("", 1, True),
        (" \n\x0c", 1, True),
        ("Paid in full.", 1, False),
        ("", 0, False),
        ("Paid in full.", 2, True),
        ("x" * 100, 2, False),
    ],
)
def test_one_page_is_a_scan_only_when_it_has_no_text(
    text: str, pages: int, scanned: bool
) -> None:
    """A scanned letter goes to OCR; a one-line receipt with real text does not."""
    assert _detect_scanned_pdf(text, page_count=pages) is scanned


def _read(source_type: str, source: Path) -> list[IngestedFragment]:
    """Ingest *source* with one ingestor and assemble what it made.

    Args:
        source_type: The registry key.
        source: A file or folder.

    Returns:
        The assembled fragments.
    """
    result = INGESTOR_REGISTRY[source_type]().ingest(source)
    assert result.errors == []
    return [assemble_ingested_fragment(parsed) for parsed in result.fragments]


@pytest.mark.parametrize("extension", [".ts", ".go", ".rs", ".sql"])
def test_a_program_is_one_technical_note(tmp_path: Path, extension: str) -> None:
    """``--type code`` keeps the whole file, and files it with other code."""
    program = tmp_path / f"lantern{extension}"
    program.write_text("light the lantern", encoding="utf-8")

    (note,) = _read("code", tmp_path)

    assert _PLATFORM_SUBFOLDER[note.fragment.source.platform] == "Technical"
    assert note.fragment.title == program.name
    assert note.body == f"```{extension[1:]}\nlight the lantern\n```"


@pytest.mark.parametrize("extension", [".ts", ".py"])
def test_an_uploaded_program_is_filed_as_code_too(
    tmp_path: Path, extension: str
) -> None:
    """An upload hands one file to the fallback, which knows a program."""
    program = tmp_path / f"lantern{extension}"
    program.write_text("light = 1", encoding="utf-8")

    (note,) = _read("generic", program)

    assert note.fragment.source.platform == "code"


def test_a_program_has_one_id_whichever_reader_takes_it(tmp_path: Path) -> None:
    """Reading a file again another way must not file it twice."""
    (tmp_path / "lantern.go").write_text("package main", encoding="utf-8")

    (by_code,) = _read("code", tmp_path)
    (by_fallback,) = _read("generic", tmp_path)

    assert by_code.fragment.id == by_fallback.fragment.id


def test_a_program_is_dated_by_its_first_commit(tmp_path: Path) -> None:
    """A clone writes every file today; the note keeps the day it was written."""
    for name, text in (("lantern.go", "package main"), ("lantern.py", '"""Light."""')):
        (tmp_path / name).write_text(text, encoding="utf-8")
    written = "2021-03-04T05:06:07+00:00"
    who = ("-c", "user.name=Ada", "-c", "user.email=ada@example.org")
    for args in (("init", "-q"), ("add", "."), (*who, "commit", "-qm", "Light")):
        subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            env=os.environ
            | {"GIT_AUTHOR_DATE": written, "GIT_COMMITTER_DATE": written},
        )
    (tmp_path / "loose").mkdir()
    (tmp_path / "loose" / "new.go").write_text("package main", encoding="utf-8")

    dated = {
        (note.fragment.title, note.fragment.authored_at.year)
        for note in _read("code", tmp_path)
        if note.fragment.authored_at is not None
    }

    assert ("lantern.go", 2021) in dated
    assert ("new.go", datetime.now(UTC).year) in dated


def test_a_program_holding_a_code_fence_stays_in_one_block(tmp_path: Path) -> None:
    """The fence around a file is longer than any fence in it."""
    program = tmp_path / "docs.ts"
    program.write_text("/*\n```ts\nx\n```\n*/", encoding="utf-8")

    (note,) = _read("generic", program)

    assert note.body.startswith("````ts\n")
    assert note.body.endswith("\n````")


def test_anything_else_is_still_unsorted(tmp_path: Path) -> None:
    """An unknown ending keeps its place and its title."""
    (tmp_path / "log.org").write_text("words", encoding="utf-8")

    (note,) = _read("generic", tmp_path)

    assert note.fragment.source.platform == "other"
    assert note.fragment.title == "log"
    assert ".org" not in SOURCE_CODE_EXTENSIONS
    assert isinstance(INGESTOR_REGISTRY["generic"](), GenericIngestor)
