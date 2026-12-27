"""ChatGPT conversation JSON ingestor for the Creek ingest pipeline.

Parses ChatGPT's tree-structured JSON export format into Creek fragments.
ChatGPT exports contain a list of conversations, each with a ``mapping``
dict of message nodes connected by ``parent``/``children`` references.

The ingestor:

1. **Discovers** ``.json`` files in a source directory.
2. **Parses** the tree-structured ``mapping`` to extract ordered
   user+assistant message pairs, following the longest branch
   when conversations branch.
3. **Converts** each pair to blockquote-formatted Markdown.
4. **Generates** YAML frontmatter with ``source.platform: "chatgpt"``.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from creek.ingest._detection import (
    CHATGPT_GROUP_CHATS_FILENAME,
    claude_conversations,
)
from creek.ingest.base import (
    EARLIER_FORM_KEY,
    EarlierForm,
    ParsedFragment,
    RawDocument,
    normalize_encoding,
)
from creek.ingest.chatgpt_markup import count_sources_not_found, without_markup
from creek.ingest.chatgpt_sources import NOT_FOUND
from creek.ingest.export_source import ExportIngestor, export_directories
from creek.ingest.turns import group_turn_runs, merge_turn_texts
from creek.models import Authorship
from creek.time import LA_TZ

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from creek.clean.filters.chatbot import ChatbotFilter

logger = logging.getLogger(__name__)

# Per-turn authorship roles stashed on ``ParsedFragment.metadata`` so the
# frontmatter stage can attribute each split turn: the human turn is the
# owner's voice, the AI turn is quarantined out of the voice proxy.
_ROLE_SELF = Authorship.SELF.value
_ROLE_AI = Authorship.AI.value


class ChatGPTIngestor(ExportIngestor):
    """Ingestor for ChatGPT JSON conversation exports.

    Handles the tree-structured ``mapping`` format used by ChatGPT's
    data export feature, where messages are connected via
    ``parent``/``children`` references.

    An optional :class:`ChatbotFilter` can be provided to filter noise
    (system prompts, tool outputs, regenerations) before turn pairing.
    """

    def __init__(
        self,
        *,
        chatbot_filter: ChatbotFilter | None = None,
    ) -> None:
        """Initialise the ChatGPT ingestor with an optional chatbot filter.

        Args:
            chatbot_filter: Optional pre-ingestion filter for noise removal.
                If ``None``, no filtering is applied.
        """
        self._chatbot_filter = chatbot_filter
        self._on_other_branches = 0
        self._without_words = 0
        self._group_chats = 0
        self._sources_not_found = 0

    def left_out(self) -> list[str]:
        """Say what the export holds that was not filed, as counts.

        Returns:
            One sentence each for messages in another version of a conversation
            (#2505), notes with nothing to read (#2516), group chats (#2515) and
            sources cited but not in the export (#2522). Nothing for a kind the
            export has none of.
        """
        said = [
            (
                self._on_other_branches,
                "ChatGPT message(s) from other versions of a conversation, made by "
                "editing a message or asking again. The version ChatGPT shows is "
                "the one that was read.",
            ),
            (
                self._without_words,
                "ChatGPT note(s) with nothing to read: a voice message the export "
                "gives no words for, or an answer that was only code or reasoning.",
            ),
            (
                self._group_chats,
                "ChatGPT group chat(s). They hold what other people wrote, so "
                "Creek does not import them.",
            ),
            (
                self._sources_not_found,
                "link(s) to sources that ChatGPT cites, since the export does not "
                f'say where they lead. Each note says "{NOT_FOUND}" there.',
            ),
        ]
        self._on_other_branches = self._without_words = self._group_chats = 0
        self._sources_not_found = 0
        return [f"Left out {count} {what}" for count, what in said if count]

    def discover_tree(self, root: Path) -> list[RawDocument]:
        """Find ChatGPT export JSON files in a folder and those below it.

        Args:
            root: The folder to look in.

        Returns:
            One ``RawDocument`` per file whose content is a ChatGPT export.
            Files that contain other JSON are skipped.
        """
        return [
            document
            for directory in export_directories(root)
            for json_file in sorted(directory.glob("*.json"))
            for document in self.discover_file(json_file)
        ]

    def discover_file(self, file_path: Path) -> list[RawDocument]:
        """Read one JSON file, when it is a ChatGPT export.

        Args:
            file_path: The file.

        Returns:
            The document, or nothing when the file is something else.
        """
        raw_bytes = file_path.read_bytes()
        _text, encoding = normalize_encoding(raw_bytes)
        if not _is_chatgpt_export(raw_bytes, encoding):
            if file_path.name == CHATGPT_GROUP_CHATS_FILENAME:
                self._group_chats += _count_group_chats(raw_bytes, encoding)
            logger.debug("Skipping non-ChatGPT JSON file: %s", file_path)
            return []
        return [
            RawDocument(
                path=file_path,
                content=raw_bytes,
                metadata={"source_type": "chatgpt"},
                detected_encoding=encoding,
            )
        ]

    def parse(self, raw: RawDocument) -> list[ParsedFragment]:
        """Extract conversation turns from a ChatGPT JSON export.

        Decodes the JSON content, iterates over conversations, and
        extracts user+assistant message pairs by traversing the
        tree-structured ``mapping``. For branching conversations,
        the branch ChatGPT shows is followed.

        Args:
            raw: A raw document containing ChatGPT JSON data.

        Returns:
            A list of ``ParsedFragment`` objects, one per user+assistant pair.
        """
        text = raw.content.decode(raw.detected_encoding, errors="replace")
        conversations: list[dict[str, Any]] = json.loads(text)

        fragments: list[ParsedFragment] = []
        for conv in conversations:
            conv_fragments = self._parse_conversation(conv, str(raw.path))
            fragments.extend(conv_fragments)
        return fragments

    def convert_to_markdown(self, fragment: ParsedFragment) -> str:
        """Convert a parsed fragment to blockquote-formatted Markdown.

        Wraps the fragment content in a blockquote and prepends the
        conversation title as a heading.

        Args:
            fragment: The parsed fragment to convert.

        Returns:
            A Markdown-formatted string with title and blockquoted content.
        """
        title = fragment.metadata.get("title", "Untitled Conversation")
        return _as_quote(title, fragment.content)

    def generate_frontmatter(self, fragment: ParsedFragment) -> dict[str, Any]:
        """Generate YAML frontmatter metadata for a ChatGPT fragment.

        Produces frontmatter with ``source.platform`` set to ``"chatgpt"``
        and includes the conversation title, creation timestamp, and
        original file path. FEAT-031: the per-message ``create_time``
        (falling back to the conversation's ``create_time``) lands on
        ``authored_at`` in UTC.

        Args:
            fragment: The parsed fragment to generate frontmatter for.

        Returns:
            A dict of frontmatter key-value pairs.
        """
        is_ai = fragment.metadata.get("author_role", _ROLE_SELF) == _ROLE_AI
        source: dict[str, Any] = {
            "platform": "chatgpt",
            "original_file": fragment.source_path,
        }
        conv_id = fragment.metadata.get("conversation_id")
        if conv_id is not None:
            source["conversation_id"] = conv_id
        if is_ai:
            # AI turns are AI-authored, excluded from the voice proxy via
            # ``voice_proxy_eligible``; zero weight is belt-and-braces. The
            # authorship half is enforced by
            # ``creek.generate.voice._eligible_register`` (#1213).
            source["author"] = _ROLE_AI
        frontmatter_dict: dict[str, Any] = {
            "title": fragment.metadata.get("title", "Untitled Conversation"),
            "created": fragment.timestamp.isoformat(),
            "source": source,
        }
        if is_ai:
            frontmatter_dict["voice_weight"] = 0.0
        authored_at: datetime | None = fragment.metadata.get("authored_at")
        if authored_at is not None:
            frontmatter_dict["authored_at"] = authored_at.isoformat()
        return frontmatter_dict

    # ---- Private helpers ----

    def _parse_conversation(
        self,
        conv: dict[str, Any],
        source_path: str,
    ) -> list[ParsedFragment]:
        """Parse a single ChatGPT conversation into fragments.

        Traverses the tree-structured mapping to extract an ordered
        list of messages, then pairs user+assistant messages into
        fragments.

        Args:
            conv: A single conversation dict from the ChatGPT export.
            source_path: The file path of the source document.

        Returns:
            A list of ``ParsedFragment`` objects for this conversation.
        """
        mapping = conv.get("mapping")
        if not mapping:
            return []

        title = conv.get("title") or "Untitled Conversation"
        create_time = conv.get("create_time", 0.0)
        timestamp = _epoch_to_la_datetime(create_time)
        conversation_id: str | None = conv.get("id")

        ordered_messages = _linearize_tree(mapping, conv.get("current_node"))
        self._on_other_branches += _count_said(
            node.get("message") for node in mapping.values()
        ) - _count_said(ordered_messages)

        # Apply chatbot filter if configured
        if self._chatbot_filter is not None:
            normalized = _normalize_chatgpt_messages(ordered_messages)
            filter_result = self._chatbot_filter.filter_conversation(
                normalized, platform="chatgpt"
            )
            ordered_messages = _denormalize_chatgpt_messages(
                filter_result.messages, ordered_messages
            )

        fragments = _pair_messages_to_fragments(
            ordered_messages,
            title,
            timestamp,
            source_path,
            conversation_id,
            conversation_create_time=create_time,
            former_title=str(conv.get("title", title)),
        )
        filed = [fragment for fragment in fragments if fragment.content.strip()]
        self._without_words += len(fragments) - len(filed)
        self._sources_not_found += sum(map(_count_sources_not_found, ordered_messages))
        return filed


def _normalize_chatgpt_messages(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize ChatGPT message dicts for the chatbot filter.

    Converts ChatGPT's ``author.role`` / ``content.parts`` structure
    into the flat ``role`` / ``content`` format expected by
    :class:`ChatbotFilter`.

    Args:
        messages: List of raw ChatGPT message dicts.

    Returns:
        List of normalized message dicts with ``role`` and ``content`` keys.
    """
    normalized: list[dict[str, Any]] = []
    for msg in messages:
        role = _get_message_role(msg)
        text = _extract_message_text(msg)
        normalized.append({"role": role, "content": text, "_original": msg})
    return normalized


def _denormalize_chatgpt_messages(
    filtered: list[dict[str, Any]],
    originals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Map filtered normalized messages back to original ChatGPT format.

    Uses the ``_original`` reference stored during normalization to
    return the original message dicts that passed filtering.

    Args:
        filtered: Filtered normalized messages from the chatbot filter.
        originals: The original unfiltered ChatGPT messages.

    Returns:
        List of original ChatGPT message dicts that passed filtering.
    """
    result: list[dict[str, Any]] = []
    for msg in filtered:
        original = msg.get("_original")
        if original is not None:
            result.append(original)
    return result


def _count_group_chats(raw_bytes: bytes, encoding: str) -> int:
    """Count the chats in an export's ``group_chats.json`` (#2515).

    Args:
        raw_bytes: The file's content.
        encoding: The detected character encoding.

    Returns:
        How many it lists. None for a file of another shape.
    """
    try:
        data = json.loads(raw_bytes.decode(encoding, errors="replace"))
    except ValueError:
        return 0
    chats = data.get("chats") if isinstance(data, dict) else None
    return len(chats) if isinstance(chats, list) else 0


def _is_chatgpt_export(raw_bytes: bytes, encoding: str) -> bool:
    """Check whether *raw_bytes* looks like a ChatGPT conversation export.

    A valid ChatGPT export is a JSON array whose elements are dicts
    (each representing a conversation).  Any other top-level JSON
    structure is rejected, and so is Claude's own array of conversations,
    which keeps its messages under another key.

    Args:
        raw_bytes: The raw file content.
        encoding: The detected character encoding.

    Returns:
        ``True`` if the content is a JSON list of dicts, ``False`` otherwise.
    """
    try:
        data = json.loads(raw_bytes.decode(encoding, errors="replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False

    if not isinstance(data, list):
        return False

    # An empty list is technically valid (no conversations)
    return claude_conversations(data) is None and all(
        isinstance(item, dict) for item in data
    )


_MISSING_TIMESTAMP_SENTINEL = datetime(2000, 1, 1, tzinfo=LA_TZ)
"""Fixed sentinel datetime used when a ChatGPT export has no timestamp."""


def _epoch_to_la_datetime(epoch: float | None) -> datetime:
    """Convert a Unix epoch float to a timezone-aware LA datetime.

    Returns a fixed sentinel value (``2000-01-01T00:00:00-08:00``)
    when *epoch* is ``None`` or ``0.0``, rather than using the
    current wall-clock time, to keep output deterministic.

    Args:
        epoch: Unix timestamp as a float, or None.

    Returns:
        A datetime in America/Los_Angeles timezone.
    """
    if epoch is None or epoch == 0.0:
        return _MISSING_TIMESTAMP_SENTINEL
    return datetime.fromtimestamp(epoch, tz=UTC).astimezone(LA_TZ)


def _node_create_time(mapping: dict[str, Any], node_id: str) -> float:
    """Return a node's message ``create_time`` (``0.0`` when missing).

    Used to order reconstructed children deterministically.
    """
    message = (mapping.get(node_id) or {}).get("message") or {}
    create_time = message.get("create_time")
    return float(create_time) if isinstance(create_time, (int, float)) else 0.0


def _reconstruct_children_from_parents(mapping: dict[str, Any]) -> None:
    """Rebuild each node's ``children`` from its ``parent`` pointer, in place.

    Current ChatGPT exports omit ``children`` arrays, carrying only ``parent``
    pointers; without reconstruction the walk in :func:`_linearize_tree` stalls
    at the root and yields zero messages (#592). Children are ordered by message
    ``create_time`` so the longest-branch walk stays deterministic.

    Args:
        mapping: The ``mapping`` dict from a ChatGPT conversation (mutated).
    """
    children: dict[str, list[str]] = {node_id: [] for node_id in mapping}
    for node_id, node in mapping.items():
        parent = node.get("parent")
        if parent is not None and parent in children:
            children[parent].append(node_id)
    for parent_id, child_ids in children.items():
        child_ids.sort(key=lambda cid: _node_create_time(mapping, cid))
        mapping[parent_id]["children"] = child_ids


def _as_quote(title: str, content: str) -> str:
    """Return a turn as it stands in a note: a heading, and the words quoted.

    Args:
        title: The turn's title.
        content: Its words.

    Returns:
        The Markdown.
    """
    lines = (f"> {line}" if line.strip() else ">" for line in content.split("\n"))
    quoted = "\n".join(lines)
    return f"# {title}\n\n{quoted}\n"


def _count_said(messages: Iterable[dict[str, Any] | None]) -> int:
    """Count the messages a person or the model wrote words in.

    Args:
        messages: Messages of a conversation; ``None`` for a node without one.

    Returns:
        How many are the owner's or the model's and hold text.
    """
    return sum(
        1
        for message in messages
        if message is not None
        and _get_message_role(message) in {"user", "assistant"}
        and _extract_message_text(message).strip()
    )


def _branch_to(node_id: object, mapping: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the messages on the way from the start to one node (#2505).

    Args:
        node_id: The conversation's ``current_node``, the last message of the
            version ChatGPT shows.
        mapping: The ``mapping`` dict from a ChatGPT conversation.

    Returns:
        The messages in order. None when the node is not in the conversation.
    """
    way: dict[str, dict[str, Any]] = {}
    while isinstance(node_id, str) and node_id in mapping and node_id not in way:
        way[node_id] = mapping[node_id]
        node_id = mapping[node_id].get("parent")
    messages = (node.get("message") for node in reversed(way.values()))
    return [message for message in messages if message is not None]


def _linearize_tree(
    mapping: dict[str, Any],
    current_node: object = None,
) -> list[dict[str, Any]]:
    """Linearize a ChatGPT tree-structured mapping into an ordered message list.

    Follows the branch that ends at *current_node*, which is the one ChatGPT
    shows. Without a usable one it finds the root node (parent is None), then
    walks the tree depth-first, always choosing the child branch with the most
    descendants when branching occurs. When the mapping carries no
    ``children`` arrays (current export format — parent pointers only), the
    children are first reconstructed from the ``parent`` links (#592).

    Args:
        mapping: The ``mapping`` dict from a ChatGPT conversation.
        current_node: The conversation's ``current_node``, if it names one.

    Returns:
        An ordered list of message dicts (excluding null messages).
    """
    if shown := _branch_to(current_node, mapping):
        return shown
    if not any(node.get("children") for node in mapping.values()):
        _reconstruct_children_from_parents(mapping)
    root_id = _find_root_id(mapping)
    if root_id is None:
        return []

    messages: list[dict[str, Any]] = []
    visited: set[str] = set()
    current_id: str | None = root_id

    while current_id is not None:
        if current_id in visited:
            logger.warning("Cycle detected at node %s; stopping traversal", current_id)
            break
        visited.add(current_id)

        node = mapping.get(current_id)
        if node is None:
            break

        msg = node.get("message")
        if msg is not None:
            messages.append(msg)

        children = node.get("children", [])
        current_id = _pick_longest_branch(children, mapping)

    return messages


def _find_root_id(mapping: dict[str, Any]) -> str | None:
    """Find the root node ID in a ChatGPT mapping (parent is None).

    Args:
        mapping: The ``mapping`` dict from a ChatGPT conversation.

    Returns:
        The ID of the root node, or None if not found.
    """
    for node_id, node in mapping.items():
        if node.get("parent") is None:
            return node_id
    return None


def _pick_longest_branch(
    children: list[str],
    mapping: dict[str, Any],
) -> str | None:
    """Choose the child node that leads to the longest branch.

    When a node has multiple children (branching conversation),
    selects the branch with the most total descendants.

    Args:
        children: List of child node IDs.
        mapping: The full mapping dict for counting descendants.

    Returns:
        The child ID leading to the longest branch, or None if no children.
    """
    if not children:
        return None
    if len(children) == 1:
        return children[0]

    best_child: str | None = None
    best_count = -1
    for child_id in children:
        count = _count_descendants(child_id, mapping)
        if count > best_count:
            best_count = count
            best_child = child_id
    return best_child


def _count_descendants(node_id: str, mapping: dict[str, Any]) -> int:
    """Count the total number of descendants of a node (iterative BFS).

    Uses an iterative breadth-first approach with a ``visited`` set to
    avoid infinite loops on malformed data and to handle arbitrarily
    deep trees without hitting Python's recursion limit.

    Args:
        node_id: The ID of the node to count descendants for.
        mapping: The full mapping dict.

    Returns:
        The total number of descendant nodes (including the node itself).
    """
    count = 0
    stack: list[str] = [node_id]
    visited: set[str] = set()

    while stack:
        nid = stack.pop()
        if nid in visited:
            continue
        visited.add(nid)
        node = mapping.get(nid)
        if node is None:
            continue
        count += 1
        stack.extend(node.get("children", []))

    return count


def _extract_message_text(msg: dict[str, Any]) -> str:
    """Extract the text content from a ChatGPT message dict.

    Joins the message's words, typed or spoken, without ChatGPT's hidden markup
    (#2517), and names what was sent with them (#2507). What a tool wrote is for
    the model and is left out, but for its pictures (#2516).

    Args:
        msg: A ChatGPT message dict.

    Returns:
        The joined text content, or an empty string if no text found.
    """
    parts = _parts_of(msg)
    if _get_message_role(msg) == "tool":
        return "\n".join(["Attachment: a picture from a tool"] * _count_pictures(parts))
    words = (
        without_markup(said, msg.get("metadata"))
        for said in map(_words_of_part, parts)
        if said
    )
    return "\n".join([*words, *_sent_with(msg, parts)])


def _count_sources_not_found(msg: dict[str, Any]) -> int:
    """Count the sources that a person's or the model's message cites in vain."""
    if _get_message_role(msg) not in {"user", "assistant"}:
        return 0
    return sum(
        count_sources_not_found(said, msg.get("metadata"))
        for said in filter(None, map(_words_of_part, _parts_of(msg)))
    )


def _parts_of(msg: dict[str, Any]) -> list[Any]:
    """Return the parts of a message's content that hold anything."""
    parts = (msg.get("content") or {}).get("parts") or []
    return [part for part in parts if part is not None]


def _former_message_text(msg: dict[str, Any]) -> str:
    """Return a message as Creek wrote it before #2507, objects and all."""
    return "\n".join(map(str, _parts_of(msg)))


def _former_turn_text(run: list[dict[str, Any]]) -> str:
    """Return half a turn as Creek wrote it then, when it read nothing by a tool."""
    return merge_turn_texts(
        [_former_message_text(m) for m in run if _get_message_role(m) != "tool"]
    )


def _words_of_part(part: object) -> str | None:
    """Return the words in one part of a message.

    Args:
        part: A string, or an object for something else than typed text.

    Returns:
        The text typed or spoken, or ``None`` for a picture or a recording.
    """
    if not isinstance(part, dict):
        return str(part)
    spoken = part.get("text")
    return spoken if isinstance(spoken, str) else None


def _sent_with(msg: dict[str, Any], parts: list[Any]) -> list[str]:
    """Name the files sent with a message, a line each.

    Args:
        msg: A ChatGPT message dict.
        parts: The parts of its content.

    Returns:
        The names the export gives. For a picture without one, only that there
        was a picture.
    """
    listed = (msg.get("metadata") or {}).get("attachments")
    names = [
        " ".join(str(one["name"]).split())
        for one in (listed if isinstance(listed, list) else [])
        if isinstance(one, dict) and one.get("name")
    ]
    unnamed = ["a picture"] * (0 if names else _count_pictures(parts))
    return [f"Attachment: {name}" for name in (*names, *unnamed)]


def _count_pictures(parts: list[Any]) -> int:
    """Count the pictures among the parts of a message."""
    return sum(
        isinstance(part, dict) and part.get("content_type") == "image_asset_pointer"
        for part in parts
    )


def _speaker_of(msg: dict[str, Any]) -> str:
    """Return whose turn a message belongs to.

    Args:
        msg: A ChatGPT message dict.

    Returns:
        Its role. ``assistant`` for a tool's message that holds a picture, which
        is part of the answer it was made for (#2516).
    """
    role = _get_message_role(msg)
    if role == "tool" and _count_pictures(_parts_of(msg)):
        return "assistant"
    return role


def _get_message_role(msg: dict[str, Any]) -> str:
    """Extract the author role from a ChatGPT message dict.

    Args:
        msg: A ChatGPT message dict.

    Returns:
        The role string (e.g., 'user', 'assistant', 'system').
    """
    author = msg.get("author", {})
    return str(author.get("role", "unknown"))


def _epoch_to_authored_at(epoch: float | None) -> datetime | None:
    """Convert a ChatGPT ``create_time`` epoch to a UTC ``authored_at`` (FEAT-031).

    ChatGPT exports stamp every node with a ``create_time`` Unix
    epoch float. Per FEAT-031 ``authored_at`` is returned in UTC
    (no LA coercion) so cross-tz aggregations downstream see the
    instant the user actually sent the message, not its LA wall
    rendering. Missing / sentinel values return ``None`` — never
    a guessed date.
    """
    if epoch is None or epoch == 0.0:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC)


def _pair_messages_to_fragments(
    messages: list[dict[str, Any]],
    title: str,
    conversation_timestamp: datetime,
    source_path: str,
    conversation_id: str | None = None,
    conversation_create_time: float | None = None,
    *,
    former_title: str,
) -> list[ParsedFragment]:
    """Pair user+assistant turns into fragments.

    Segments the ordered message list into ``(user_run, assistant_run)``
    turns via :func:`creek.ingest.turns.group_turn_runs`, merging each
    run's text. System messages are skipped, and so are a tool's but for its
    pictures; an unanswered user
    turn at the end is filed alone (#2506). Each fragment title includes a turn
    index to prevent collisions.

    Until #1333 this was an index walk that paired a user message only
    with a *strictly adjacent* assistant message, which lost content
    three ways, all silently: the first of two consecutive user messages
    was skipped entirely, the second of two consecutive assistant
    messages was swept up by the "any other role" arm, and a system node
    sitting between a question and its answer suppressed the whole
    exchange — despite this docstring already claiming system messages
    were skipped. The user-side loss is the costly one: those fragments
    are ``source.author=self`` and are what the voice fingerprint trains
    on.

    FEAT-031: each pair carries ``authored_at`` derived from the
    user message's ``create_time``. When the per-message field is
    absent we fall through to the conversation-level ``create_time``
    so a Substack-style "everything stamped at the conversation
    moment" export still anchors to a real source date instead of
    going to ``None``.

    Args:
        messages: Ordered list of ChatGPT message dicts.
        title: The conversation title.
        conversation_timestamp: The conversation creation timestamp.
        source_path: The source file path.
        conversation_id: Optional ChatGPT conversation ID for metadata.
        conversation_create_time: Raw epoch float from the conversation's
            ``create_time`` for the FEAT-031 ``authored_at`` fallback.
        former_title: The title an older Creek gave the conversation.

    Returns:
        A list of ``ParsedFragment`` objects, two per answered turn.
    """
    conv_authored_at = _epoch_to_authored_at(conversation_create_time)
    turns = group_turn_runs(
        messages,
        role_of=_speaker_of,
        human_role="user",
        assistant_role="assistant",
    )

    fragments: list[ParsedFragment] = []
    for turn_idx, (user_run, assistant_run) in enumerate(turns):
        fragments.extend(
            _build_turn_fragments(
                user_run=user_run,
                assistant_run=assistant_run,
                turn_idx=turn_idx,
                title=title,
                conversation_timestamp=conversation_timestamp,
                source_path=source_path,
                conversation_id=conversation_id,
                conv_authored_at=conv_authored_at,
                former_title=former_title,
            )
        )
    return fragments


def _build_turn_fragments(
    *,
    user_run: list[dict[str, Any]],
    assistant_run: list[dict[str, Any]],
    turn_idx: int,
    title: str,
    conversation_timestamp: datetime,
    source_path: str,
    conversation_id: str | None,
    conv_authored_at: datetime | None,
    former_title: str,
) -> list[ParsedFragment]:
    """Build the human and AI fragments for one ChatGPT turn.

    The human turn and the AI turn are emitted as two
    separately-attributed fragments rather than one merged fragment, so
    the model's prose can never train the voice proxy. Both share the
    conversation id, turn index, and timestamp so threading/linking
    still works.

    Args:
        user_run: The turn's consecutive user messages, in order.
        assistant_run: The turn's consecutive assistant messages.
        turn_idx: Zero-based index of this turn in the conversation.
        title: The conversation title.
        conversation_timestamp: Fallback timestamp for the turn.
        source_path: The source file path.
        conversation_id: Optional ChatGPT conversation ID for metadata.
        conv_authored_at: Conversation-level FEAT-031 fallback.
        former_title: The title an older Creek gave the conversation.

    Returns:
        ``[human_fragment, ai_fragment]`` for this turn, or the first alone
        when the model never answered. A half with nothing to read is blank.
    """
    # The run's *last* user message stamps the turn — the one the reply
    # actually answered, and the one the pre-#1333 adjacency walk already
    # picked, so no already-correct fragment id churns.
    user_time: float | None = user_run[-1].get("create_time")
    fragment_ts = (
        _epoch_to_la_datetime(user_time) if user_time else conversation_timestamp
    )
    msg_authored_at = _epoch_to_authored_at(user_time)
    authored_at = msg_authored_at if msg_authored_at is not None else conv_authored_at

    base_meta: dict[str, Any] = {
        "platform": "chatgpt",
        "authored_at": authored_at,
    }
    if conversation_id is not None:
        base_meta["conversation_id"] = conversation_id

    turn = f"turn {turn_idx}"
    said = [(_ROLE_SELF, turn, user_run)]
    if assistant_run:
        said.append((_ROLE_AI, f"{turn}, AI", assistant_run))
    fragments: list[ParsedFragment] = []
    for role, which, run in said:
        content = merge_turn_texts([_extract_message_text(m) for m in run])
        titled = f"{title} ({which})"
        former = f"{former_title} ({which})"
        body = _as_quote(former, _former_turn_text(run))
        metadata = base_meta | {"title": titled, "author_role": role}
        if body != _as_quote(titled, content):
            metadata[EARLIER_FORM_KEY] = EarlierForm(
                body=body, title=former, authored_at=authored_at
            )
        fragments.append(
            ParsedFragment(
                content=content,
                metadata=metadata,
                source_path=source_path,
                timestamp=fragment_ts,
            )
        )
    return fragments
