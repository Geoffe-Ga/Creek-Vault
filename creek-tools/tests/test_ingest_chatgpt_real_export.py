"""ChatGPT's export, read the way ChatGPT writes it (#2505 to #2508).

Made up, in the shape of an export from 2025 on: numbered ``conversations``
files, a tree of messages per conversation with a ``current_node``, objects
beside the text of a message, and ``chat.html``, which repeats all of it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import CreekConfig
from creek.ingest._detection import belongs_to_the_export
from creek.ingest.chatgpt import ChatGPTIngestor
from creek.ingest.documents import DocumentIngestor
from creek.pipeline import Pipeline
from creek.scaffold import scaffold_vault

if TYPE_CHECKING:
    from pathlib import Path

_START = 1_700_000_000


def _node(
    parent: str | None,
    role: str,
    *parts: object,
    at: int = 0,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return one node of a conversation."""
    message = {
        "author": {"role": role},
        "create_time": _START + at,
        "content": {"content_type": "text", "parts": list(parts)},
        "metadata": metadata or {},
    }
    return {"parent": parent, "children": [], "message": message}


def _conversation(
    nodes: dict[str, dict[str, Any]], current: object, title: str | None = "The river"
) -> dict[str, Any]:
    """Return a conversation of *nodes* that shows the branch ending at *current*."""
    mapping = {"root": {"parent": None, "children": [], "message": None}} | nodes
    for name, node in mapping.items():
        if node["parent"] is not None:
            mapping[node["parent"]]["children"].append(name)
    return {
        "id": "conv-1",
        "title": title,
        "create_time": _START,
        "current_node": current,
        "mapping": mapping,
    }


def _edited(current: object = "a2") -> dict[str, Any]:
    """Return a conversation whose abandoned version is the longer one."""
    return _conversation(
        {
            "q1": _node("root", "user", "What is a weir?", at=1),
            "a1": _node("q1", "assistant", "A low dam.", at=2),
            "q1b": _node("a1", "user", "Do fish mind?", at=3),
            "a1b": _node("q1b", "assistant", "They climb it.", at=4),
            "q2": _node("root", "user", "What is an eddy?", at=5),
            "a2": _node("q2", "assistant", "Water turning back.", at=6),
        },
        current,
    )


def _export(root: Path, *conversations: dict[str, Any]) -> Path:
    """Write an export, one conversation to a file, and return its folder."""
    root.mkdir(parents=True, exist_ok=True)
    for number, one in enumerate(conversations):
        path = root / f"conversations-{number:03d}.json"
        path.write_text(json.dumps([one]), encoding="utf-8")
    (root / "chat.html").write_text(
        f"<html><body>All of it again: {json.dumps(conversations)}</body></html>",
        encoding="utf-8",
    )
    return root


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    """A real scaffolded vault."""
    path = tmp_path / "vault"
    scaffold_vault(path)
    return path


def _said(root: Path) -> list[str]:
    """Return what every turn of an export says."""
    return [one.content for one in ChatGPTIngestor().ingest(root).fragments]


def _notes(vault: Path) -> list[frontmatter.Post]:
    """Return every note in the vault."""
    found = sorted((vault / "01-Fragments").rglob("*.md"))
    return [frontmatter.load(str(path)) for path in found]


def _ingest(root: Path, vault: Path) -> str:
    """Run ``creek ingest`` and return what it printed, on one line."""
    args = ["ingest", "--type", "chatgpt", "--input", str(root), "--yes"]
    outcome = CliRunner().invoke(app, [*args, "--vault", str(vault)])
    assert outcome.exit_code == 0, outcome.output
    return " ".join(outcome.output.split())


class TestVersions:
    """The version of a conversation that ChatGPT shows is the one filed."""

    def test_the_branch_on_screen_is_followed(self, tmp_path: Path) -> None:
        """Though the one the owner left is longer."""
        root = _export(tmp_path, _edited())

        assert _said(root) == ["What is an eddy?", "Water turning back."]

    @pytest.mark.parametrize("current", [None, "gone", 7])
    def test_without_a_current_node_the_longest_is(
        self, tmp_path: Path, current: object
    ) -> None:
        """As before, for an export that does not say."""
        assert _said(_export(tmp_path, _edited(current)))[0] == "What is a weir?"

    def test_a_circle_of_parents_ends(self, tmp_path: Path) -> None:
        """A damaged file does not hang the import."""
        broken = _edited()
        broken["mapping"]["q2"]["parent"] = "a2"

        assert _said(_export(tmp_path, broken)) == [
            "What is an eddy?",
            "Water turning back.",
        ]

    def test_the_run_says_what_stands_in_other_versions(
        self, tmp_path: Path, vault: Path
    ) -> None:
        """Counting messages with words, and no names."""
        said = _ingest(_export(tmp_path / "export", _edited()), vault)

        assert "Left out 4 ChatGPT message(s) from other versions" in said

    def test_one_version_gives_no_notice(self, tmp_path: Path) -> None:
        """And a second run starts from nothing."""
        reader = ChatGPTIngestor()
        edited = _export(tmp_path / "edited", _edited())
        plain = _export(
            tmp_path / "plain",
            _conversation({"q": _node("root", "user", "Alone")}, "q"),
        )

        assert len(reader.ingest(edited).notices) == 1
        assert not reader.ingest(plain).notices


def test_a_last_question_without_an_answer_is_filed(tmp_path: Path) -> None:
    """It is the owner's writing, answered or not."""
    talk = _conversation(
        {
            "q": _node("root", "user", "Does it freeze?", at=1),
            "a": _node("q", "assistant", "Rarely.", at=2),
            "last": _node("a", "user", "And the pond?", at=3),
        },
        "last",
    )

    turns = ChatGPTIngestor().ingest(_export(tmp_path, talk)).fragments

    assert [turn.content for turn in turns][-1] == "And the pond?"
    assert turns[-1].metadata["author_role"] == "self"
    assert turns[-1].metadata["title"] == "The river (turn 1)"


_PICTURE = {"content_type": "image_asset_pointer", "asset_pointer": "file-service://1"}
_SPEECH = {"content_type": "audio_transcription", "text": "Is that a heron?"}
_SOUND = {"content_type": "real_time_user_audio_video_asset_pointer"}


@pytest.mark.parametrize(
    ("parts", "metadata", "words"),
    [
        (
            (_PICTURE, "What bird?"),
            {"attachments": [{"name": "grey\nbird.png"}, {"id": "x"}, "odd"]},
            "What bird?\nAttachment: grey bird.png",
        ),
        ((_PICTURE, "What bird?"), {}, "What bird?\nAttachment: a picture"),
        ((_PICTURE,), {"attachments": None}, "Attachment: a picture"),
        ((_SPEECH, _SOUND), {}, "Is that a heron?"),
        (
            ("Read this",),
            {"attachments": [{"name": "tides.pdf"}]},
            "Read this\nAttachment: tides.pdf",
        ),
        (("One", None, "two"), {}, "One\ntwo"),
    ],
)
def test_what_a_message_holds_beside_its_text(
    tmp_path: Path, parts: tuple[object, ...], metadata: dict[str, Any], words: str
) -> None:
    """Words are words, and a file is a line with its name."""
    talk = _conversation({"q": _node("root", "user", *parts, metadata=metadata)}, "q")

    assert _said(_export(tmp_path, talk)) == [words]


@pytest.mark.parametrize("title", [None, ""])
def test_a_conversation_without_a_title_is_not_called_none(
    tmp_path: Path, title: str | None
) -> None:
    """A null title is no title, and nor is an empty one."""
    talk = _conversation({"q": _node("root", "user", "Hm")}, "q", title=title)

    [turn] = ChatGPTIngestor().ingest(_export(tmp_path, talk)).fragments

    assert turn.metadata["title"] == "Untitled Conversation (turn 0)"


def test_a_note_filed_as_code_is_put_right(tmp_path: Path, vault: Path) -> None:
    """In place, by importing the same export again."""
    metadata = {"attachments": [{"name": "bird.png"}]}
    talk = _conversation(
        {
            "q": _node("root", "user", _PICTURE, "What bird?", metadata=metadata),
            "a": _node("q", "assistant", "A heron."),
        },
        "a",
        title=None,
    )
    root = _export(tmp_path / "export", talk)
    _ingest(root, vault)
    for path in (vault / "01-Fragments").rglob("*.md"):
        note = frontmatter.load(str(path))
        note["title"] = note["title"].replace("Untitled Conversation", "None")
        note.content = note.content.replace("Untitled Conversation", "None").replace(
            "> What bird?\n> Attachment: bird.png", f"> {_PICTURE}\n> What bird?"
        )
        path.write_text(frontmatter.dumps(note), encoding="utf-8")
    ids = [note["id"] for note in _notes(vault)]

    assert "0 created, 2 updated, 0 unchanged" in _ingest(root, vault)

    notes = _notes(vault)
    words = "\n".join(note.content for note in notes)
    assert [note["id"] for note in notes] == ids
    assert "content_type" not in words
    assert "> What bird?\n> Attachment: bird.png" in words
    assert all(note["title"].startswith("Untitled") for note in notes)


class TestTheWebPage:
    """``chat.html`` repeats the conversations, and is not read (#2508)."""

    def test_an_unzipped_export_is_filed_once(
        self, tmp_path: Path, vault: Path
    ) -> None:
        """No note holds the whole history, and the gate does not read it."""
        root = _export(tmp_path / "export", _edited())
        page = root / "chat.html"
        page.write_text(f"{page.read_text()} wren@example.com 415-555-0132")

        result = Pipeline(config=CreekConfig()).run(source_path=root, vault_path=vault)

        assert result.fragments_created == 2
        assert result.unclaimed_sources == []
        assert "All of it again" not in "".join(n.content for n in _notes(vault))

    def test_the_page_is_read_when_it_is_what_was_named(self, tmp_path: Path) -> None:
        """The owner asked for that file and no other."""
        root = _export(tmp_path, _edited())

        assert not DocumentIngestor().ingest(root).fragments
        assert len(DocumentIngestor().ingest(root / "chat.html").fragments) == 1

    def test_a_page_of_that_name_elsewhere_is_a_document(self, tmp_path: Path) -> None:
        """Without the conversations beside it, it is the owner's page."""
        page = tmp_path / "chat.html"
        page.write_text("<p>Minutes of a chat</p>", encoding="utf-8")

        assert not belongs_to_the_export(page)
        assert len(DocumentIngestor().ingest(tmp_path).fragments) == 1
