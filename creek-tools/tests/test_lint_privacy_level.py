"""``creek lint`` lists notes filed below the level their original names (#2632).

Before #1406 a slip anywhere in a file's header lost its ``privacy_tier`` mark,
and the note was filed as ``personal``. The notes here come from a real import,
with that slip put back where a test needs it.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.ingest import markdown
from creek.lint import LintRunner
from creek.lint.checks import privacy_level

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.lint import CheckResult

_WORD = "Quillbright"
"""A made-up word that every original holds in its header and its text."""

_BROKEN = f"title: Monday: the {_WORD}\nprivacy_tier: intimate"
"""A header with a mark, and one colon too many."""

_FINE = f"title: The {_WORD}\nprivacy_tier: intimate"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A new vault, whose settings say where the originals are kept."""
    root = tmp_path / "vault"
    assert CliRunner().invoke(app, ["init", "--vault", str(root)]).exit_code == 0
    settings = root / "00-Creek-Meta" / "creek_config.yaml"
    kept = settings.read_text(encoding="utf-8").splitlines()
    kept = [line for line in kept if not line.startswith("source_drive:")]
    kept.append(f"source_drive: {tmp_path / 'exports'}")
    settings.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return root


def _import(vault: Path, header: str) -> tuple[Path, Path]:
    """Import one file with *header*; return the note and its original."""
    original = vault.parent / "exports" / "diary" / "day.md"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_text(f"---\n{header}\n---\nThe {_WORD} came by.\n", encoding="utf-8")
    command = f"ingest --type markdown --input {original.parent} --vault {vault} --yes"
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 0, result.output
    [note] = (vault / "01-Fragments").rglob("*.md")
    return note, original


@pytest.fixture
def lost_mark(vault: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Import a file whose mark is lost, as it was before #1406."""
    with monkeypatch.context() as patched:
        patched.setattr(markdown, "_mark_kept_from", lambda _text, _path: {})
        note, original = _import(vault, _BROKEN)
    assert _level(note) == "personal"
    return note, original


def _level(note: Path) -> object:
    """Return the level the note itself has."""
    return frontmatter.load(str(note))["privacy_tier"]


def _set_level(note: Path, level: str) -> None:
    """Change the note's level, as its owner would in Obsidian."""
    text = note.read_text(encoding="utf-8")
    changed = text.replace(
        f"privacy_tier: {_level(note)}\n", f"privacy_tier: {level}\n", 1
    )
    assert changed != text
    note.write_text(changed, encoding="utf-8")


def _said(result: CheckResult) -> str:
    """Return all that the check would put in a report."""
    return "\n".join([result.summary, *result.findings])


def test_a_note_that_lost_its_mark_is_listed_and_left_alone(
    vault: Path, lost_mark: tuple[Path, Path]
) -> None:
    """By its path and both levels, with no word of it, in a plain lint."""
    note, original = lost_mark
    before = note.read_bytes(), original.read_bytes()

    report = LintRunner(vault).run()

    [result] = [r for r in report.results if r.name == "privacy-level"]
    [finding] = result.findings
    assert f"`{note.relative_to(vault)}`" in finding
    assert "`personal`" in finding
    assert "`intimate`" in finding
    assert _WORD not in finding.replace(note.name, "")
    assert str(vault.parent) not in _said(result)
    assert (note.read_bytes(), original.read_bytes()) == before


def test_it_is_found_when_its_original_is_gone(
    vault: Path, lost_mark: tuple[Path, Path]
) -> None:
    """The note kept the header Creek couldn't read, mark and all."""
    _note, original = lost_mark
    original.unlink()

    result = privacy_level.run(vault)

    assert len(result.findings) == 1
    assert "can't check" not in result.summary


def test_it_is_found_when_the_original_was_put_right(
    vault: Path, lost_mark: tuple[Path, Path]
) -> None:
    """The next import leaves the level alone, so the note still has it wrong."""
    _note, original = lost_mark
    original.write_text(f"---\n{_FINE}\n---\nText.\n", encoding="utf-8")

    [finding] = privacy_level.run(vault).findings

    assert "its original says `intimate`" in finding


def test_a_level_the_owner_chose_is_no_error(vault: Path) -> None:
    """Nothing records who set a level, so the check says when it is right."""
    note, _original = _import(vault, _FINE)
    assert privacy_level.run(vault).findings == []
    _set_level(note, "open")

    result = privacy_level.run(vault)

    [finding] = result.findings
    assert "the note is `open`, its original says `intimate`" in finding
    assert "right if you chose it" in result.summary
    assert not {"error", "wrong", "must"} & set(_said(result).lower().split())


@pytest.mark.parametrize(
    ("header", "level"),
    [
        (_BROKEN, "intimate"),
        ("privacy_tier: open", "personal"),
        (f"title: {_WORD}", "open"),
        (f"title: Monday: {_WORD}", "open"),
    ],
    ids=["now intimate", "a looser mark", "no mark", "a slip and no mark"],
)
def test_a_note_as_private_as_its_original_is_not_listed(
    vault: Path, header: str, level: str
) -> None:
    """A stricter note is fine, and an original without a mark names no level."""
    note, _original = _import(vault, header)
    if _level(note) != level:
        _set_level(note, level)

    result = privacy_level.run(vault)

    assert result.findings == []
    assert result.summary.startswith("0 note(s)")
    assert "can't check" not in result.summary


def test_a_key_with_nothing_after_it_is_no_mark(vault: Path) -> None:
    """As everywhere else, it reads as if the key weren't there."""
    _note, original = _import(vault, "title: x")
    original.write_text("---\nprivacy_tier:\n---\nText.\n", encoding="utf-8")

    assert privacy_level.run(vault).findings == []


def test_a_mark_that_is_no_level_counts_as_intimate(vault: Path) -> None:
    """A typo reads as the strictest level everywhere else, too."""
    _note, original = _import(vault, "title: x")
    original.write_text("---\nprivacy_tier: intimte\n---\nText.\n", encoding="utf-8")

    [finding] = privacy_level.run(vault).findings

    assert "`intimate`" in finding
    assert "intimte" not in finding


def _gone(original: Path) -> None:
    """Delete the original."""
    original.unlink()


def _a_folder(original: Path) -> None:
    """Put a folder in its place."""
    original.unlink()
    original.mkdir()


@pytest.mark.parametrize("lose", [_gone, _a_folder])
def test_an_original_that_cannot_be_read_is_counted_not_guessed(
    vault: Path, lose: Callable[[Path], None]
) -> None:
    """A mark may have been lost, or not; nothing left says which."""
    _note, original = _import(vault, "title: x")
    lose(original)

    result = privacy_level.run(vault)

    assert result.findings == []
    assert "can't check 1 note(s)" in result.summary


def test_a_vault_whose_settings_cannot_be_read_is_checked_all_the_same(
    vault: Path, lost_mark: tuple[Path, Path]
) -> None:
    """Only the originals outside the vault can't be found then."""
    settings = vault / "00-Creek-Meta" / "creek_config.yaml"
    settings.write_text("source_drive: [", encoding="utf-8")

    assert len(privacy_level.run(vault).findings) == 1


@pytest.mark.parametrize("original", ["export.json", None])
def test_a_note_from_a_format_without_a_mark_is_passed_over(
    vault: Path, original: str | None
) -> None:
    """A chat export has no header to name a level in."""
    note, _original = _import(vault, "title: x")
    post = frontmatter.load(str(note))
    post["source"]["original_file"] = original
    note.write_text(frontmatter.dumps(post), encoding="utf-8")
    (vault / "01-Fragments" / "mine.md").write_text("My own page.\n", encoding="utf-8")

    result = privacy_level.run(vault)

    assert (result.findings, "can't check" in result.summary) == ([], False)


@pytest.mark.parametrize("linked", ["note", "folder", "home"])
def test_a_place_that_links_out_of_the_vault_is_counted(
    vault: Path, lost_mark: tuple[Path, Path], linked: str
) -> None:
    """The note isn't read through the link, and the summary says a place is missing."""
    note, _original = lost_mark
    moved = {
        "note": note,
        "folder": note.parent,
        "home": vault / "01-Fragments",
    }[linked]
    outside = vault.parent / "elsewhere"
    outside.mkdir()
    target = moved.rename(outside / moved.name)
    moved.symlink_to(target, target_is_directory=target.is_dir())

    result = privacy_level.run(vault)

    assert result.findings == []
    assert "didn't look in 1 place(s)" in result.summary


def test_a_folder_that_cannot_be_listed_is_counted(
    vault: Path, lost_mark: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder that can't be opened is not taken for an empty one."""
    closed = lost_mark[0].parent
    real = os.scandir

    def _refuse(path: str | Path) -> object:
        if str(path) == str(closed):
            raise PermissionError(13, "no", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", _refuse)

    result = privacy_level.run(vault)

    assert result.findings == []
    assert "didn't look in 1 place(s)" in result.summary


def test_a_vault_with_every_place_open_says_nothing_of_it(
    vault: Path, lost_mark: tuple[Path, Path]
) -> None:
    """An absent home, such as one never made, is no closed place."""
    assert "didn't look" not in privacy_level.run(vault).summary
