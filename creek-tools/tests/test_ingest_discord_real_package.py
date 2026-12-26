"""Discord's data package, read the way Discord writes it (#2494 to #2497).

The samples are made up. Their shape is that of a package from 2024 on: newest
message first, capitalised keys, addresses in ``Attachments``, an ``index.json``
naming every channel and a ``channel.json`` naming only some.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import CreekConfig
from creek.ingest._detection import is_discord_companion
from creek.ingest.discord import (
    DiscordIngestor,
    run_discord_data_package,
)
from creek.pipeline import Pipeline
from creek.scaffold import scaffold_vault

if TYPE_CHECKING:
    from pathlib import Path

    from creek.ingest.base import ParsedFragment

_PICTURE = "https://cdn.discordapp.com/attachments/1/2/tide%20table.png?ex=6&hm=ab"
_NAMED = "100000000000000001"
_DIRECT = "100000000000000002"
_LEFT = "100000000000000003"
_LEFT_TOO = "100000000000000004"
_GROUP = "100000000000000005"


def _message(number: int, when: str, text: str, files: str = "") -> dict[str, Any]:
    """Return one message as the package writes it."""
    return {
        "ID": number,
        "Timestamp": f"2024-01-0{when}",
        "Contents": text,
        "Attachments": files,
    }


_TALK = [
    _message(13, "1 10:04:00", "third, so we moved the boat"),
    _message(12, "1 10:02:00", "second, the river had risen", _PICTURE),
    _message(11, "1 10:00:00", "first, it rained all night"),
]


def _write(root: Path, channels: dict[str, tuple[dict[str, Any], list[Any]]]) -> Path:
    """Write a package holding *channels* and return its root."""
    messages = root / "Messages"
    for number, (channel, said) in channels.items():
        folder = messages / f"c{number}"
        folder.mkdir(parents=True)
        (folder / "channel.json").write_text(json.dumps({"id": number} | channel))
        (folder / "messages.json").write_text(json.dumps(said))
    index = {
        _NAMED: "boats in River Folk",
        _DIRECT: "Direct Message with ferrywoman#0",
        _LEFT: "Unknown channel in River Folk",
        _LEFT_TOO: "Unknown channel in River Folk",
        _GROUP: "None",
    }
    (messages / "index.json").write_text(json.dumps(index))
    return root


@pytest.fixture()
def package(tmp_path: Path) -> Path:
    """A package with one named channel holding one conversation."""
    named = {"type": "GUILD_TEXT", "name": "boats", "guild": {"name": "River Folk"}}
    return _write(tmp_path / "package", {_NAMED: (named, _TALK)})


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    """A real scaffolded vault."""
    path = tmp_path / "vault"
    scaffold_vault(path)
    return path


def _notes(vault: Path) -> list[frontmatter.Post]:
    """Return every Discord note in the vault."""
    folder = vault / "01-Fragments" / "Messages"
    return [frontmatter.load(str(path)) for path in sorted(folder.glob("*.md"))]


def _ingest(package: Path, vault: Path) -> str:
    """Run ``creek ingest`` and return what it printed, on one line."""
    args = ["ingest", "--type", "discord", "--input", str(package), "--yes"]
    outcome = CliRunner().invoke(app, [*args, "--vault", str(vault)])
    assert outcome.exit_code == 0, outcome.output
    return " ".join(outcome.output.split())


def _only(fragments: list[ParsedFragment]) -> ParsedFragment:
    """Return the one fragment there is."""
    assert len(fragments) == 1
    return fragments[0]


class TestOrder:
    """A conversation reads from its first message to its last (#2494)."""

    def test_a_newest_first_file_is_written_oldest_first(
        self, package: Path, vault: Path
    ) -> None:
        """The note reads forwards, and is dated by its first message."""
        _ingest(package, vault)

        [note] = _notes(vault)
        words = [note.content.index(w) for w in ("first,", "second,", "third,")]
        assert words == sorted(words)
        assert note["authored_at"].startswith("2024-01-01T10:00:00")
        assert note["title"] == "boats 2024-01-01"

    def test_messages_of_one_second_go_by_their_number(self, tmp_path: Path) -> None:
        """Discord numbers rise with time, and break a tie."""
        said = [
            _message(22, "1 10:00:00", "and this after"),
            _message(9, "1 10:00:00", "this came before"),
        ]
        root = _write(tmp_path, {_NAMED: ({"name": "boats"}, said)})

        body = _only(DiscordIngestor().ingest(root).fragments).content

        assert body.index("this came before") < body.index("and this after")

    def test_a_file_with_an_undated_message_keeps_its_order(
        self, tmp_path: Path
    ) -> None:
        """No place is right for a message without a time, so none moves."""
        said = [*_TALK, {"ID": 10, "Timestamp": "", "Contents": "undated words"}]
        root = _write(tmp_path, {_NAMED: ({"name": "boats"}, said)})

        bodies = [one.content for one in DiscordIngestor().ingest(root).fragments]

        assert bodies[0].index("third,") < bodies[0].index("first,")
        assert "undated words" in bodies[1]

    def test_times_with_and_without_a_zone_are_ordered_together(
        self, tmp_path: Path
    ) -> None:
        """A time without a zone is UTC, as the package's are."""
        said = [
            {"id": "2", "timestamp": "2024-01-01T10:01:00", "content": "later words"},
            {"id": "1", "timestamp": "2024-01-01T10:00:00Z", "content": "early words"},
        ]
        root = _write(tmp_path, {_NAMED: ({"name": "boats"}, said)})

        bodies = [one.content for one in DiscordIngestor().ingest(root).fragments]

        assert "early words" in bodies[0]


class TestAttachments:
    """What was sent with a message stands under it (#2495)."""

    def test_an_address_becomes_a_named_link(self, package: Path) -> None:
        """The file's own name is what the owner reads."""
        body = _only(DiscordIngestor().ingest(package).fragments).content

        assert (
            "second, the river had risen\n"
            f"Attachment: [tide table.png](<{_PICTURE}>)" in body
        )

    def test_every_address_of_a_message_is_kept(self, tmp_path: Path) -> None:
        """The package parts them by a space."""
        two = "https://cdn.example.com/a.png https://cdn.example.com/b.pdf"
        said = [_message(1, "1 10:00:00", "two of them", two)]
        root = _write(tmp_path, {_NAMED: ({"name": "boats"}, said)})

        body = _only(DiscordIngestor().ingest(root).fragments).content

        assert "[a.png](<https://cdn.example.com/a.png>)" in body
        assert "[b.pdf](<https://cdn.example.com/b.pdf>)" in body

    @pytest.mark.parametrize(
        ("attachment", "line"),
        [
            (
                {"url": "https://cdn.example.com/x/1", "fileName": "a [b].png"},
                "Attachment: [a b .png](<https://cdn.example.com/x/1>)",
            ),
            (
                {"url": "boats_Files/map.png", "fileName": "map.png"},
                "Attachment: map.png",
            ),
            ({"url": "https://cdn.example.com"}, "[file](<https://cdn.example.com>)"),
        ],
    )
    def test_a_saved_channels_attachments(
        self, tmp_path: Path, attachment: dict[str, str], line: str
    ) -> None:
        """DiscordChatExporter lists them as objects, some of them local."""
        saved = {
            "guild": {"name": "River Folk"},
            "channel": {"id": "1", "name": "boats"},
            "messages": [
                {
                    "id": "1",
                    "type": "Default",
                    "timestamp": "2024-01-01T10:00:00+00:00",
                    "content": "look at this",
                    "author": {"name": "ferrywoman"},
                    "attachments": [attachment, "nonsense", {}],
                }
            ],
        }
        (tmp_path / "boats.json").write_text(json.dumps(saved))

        body = _only(DiscordIngestor().ingest(tmp_path).fragments).content

        assert line in body
        assert body.count("Attachment:") == 1


class TestChannelNames:
    """A channel is called what the package calls it (#2497)."""

    @pytest.mark.parametrize(
        ("number", "name"),
        [
            (_DIRECT, "Direct Message with ferrywoman"),
            (_LEFT, "Unknown channel in River Folk (0003)"),
            (_LEFT_TOO, "Unknown channel in River Folk (0004)"),
            (_GROUP, "Group message (0005)"),
            ("100000000000000006", "Unknown channel (0006)"),
        ],
    )
    def test_a_channel_without_a_name_of_its_own(
        self, tmp_path: Path, number: str, name: str
    ) -> None:
        """The index names it, and two nameless channels stay two."""
        root = _write(tmp_path, {number: ({"type": "DM"}, _TALK)})

        one = _only(DiscordIngestor().ingest(root).fragments)

        assert one.metadata["frontmatter"]["title"] == f"{name} 2024-01-01"
        assert one.metadata["frontmatter"]["source"]["channel"] == name
        assert one.metadata["markdown"].startswith(f"# {name}\n\n")

    def test_a_name_of_its_own_wins(self, package: Path) -> None:
        """A server's channel keeps the name and the mark it had."""
        one = _only(DiscordIngestor().ingest(package).fragments)

        assert one.metadata["markdown"].startswith("# #boats\n\n")

    @pytest.mark.parametrize("index", ["not json", "[]", None])
    def test_without_an_index_the_folder_names_it(
        self, tmp_path: Path, index: str | None
    ) -> None:
        """As before, for a package that names nothing."""
        root = _write(tmp_path, {_DIRECT: ({"name": None}, _TALK)})
        path = root / "Messages" / "index.json"
        path.unlink() if index is None else path.write_text(index)

        one = _only(DiscordIngestor().ingest(root).fragments)

        assert one.metadata["channel_name"] == f"c{_DIRECT}"

    def test_the_files_that_name_channels_are_not_called_unread(
        self, package: Path, vault: Path
    ) -> None:
        """``creek process`` listed each of them as claimed by nobody."""
        (package / "index.json").write_text("{}")

        result = Pipeline(config=CreekConfig()).run(
            source_path=package, vault_path=vault
        )

        assert result.unclaimed_sources == [str(package / "index.json")]

    def test_only_a_packages_own_files_are_companions(self, tmp_path: Path) -> None:
        """A file of the same name elsewhere is the owner's."""
        lone = tmp_path / "channel.json"
        lone.write_text("{}")

        assert not is_discord_companion(lone)


class TestLeftOut:
    """What is left out is counted, and the owner decides (#2496)."""

    _SAID = (
        _message(6, "1 10:05:00", "ok"),
        _message(5, "1 10:04:00", "", _PICTURE),
        _message(4, "1 10:03:00", "", _PICTURE),
        _message(3, "1 10:02:00", "https://example.com/tides"),
        _message(2, "1 10:01:00", "\U0001f6a3"),
        _message(1, "1 10:00:00", "words worth keeping"),
    )

    def test_the_run_says_how_many_and_why(self, tmp_path: Path, vault: Path) -> None:
        """Most frequent first, with the setting that governs it."""
        root = _write(tmp_path / "p", {_NAMED: ({"name": "boats"}, list(self._SAID))})

        said = _ingest(root, vault)

        assert "Left out 5 Discord message(s): 2 only an attachment" in said
        for reason in ("1 only a link", "1 only emoji", "1 too short"):
            assert reason in said
        assert "cleaning.discord" in said

    def test_a_run_that_keeps_everything_says_nothing(self, package: Path) -> None:
        """No count of nought."""
        assert DiscordIngestor().ingest(package).notices == []

    def test_one_reader_counts_each_run_alone(self, tmp_path: Path) -> None:
        """A second run starts from nothing."""
        root = _write(tmp_path, {_NAMED: ({"name": "boats"}, list(self._SAID))})
        reader = DiscordIngestor()

        assert reader.ingest(root).notices == reader.ingest(root).notices

    @pytest.mark.parametrize("surface", ["ingest", "process", "package"])
    def test_the_owners_settings_are_followed(
        self, surface: str, tmp_path: Path, vault: Path
    ) -> None:
        """They were read by nothing, so changing them changed nothing."""
        root = _write(tmp_path / "p", {_NAMED: ({"name": "boats"}, list(self._SAID))})
        config = vault / "00-Creek-Meta" / "creek_config.yaml"
        rules = "skip_media_only: false\n    flag_link_dumps: false"
        config.write_text(f"cleaning:\n  discord:\n    {rules}\n", encoding="utf-8")

        if surface == "ingest":
            _ingest(root, vault)
        elif surface == "process":
            args = ["process", "--source", str(root), "--vault", str(vault), "--yes"]
            CliRunner().invoke(app, args)
        else:
            run_discord_data_package(vault, root)

        words = "\n".join(note.content for note in _notes(vault))
        assert "https://example.com/tides" in words
        assert words.count("Attachment: [tide table.png]") == 2
        assert "\U0001f6a3" not in words

    def test_a_config_that_will_not_load_means_the_default_rules(
        self, package: Path, vault: Path
    ) -> None:
        """The direct import path does not fail on somebody else's typo."""
        config = vault / "00-Creek-Meta" / "creek_config.yaml"
        config.write_text("cleaning: [", encoding="utf-8")

        assert run_discord_data_package(vault, package) == 1


def _as_filed_before(vault: Path, *, title: str, channel: str, body: str) -> Path:
    """Turn the one note in *vault* into what an older Creek wrote."""
    [path] = (vault / "01-Fragments" / "Messages").glob("*.md")
    note = frontmatter.load(str(path))
    note["title"] = title
    note["authored_at"] = "2024-01-01T10:04:00Z"
    note["source"]["channel"] = channel
    note["praxis_type"] = "practice"
    note.content = body
    path.write_text(frontmatter.dumps(note), encoding="utf-8")
    return path


_BACKWARDS = (
    "**self**: third, so we moved the boat\n\n"
    "**self**: second, the river had risen\n\n"
    "**self**: first, it rained all night"
)


class TestNotesFiledBefore:
    """Importing again puts an older Creek's notes right, in place."""

    def _direct(self, tmp_path: Path) -> Path:
        return _write(tmp_path / "p", {_DIRECT: ({"type": "DM"}, _TALK)})

    @pytest.mark.parametrize("surface", ["ingest", "process", "package"])
    def test_a_backwards_note_is_corrected_and_not_doubled(
        self, surface: str, tmp_path: Path, vault: Path
    ) -> None:
        """It keeps its file, its id and what was learnt about it."""
        root = self._direct(tmp_path)
        _ingest(root, vault)
        path = _as_filed_before(
            vault,
            title=f"c{_DIRECT} 2024-01-01",
            channel=f"c{_DIRECT}",
            body=f"# #c{_DIRECT}\n\n{_BACKWARDS}",
        )
        known_as = frontmatter.load(str(path))["id"]

        if surface == "ingest":
            assert "0 created, 1 updated, 0 unchanged" in _ingest(root, vault)
        elif surface == "process":
            result = Pipeline(config=CreekConfig()).run(
                source_path=root, vault_path=vault
            )
            assert (result.updated, result.already_filed) == (1, 0)
        else:
            assert run_discord_data_package(vault, root) == 0

        [note] = _notes(vault)
        assert path.is_file()
        assert note["id"] == known_as
        assert note["praxis_type"] == "practice"
        assert note["title"] == "Direct Message with ferrywoman 2024-01-01"
        assert note["source"]["channel"] == "Direct Message with ferrywoman"
        assert note["authored_at"].startswith("2024-01-01T10:00:00")
        assert note.content.index("first,") < note.content.index("third,")
        assert "Attachment: [tide table.png]" in note.content
        # And again: it is now simply a note the vault holds.
        assert "0 created, 0 updated, 1 unchanged" in _ingest(root, vault)

    def test_a_group_whose_name_is_null_was_called_none(self, tmp_path: Path) -> None:
        """The older Creek wrote the word, so that is what is looked for."""
        root = _write(tmp_path, {_GROUP: ({"type": "GROUP_DM", "name": None}, _TALK)})

        earlier = _only(DiscordIngestor().ingest(root).fragments).metadata[
            "earlier_form"
        ]

        assert earlier.channel == "None"
        assert earlier.title == "None 2024-01-01"
        assert earlier.body.startswith("# #None\n\n")

    def test_a_title_of_the_owners_own_stays(self, tmp_path: Path, vault: Path) -> None:
        """Only the title Creek gave is Creek's to change."""
        root = self._direct(tmp_path)
        _ingest(root, vault)
        _as_filed_before(
            vault,
            title="The night of the flood",
            channel=f"c{_DIRECT}",
            body=f"# #c{_DIRECT}\n\n{_BACKWARDS}",
        )

        _ingest(root, vault)

        [note] = _notes(vault)
        assert note["title"] == "The night of the flood"

    def test_a_note_the_owner_edited_is_left_alone(
        self, tmp_path: Path, vault: Path
    ) -> None:
        """Its words are no longer Creek's, so nothing overwrites them."""
        root = self._direct(tmp_path)
        _ingest(root, vault)
        mine = f"# #c{_DIRECT}\n\n{_BACKWARDS}\n\nMy own afterthought."
        path = _as_filed_before(
            vault, title="t 2024-01-01", channel=f"c{_DIRECT}", body=mine
        )

        _ingest(root, vault)

        assert frontmatter.load(str(path)).content == mine

    def test_a_group_without_numbers_is_not_guessed_at(self, tmp_path: Path) -> None:
        """Two groups of unnumbered messages cannot be told apart."""
        said = [
            _message(0, "2 10:00:00", "the second day", _PICTURE),
            _message(0, "1 10:00:00", "the first day", _PICTURE),
        ]
        for message in said:
            del message["ID"]
        root = _write(tmp_path, {_NAMED: ({"name": "boats"}, said)})

        for one in DiscordIngestor().ingest(root).fragments:
            words = "first" if "first" in one.content else "second"
            assert words in one.metadata["earlier_form"].body

    def test_a_conversation_drawn_otherwise_takes_the_place_of_its_start(
        self, tmp_path: Path
    ) -> None:
        """Where a file turns about, reading it in order made other groups.

        The new note then replaces the older one that holds its first message.
        """
        said = [
            _message(4, "1 10:12:00", "fourth, we were home"),
            _message(1, "1 10:00:00", "first, it rained"),
            _message(2, "1 10:04:00", "second, the river rose"),
            _message(3, "1 10:08:00", "third, the boat held"),
        ]
        root = _write(tmp_path, {_DIRECT: ({"type": "DM"}, said)})

        one = _only(DiscordIngestor().ingest(root).fragments)

        assert "fourth" in one.content
        earlier = one.metadata["earlier_form"].body
        assert "first" in earlier
        assert "fourth" not in earlier
