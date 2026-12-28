"""Format-detection helpers shared by the ingestors.

Lives in its own module so neither :mod:`creek.ingest.documents` nor
:mod:`creek.ingest.substack` needs to import from the other to ask
"does this directory look like a Substack export?". Keeping detection
helpers cycle-free here means new format detectors can be added without
having to think about import order.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

POSTS_CSV_FILENAME = "posts.csv"
"""The canonical Substack-export metadata sidecar."""

_LEADING_DIGITS = re.compile(r"^(\d+)")
"""Capture the leading numeric component of a Substack HTML filename."""


SUBSCRIBER_CSV_SUFFIXES: frozenset[str] = frozenset(
    {".delivers.csv", ".opens.csv"},
)
"""Filename suffixes for per-post subscriber-engagement CSVs.

These files record which subscribers received or opened each post and
are pure PII. They MUST NOT produce fragments. The check is suffix-based
because Substack names them ``<post_id>.<slug>.delivers.csv`` /
``<post_id>.<slug>.opens.csv``.
"""

SUBSCRIBER_LIST_PREFIX = "email_list"
"""Filename prefix for the top-level subscriber list CSV (also PII)."""


def extract_post_id(filename: str) -> str | None:
    """Return the leading numeric component of a Substack HTML filename.

    Substack names post files ``<post_id>.<slug>.html``. We split on the
    leading digit run rather than ``"."`` because some slugs themselves
    contain ``.``, and a regex anchored at the start is the simplest
    way to read past those without misclassifying.
    """
    match = _LEADING_DIGITS.match(filename)
    if match is None:
        return None
    return match.group(1)


def is_substack_export(path: Path) -> bool:
    """Return whether *path* looks like a Substack export directory.

    A Substack export root holds a ``posts.csv`` sidecar plus at least
    one ``<post_id>.<slug>.html`` post file (Substack drops the HTML
    files either next to ``posts.csv`` or one level down inside a
    ``posts/`` subdirectory). Files and missing paths short-circuit to
    ``False`` so the check is safe to call against arbitrary CLI input.
    """
    if not path.exists() or not path.is_dir():
        return False
    if not (path / POSTS_CSV_FILENAME).is_file():
        return False
    return any(
        extract_post_id(p.name) is not None for p in path.rglob("*.html") if p.is_file()
    )


def is_subscriber_csv(path: Path) -> bool:
    """Return whether *path* is a subscriber-engagement CSV (PII).

    Covers both layouts: per-post ``<post_id>.<slug>.delivers.csv`` /
    ``.opens.csv`` and the top-level ``email_list*.csv`` roster.

    Decided from the file's name alone, and the one predicate every arrival
    route uses: all the readers, through
    :meth:`creek.ingest.base.Ingestor.ingest` (#2493), and the loose
    single-file upload in :mod:`creek_mcp.tools.upload` (#2133).

    Args:
        path: The file's path; only its last component is read.

    Returns:
        ``True`` when the name is one of Substack's subscriber CSVs.
    """
    name = path.name.lower()
    if name.startswith(SUBSCRIBER_LIST_PREFIX) and name.endswith(".csv"):
        return True
    return any(name.endswith(suffix) for suffix in SUBSCRIBER_CSV_SUFFIXES)


def subscriber_lists_notice(count: int) -> str:
    """Say that *count* subscriber lists were left out of an import.

    Args:
        count: How many files, at least one.

    Returns:
        A sentence naming no file, so it is safe to send to any caller.
    """
    lists = "list" if count == 1 else "lists"
    return (
        f"Left out {count} Substack subscriber {lists} (email_list*.csv, "
        "*.delivers.csv, *.opens.csv): they hold other people's email addresses."
    )


DISCORD_MESSAGES_FOLDERS: tuple[str, ...] = ("messages", "Messages")
"""The names a Discord package gives its channels' parent folder, preferred first.

Discord has named its package's top-level folders ``Account/``, ``Activity/``,
``Messages/`` and ``Servers/`` since 2024, and ``messages/`` before that; the
file names inside each channel folder are lowercase in both (#2171).
"""


def discord_messages_dir(root: Path) -> Path | None:
    """Return the folder under *root* that holds a Discord package's channels.

    The match is made against *root*'s real directory entries, never by
    joining a name and asking whether it exists: on a case-insensitive file
    system ``root / "messages"`` answers for ``Messages/`` too, so a joined
    path would pass there and then miss on the case-sensitive file system a
    vault runs on.

    Args:
        root: A candidate Discord export root.

    Returns:
        The channels' folder, or ``None`` when *root* has neither spelling.
    """
    if not root.is_dir():
        return None
    entries = {child.name: child for child in root.iterdir()}
    for name in DISCORD_MESSAGES_FOLDERS:
        folder = entries.get(name)
        if folder is not None and folder.is_dir():
            return folder
    return None


def is_discord_companion(path: Path) -> bool:
    """Report whether *path* names the channels of a Discord package (#2497).

    ``channel.json`` beside a channel's messages, and ``index.json`` beside the
    channels' folders, are read for what the channels are called. No note is
    made from them, which is not the same as nobody having read them.

    Args:
        path: A file of a source folder.

    Returns:
        ``True`` for either file.
    """
    if path.name == "channel.json":
        return (path.parent / "messages.json").is_file()
    return (
        path.name == "index.json"
        and path.parent.name in DISCORD_MESSAGES_FOLDERS
        and any(path.parent.glob("*/messages.json"))
    )


CHATGPT_GROUP_CHATS_FILENAME = "group_chats.json"
"""Where a ChatGPT export keeps chats with other people, which stay out (#2515)."""


def belongs_to_the_export(path: Path) -> bool:
    """Report whether *path* only describes or repeats the export beside it.

    Read as a document, each of these is a note the owner never wrote: ChatGPT's
    ``chat.html`` holds every conversation a second time (#2508) and its
    ``group_chats.json`` what other people wrote (#2515), Substack's
    ``posts.csv`` is a table of the posts, and Discord's ``README.txt`` is
    Discord's own (#2513).

    Args:
        path: A file of a source folder.

    Returns:
        ``True`` for such a file, when its export stands beside it.
    """
    folder = path.parent
    if path.name in {"chat.html", CHATGPT_GROUP_CHATS_FILENAME}:
        return any(folder.glob("conversations*.json"))
    if path.name == "README.txt":
        return any(
            is_discord_companion(folder / messages / "index.json")
            for messages in DISCORD_MESSAGES_FOLDERS
        )
    return path.name == POSTS_CSV_FILENAME and is_substack_export(folder)


def is_left_unread(path: Path) -> bool:
    """Report whether no reader takes a file of a source folder.

    Args:
        path: The file.

    Returns:
        ``True`` for a list of subscribers and for a file about an export.
    """
    return is_subscriber_csv(path) or belongs_to_the_export(path)


CLAUDE_MESSAGES_KEY = "chat_messages"
"""The key a claude.ai data export keeps one conversation's messages under."""


def _dicts_in(entries: list[Any]) -> list[dict[str, Any]]:
    """Return the entries of a parsed JSON array that are objects.

    Args:
        entries: The array.

    Returns:
        Its objects, in order.
    """
    return [entry for entry in entries if isinstance(entry, dict)]


def _is_one_claude_conversation(document: dict[str, Any]) -> bool:
    """Report whether *document* is a single Claude conversation.

    Args:
        document: One parsed JSON object.

    Returns:
        ``True`` with ``chat_messages``, or with ``messages`` and an id.
    """
    if CLAUDE_MESSAGES_KEY in document:
        return True
    return "messages" in document and not document.keys().isdisjoint(
        {"conversation_id", "uuid"}
    )


def claude_conversations(document: object) -> list[dict[str, Any]] | None:
    """Return the conversations a Claude export holds, or ``None``.

    The one statement of what a Claude export looks like, asked by the ingestor
    that reads it and by the upload surface that has to name it (#1428). Three
    shapes are read:

    * claude.ai's own ``conversations.json``: a top-level array whose entries
      carry ``chat_messages``. No other export has that key, so a ChatGPT or
      Discord array is never mistaken for this one;
    * ``{"conversations": [...]}``;
    * one conversation, ``{"messages": [...]}`` with an id.

    Args:
        document: One parsed JSON document.

    Returns:
        The conversation dicts, or ``None`` when *document* is something else.
        An empty array is something else: nothing in it says whose it is.
    """
    if isinstance(document, list):
        conversations = _dicts_in(document)
        is_export = any(CLAUDE_MESSAGES_KEY in entry for entry in conversations)
        return conversations if is_export else None
    if not isinstance(document, dict):
        return None
    wrapped = document.get("conversations")
    if isinstance(wrapped, list):
        return _dicts_in(wrapped)
    return [document] if _is_one_claude_conversation(document) else None
