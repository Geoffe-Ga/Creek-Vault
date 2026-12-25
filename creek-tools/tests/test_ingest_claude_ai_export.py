"""claude.ai's own data export, read as it is shipped (#1428).

Every other Claude fixture in the suite uses ``role``/``content`` messages in a
``{"conversations": [...]}`` wrapper, a shape claude.ai does not write. These
use the real one: a top-level array of conversations, each with
``chat_messages`` whose author is ``sender``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

from creek.ingest._detection import claude_conversations
from creek.ingest.chatgpt import ChatGPTIngestor
from creek.ingest.claude import ClaudeIngestor
from creek.main import app
from tests.archive_export_support import (
    CLAUDE_QUESTION,
    chatgpt_conversations,
    claude_export,
)

if TYPE_CHECKING:
    from pathlib import Path

ANSWER = "A thread runs; an eddy turns in place."


def _export_dir(tmp_path: Path, document: object) -> Path:
    """Write *document* as ``conversations.json`` in a folder of its own.

    Args:
        tmp_path: pytest's per-test directory.
        document: The JSON document.

    Returns:
        The export's folder.
    """
    root = tmp_path / "claude"
    root.mkdir()
    (root / "conversations.json").write_text(json.dumps(document), encoding="utf-8")
    return root


def test_a_real_export_becomes_one_note_per_turn(tmp_path: Path) -> None:
    """``creek ingest --type claude`` files both sides of both exchanges."""
    source = _export_dir(tmp_path, claude_export())
    vault = tmp_path / "vault"
    runner = CliRunner()
    assert runner.invoke(app, ["init", "--vault", str(vault)]).exit_code == 0

    result = runner.invoke(
        app,
        [
            "ingest",
            "--type",
            "claude",
            "--input",
            str(source),
            "--vault",
            str(vault),
            "--yes",
        ],
    )

    assert result.exit_code == 0, result.output
    notes = sorted((vault / "01-Fragments" / "Conversations").glob("*.md"))
    assert len(notes) == 4
    bodies = "\n".join(note.read_text(encoding="utf-8") for note in notes)
    assert CLAUDE_QUESTION in bodies
    assert ANSWER in bodies


def test_each_side_keeps_its_author_words_and_date(tmp_path: Path) -> None:
    """The owner's turn is theirs, the reply is the AI's, and words come once."""
    ingestor = ClaudeIngestor()
    (raw,) = ingestor.discover(_export_dir(tmp_path, claude_export()))

    human, reply = ingestor.parse(raw)[:2]

    assert human.content == CLAUDE_QUESTION
    assert reply.content == ANSWER
    assert human.metadata["author_role"] == "self"
    assert ingestor.generate_frontmatter(reply)["source"]["author"] == "ai"
    assert human.metadata["conversation_name"] == "Threads and eddies"
    assert human.metadata["authored_at"].isoformat() == "2024-11-15T10:30:00+00:00"


@pytest.mark.parametrize("content", [None, [], [{"type": "tool_use", "name": "x"}]])
def test_flat_text_is_read_when_the_parts_hold_no_words(
    tmp_path: Path, content: object
) -> None:
    """An older export has ``text`` and no parts, and still reads."""
    export = claude_export()
    for message in export[0]["chat_messages"]:
        if content is None:
            del message["content"]
        else:
            message["content"] = content
    ingestor = ClaudeIngestor()
    (raw,) = ingestor.discover(_export_dir(tmp_path, export))

    assert ingestor.parse(raw)[0].content == CLAUDE_QUESTION


def test_tool_parts_are_left_out_of_a_reply(tmp_path: Path) -> None:
    """A reply that used a tool keeps its words and not the tool's traffic."""
    export = claude_export()
    export[0]["chat_messages"][1]["content"].insert(
        0, {"type": "tool_result", "content": "SECRET PAYLOAD"}
    )
    ingestor = ClaudeIngestor()
    (raw,) = ingestor.discover(_export_dir(tmp_path, export))

    assert ingestor.parse(raw)[1].content == ANSWER


def test_an_empty_conversation_does_not_hide_the_others(tmp_path: Path) -> None:
    """claude.ai exports chats nobody wrote in; the rest still arrive."""
    empty: dict[str, Any] = {"uuid": "empty", "name": "", "chat_messages": []}
    ingestor = ClaudeIngestor()
    (raw,) = ingestor.discover(_export_dir(tmp_path, [empty, *claude_export()]))

    assert len(ingestor.parse(raw)) == 4


@pytest.mark.parametrize(
    "document",
    [
        [],
        [1, 2],
        [{"uuid": "a", "name": "A project", "docs": []}],
        {"conversations": 3},
        {"anything": "else"},
        "text",
    ],
)
def test_other_json_is_not_a_claude_export(document: object) -> None:
    """The export's sibling files, and anything else, are left alone."""
    assert claude_conversations(document) is None


def test_the_two_chat_exports_are_never_read_as_each_other(tmp_path: Path) -> None:
    """Both are arrays of conversations, told apart by where messages live."""
    claude = _export_dir(tmp_path, claude_export())
    assert ChatGPTIngestor().discover(claude) == []
    assert claude_conversations(chatgpt_conversations()) is None
