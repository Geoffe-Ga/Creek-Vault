"""What the vault already holds is not filed, or asked about, again (#2416, #2417)."""

from __future__ import annotations

import json
import zipfile
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from creek.classify.llm import providers
from creek.ingest.discord import run_discord_data_package
from creek.main import app
from creek.pipeline import Pipeline
from tests.archive_export_support import (
    chatgpt_archive,
    claude_archive,
    discord_archive,
    substack_archive,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_EXPORTS: dict[str, Callable[..., bytes]] = {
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


def _run(*args: str) -> str:
    """Run a ``creek`` command that should succeed and return what it printed."""
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def _notes(vault: Path) -> set[Path]:
    """Every note under ``01-Fragments``."""
    return set((vault / "01-Fragments").rglob("*.md"))


def _ingest(source_type: str, source: Path, vault: Path) -> str:
    """Ingest *source* and return the summary line."""
    source_args = ("--type", source_type, "--input", str(source), "--yes")
    said = _run("ingest", *source_args, "--vault", str(vault))
    return next(line for line in said.splitlines() if "Ingest summary" in line)


@pytest.mark.parametrize("source_type", _EXPORTS)
def test_the_same_chats_under_a_new_name_are_filed_once(
    source_type: str, vault: Path, tmp_path: Path
) -> None:
    """A later download carries its date in its name, and nothing new inside."""
    older, newer = tmp_path / "data-2026-10.zip", tmp_path / "data-2026-12.zip"
    older.write_bytes(_EXPORTS[source_type]())
    newer.write_bytes(_EXPORTS[source_type]())
    first = _ingest(source_type, older, vault)
    held = _notes(vault)
    assert held

    again = [_ingest(source_type, source, vault) for source in (older, newer)]

    assert f"{len(held)} created" in first
    assert all(f"0 created, 0 updated, {len(held)} unchanged" in line for line in again)
    assert _notes(vault) == held


def _claude(turns: int) -> bytes:
    """A Claude export of one conversation that has run to *turns* turns."""
    messages: list[dict[str, Any]] = []
    for turn in range(turns):
        for minute, sender in enumerate(("human", "assistant")):
            messages.append(
                {
                    "sender": sender,
                    "text": f"{sender} on turn {turn}: the herons came back",
                    "created_at": f"2026-10-0{turn + 1}T10:0{minute}:00Z",
                }
            )
    return json.dumps(
        [
            {
                "uuid": "conversation-1",
                "name": "Herons",
                "created_at": "2026-10-01T10:00:00Z",
                "chat_messages": messages,
            }
        ]
    ).encode()


def test_a_conversation_that_went_on_adds_only_its_new_turns(
    vault: Path, tmp_path: Path
) -> None:
    """Two exports in one folder, read in one run, are compared with each other."""
    exports = tmp_path / "exports"
    exports.mkdir()
    for name, turns in (("october", 2), ("november", 3)):
        with zipfile.ZipFile(exports / f"{name}.zip", "w") as archive:
            archive.writestr("conversations.json", _claude(turns))

    summary = _ingest("claude", exports, vault)

    # A turn is two notes: what the owner said, and what Claude answered.
    assert "6 created, 0 updated, 4 unchanged" in summary
    assert len(_notes(vault)) == 6


def test_two_undated_notes_that_agree_are_two_notes(
    vault: Path, tmp_path: Path
) -> None:
    """Without a date there is nothing to say they are one, so both are kept."""
    undated = json.loads(_claude(1))
    del undated[0]["created_at"]
    for message in undated[0]["chat_messages"]:
        del message["created_at"]
    for name in ("a", "b"):
        source = tmp_path / name
        source.mkdir()
        (source / "conversations.json").write_text(json.dumps(undated), "utf-8")
        assert "2 created" in _ingest("claude", source, vault)

    assert len(_notes(vault)) == 4


def test_a_moved_discord_package_brings_nothing_new(
    vault: Path, tmp_path: Path
) -> None:
    """``creek discord --mode data_package`` keeps the promise its docs make."""
    counts = []
    for name in ("downloads", "archive"):
        with zipfile.ZipFile(_written(tmp_path / f"{name}.zip")) as archive:
            archive.extractall(tmp_path / name)
        counts.append(run_discord_data_package(vault, tmp_path / name))

    assert counts[0] > 0
    assert counts[1] == 0


def _written(path: Path) -> Path:
    """A Discord package's archive at *path*."""
    path.write_bytes(discord_archive())
    return path


def test_a_second_process_asks_the_model_nothing(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a new file is worth a call, and the summary tells the two apart."""
    notes = tmp_path / "notes"
    notes.mkdir()
    for name in ("beans", "herons"):
        (notes / f"{name}.md").write_text(f"# {name}\n\nAbout {name}.\n", "utf-8")
    asked = MagicMock()
    asked.return_value.json.return_value = {"response": "{}"}
    monkeypatch.setattr(providers, "ollama_post", asked)
    monkeypatch.setattr(providers, "check_ollama_available", lambda *_a, **_k: True)
    monkeypatch.setattr(Pipeline, "_run_linking", lambda *_a: [])
    command = ("process", "--source", str(notes), "--vault", str(vault), "--yes")

    first = _run(*command)
    calls = asked.call_count
    second = _run(*command)
    calls_again = asked.call_count - calls
    (notes / "gravel.md").write_text("# gravel\n\nAbout gravel.\n", "utf-8")
    third = _run(*command)

    assert calls == 2
    assert calls_again == 0
    assert asked.call_count == 3
    assert "Fragments created: 2" in first
    assert "Already in your vault" not in first
    assert "Fragments created: 0" in second
    assert "Already in your vault: 2" in second
    assert "Fragments created: 1" in third
    assert len(_notes(vault)) == 3


def test_another_authors_page_is_new_once(vault: Path, tmp_path: Path) -> None:
    """Its note is outside ``01-Fragments``, so every run called it new (#2555).

    An edit to the file was lost: the note was looked for in the wrong place.
    """
    source = tmp_path / "copied"
    source.mkdir()
    page = source / "of-experience.md"
    page.write_text(
        "---\nsource:\n  platform: markdown\n  author: other\n"
        "  author_slug: montaigne\n---\n"
        "# Of experience\n\nThe herons came back.\n"
    )
    process = ("process", "--source", str(source), "--yes", "--vault", str(vault))

    # Without a model the notes are filed unsorted, and the command exits 1.
    first = CliRunner().invoke(app, list(process)).output
    (note,) = (vault / "11-Other-Authors/montaigne").glob("2*.md")
    held = note.read_text()
    again = CliRunner().invoke(app, list(process)).output

    assert "Fragments created: 1" in first
    assert "Fragments created: 0" in again
    assert "Already in your vault: 1" in again
    assert note.read_text() == held

    page.write_text(page.read_text().replace("herons", "swallows"))
    edited = CliRunner().invoke(app, list(process)).output

    assert "Fragments created: 0" in edited
    assert "The swallows came back." in note.read_text()
    assert list((vault / "11-Other-Authors/montaigne").glob("2*.md")) == [note]
