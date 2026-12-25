"""An export is read the way the platform ships it (#2396).

Each test runs the command a person would type, because the class-level tests
passed for as long as the documented ``.zip`` commands created nothing.
"""

from __future__ import annotations

import zipfile
from typing import TYPE_CHECKING, Final

import pytest
from typer.testing import CliRunner

from creek.ingest import INGESTOR_REGISTRY
from creek.ingest.archive import (
    ArchiveLimits,
    ArchiveRefusedError,
    extract_archive,
)
from creek.ingest.base import PartialDiscoveryError
from creek.ingest.export_source import export_directories
from creek.ingest.pipeline import derive_source_key, split_out_of_vault_key
from creek.main import app
from tests.archive_export_support import (
    chatgpt_archive,
    claude_archive,
    discord_archive,
    substack_archive,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_ARCHIVES: Final[dict[str, Callable[..., bytes]]] = {
    "chatgpt": chatgpt_archive,
    "claude": claude_archive,
    "discord": discord_archive,
    "substack": substack_archive,
}


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A freshly initialised vault."""
    root = tmp_path / "vault"
    _run("init", "--vault", str(root))
    return root


def _run(*args: str, expect: int = 0) -> str:
    """Run a ``creek`` command and return what it printed.

    Args:
        *args: The command line after ``creek``.
        expect: The exit code it should end with.

    Returns:
        Everything it printed, on one line per terminal line.
    """
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == expect, result.output
    return result.output


def _notes(vault: Path) -> dict[str, str]:
    """Return every fragment in the vault, by file name.

    Args:
        vault: The vault.

    Returns:
        ``{file name: text}``.
    """
    return {
        note.name: note.read_text(encoding="utf-8")
        for note in (vault / "01-Fragments").rglob("*.md")
    }


def _zip(path: Path, build: Callable[..., bytes], prefix: str = "") -> Path:
    """Write one of the shared export archives to *path*.

    Args:
        path: Where to write it.
        build: The archive builder.
        prefix: A folder the platform wraps the export in.

    Returns:
        *path*.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(build(prefix=prefix))
    return path


@pytest.mark.parametrize("prefix", ["", "package/"])
@pytest.mark.parametrize("source_type", sorted(_ARCHIVES))
def test_the_zip_gives_the_notes_its_folder_gives(
    source_type: str, prefix: str, vault: Path, tmp_path: Path
) -> None:
    """The documented ``.zip`` command files what the unpacked folder files."""
    archive = _zip(tmp_path / "exports" / "mine.zip", _ARCHIVES[source_type], prefix)
    unpacked = tmp_path / "unpacked"
    with zipfile.ZipFile(archive) as opened:
        opened.extractall(unpacked)
    other = tmp_path / "other-vault"
    _run("init", "--vault", str(other))

    for source, into in ((archive, vault), (unpacked / prefix, other)):
        args = ("--type", source_type, "--input", str(source), "--yes")
        _run("ingest", *args, "--vault", str(into))

    assert _notes(vault)
    assert _notes(vault).keys() == _notes(other).keys()


@pytest.mark.parametrize("source_type", sorted(_ARCHIVES))
def test_the_same_zip_twice_files_nothing_twice(
    source_type: str, vault: Path, tmp_path: Path
) -> None:
    """Identity comes from the archive, not from where it was unpacked."""
    archive = _zip(tmp_path / "mine.zip", _ARCHIVES[source_type])
    args = ("--type", source_type, "--input", str(archive), "--yes")
    _run("ingest", *args, "--vault", str(vault))
    first = _notes(vault)

    _run("ingest", *args, "--vault", str(vault))

    assert _notes(vault) == first
    assert not any("creek-export-" in text for text in first.values())


def test_a_file_named_directly_is_read(vault: Path, tmp_path: Path) -> None:
    """``conversations.json`` itself can be the input."""
    archive = _zip(tmp_path / "chatgpt.zip", chatgpt_archive)
    with zipfile.ZipFile(archive) as opened:
        opened.extract("conversations.json", tmp_path)

    _run(
        *("ingest", "--type", "chatgpt", "--yes", "--vault", str(vault)),
        *("--input", str(tmp_path / "conversations.json")),
    )

    assert _notes(vault)


def test_process_finds_exports_one_folder_down(vault: Path, tmp_path: Path) -> None:
    """``creek process --source ~/exports`` reads each export inside it.

    It ends 1 because no model is reachable from a test, which is not the
    question here: the notes are filed before a model is asked anything.
    """
    exports = tmp_path / "exports"
    _zip(exports / "discord.zip", discord_archive)
    with zipfile.ZipFile(_zip(tmp_path / "c.zip", claude_archive)) as opened:
        opened.extractall(exports / "claude")

    printed = _run(
        "process", "--source", str(exports), "--vault", str(vault), "--yes", expect=1
    )

    platforms = {
        platform
        for platform in ("claude", "discord")
        for text in _notes(vault).values()
        if f"platform: {platform}" in text
    }
    assert platforms == {"claude", "discord"}
    assert "Unclaimed" not in printed


def test_erasing_by_the_archives_path_erases_what_came_out_of_it(
    vault: Path, tmp_path: Path
) -> None:
    """``creek purge source --source-path …/unwanted.zip`` finds every note."""
    archive = _zip(tmp_path / "unwanted.zip", discord_archive)
    keep = _zip(tmp_path / "keep.zip", claude_archive)
    for source_type, source in (("discord", archive), ("claude", keep)):
        args = ("--type", source_type, "--input", str(source), "--yes")
        _run("ingest", *args, "--vault", str(vault))

    _run("purge", "source", "--source-path", str(archive), "--vault", str(vault), "-y")

    left = _notes(vault).values()
    assert left
    assert all("platform: claude" in text for text in left)


def test_an_unreadable_zip_is_named_and_the_rest_is_read(tmp_path: Path) -> None:
    """One bad download does not hide the good export beside it."""
    _zip(tmp_path / "good.zip", chatgpt_archive)
    (tmp_path / "bad.zip").write_bytes(b"not a zip")

    with pytest.raises(PartialDiscoveryError) as caught:
        INGESTOR_REGISTRY["chatgpt"]().discover(tmp_path)

    assert len(caught.value.documents) == 1
    assert [reason.split(":")[0] for reason in caught.value.reasons] == [
        str(tmp_path / "bad.zip")
    ]


def test_a_zip_with_no_export_in_it_is_left_packed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup of photographs is not unpacked to find that out."""
    with zipfile.ZipFile(tmp_path / "photos.zip", "w") as archive:
        archive.writestr("one.jpg", b"picture")
        archive.writestr("__MACOSX/conversations.json", b"[]")
    monkeypatch.setattr(
        "creek.ingest.export_source.extract_archive",
        lambda *_args, **_kwargs: pytest.fail("unpacked"),
    )

    assert INGESTOR_REGISTRY["claude"]().discover(tmp_path) == []


def test_only_wanted_members_are_counted_and_written(tmp_path: Path) -> None:
    """An export's gigabytes of pictures neither land on disk nor refuse it."""
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as opened:
        opened.writestr("huge.png", b"x" * 100)
        opened.writestr("conversations.json", b"[]")
    limits = ArchiveLimits(entries=1, extracted_bytes=10)
    out = tmp_path / "out"
    out.mkdir()

    extract_archive(archive, out, limits=limits, wanted=lambda n: n.endswith(".json"))

    assert [path.name for path in out.iterdir()] == ["conversations.json"]
    with pytest.raises(ArchiveRefusedError):
        extract_archive(archive, out, limits=limits)


def test_an_unpacked_file_keeps_the_archives_date(tmp_path: Path) -> None:
    """Two unpackings of one archive agree, even when its clock was unset."""
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as opened:
        opened.writestr(zipfile.ZipInfo("a.json", (2024, 3, 15, 9, 0, 0)), b"[]")
        opened.writestr(zipfile.ZipInfo("b.json", (1980, 0, 0, 0, 0, 0)), b"[]")

    extract_archive(archive, tmp_path)

    assert (tmp_path / "a.json").stat().st_mtime == 1710493200
    assert (tmp_path / "b.json").stat().st_mtime == 315532800


def test_machinery_folders_are_not_searched(tmp_path: Path) -> None:
    """A package's own JSON is not opened to look for conversations."""
    for name in ("claude/2026", "node_modules/pkg", ".git"):
        (tmp_path / name).mkdir(parents=True)

    assert export_directories(tmp_path) == [
        tmp_path,
        tmp_path / "claude",
        tmp_path / "claude" / "2026",
    ]


def test_a_folder_called_zip_keeps_the_key_it_always_had(tmp_path: Path) -> None:
    """Only a real archive changes how a source is keyed."""
    vault = tmp_path / "vault"
    folder = tmp_path / "old.zip" / "note.md"
    folder.parent.mkdir()
    folder.write_text("x", encoding="utf-8")
    archive = _zip(tmp_path / "new.zip", claude_archive)

    ordinary = derive_source_key(str(folder), vault)
    packed = derive_source_key(str(archive / "a" / "conversations.json"), vault)

    assert ordinary.endswith("/note.md")
    assert packed == (derive_source_key(str(archive), vault) + "/a/conversations.json")
    for key in (ordinary, packed):
        assert split_out_of_vault_key(key) is not None
        assert derive_source_key(key, vault) == key
