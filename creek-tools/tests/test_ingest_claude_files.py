"""Files sent in a Claude conversation, and halves with nothing to read (#2521)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.ingest import claude
from creek.scaffold import scaffold_vault

if TYPE_CHECKING:
    from pathlib import Path


def _message(sender: str, words: str, **sent: Any) -> dict[str, Any]:
    """Return one message of an export, in claude.ai's shape."""
    return {
        "sender": sender,
        "text": words,
        "content": [{"type": "text", "text": words}] if words else [],
        "created_at": "2026-10-01T10:00:00Z",
        "files": [],
        "attachments": [],
        **sent,
    }


def _export(root: Path, *messages: dict[str, Any]) -> Path:
    """Write an export of one conversation and return its folder."""
    root.mkdir(exist_ok=True)
    talk = {"uuid": "c1", "name": "The weir", "created_at": "2026-10-01T10:00:00Z"}
    (root / "conversations.json").write_text(
        json.dumps([talk | {"chat_messages": messages}]), encoding="utf-8"
    )
    return root


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    """A real scaffolded vault."""
    path = tmp_path / "vault"
    scaffold_vault(path)
    return path


def _ingest(vault: Path, export: Path) -> str:
    """Import *export* and return what the run said, on one line."""
    run = CliRunner().invoke(
        app,
        [
            *("ingest", "--type", "claude", "--input", str(export)),
            *("--vault", str(vault), "--yes"),
        ],
    )
    assert run.exit_code == 0, run.output
    return " ".join(run.output.split())


def _notes(vault: Path) -> dict[str, str]:
    """Return each note's title and body."""
    posts = [
        frontmatter.load(str(path))
        for path in (vault / "01-Fragments").rglob("*.md")
        if not path.name.startswith("_")
    ]
    return {str(post["title"]): post.content for post in posts}


_PICTURE = {"file_name": "the  weir.png", "file_uuid": "f1"}


def test_a_message_that_is_only_a_file_says_which(tmp_path: Path, vault: Path) -> None:
    """It used to be a note whose body was a single ``>``."""
    export = _export(
        tmp_path / "export",
        _message("human", "", files=[_PICTURE]),
        _message("assistant", "That is a fish ladder."),
    )

    said = _ingest(vault, export)

    assert _notes(vault) == {
        "The weir (turn 0)": "> Attachment: the weir.png",
        "The weir (turn 0, AI)": "That is a fish ladder.",
    }
    assert "Left out" not in said


def test_files_follow_the_words_and_each_is_named_once(
    tmp_path: Path, vault: Path
) -> None:
    """Pasted text has no name in an export, and its words are not taken."""
    export = _export(
        tmp_path / "export",
        _message(
            "human",
            "What do these say?",
            files=[_PICTURE, _PICTURE, {"file_uuid": "f2"}, None],
            attachments=[
                {"file_name": "permit.pdf", "extracted_content": "Permit 4"},
                {"file_name": "", "extracted_content": "Somebody else's words"},
                {"file_name": "", "extracted_content": "A second paste"},
            ],
        ),
        _message("assistant", "One is a permit."),
    )

    _ingest(vault, export)

    assert _notes(vault)["The weir (turn 0)"].splitlines() == [
        "> What do these say?",
        "> Attachment: the weir.png",
        "> Attachment: a file",
        "> Attachment: permit.pdf",
        "> Attachment: pasted text",
        "> Attachment: pasted text",
    ]


def test_a_half_with_nothing_to_read_is_counted_and_not_filed(
    tmp_path: Path, vault: Path
) -> None:
    """An answer that only used a tool has no words of its own."""
    tool = [{"type": "tool_use", "name": "search", "input": {}}]
    export = _export(
        tmp_path / "export",
        _message("human", "Look it up."),
        _message("assistant", "", content=tool),
    )

    said = _ingest(vault, export)

    assert _notes(vault) == {"The weir (turn 0)": "> Look it up."}
    assert "Left out 1 Claude note(s) with nothing to read" in said


@pytest.mark.parametrize("words", ["", "What is this?"])
def test_a_note_filed_without_its_files_is_put_right_in_its_place(
    tmp_path: Path, vault: Path, monkeypatch: pytest.MonkeyPatch, words: str
) -> None:
    """The next import of the same export makes no second copy."""
    export = _export(
        tmp_path / "export",
        _message("human", words, files=[_PICTURE]),
        _message("assistant", "A fish ladder."),
    )
    with monkeypatch.context() as older:
        older.setattr(claude, "_sent_with", lambda _msg: [])
        older.setattr(claude, "_has_words", lambda _fragment: True)
        _ingest(vault, export)
    assert "Attachment" not in "".join(_notes(vault).values())

    _ingest(vault, export)

    notes = _notes(vault)
    assert len(notes) == 2
    assert notes["The weir (turn 0)"].endswith("> Attachment: the weir.png")
