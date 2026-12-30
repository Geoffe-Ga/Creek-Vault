"""Discord message ingestor — data package to fragments with context.

This module implements the ``DiscordIngestor`` class, which processes Discord
data exports (per-channel JSON files) into Creek fragments. Messages are
grouped by conversational context: reply chains and time-proximity blocks
(same author within 5 minutes). Channel metadata provides context headers.

Discord data package structure::

    messages/{channel_id}/messages.json — message array
    messages/{channel_id}/channel.json — channel metadata

Each message object::

    {
        "id": "...",
        "timestamp": "ISO8601",
        "content": "...",
        "author": {"name": "..."},
        "reference": {"messageId": "..."}
    }

A message the CrawDad bot captured also says how private its channel was declared
(``privacy_tier``), and the note lands at that level (#1262).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from collections import Counter
from datetime import datetime, timedelta
from functools import reduce
from operator import itemgetter
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Final, NamedTuple
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

from rich.console import Console

from creek._containment import EscapingSymlinkError
from creek.clean.filters.discord import DiscordFilter, DiscordFilterConfig
from creek.ingest._detection import discord_messages_dir
from creek.ingest.base import (
    EARLIER_FORM_KEY,
    EarlierForm,
    IngestResult,
    ParsedFragment,
    RawDocument,
    normalize_timestamp,
    parse_authored_at,
)
from creek.ingest.discord_exporter import (
    EXPORTER_SUFFIXES,
    is_exporter_file,
    read_exporter_file,
)
from creek.ingest.export_source import ExportIngestor, export_directories
from creek.models import PrivacyTier
from creek.vault.tier_reading import (
    DEFAULT_TIER,
    UNREADABLE_TIER,
    declares_tier,
    parse_tier,
)

logger = logging.getLogger(__name__)

# ---- Constants ----

TIME_PROXIMITY_MINUTES = 5
"""Maximum gap (minutes) between messages from the same author to group."""

_SPOILER_PATTERN = re.compile(r"\|\|(.+?)\|\|")
"""Regex pattern matching Discord spoiler tags ``||content||``."""


_SAVED_CHANNEL = "saved_channel"
"""Metadata key marking a DiscordChatExporter file, which names its own channel."""


_CHANNEL_INDEX = "index.json"
"""The package's own list of its channels, by id, beside their folders."""

_TIER_KEY: Final[str] = "privacy_tier"
"""Where a captured message, its channel and its note each say how private they are."""

_LEFT_OUT_REASONS: Final[dict[str, str]] = {
    "media_only": "only an attachment",
    "link_dump": "only a link",
    "emoji_only": "only emoji",
    "below_min_length": "too short",
    "command_invocation": "a command",
    "bot_message": "from a bot",
}
"""What the owner is told for each reason :class:`DiscordFilter` gives."""


# ---- What a channel is called ----


class _ChannelName(NamedTuple):
    """What one channel is called, and what an older Creek called it.

    Attributes:
        name: The name.
        heading: How the name stands at the top of a note.
        former: The name an older Creek used (#2497).
    """

    name: str
    heading: str
    former: str


def _name_in_index(entry: object, channel_id: str) -> str:
    """Return what the package's own index calls a channel.

    Discord writes ``Direct Message with <who>``, ``Unknown channel in
    <server>`` for one the owner has left, and ``None`` for a group without a
    name. Many channels can share one of the last two, so those also carry the
    end of the channel's number.

    Args:
        entry: The index's text for the channel, if it has one.
        channel_id: The channel's number.

    Returns:
        A name no other channel of the package has by default.
    """
    # "#0" ends the name of everyone who has no old four-digit tag.
    said = re.sub(r"#0$", "", str(entry or ""))
    if said and "unknown" not in said.lower() and said != "None":
        return said
    nameless = "Group message" if said == "None" else "Unknown channel"
    return f"{nameless if said in {'', 'None'} else said} ({channel_id[-4:]})"


def _channel_index(messages_dir: Path) -> dict[str, Any]:
    """Return the package's list of its channels.

    Args:
        messages_dir: The folder that holds the channels' folders.

    Returns:
        ``{channel id: name}``, empty when the list is missing or unreadable.
    """
    try:
        index = json.loads((messages_dir / _CHANNEL_INDEX).read_bytes())
    except (OSError, ValueError):
        return {}
    return index if isinstance(index, dict) else {}


# ---- How private a message is (#1262) ----


def _tier_on(record: dict[str, Any]) -> PrivacyTier:
    """Return the level a message or a channel declares.

    Args:
        record: A message, or a channel's metadata.

    Returns:
        The level; ``unclassified`` when it declares none, and ``intimate`` for
        a word that is not a level, as for any other mark (ADR-0021).
    """
    if not declares_tier(record):
        return PrivacyTier.UNCLASSIFIED
    return parse_tier(record[_TIER_KEY]) or UNREADABLE_TIER


def _strictest(tiers: Iterable[PrivacyTier]) -> PrivacyTier:
    """Return the most private of *tiers*, ``unclassified`` when none is declared."""
    # Deferred import: creek.classify pulls heavy deps; keep import light.
    from creek.classify.privacy_pass import escalate

    return reduce(escalate, tiers, PrivacyTier.UNCLASSIFIED)


def _tier_of_group(
    group: list[dict[str, Any]],
    msg_index: dict[str, dict[str, Any]],
    channel_tier: PrivacyTier,
) -> PrivacyTier:
    """Return the level the note made of *group* is filed at.

    A note is as private as the most private words in it, and those include the
    message a reply quotes. Each message counts at the level it declares. One
    that declares none, written by a bot from before #1262, counts at its
    channel's, but never below ``personal``: only a message that says ``open``
    is ``open``.

    Args:
        group: The messages of the note.
        msg_index: Every message of the channel, to find the quoted ones in.
        channel_tier: The strictest level any message of the channel declares.

    Returns:
        The level, or ``unclassified`` when nothing here declares one, which is
        every export that did not come from the bot.
    """
    quoted = [
        msg_index[number]
        for number in map(_get_reference_id, group)
        if number is not None and number in msg_index
    ]
    declared = [_tier_on(message) for message in (*group, *quoted)]
    if _strictest((channel_tier, *declared)) is PrivacyTier.UNCLASSIFIED:
        return PrivacyTier.UNCLASSIFIED
    unmarked = _strictest((channel_tier, DEFAULT_TIER))
    return _strictest(
        unmarked if tier is PrivacyTier.UNCLASSIFIED else tier for tier in declared
    )


# ---- Attachments ----


def _attachments_of(listed: object) -> list[dict[str, Any]]:
    """Return a data package message's attachments as the other formats list them.

    Args:
        listed: The package's ``Attachments``: addresses parted by spaces.

    Returns:
        One ``{"url": ...}`` for each.
    """
    return [{"url": address} for address in str(listed or "").split()]


def _format_attachment(attachment: object) -> str:
    """Write one attachment as a line of Markdown.

    Args:
        attachment: The export's entry for it.

    Returns:
        Its name, linked when it is on the web. A channel saved with its files
        names them by where they lie beside it, which leads nowhere from a
        note. Empty for an entry that is neither.
    """
    if not isinstance(attachment, dict):
        return ""
    address = str(attachment.get("url") or "")
    parts = urlsplit(address)
    given = attachment.get("fileName") or PurePosixPath(unquote(parts.path)).name
    name = re.sub(r"[\[\]\s]+", " ", str(given)).strip()
    if parts.scheme in {"http", "https"}:
        return f"Attachment: [{name or 'file'}](<{address}>)"
    return f"Attachment: {name}" if name else ""


# ---- Discord formatting helpers ----


def _list_in(msg: dict[str, Any], key: str) -> list[Any]:
    """Return the list a message keeps under *key*, or an empty one."""
    listed = msg.get(key)
    return listed if isinstance(listed, list) else []


def _format_discord_content(content: str) -> str:
    """Convert Discord-specific formatting to Markdown equivalents.

    Handles spoiler tags by converting ``||text||`` to ``>!text!<`` style,
    and preserves standard Markdown formatting that Discord shares
    (bold, italic, code blocks, etc.).

    Args:
        content: The raw Discord message content string.

    Returns:
        The content with Discord formatting converted to Markdown.
    """
    # Convert spoiler tags: ||spoiler|| -> [SPOILER: spoiler]
    result = _SPOILER_PATTERN.sub(r"[SPOILER: \1]", content)
    return result


def _format_reply_context(parent_msg: dict[str, Any]) -> str:
    """Format a parent message as a quoted reply context block.

    Args:
        parent_msg: The parent message dict being replied to.

    Returns:
        A Markdown-formatted quote block with author attribution.
    """
    author = _safe_author_name(parent_msg)
    content = parent_msg.get("content", "")
    return f"> **{author}**: {content}"


def _safe_author_name(msg: dict[str, Any]) -> str:
    """Safely extract the author name from a message dict.

    Args:
        msg: A Discord message dict.

    Returns:
        The author name, or ``"Unknown"`` if missing.
    """
    author = msg.get("author")
    if isinstance(author, dict):
        return str(author.get("name", "Unknown"))
    return "Unknown"


def _safe_timestamp(msg: dict[str, Any]) -> str:
    """Safely extract the timestamp string from a message dict.

    Args:
        msg: A Discord message dict.

    Returns:
        The ISO 8601 timestamp string, or an empty string if missing.
    """
    return str(msg.get("timestamp", ""))


def _parse_msg_timestamp(msg: dict[str, Any]) -> datetime | None:
    """Parse the timestamp from a message dict into a datetime.

    Args:
        msg: A Discord message dict.

    Returns:
        A timezone-aware datetime, or ``None`` if parsing fails. Discord's
        times are UTC where they name no zone.
    """
    ts_str = _safe_timestamp(msg)
    if not ts_str:
        return None
    try:
        moment = datetime.fromisoformat(ts_str)
        if moment.tzinfo is None:
            moment = datetime.fromisoformat(_normalize_timestamp(ts_str))
    except ValueError:
        return None
    return moment


_SELF_AUTHOR_NAME = "self"
"""Author name for messages from the current data package (the owner's own)."""


def _normalize_timestamp(timestamp: str) -> str:
    """Coerce a data-package timestamp (``"YYYY-MM-DD HH:MM:SS"``) to ISO 8601.

    The current Discord data package uses a space-separated, timezone-naive
    timestamp; :func:`datetime.fromisoformat` wants a ``T`` separator and the
    timestamps are UTC, so a ``+00:00`` offset is appended when none is present.
    """
    iso = timestamp.strip()
    if not iso:
        return iso
    iso = iso.replace(" ", "T", 1)
    if "+" not in iso[10:] and "Z" not in iso[10:]:
        iso = f"{iso}+00:00"
    return iso


def _normalize_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Discord message to the canonical lowercase schema (#593).

    The current Discord data package uses capitalized flat keys
    (``ID`` / ``Timestamp`` / ``Contents``) and carries no author field — the
    package contains only the requester's own messages. Map those to the
    ``id`` / ``timestamp`` / ``content`` / ``author`` schema the rest of the
    ingestor reads, normalising the timestamp to ISO 8601 and attributing the
    message to the export owner. Messages already in the lowercase schema
    (older exports / DiscordChatExporter) are returned unchanged.

    Args:
        msg: A raw Discord message dict.

    Returns:
        The message in the canonical lowercase schema.
    """
    if "content" in msg or "id" in msg:
        return msg
    normalized = msg.copy()
    if "Contents" in msg:
        normalized["content"] = msg.get("Contents", "")
    if "Attachments" in msg:
        normalized["attachments"] = _attachments_of(msg["Attachments"])
    if "ID" in msg:
        normalized["id"] = str(msg.get("ID", ""))
    if "Timestamp" in msg:
        normalized["timestamp"] = _normalize_timestamp(str(msg.get("Timestamp", "")))
    normalized.setdefault("author", {"name": _SELF_AUTHOR_NAME})
    return normalized


# ---- Grouping logic ----


def _oldest_first(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put a channel's messages in the order they were written (#2494).

    Discord's own package runs newest first.

    Args:
        messages: The messages, in the order the file has them.

    Returns:
        The messages by time, and by id within one second. In the file's order
        when any of them has no time, since no place for it could be right.
    """
    dated: list[tuple[datetime, int, dict[str, Any]]] = []
    for message in messages:
        moment = _parse_msg_timestamp(message)
        if moment is None:
            return messages
        number = str(message.get("id", ""))
        dated.append((moment, int(number) if number.isdecimal() else 0, message))
    return [message for *_order, message in sorted(dated, key=itemgetter(0, 1))]


def _build_message_index(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Build a lookup index from message ID to message dict.

    Args:
        messages: The list of message dicts.

    Returns:
        A dict mapping message ID strings to their message dicts.
    """
    return {str(msg.get("id", "")): msg for msg in messages if msg.get("id")}


def _get_reference_id(msg: dict[str, Any]) -> str | None:
    """Extract the referenced (replied-to) message ID, if present.

    Args:
        msg: A Discord message dict.

    Returns:
        The referenced message ID string, or ``None``.
    """
    ref = msg.get("reference")
    if isinstance(ref, dict):
        mid = ref.get("messageId")
        if mid is not None:
            return str(mid)
    return None


def _group_messages(
    messages: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Group messages by reply chains and time proximity.

    Messages are processed in chronological order. A message joins the
    current group if:

    1. It is a reply to a message already in the current group, OR
    2. It is from the same author as the last message and within
       5 minutes (time proximity).

    Otherwise, a new group is started.

    Args:
        messages: A chronologically sorted list of message dicts.

    Returns:
        A list of message groups, each group being a list of message dicts.
    """
    if not messages:
        return []

    groups: list[list[dict[str, Any]]] = []
    current_group: list[dict[str, Any]] = [messages[0]]
    current_group_ids: set[str] = {str(messages[0].get("id", ""))}

    for msg in messages[1:]:
        if _should_join_group(msg, current_group, current_group_ids):
            current_group.append(msg)
            msg_id = str(msg.get("id", ""))
            if msg_id:
                current_group_ids.add(msg_id)
        else:
            groups.append(current_group)
            current_group = [msg]
            current_group_ids = {str(msg.get("id", ""))}

    groups.append(current_group)
    return groups


class _EarlierGroups:
    """The groups an older Creek made of one channel, each found once (#2494).

    It read the file in its own order. Where that runs one way the groups are
    the same ones; where it turns about, a few are drawn differently.
    """

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        """Group *messages* as they stand.

        Args:
            messages: The messages, in the order the file has them.
        """
        # A message without a number cannot be told from another, so its group
        # is not looked for.
        self._by_message = {
            number: group
            for group in _group_messages(messages)
            for message in group
            if (number := str(message.get("id", "")))
        }

    def claim(self, group: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return the older group *group* takes the place of.

        Args:
            group: A group of this Creek's.

        Returns:
            The first one holding a message of it that no other group has
            claimed, or *group* itself when there is none.
        """
        for message in group:
            older = self._by_message.get(str(message.get("id", "")))
            if older is not None:
                for claimed in older:
                    self._by_message.pop(str(claimed.get("id", "")), None)
                return older
        return group


def _should_join_group(
    msg: dict[str, Any],
    current_group: list[dict[str, Any]],
    current_group_ids: set[str],
) -> bool:
    """Determine whether a message should join the current group.

    Args:
        msg: The message to evaluate.
        current_group: The current group of messages.
        current_group_ids: Set of message IDs in the current group.

    Returns:
        ``True`` if the message should join the current group.
    """
    # Check reply chain: does this message reply to one in the group?
    ref_id = _get_reference_id(msg)
    if ref_id is not None and ref_id in current_group_ids:
        return True

    # Check time proximity: same author within 5 minutes of last message
    last_msg = current_group[-1]
    return _is_time_proximate(msg, last_msg)


def _is_time_proximate(msg: dict[str, Any], last_msg: dict[str, Any]) -> bool:
    """Check if two messages are from the same author within time threshold.

    Args:
        msg: The candidate message.
        last_msg: The last message in the current group.

    Returns:
        ``True`` if same author and within the time proximity threshold.
    """
    msg_author = _safe_author_name(msg)
    last_author = _safe_author_name(last_msg)
    if msg_author != last_author:
        return False

    msg_ts = _parse_msg_timestamp(msg)
    last_ts = _parse_msg_timestamp(last_msg)
    if msg_ts is None or last_ts is None:
        return False

    delta = abs(msg_ts - last_ts)
    return delta <= timedelta(minutes=TIME_PROXIMITY_MINUTES)


# ---- DiscordIngestor ----


def _name_of(channel: dict[str, Any]) -> _ChannelName:
    """Return what a channel is called.

    Args:
        channel: Its metadata, as a document carries it.

    Returns:
        Its name now, on a note's first line, and to an older Creek.
    """
    name = str(channel.get("channel_name", "unknown"))
    former = channel.get("former_name")
    # "#" is how a server's channel is written. A direct message has none, and
    # would be read as a hashtag.
    heading = f"#{name}" if former is None else name
    return _ChannelName(name=name, heading=heading, former=former or name)


def _is_how_it_reads_now(earlier: EarlierForm, fragment: ParsedFragment) -> bool:
    """Report whether an older Creek already read *fragment* rightly.

    Args:
        earlier: What it would have written.
        fragment: What is written now.

    Returns:
        ``True`` when nothing about the note has changed.
    """
    now = fragment.metadata
    return (
        earlier.channel == now["channel_name"]
        and earlier.authored_at == now["authored_at"]
        and earlier.body.endswith(f"\n\n{fragment.content}")
    )


class DiscordIngestor(ExportIngestor):
    """Ingestor for Discord data export packages.

    Processes per-channel ``messages.json`` and ``channel.json`` files
    from Discord data exports. Groups messages by reply chains and
    time proximity, then converts each group into a Creek fragment.

    Optionally applies a :class:`DiscordFilter` to skip low-value
    messages before fragment creation.

    Attributes:
        discord_filter: The pre-ingestion filter instance.
    """

    def __init__(
        self,
        discord_filter_config: DiscordFilterConfig | None = None,
    ) -> None:
        """Initialise the ingestor with optional filter configuration.

        Args:
            discord_filter_config: Configuration for pre-ingestion
                filtering.  Uses defaults (all filters enabled) if
                ``None``.
        """
        self.discord_filter = DiscordFilter(
            config=discord_filter_config,
        )
        self._left_out: Counter[str] = Counter()

    def left_out(self) -> list[str]:
        """Say how many messages the owner's rules left out, and why (#2496).

        Returns:
            One sentence, or nothing when every message was filed.
        """
        counts, self._left_out = self._left_out, Counter()
        if not counts:
            return []
        listed = ", ".join(
            f"{count} {_LEFT_OUT_REASONS.get(reason, reason)}"
            for reason, count in counts.most_common()
        )
        return [
            f"Left out {counts.total()} Discord message(s): {listed}. The rules "
            "are under cleaning.discord in creek_config.yaml."
        ]

    def discover_tree(self, root: Path) -> list[RawDocument]:
        """Find Discord's own package and channels saved by DiscordChatExporter.

        Expects the Discord export structure, in *root* or a folder below it::

            package/messages/{channel_id}/messages.json
            package/messages/{channel_id}/channel.json

        A package from 2024 on names the folder ``Messages/``; either is read.

        Args:
            root: The folder to look in.

        Returns:
            A list of ``RawDocument`` objects, one per channel.
        """
        directories = export_directories(root)
        packaged = [
            document
            for directory in directories
            if (messages_dir := discord_messages_dir(directory)) is not None
            for index in (_channel_index(messages_dir),)
            for channel_dir in sorted(messages_dir.iterdir())
            for document in self._read_channel(channel_dir, index)
        ]
        return packaged + [
            document
            for directory in directories
            for path in sorted(directory.iterdir())
            for document in self.discover_file(path)
        ]

    def discover_file(self, file_path: Path) -> list[RawDocument]:
        """Read one channel saved by DiscordChatExporter, as JSON or HTML.

        Args:
            file_path: Any entry of a folder.

        Returns:
            The document, or nothing when the file is something else.
        """
        if file_path.suffix.lower() not in EXPORTER_SUFFIXES or not file_path.is_file():
            return []
        content = file_path.read_bytes()
        if not is_exporter_file(content):
            return []
        return [
            RawDocument(
                path=file_path,
                content=content,
                metadata={_SAVED_CHANNEL: True},
                detected_encoding="utf-8",
            )
        ]

    def _read_channel(
        self, channel_dir: Path, index: dict[str, Any]
    ) -> list[RawDocument]:
        """Read one channel's messages, when the folder holds any.

        Args:
            channel_dir: An entry of the package's messages folder.
            index: The package's own list of its channels.

        Returns:
            The channel's document, or nothing.
        """
        messages_file = channel_dir / "messages.json"
        if not messages_file.is_file():
            return []
        return [
            RawDocument(
                path=messages_file,
                content=messages_file.read_bytes(),
                metadata=self._load_channel_metadata(channel_dir, index)
                | {"channel_dir": str(channel_dir)},
                detected_encoding="utf-8",
            )
        ]

    def _load_channel_metadata(
        self, channel_dir: Path, index: dict[str, Any]
    ) -> dict[str, Any]:
        """Load channel metadata from ``channel.json`` if it exists.

        Args:
            channel_dir: The directory containing channel files.
            index: The package's own list of its channels, which names the
                direct messages and the servers ``channel.json`` does not.

        Returns:
            A dict of channel metadata, or defaults if file is missing.
        """
        data: dict[str, Any] = {}
        channel_file = channel_dir / "channel.json"
        if channel_file.is_file():
            try:
                read = json.loads(channel_file.read_bytes())
            except (json.JSONDecodeError, OSError):
                logger.warning("Failed to parse channel.json in %s", channel_dir)
            else:
                data = read if isinstance(read, dict) else {}

        channel_id = str(data.get("id", channel_dir.name))
        channel = {
            "channel_id": channel_id,
            "channel_name": str(data.get("name") or channel_dir.name),
            "channel_type": str(data.get("type", "text" if data else "unknown")),
            _TIER_KEY: _tier_on(data).value,
        }
        if data.get("name") or not index:
            return channel
        listed = index.get(channel_id.removeprefix("c"))
        return channel | {
            "channel_name": _name_in_index(listed, channel_id),
            # A group whose name is null was called "None".
            "former_name": str(data.get("name", channel_dir.name)),
        }

    def parse(self, raw: RawDocument) -> list[ParsedFragment]:
        """Extract message groups as fragments from a channel's messages.

        Groups messages by reply chains and time proximity, then creates
        one ``ParsedFragment`` per group.

        Args:
            raw: The raw document containing messages JSON.

        Returns:
            A list of ``ParsedFragment`` objects, one per message group.
        """
        channel, messages = self._read_document(raw)
        if not messages:
            return []

        # Apply pre-ingestion filter to remove noise before grouping
        messages, stats = self.discord_filter.filter_messages(messages)
        self._left_out.update(stats.reasons)
        if not messages:
            return []

        msg_index = _build_message_index(messages)
        filed_before = _EarlierGroups(messages)
        name = _name_of(channel)
        channel_id = channel.get("channel_id", "unknown")
        channel_tier = _tier_on(channel)

        fragments: list[ParsedFragment] = []
        for group in _group_messages(_oldest_first(messages)):
            fragment = self._group_to_fragment(
                group=group,
                msg_index=msg_index,
                channel=name,
                channel_id=channel_id,
                source_path=str(raw.path),
            )
            if fragment is None:
                continue
            fragment.metadata[_TIER_KEY] = _tier_of_group(
                group, msg_index, channel_tier
            )
            earlier = self._earlier_form(
                filed_before.claim(group), msg_index, name.former
            )
            if not _is_how_it_reads_now(earlier, fragment):
                fragment.metadata[EARLIER_FORM_KEY] = earlier
            fragments.append(fragment)

        return fragments

    def _earlier_form(
        self,
        group: list[dict[str, Any]],
        msg_index: dict[str, dict[str, Any]],
        channel_name: str,
    ) -> EarlierForm:
        """Return the note Creek wrote for *group* before #2494.

        In the file's order, without attachments (#2495), and under the
        channel's number where it had no name (#2497).

        Args:
            group: The group's messages, in the order the file has them.
            msg_index: Lookup index for all messages (for reply context).
            channel_name: What the channel was called then.

        Returns:
            The note as it may stand in the vault.
        """
        bare = [message | {"attachments": None} for message in group]
        content = "\n\n".join(
            part for msg in bare if (part := self._format_message(msg, msg_index))
        )
        first = _safe_timestamp(group[0])
        authored_at = self._resolve_authored_at(first)
        day = (authored_at or self._resolve_timestamp(first)).date()
        return EarlierForm(
            body=f"# #{channel_name}\n\n{content}",
            title=f"{channel_name} {day.isoformat()}",
            channel=channel_name,
            authored_at=authored_at,
        )

    def _read_document(
        self, raw: RawDocument
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Return which channel a document is, and its messages.

        Args:
            raw: A document :meth:`discover` found.

        Returns:
            The channel's ``channel_name`` and ``channel_id``, beside the
            messages in the schema the rest of this class reads.
        """
        if not raw.metadata.get(_SAVED_CHANNEL):
            text = raw.content.decode(raw.detected_encoding, errors="replace")
            return raw.metadata, self._parse_messages_json(text, raw.path)
        saved = read_exporter_file(raw.content) or {}
        channel = saved.get("channel", {})
        return {
            "channel_name": str(channel.get("name", "unknown")),
            "channel_id": str(channel.get("id", "unknown")),
        }, saved.get("messages", [])

    def _parse_messages_json(self, text: str, path: Path) -> list[dict[str, Any]]:
        """Parse the messages JSON text, handling both array and object formats.

        Supports two formats:

        1. A bare JSON array of messages: ``[{...}, ...]``
        2. An object with a ``"messages"`` key: ``{"messages": [{...}, ...]}``

        Args:
            text: The JSON text content.
            path: The file path (for error messages).

        Returns:
            A list of message dicts, or empty list on parse failure.
        """
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("Failed to parse messages JSON at %s", path)
            return []

        if isinstance(data, list):
            return [_normalize_message(m) for m in data if isinstance(m, dict)]
        if isinstance(data, dict) and "messages" in data:
            msgs = data["messages"]
            if isinstance(msgs, list):
                return [_normalize_message(m) for m in msgs if isinstance(m, dict)]
        return []

    def _group_to_fragment(
        self,
        group: list[dict[str, Any]],
        msg_index: dict[str, dict[str, Any]],
        channel: _ChannelName,
        channel_id: str,
        source_path: str,
    ) -> ParsedFragment | None:
        """Convert a message group into a ParsedFragment.

        Args:
            group: The list of message dicts in this group.
            msg_index: Lookup index for all messages (for reply context).
            channel: What the channel is called.
            channel_id: The channel ID string.
            source_path: Path to the source file.

        Returns:
            A ``ParsedFragment``, or ``None`` if the group has no content.
        """
        content_parts: list[str] = []
        authors: set[str] = set()

        for msg in group:
            part = self._format_message(msg, msg_index)
            if part:
                content_parts.append(part)
            authors.add(_safe_author_name(msg))

        if not content_parts:
            return None

        content = "\n\n".join(content_parts)
        first_ts = _safe_timestamp(group[0])
        timestamp = self._resolve_timestamp(first_ts)
        # FEAT-031: ``authored_at`` is the source-side message timestamp,
        # preserved with its native tz. ``timestamp`` (LA-anchored) is
        # what the ID hash and other LA-tied surfaces use; the two
        # carry the same instant but in different timezones.
        authored_at = self._resolve_authored_at(first_ts)

        return ParsedFragment(
            content=content,
            metadata={
                "channel_name": channel.name,
                "channel_heading": channel.heading,
                "channel_id": channel_id,
                "authors": sorted(authors),
                "message_count": len(group),
                "message_ids": [str(m.get("id", "")) for m in group],
                "authored_at": authored_at,
            },
            source_path=source_path,
            timestamp=timestamp,
        )

    def _format_message(
        self,
        msg: dict[str, Any],
        msg_index: dict[str, dict[str, Any]],
    ) -> str:
        """Format a single Discord message as Markdown text.

        Includes reply context (quoted parent) if the message is a reply.

        Args:
            msg: The message dict to format.
            msg_index: Lookup index for resolving reply parents.

        Returns:
            A formatted Markdown string for this message.
        """
        parts: list[str] = []

        # Add reply context if this is a reply
        ref_id = _get_reference_id(msg)
        if ref_id is not None and ref_id in msg_index:
            # blank line after quote
            parts.extend((_format_reply_context(msg_index[ref_id]), ""))

        author = _safe_author_name(msg)
        content = _format_discord_content(msg.get("content", ""))

        parts.append(f"**{author}**: {content}")

        parts.extend(
            filter(None, map(_format_attachment, _list_in(msg, "attachments")))
        )
        parts.extend(filter(None, map(self._format_embed, _list_in(msg, "embeds"))))
        if reaction_text := self._format_reactions(_list_in(msg, "reactions")):
            parts.append(reaction_text)

        return "\n".join(parts)

    def _format_embed(self, embed: Any) -> str:
        """Format a Discord embed as Markdown.

        Args:
            embed: The embed object (expected to be a dict).

        Returns:
            A Markdown-formatted string, or empty string if not a dict.
        """
        if not isinstance(embed, dict):
            return ""

        parts: list[str] = []
        title = embed.get("title")
        if title:
            parts.append(f"  *[Embed: {title}]*")
        description = embed.get("description")
        if description:
            parts.append(f"  > {description}")
        url = embed.get("url")
        if url:
            parts.append(f"  Link: {url}")

        return "\n".join(parts)

    def _format_reactions(self, reactions: list[Any]) -> str:
        """Format message reactions as a compact text line.

        Args:
            reactions: List of reaction objects.

        Returns:
            A formatted reactions line, or empty string if none valid.
        """
        parts: list[str] = []
        for reaction in reactions:
            if not isinstance(reaction, dict):
                continue
            emoji = reaction.get("emoji", {})
            name = emoji.get("name", "?") if isinstance(emoji, dict) else str(emoji)
            count = reaction.get("count", 1)
            parts.append(f"{name} x{count}")

        if not parts:
            return ""
        return f"Reactions: {', '.join(parts)}"

    def _resolve_timestamp(self, ts_str: str) -> datetime:
        """Resolve a timestamp string to a normalized datetime.

        Falls back to epoch if parsing fails.

        Args:
            ts_str: The ISO 8601 timestamp string.

        Returns:
            A timezone-aware datetime in America/Los_Angeles, the anchor
            every normalized Creek timestamp uses (:data:`creek.time.LA_TZ`).
        """
        if not ts_str:
            return normalize_timestamp("1970-01-01T00:00:00Z", None)
        try:
            return normalize_timestamp(ts_str, None)
        except ValueError:
            return normalize_timestamp("1970-01-01T00:00:00Z", None)

    def _resolve_authored_at(self, ts_str: str) -> datetime | None:
        """Resolve a Discord message ``timestamp`` into ``authored_at`` (FEAT-031).

        Discord exports stamp every message with an ISO-8601 timestamp
        in its ``timestamp`` field — the canonical source-side answer
        to "when was this said?". Returns ``None`` only when the field
        is missing or unparseable; never guesses a fallback (the
        epoch sentinel used by :meth:`_resolve_timestamp` for the
        ID-hash path is deliberately not reused here).
        """
        if not ts_str:
            return None
        try:
            return parse_authored_at(ts_str)
        except ValueError:
            logger.warning("Discord message has unparseable timestamp %r", ts_str)
            return None

    def convert_to_markdown(self, fragment: ParsedFragment) -> str:
        """Convert a parsed Discord fragment to clean Markdown.

        Adds the channel name as a header and preserves the formatted
        message content.

        Args:
            fragment: The parsed fragment to convert.

        Returns:
            A Markdown-formatted string with channel header.
        """
        channel = fragment.metadata.get("channel_name", "unknown")
        heading = fragment.metadata.get("channel_heading", f"#{channel}")
        return f"# {heading}\n\n{fragment.content}"

    def generate_frontmatter(self, fragment: ParsedFragment) -> dict[str, Any]:
        """Generate YAML frontmatter metadata for a Discord fragment.

        Produces frontmatter with a title, source platform, channel,
        timestamps, and participant information. FEAT-031: the message's
        source-side ``timestamp`` (preserved with its native offset) lands
        on ``authored_at``. A level its messages declared lands on
        ``privacy_tier`` (#1262); without one the key is left out, and the
        import settles it (:func:`creek.ingest.intake.settle_tier`).

        Issue #880: the ``title`` key is emitted here rather than left to
        :func:`creek.ingest.base.assemble_ingested_fragment`'s filename-stem
        fallback. :meth:`discover` only ever reads
        ``<channel_dir>/messages.json``, so that fallback gave *every*
        Discord fragment in every vault the title ``messages`` — and since
        :class:`~creek.models.Fragment` carries no body, a fragment's title
        is the only text the linker ever sees. 30,795 identical titles are
        what named a mega-eddy ``Messages``. Naming the channel and the day
        gives the linker something that actually distinguishes one
        conversation from another.

        No fragment id churns: :func:`creek.ingest.base.generate_fragment_id`
        hashes source path, timestamp and content, never the title.

        Args:
            fragment: The parsed fragment.

        Returns:
            A dict of frontmatter key-value pairs.
        """
        channel = fragment.metadata.get("channel_name", "unknown")
        authored_at: datetime | None = fragment.metadata.get("authored_at")
        # The source-side day when the export carried one, so the title
        # agrees with ``authored_at`` rather than with the LA-anchored
        # ingest timestamp (FEAT-031).
        titled_on = (authored_at or fragment.timestamp).date()
        frontmatter_dict: dict[str, Any] = {
            "title": f"{channel} {titled_on.isoformat()}",
            "source": {
                "platform": "discord",
                "channel": channel,
                "channel_id": fragment.metadata.get("channel_id", "unknown"),
            },
            "created": fragment.timestamp.isoformat(),
            "authors": fragment.metadata.get("authors", []),
            "message_count": fragment.metadata.get("message_count", 0),
        }
        if authored_at is not None:
            frontmatter_dict["authored_at"] = authored_at.isoformat()
        tier = _tier_on(fragment.metadata)
        if tier is not PrivacyTier.UNCLASSIFIED:
            frontmatter_dict[_TIER_KEY] = tier.value
        return frontmatter_dict


# ---- Bot-capture consumption (#687) ----
#
# The CrawDad bot-capture path logs each message to
# ``<capture_dir>/<channel>/<date>.jsonl`` — one JSON object per line in the
# lowercase message schema this ingestor already reads (``id`` / ``timestamp`` /
# ``content`` / ``author`` / optional ``reference``), and since #1262 with the
# channel's id and declared ``privacy_tier`` on each. To consume it without a
# parser rewrite, the helpers below reshape the capture dir into the
# Data-Package layout (``messages/<channel>/messages.json`` + ``channel.json``)
# that :meth:`DiscordIngestor.discover` expects.


def discord_rules(vault: Path) -> DiscordFilterConfig | None:
    """Return which messages the owner of *vault* wants left out (#2496).

    Args:
        vault: The vault root.

    Returns:
        Its ``cleaning.discord`` settings, or ``None``, which means the default
        rules, for a config that will not load. The commands that need the
        config say so themselves.
    """
    from creek.config import CONFIG_LOAD_FAILURES, load_vault_config

    try:
        return load_vault_config(vault).cleaning.discord
    except CONFIG_LOAD_FAILURES:
        return None


def _capture_sort_key(message: dict[str, Any]) -> str:
    """Chronological sort key — the ISO-8601 ``timestamp`` (UTC, so lexical)."""
    return str(message.get("timestamp", ""))


def _read_capture_messages(channel_dir: Path) -> list[dict[str, Any]]:
    """Read every JSONL line under one capture channel dir, deduped and sorted.

    Discord message ids are stable, so a line repeated across the live stream
    and a backfill collapses to one message (keyed by id), at the strictest
    level any of its lines declares. Returns the messages sorted chronologically
    by ``timestamp`` so reply/time grouping stays correct.

    Args:
        channel_dir: A ``<capture_dir>/<channel>/`` directory of ``*.jsonl``.

    Returns:
        The deduped, chronologically sorted message dicts.
    """
    by_id: dict[str, dict[str, Any]] = {}
    for jsonl in sorted(channel_dir.glob("*.jsonl")):
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                logger.warning("Skipping malformed capture line in %s", jsonl)
                continue
            if isinstance(obj, dict) and obj.get("id"):
                number = str(obj["id"])
                if number in by_id:
                    obj[_TIER_KEY] = _strictest(map(_tier_on, (by_id[number], obj)))
                by_id[number] = obj
    return sorted(by_id.values(), key=_capture_sort_key)


def _staged_channel(name: str, messages: list[dict[str, Any]]) -> dict[str, str]:
    """Return the ``channel.json`` for one captured channel (#1262).

    Args:
        name: The capture folder, which the bot names after the channel.
        messages: Every message captured there.

    Returns:
        The channel's name, its Discord id and the strictest level any message
        declares. The id is the folder's name when no message carries one, or
        when two channels of one name share the folder. The level is left out
        when no message declares any.
    """
    numbers = {
        str(message["channelId"]) for message in messages if "channelId" in message
    }
    channel = {"id": numbers.pop() if len(numbers) == 1 else name, "name": name}
    tier = _strictest(map(_tier_on, messages))
    if tier is PrivacyTier.UNCLASSIFIED:
        return channel
    return channel | {_TIER_KEY: tier.value}


def stage_capture_as_data_package(capture_dir: Path, staging_dir: Path) -> None:
    """Reshape a ``discord-capture/`` dir into the Data-Package layout (#687).

    Writes ``staging_dir/messages/<channel>/messages.json`` (deduped by stable
    message id, chronologically sorted) plus a ``channel.json`` so the existing
    :class:`DiscordIngestor` reads the captured messages with no parser rewrite.
    Both keep the level the operator declared for the channel (#1262).

    Args:
        capture_dir: The ``<vault>/discord-capture`` root the bot appends to.
        staging_dir: A scratch dir to materialise the Data-Package layout into.
    """
    if not capture_dir.is_dir():
        return
    for channel_dir in sorted(capture_dir.iterdir()):
        if not channel_dir.is_dir():
            continue
        messages = _read_capture_messages(channel_dir)
        if not messages:
            continue
        channel = channel_dir.name
        out_dir = staging_dir / "messages" / channel
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "messages.json").write_text(json.dumps(messages), encoding="utf-8")
        (out_dir / "channel.json").write_text(
            json.dumps(_staged_channel(channel, messages)), encoding="utf-8"
        )


def write_fragments(result: IngestResult, vault: Path) -> list[Path]:
    """Assemble + write every parsed fragment; return the written vault paths.

    The shared writer for all three Discord ingest paths — bot-capture
    (:func:`ingest_capture_dir`), Data Package (:func:`run_discord_data_package`),
    and the user-token exporter (:meth:`ExporterConnector._ingest`). This
    **always** writes each fragment — it does not skip existing files — but the
    path is deterministic (``frag-<sha>``), so re-writing an already-present
    fragment overwrites the same file in place. Callers that need a "new only"
    count diff the returned paths against a pre-run snapshot (see
    :func:`run_discord_data_package`).

    **Holds the vault content-mutation lock across the writes (#2086).** Every
    Discord path writes ``01-Fragments`` here, so this is the one place the
    boundary can be taken without any of the three callers forgetting it —
    a deliberate exception to the "lock at the surface" rule in
    :mod:`creek.vault.mutations`, safe because no caller holds the lock.
    **Callers must not hold it**: it is not reentrant, so a caller that did
    would wait out the bound and fail. Parsing and staging stay outside the
    hold, and so does the exporter's network export.

    Args:
        result: The ingestor's result carrying the parsed fragments.
        vault: The Creek vault to write into.

    Returns:
        The vault path written for each fragment, in order.

    Raises:
        ContentMutationBusyError: When another writer held the content lock
            past the bounded wait; nothing was written. Raised as itself, not
            as ``typer.Exit``, because :func:`ingest_capture_dir` also runs
            behind the bot with no Typer context.
    """
    from creek.ingest.already_filed import FiledNotes
    from creek.ingest.base import assemble_ingested_fragment
    from creek.ingest.intake import SecretScan, take_in
    from creek.vault.mutations import hold_content_mutation
    from creek.vault.writer import VaultWriter

    # Constructed before the hold so a vault without its folders is refused
    # before the lock scaffolds ``00-Creek-Meta/locks/`` into it.
    writer = VaultWriter(vault_path=vault)
    for notice in result.notices:
        logger.warning("%s", notice)
    scan = SecretScan.for_vault(vault)
    filed = FiledNotes(writer, vault)
    paths: list[Path] = []
    with hold_content_mutation(vault):
        for parsed in result.fragments:
            assembled = take_in(assemble_ingested_fragment(parsed), scan)
            # No `record_source_provenance` call here, deliberately (#1575).
            # This is the third caller of `assemble_ingested_fragment` and it
            # does skip `run_ingest`, but `DiscordIngestor.parse` writes no
            # `source.original_file` at all, so there is no host path to
            # redact — and stamping one in would hand every fragment from a
            # channel the same non-null source key, which is a grouping signal
            # `creek/generate/voice_authenticity.py::_conversation_key` reads.
            # `tests/test_ingest_source_path_privacy.py` pins both halves of
            # that reasoning, so this exemption fails loudly if Discord ever
            # starts recording a source path.
            # Forwarded even though this ingestor emits no passthrough keys
            # today (#1392): every assemble->write chain carries the same
            # contract, so Discord capture cannot silently diverge from
            # `creek ingest`.
            held = filed.put_right(assembled) or filed.find(
                assembled.fragment, assembled.body
            )
            if held is not None:
                assembled.fragment.id = held
            paths.append(
                writer.write_fragment(
                    assembled.fragment,
                    body=assembled.body,
                    extra_frontmatter=assembled.extra_frontmatter,
                )
            )
    return paths


_REFUSAL_CONSOLE = Console(stderr=True)
"""stderr sink for a containment refusal (#1377).

stderr, not stdout: two of the three Discord entry points return a *count* on
stdout that a caller may be parsing, and a refusal is not a result.
"""


def _print_containment_refusal(exc: EscapingSymlinkError) -> None:
    """Show a containment refusal as a message rather than a traceback (#1377).

    The three Discord ingest entry points call ``DiscordIngestor().ingest``
    directly, and their CLI parents catch only unrelated exceptions
    (``TokenMissingError`` / ``CalledProcessError``, or nothing at all), so
    before #1377 an :class:`~creek._containment.EscapingSymlinkError` reached
    the operator as a raw traceback — from the one path whose operator is
    least equipped to read one, since a Discord Data Package is a ZIP someone
    unzipped wherever they happened to unzip it.

    **The caller must re-raise, and every caller here does.** Collecting this
    error into an ``IngestResult.errors`` list and continuing is not a
    degraded pass, it is mass data loss: a swallowed refusal leaves
    ``run_ingest``'s ``seen_keys`` empty and ``tomb_missing_units`` then
    soft-tombs every live ledger key. This function therefore only *prints*;
    it deliberately does not raise ``typer.Exit`` either, because
    :func:`ingest_capture_dir` also runs behind the bot with no typer context,
    where ``typer.Exit`` would surface as an unhandled click error.

    ``markup=False`` so a path containing square brackets cannot be eaten as
    Rich markup, and ``soft_wrap=True`` so the link's name is never split
    across a wrap point — the operator has to be able to copy it.

    Args:
        exc: The refusal to render. Its message names the link exactly as
            walked and never its resolved target, per #1087; nothing is added
            here that could reintroduce that oracle.
    """
    _REFUSAL_CONSOLE.print(
        f"Symlink containment: {exc}",
        style="red",
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


def ingest_capture_dir(capture_dir: Path, vault: Path) -> int:
    """Stage + ingest a bot-capture dir into *vault*; return fragments written.

    Idempotent: the messages stage into a **stable** vault-relative path, so the
    ``frag-<sha>`` id (which hashes the staged source path) is identical across
    runs. Combined with stable Discord message ids, re-running over an
    overlapping capture writes no duplicate fragments.

    Args:
        capture_dir: The ``<vault>/discord-capture`` root the bot appends to.
        vault: The Creek vault to write fragments into.

    Returns:
        The number of fragments written this run.

    Raises:
        ContentMutationBusyError: When another writer held the vault
            content-mutation lock past the bounded wait (#2086). Propagated
            for the bot to retry on its next pass, never turned into
            ``typer.Exit``: this runs with no Typer context.
    """
    # Stable, deterministic staging path (not a random tempdir) so the
    # source-path-derived fragment id stays constant across runs. A kill between
    # the rmtree and ingest leaves an empty/partial staging dir and writes zero
    # fragments — self-healing: the next run re-stages from the intact capture
    # dir, so a one-off "0 fragments" in the logs is not data loss.
    staging = vault / "00-Creek-Meta" / "State" / "discord" / "capture-staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    stage_capture_as_data_package(capture_dir, staging)
    try:
        documents = DiscordIngestor(discord_rules(vault)).ingest(staging)
    except EscapingSymlinkError as exc:
        _print_containment_refusal(exc)
        raise
    return len(write_fragments(documents, vault))


def run_discord_data_package(vault: Path, package: Path) -> int:
    """Ingest a downloaded Discord Data Package into *vault*; return new count (#688).

    The clean, always-available compliant path. The existing
    :class:`DiscordIngestor` reads the package in place (``messages/<channel>/``)
    with no reshape and no parser rewrite. Stable Discord message ids make a
    re-pointed or overlapping package a clean **no-op**: only fragments whose
    vault file did not already exist are counted as ingested, so there is no
    LLM/link re-spend on already-seen messages. The token-bearing modes
    (exporter/bot-capture) are unaffected — this path carries no secret.

    Args:
        vault: The Creek vault to write fragments into.
        package: Path to the downloaded Discord Data Package root (the dir
            containing ``messages/``).

    Returns:
        The number of **newly created** fragments this run (overwrites of
        already-present fragments are not counted).

    Raises:
        ContentMutationBusyError: When another writer held the vault
            content-mutation lock past the bounded wait (#2086); nothing was
            written. The ``before`` snapshot is taken outside that hold, so
            the advisory "new" count can drift if another writer lands a
            fragment between the snapshot and the writes; the vault itself
            cannot.
    """
    fragments_root = vault / "01-Fragments"
    before = set(fragments_root.rglob("*.md")) if fragments_root.is_dir() else set()
    try:
        documents = DiscordIngestor(discord_rules(vault)).ingest(package)
    except EscapingSymlinkError as exc:
        _print_containment_refusal(exc)
        raise
    written = write_fragments(documents, vault)
    # New = distinct written paths that did not pre-exist. `set(written)` also
    # collapses any duplicate path emitted within a single run, so a fragment is
    # counted at most once.
    return len(set(written) - before)
