"""A channel saved by DiscordChatExporter is read, as JSON and as a page (#2397)."""

from __future__ import annotations

import base64
import json
import re
import sys
import zipfile
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

from creek.ingest.archive import detect_document_export_type, detect_export_type
from creek.ingest.discord import DiscordIngestor
from creek.ingest.discord_exporter import is_exporter_file, read_exporter_file
from creek.main import app
from creek.models import PrivacyTier
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.upload import upload_tool

if TYPE_CHECKING:
    from pathlib import Path

_START = datetime(2024, 11, 10, 17, 0, tzinfo=UTC)
_OPENING = "The river was high this morning & the herons moved upstream"
_ANSWER = "They do that every November, once the gravel bar is under"
_CARRIED_ON = "It should be back out by the new year, going by last time"


def _sent(minute: int) -> datetime:
    """When the message at *minute* of the made-up conversation was sent."""
    return _START.replace(minute=minute)


def _id(minute: int) -> str:
    """The Discord id of a message sent at *minute*."""
    since = _sent(minute) - datetime(2015, 1, 1, tzinfo=UTC)
    return str(int(since.total_seconds() * 1000) << 22)


def _message(minute: int, name: str, content: str, **extra: Any) -> dict[str, Any]:
    """One message as the exporter's JSON writes it."""
    return {
        "id": _id(minute),
        "type": "Default",
        "timestamp": _sent(minute).isoformat(),
        "content": content,
        "author": {"id": "5", "name": name, "isBot": False},
        "attachments": [],
        "embeds": [],
        "reactions": [],
    } | extra


def _json_export() -> bytes:
    """A saved channel: an opening, a notice, a reply that runs on, and a bot."""
    return json.dumps(
        {
            "guild": {"id": "1", "name": "Orchard"},
            "channel": {"id": "9", "type": "GuildTextChat", "name": "riverbank"},
            "dateRange": {"after": None, "before": None},
            "messages": [
                _message(0, "ada", _OPENING),
                _message(
                    1, "ada", "Pinned a message here.", type="ChannelPinnedMessage"
                ),
                _message(
                    20,
                    "ben",
                    _ANSWER,
                    type="Reply",
                    reference={"messageId": _id(0), "channelId": "9", "guildId": "1"},
                ),
                _message(21, "ben", _CARRIED_ON),
                _message(
                    22,
                    "tidebot",
                    "High water is expected at noon today",
                    author={"id": "7", "name": "tidebot", "isBot": True},
                ),
            ],
            "messageCount": 5,
        }
    ).encode()


def _said(minute: int, words: str, *, header: str = "", reply: str = "") -> str:
    """One message as the exporter's page writes it."""
    return (
        f'<div class="chatlog__message-container" data-message-id="{_id(minute)}">'
        f'<div class="chatlog__message">{reply}{header}'
        '<div class="chatlog__content chatlog__markdown">'
        f'<span class="chatlog__markdown-preserve">{words}</span></div></div></div>'
    )


def _by(author: str, tag: str = "") -> str:
    """The header the first message of a run carries."""
    return (
        '<div class="chatlog__header">'
        f'<span class="chatlog__author" title="{author}" data-user-id="5">{author}'
        f'</span>{tag}<span class="chatlog__timestamp">10/11/2024 17:00</span></div>'
    )


def _page_export() -> bytes:
    """The same channel saved as a web page."""
    reply = (
        '<div class="chatlog__reply"><div class="chatlog__reply-content">'
        '<span class="chatlog__reply-link" '
        f"onclick=\"scrollToMessage(event, '{_id(0)}')\">The river was</span>"
        "</div></div>"
    )
    notice = (
        f'<div class="chatlog__message-container" data-message-id="{_id(1)}">'
        '<div class="chatlog__system-notification-content">pinned a message</div></div>'
    )
    bot = _by("tidebot", '<span class="chatlog__author-tag">BOT</span>')
    body = "".join(
        (
            _said(0, _OPENING.replace("&", "&amp;"), header=_by("ada")),
            notice,
            _said(20, _ANSWER, header=_by("ben"), reply=reply),
            _said(21, f'{_CARRIED_ON}<br><img alt="🌊" src="wave.svg">'),
            _said(22, "High water is expected at noon today", header=bot),
        )
    )
    return (
        "<!DOCTYPE html><html><head><title>Orchard - riverbank</title></head><body>"
        '<div class="preamble"><div class="preamble__entry">Orchard</div>'
        '<div class="preamble__entry">Outdoors / riverbank</div></div>'
        f'<div class="chatlog">{body}</div></body></html>'
    ).encode()


_EXPORTS = {
    "Orchard - riverbank [9].json": _json_export(),
    "Orchard - riverbank [9].html": _page_export(),
}


def _run(*args: str) -> str:
    """Run a ``creek`` command that should succeed and return what it printed."""
    result = CliRunner().invoke(app, list(args), catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.output


def _notes(vault: Path) -> list[str]:
    """Every note filed under ``01-Fragments/Messages``, oldest name first."""
    folder = vault / "01-Fragments" / "Messages"
    return [path.read_text(encoding="utf-8") for path in sorted(folder.glob("*.md"))]


def _assert_is_the_conversation(vault: Path) -> None:
    """The channel is one named, dated note without the notice or the bot."""
    assert not list((vault / "01-Fragments" / "Unsorted").glob("*.md"))
    [note] = _notes(vault)
    assert re.search(r"^title: riverbank 2024-11-10$", note, re.M)
    assert re.search(r"^authored_at: '2024-11-10T17:00:00Z'$", note, re.M)
    assert f"**ada**: {_OPENING}" in note
    assert f"> **ada**: {_OPENING}\n\n**ben**: {_ANSWER}" in note
    assert f"**ben**: {_CARRIED_ON}" in note
    assert "inned a message" not in note
    assert "tidebot" not in note


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A freshly initialised vault."""
    root = tmp_path / "vault"
    _run("init", "--vault", str(root))
    return root


@pytest.mark.parametrize("name", _EXPORTS)
@pytest.mark.parametrize("handed_over_as", ["file", "folder", "zip"])
def test_a_saved_channel_becomes_its_conversation(
    tmp_path: Path, vault: Path, name: str, handed_over_as: str
) -> None:
    """The command a person types works on the file, its folder and its ``.zip``."""
    folder = tmp_path / "exports" / "discord"
    folder.mkdir(parents=True)
    saved = folder / name
    source = {"file": saved, "folder": folder.parent, "zip": folder / "saved.zip"}
    if handed_over_as == "zip":
        with zipfile.ZipFile(source["zip"], "w") as archive:
            archive.writestr(name, _EXPORTS[name])
    else:
        saved.write_bytes(_EXPORTS[name])
    command = (
        *("ingest", "--type", "discord", "--input", str(source[handed_over_as])),
        *("--vault", str(vault), "--yes"),
    )

    _run(*command)
    _run(*command)

    _assert_is_the_conversation(vault)


@pytest.mark.parametrize("name", _EXPORTS)
def test_a_saved_channel_sent_by_an_assistant(vault: Path, name: str) -> None:
    """An upload is recognised by its contents, whichever format it is in."""
    result = upload_tool(
        vault_path=vault,
        filename=name,
        content_base64=base64.b64encode(_EXPORTS[name]).decode(),
        external_id="riverbank",
        tier=PrivacyTier.PERSONAL.value,
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )

    assert result["status"] == "ok", result
    _assert_is_the_conversation(vault)


@pytest.mark.parametrize("name", _EXPORTS)
def test_an_archive_of_saved_channels_is_discord(tmp_path: Path, name: str) -> None:
    """The upload surface names an unpacked archive by what is in it."""
    (tmp_path / name).write_bytes(_EXPORTS[name])

    assert detect_export_type(tmp_path) == ("discord", tmp_path)


@pytest.mark.parametrize(
    "raw",
    [
        b"<html><body><p>chatlog of a day on the river</p></body></html>",
        b"A plain note that mentions chatlog__message by name",
        b'{"guild": {}, "messages": []}',
        b"[" * 100_000,
        b"\xff\xfe not text",
    ],
)
def test_other_files_are_not_saved_channels(tmp_path: Path, raw: bytes) -> None:
    """An ordinary page, note or object is left to whoever else reads it."""
    (tmp_path / "other.html").write_bytes(raw)
    (tmp_path / "other.json").write_bytes(raw)

    assert not is_exporter_file(raw)
    assert read_exporter_file(raw) is None
    assert detect_document_export_type(raw) is None
    assert detect_export_type(tmp_path) is None
    assert DiscordIngestor().discover(tmp_path) == []


def test_a_page_missing_its_heading_still_gives_its_messages() -> None:
    """A page whose layout has moved on costs the channel's name, not its words."""
    page = _said(0, _OPENING) + _said(1, "x").replace(_id(1), "not-a-number")

    saved = read_exporter_file(page.encode())

    assert saved is not None
    assert saved["channel"] == {}
    [message] = saved["messages"]
    assert message["content"] == _OPENING
    assert message["author"] == {"name": "Unknown"}


def test_a_page_needs_the_html_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without it the refusal says what to install."""
    monkeypatch.setitem(sys.modules, "bs4", None)

    with pytest.raises(ImportError, match=r"creek-tools\[documents\]"):
        read_exporter_file(_page_export())
