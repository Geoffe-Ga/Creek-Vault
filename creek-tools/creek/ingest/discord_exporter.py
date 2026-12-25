"""Read a channel saved by DiscordChatExporter, as ``.json`` or ``.html`` (#2397).

Discord's own data package holds only the owner's messages, so many people save
whole channels with DiscordChatExporter instead. It writes one file per channel.
The JSON is an object with ``guild``, ``channel`` and ``messages``, whose
messages already use the field names
:class:`~creek.ingest.discord.DiscordIngestor` reads. The HTML is the same
channel as a web page, and :func:`_page_as_export` turns it back into that
object, so one reader serves both.

A page prints its times in the format and timezone of whoever exported it. The
moment each message was sent is also inside its id, as Discord's ids count
milliseconds from 2015, and that is what is read here.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, TypeGuard

if TYPE_CHECKING:
    from bs4 import Tag

EXPORTER_SUFFIXES: Final[frozenset[str]] = frozenset({".json", ".html"})
"""The endings a saved channel is looked for under."""

_PAGE_MARK: Final[bytes] = b"chatlog__message"
"""A class name on every message of a saved page, and on no ordinary page."""

_WRITTEN_TYPES: Final[frozenset[str]] = frozenset({"Default", "Reply"})
"""The message types a person wrote; the rest are notices, like "pinned"."""

_DISCORD_EPOCH: Final[datetime] = datetime(2015, 1, 1, tzinfo=UTC)
"""The moment Discord's ids count milliseconds from."""

_ID_TIME_SHIFT: Final[int] = 22
"""How many low bits of an id are not its time."""

_REPLIED_TO: Final[re.Pattern[str]] = re.compile(r"scrollToMessage\(event,\s*'(\d+)'")
"""The id a page's reply line scrolls to."""


def is_exporter_page(raw: bytes) -> bool:
    """Report whether a file is a channel saved as a web page.

    Args:
        raw: The file's bytes.

    Returns:
        ``True`` for HTML carrying the exporter's messages.
    """
    return _PAGE_MARK in raw and raw.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"<")


def is_exporter_document(document: object) -> TypeGuard[dict[str, Any]]:
    """Report whether a parsed JSON document is a saved channel.

    Args:
        document: One parsed JSON document.

    Returns:
        ``True`` for an object naming a server and a channel beside its list of
        messages, which no other export does.
    """
    return (
        isinstance(document, dict)
        and isinstance(document.get("guild"), dict)
        and isinstance(document.get("channel"), dict)
        and isinstance(document.get("messages"), list)
    )


def is_exporter_file(raw: bytes) -> bool:
    """Report whether a file is a saved channel, in either format.

    Args:
        raw: The file's bytes.

    Returns:
        ``True`` when :func:`read_exporter_file` would find a channel in it.
    """
    return is_exporter_page(raw) or is_exporter_document(_parsed(raw))


def _parsed(raw: bytes) -> object:
    """Return the JSON in *raw*, or ``None``.

    Args:
        raw: The file's bytes.

    Returns:
        The parsed document, or ``None`` for bytes that are not JSON.
    """
    try:
        document: object = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except (ValueError, RecursionError):
        # RecursionError: nested past the interpreter's limit is not an export.
        return None
    return document


def read_exporter_file(raw: bytes) -> dict[str, Any] | None:
    """Return the channel a file holds, or ``None`` when it holds none.

    Args:
        raw: The bytes of a ``.json`` or ``.html`` file.

    Returns:
        The exporter's own JSON object, without the notices Discord writes
        itself, whichever of the two formats *raw* is in.
    """
    if is_exporter_page(raw):
        return _page_as_export(raw)
    document = _parsed(raw)
    if not is_exporter_document(document):
        return None
    written = [message for message in document["messages"] if _is_written(message)]
    return document | {"messages": written}


def _is_written(message: object) -> bool:
    """Report whether a person wrote this message.

    Args:
        message: One entry of the channel's ``messages``.

    Returns:
        ``False`` for a notice, and for an entry that is not a message.
    """
    return (
        isinstance(message, dict) and message.get("type", "Default") in _WRITTEN_TYPES
    )


def _page_as_export(raw: bytes) -> dict[str, Any]:
    """Turn a saved page back into the object the JSON format holds.

    Args:
        raw: The page.

    Returns:
        The channel and its messages, in the page's order.

    Raises:
        ImportError: When the library that reads HTML is not installed.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:
        msg = (
            "beautifulsoup4 is required to read a Discord channel saved as HTML. "
            "Install it with: pip install 'creek-tools[documents]'"
        )
        raise ImportError(msg) from exc
    page = BeautifulSoup(raw, "html.parser")
    heading = [entry.get_text(strip=True) for entry in page.select(".preamble__entry")]
    messages: list[dict[str, Any]] = []
    author: dict[str, Any] = {"name": "Unknown"}
    for container in page.select(".chatlog__message-container[data-message-id]"):
        # Only the first message of a run by one person names them.
        author = _page_author(container) or author
        if (message := _page_message(container, author)) is not None:
            messages.append(message)
    return {
        "guild": {"name": heading[0] if heading else ""},
        # The page writes "Category / channel" on its second line.
        "channel": {"name": heading[1].rpartition(" / ")[2]} if heading[1:] else {},
        "messages": messages,
    }


def _page_author(container: Tag) -> dict[str, Any] | None:
    """Return who a message's own header names.

    Args:
        container: One message on the page.

    Returns:
        The author as the JSON format writes one, or ``None`` for a message that
        carries on the run above it.
    """
    name = container.select_one(".chatlog__author")
    if name is None:
        return None
    return {
        "id": str(name.get("data-user-id", "")),
        "name": name.get_text(strip=True),
        "isBot": container.select_one(".chatlog__author-tag") is not None,
    }


def _page_message(container: Tag, author: dict[str, Any]) -> dict[str, Any] | None:
    """Return one message as the JSON format writes it.

    Args:
        container: One message on the page.
        author: Who sent it.

    Returns:
        The message, or ``None`` for one with no words, such as a notice or a
        lone picture.
    """
    words = container.select_one(".chatlog__content .chatlog__markdown-preserve")
    message_id = str(container["data-message-id"])
    if words is None or not message_id.isdecimal():
        return None
    message: dict[str, Any] = {
        "id": message_id,
        "timestamp": _sent_at(int(message_id)).isoformat(),
        "content": _page_words(words),
        "author": author,
    }
    if (replied_to := _REPLIED_TO.search(str(container))) is not None:
        message["reference"] = {"messageId": replied_to.group(1)}
    return message


def _page_words(words: Tag) -> str:
    """Return a message's text, with its emoji and line breaks.

    Args:
        words: The element holding the message's text.

    Returns:
        The text as it was typed, as nearly as the page keeps it.
    """
    for emoji in words.select("img[alt]"):
        emoji.replace_with(str(emoji["alt"]))
    for line_break in words.select("br"):
        line_break.replace_with("\n")
    return words.get_text().strip()


def _sent_at(message_id: int) -> datetime:
    """Return when a message was sent, which Discord writes into its id.

    Args:
        message_id: The message's id.

    Returns:
        The moment, in UTC.
    """
    return _DISCORD_EPOCH + timedelta(milliseconds=message_id >> _ID_TIME_SHIFT)


__all__ = [
    "EXPORTER_SUFFIXES",
    "is_exporter_document",
    "is_exporter_file",
    "is_exporter_page",
    "read_exporter_file",
]
