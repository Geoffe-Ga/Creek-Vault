"""What a real ChatGPT export holds beside plain words (#2515, #2516, #2517).

Made up, in the shapes such an export has: chats with other people in a file of
their own, voice messages without their words, answers that are only code or
reasoning, pictures that a tool made, and marks that ChatGPT never shows.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import CreekConfig
from creek.ingest.chatgpt import ChatGPTIngestor
from creek.ingest.chatgpt_markup import without_markup
from creek.ingest.chatgpt_sources import NOT_FOUND
from creek.pipeline import Pipeline
from creek.scaffold import scaffold_vault

if TYPE_CHECKING:
    from pathlib import Path

_START = 1_700_000_000
_PICTURE = {"content_type": "image_asset_pointer", "asset_pointer": "sediment://1"}
_WORDLESS_VOICE = {"content_type": "audio_transcription", "direction": "in"}
_CODE = {"content_type": "code", "language": "python", "text": "print(1)"}
_REASONING = {"content_type": "thoughts", "thoughts": [{"content": "Hm"}]}


def _text(*parts: object) -> dict[str, Any]:
    """Return the content of a message in parts."""
    return {"content_type": "multimodal_text", "parts": list(parts)}


def _talk(*said: tuple[str, dict[str, Any]], **metadata: Any) -> dict[str, Any]:
    """Return a conversation that says each ``(role, content)`` in turn."""
    mapping: dict[str, Any] = {"m0": {"parent": None, "message": None}}
    for at, (role, content) in enumerate(said, start=1):
        mapping[f"m{at}"] = {
            "parent": f"m{at - 1}",
            "message": {
                "author": {"role": role},
                "create_time": _START + at,
                "content": content,
                "metadata": metadata,
            },
        }
    return {
        "id": "c",
        "title": "The river",
        "create_time": _START,
        "current_node": f"m{len(said)}",
        "mapping": mapping,
    }


def _export(root: Path, *talks: dict[str, Any], group_chats: object = None) -> Path:
    """Write an export and return its folder."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "conversations-000.json").write_text(json.dumps(talks), encoding="utf-8")
    if group_chats is not None:
        path = root / "group_chats.json"
        path.write_text(json.dumps(group_chats), encoding="utf-8")
    return root


def _group(words: str) -> dict[str, Any]:
    """Return a chat with other people that says *words*."""
    said = {"role": "user", "text": words, "created_at": "2025-01-01T10:00:00Z"}
    return {"id": "g", "title": "Wren's plans", "messages": [said]}


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    """A real scaffolded vault."""
    path = tmp_path / "vault"
    scaffold_vault(path)
    return path


def _in(vault: Path) -> str:
    """Return every word in the vault's notes."""
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((vault / "01-Fragments").rglob("*.md"))
    )


_GROUPS = {"chats": [_group("Meet at the weir"), _group("Bring the boat")]}


class TestGroupChats:
    """They stay out, and the run says how many there were."""

    @pytest.mark.parametrize("command", ["ingest", "process"])
    def test_the_run_counts_them_and_names_nothing(
        self, tmp_path: Path, vault: Path, command: str
    ) -> None:
        """Neither who was there nor what was said."""
        root = _export(
            tmp_path / "export",
            _talk(("user", _text("What is a weir?"))),
            group_chats=_GROUPS,
        )
        source = (
            ["ingest", "--type", "chatgpt", "--input", str(root)]
            if command == "ingest"
            else ["process", "--source", str(root)]
        )

        run = CliRunner().invoke(app, [*source, "--vault", str(vault), "--yes"])

        said = " ".join(run.output.split())
        assert "Left out 2 ChatGPT group chat(s)" in said
        assert "Wren" not in said + _in(vault)
        assert "Meet at" not in said + _in(vault)
        assert _in(vault).count("What is a weir?") == 1

    def test_nobody_else_reads_the_file(self, tmp_path: Path, vault: Path) -> None:
        """Nor calls it a file that was missed, nor stops at an address in it."""
        root = _export(
            tmp_path / "export",
            _talk(("user", _text("Alone"))),
            group_chats={"chats": [_group("Write to wren@example.com")]},
        )

        result = Pipeline(config=CreekConfig()).run(source_path=root, vault_path=vault)

        assert result.fragments_created == 1
        assert not result.unclaimed_sources

    @pytest.mark.parametrize("found", [{"chats": []}, {"chats": None}, {}, "x"])
    def test_a_file_without_any_gives_no_notice(
        self, tmp_path: Path, found: object
    ) -> None:
        """Whatever its shape."""
        root = _export(tmp_path, _talk(("user", _text("Hi"))), group_chats=found)

        assert not ChatGPTIngestor().ingest(root).notices

    def test_a_damaged_file_does_not_stop_the_import(self, tmp_path: Path) -> None:
        """The conversations beside it are read."""
        root = _export(tmp_path, _talk(("user", _text("Hi"))))
        (root / "group_chats.json").write_text("{", encoding="utf-8")

        assert len(ChatGPTIngestor().ingest(root).fragments) == 1


class TestNothingToRead:
    """Half a turn with no words and no picture is counted, not filed."""

    def test_only_the_half_that_says_something_is_filed(self, tmp_path: Path) -> None:
        """And the turns keep their numbers."""
        root = _export(
            tmp_path,
            _talk(
                ("user", _text(_WORDLESS_VOICE)),
                ("assistant", _text("I hear a river.")),
                ("user", _text("Count the herons")),
                ("assistant", _REASONING),
                ("assistant", _CODE),
                ("user", _text("Thanks")),
                ("assistant", _text("Any time.")),
            ),
        )

        result = ChatGPTIngestor().ingest(root)

        assert [one.content for one in result.fragments] == [
            "I hear a river.",
            "Count the herons",
            "Thanks",
            "Any time.",
        ]
        assert [one.metadata["title"] for one in result.fragments] == [
            "The river (turn 0, AI)",
            "The river (turn 1)",
            "The river (turn 2)",
            "The river (turn 2, AI)",
        ]
        [notice] = result.notices
        assert notice.startswith("Left out 2 ChatGPT note(s) with nothing to read")

    def test_what_a_tool_wrote_is_not_an_answer(self, tmp_path: Path) -> None:
        """It is for the model."""
        root = _export(
            tmp_path,
            _talk(
                ("user", _text("Look it up")),
                ("tool", _text("Page 1 of 9")),
                ("assistant", _text("Found it.")),
            ),
        )

        said = [one.content for one in ChatGPTIngestor().ingest(root).fragments]

        assert said == ["Look it up", "Found it."]


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        ([("tool", _text(_PICTURE))], "Attachment: a picture from a tool"),
        (
            [
                ("assistant", _CODE),
                ("tool", _text("Shown to the user", _PICTURE, _PICTURE)),
                ("assistant", _text("Here they are.")),
            ],
            "Attachment: a picture from a tool\nAttachment: a picture from a tool"
            "\n\nHere they are.",
        ),
    ],
)
def test_a_picture_from_a_tool_is_a_line_in_the_answer(
    tmp_path: Path, answer: list[tuple[str, dict[str, Any]]], words: str
) -> None:
    """It is the model's, and what the tool said with it stays out."""
    root = _export(tmp_path, _talk(("user", _text("Draw a weir")), *answer))

    result = ChatGPTIngestor().ingest(root)

    assert [one.content for one in result.fragments] == ["Draw a weir", words]
    assert result.fragments[1].metadata["author_role"] == "ai"
    assert not result.notices


def _tag(*fields: str) -> str:
    """Return a hidden tag of *fields*."""
    return "\ue200" + "\ue202".join(fields) + "\ue201"


def _entity(listed: str) -> str:
    """Return a hidden tag that names something."""
    return _tag("entity", listed)


_WYE = '["river","The Wye","in Wales"]'
_UNNAMED = '["river"]'
_NUMBERED = '["river", 3]'
_OBJECT = '{"a": 1}'
_NOT_JSON = "not json"
_CITE = _tag("cite", "turn0search1", "turn0news4")
_LINK = "([rivers.example](https://rivers.example/weir))"


class TestHiddenMarkup:
    """The text is what ChatGPT shows."""

    @pytest.mark.parametrize(
        ("text", "shown"),
        [
            (f"A weir is a low dam {_CITE}.", f"A weir is a low dam ({NOT_FOUND})."),
            (f"\ue203Herons wade\ue204 {_CITE}", f"Herons wade ({NOT_FOUND})"),
            (f"One {_tag('cite')} two", "One two"),
            (f"One {_tag('navlist', 'turn0news1')} two", "One two"),
            (
                f"By {_entity(_WYE)} at noon",
                "By The Wye at noon",
            ),
            (f"By {_entity(_UNNAMED)} at noon", "By at noon"),
            (f"By {_entity(_NUMBERED)} at noon", "By at noon"),
            (f"By {_entity(_OBJECT)} at noon", "By at noon"),
            (f"By {_entity(_NOT_JSON)} at noon", "By at noon"),
            (f"By {_tag('entity')} at noon", "By at noon"),
            (
                f"See {_tag('url', 'Weirs', 'https://weirs.example')}",
                "See [Weirs](https://weirs.example)",
            ),
            (f"See {_tag('url', 'Weirs', 'turn0search1')}", "See Weirs"),
            (f"See {_tag('url')} now", "See now"),
            ("Cut off \ue200cite\ue202turn0search1", f"Cut off ({NOT_FOUND})"),
            ("Cut off \ue200navlist\ue202turn0news1", "Cut off"),
            ("Cut off \ue200cite", "Cut off"),
            ("Cut off \ue200cite\ue202", "Cut off"),
            ("A stray \ue200mark stays", "A stray mark stays"),
            ("An icon \ue0a0 and \uf8ff stay", "An icon \ue0a0 and \uf8ff stay"),
            ("Nothing  hidden ", "Nothing  hidden "),
        ],
    )
    def test_a_tag_is_what_it_carries_or_nothing(self, text: str, shown: str) -> None:
        """And no other private character is touched."""
        assert without_markup(text, None) == shown

    def test_a_citation_is_the_link_the_export_gives(self, tmp_path: Path) -> None:
        """Each tag its own, and a tag with an empty one goes."""
        other = _tag("image_group", '{"query":["weir"]}')
        references = [
            {"matched_text": _CITE, "alt": _LINK},
            {"matched_text": other, "alt": ""},
            {"matched_text": other},
            {"matched_text": " ", "alt": None},
            "odd",
        ]
        talk = _talk(
            ("assistant", _text("Hello")),
            ("user", _text("What is a weir?")),
            ("assistant", _text(f"A low dam. {_CITE}{other}")),
            content_references=references,
        )

        said = [
            one.content
            for one in ChatGPTIngestor().ingest(_export(tmp_path, talk)).fragments
        ]

        assert said == ["What is a weir?", f"A low dam. {_LINK}"]

    @pytest.mark.parametrize("listed", [None, "x", {"a": 1}])
    def test_metadata_of_another_shape_says_nothing(self, listed: object) -> None:
        """The note says that the source is missing."""
        shown = without_markup(f"A {_CITE}", {"content_references": listed})

        assert shown == f"A ({NOT_FOUND})"

    def test_a_note_filed_with_marks_is_put_right(
        self, tmp_path: Path, vault: Path
    ) -> None:
        """In place, by importing the same export again."""
        talk = _talk(
            ("user", _text("What is a weir?")),
            ("tool", _text(_PICTURE)),
            ("assistant", _text(f"A low dam {_CITE}.")),
        )
        root = _export(tmp_path / "export", talk)
        args = ["ingest", "--type", "chatgpt", "--input", str(root), "--yes"]
        CliRunner().invoke(app, [*args, "--vault", str(vault)])
        [path] = [
            path
            for path in (vault / "01-Fragments").rglob("*.md")
            if "low dam" in path.read_text(encoding="utf-8")
        ]
        note = frontmatter.load(str(path))
        now = note.content
        note.content = f"# {note['title']}\n\n> A low dam {_CITE}."
        path.write_text(frontmatter.dumps(note), encoding="utf-8")

        run = CliRunner().invoke(app, [*args, "--vault", str(vault)])

        assert "0 created, 1 updated, 1 unchanged" in " ".join(run.output.split())
        assert frontmatter.load(str(path)).content == now
        assert "Attachment: a picture from a tool" in now
