"""Claude conversation JSON ingestor for the Creek ingest pipeline.

This module provides ``ClaudeIngestor``, a concrete ``Ingestor`` subclass
that reads Claude (claude.ai) conversation exports in JSON format and
produces ``ParsedFragment`` objects for downstream processing.

Supported export formats:

- **claude.ai's data export**: ``conversations.json``, a top-level array of
  ``{"uuid": ..., "name": ..., "chat_messages": [{"sender": ..., "text": ...,
  "content": [...]}]}`` (#1428)
- **Multi-conversation**: ``{"conversations": [{"uuid": ..., "messages": ...}, ...]}``
- **Single-conversation**: ``{"conversation_id": ..., "messages": [...]}``

Each human+assistant turn pair becomes one fragment. System prompts are
skipped. Timestamps are normalized to America/Los_Angeles.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from creek.ingest._detection import CLAUDE_MESSAGES_KEY, claude_conversations
from creek.ingest.base import (
    EARLIER_FORM_KEY,
    EarlierForm,
    ParsedFragment,
    RawDocument,
    normalize_encoding,
    normalize_timestamp,
    parse_authored_at,
)
from creek.ingest.export_source import ExportIngestor, export_directories
from creek.ingest.turns import group_turn_runs, merge_turn_texts
from creek.models import Authorship

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

    from creek.clean.filters.chatbot import ChatbotFilter

logger = logging.getLogger(__name__)

# Per-turn authorship roles stashed on ``ParsedFragment.metadata`` so the
# convert/frontmatter stages can attribute each split turn correctly: the
# human turn is the owner's voice, the AI turn is not.
_ROLE_SELF = Authorship.SELF.value
_ROLE_AI = Authorship.AI.value

_WORDS_ALONE = "words_alone"
"""Where a normalized message keeps its text without the files sent with it."""

# ---- Content Extraction ----


def _extract_text(content: str | list[dict[str, Any]]) -> str:
    """Extract plain text from a message content field.

    Claude exports may represent content as a plain string or as a
    list of typed parts (e.g., ``[{"type": "text", "text": "..."}]``).

    Args:
        content: The message content, either a string or a list of parts.

    Returns:
        The extracted text as a single string.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = [
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        return "\n".join(parts)
    return str(content)


def _sent_with(msg: dict[str, Any]) -> list[str]:
    """Name the files sent with a message, a line each (#2521).

    claude.ai lists a picture under ``files`` and a document under
    ``attachments``, where long pasted text is an entry without a name.

    Args:
        msg: A raw message dict.

    Returns:
        One ``Attachment:`` line for each file, in the export's order. A name
        listed twice is said once; each file without a name counts.
    """
    lines: list[str] = []
    for key, unnamed in (("files", "a file"), ("attachments", "pasted text")):
        listed = msg.get(key)
        for one in listed if isinstance(listed, list) else []:
            if not isinstance(one, dict):
                continue
            name = " ".join(str(one.get("file_name") or "").split())
            line = f"Attachment: {name or unnamed}"
            if not name or line not in lines:
                lines.append(line)
    return lines


def _as_note(text: str, role: str) -> str:
    """Return a turn as it stands in a note: the owner's words are quoted.

    Args:
        text: The turn's words.
        role: Who wrote them.

    Returns:
        The Markdown.
    """
    if role == _ROLE_AI:
        return text
    return "\n".join(f"> {line}" for line in text.split("\n"))


# ---- Conversation Normalization ----


def _normalize_conversations(data: object) -> list[dict[str, Any]]:
    """Normalize raw JSON data into a list of conversation dicts.

    Which documents are Claude exports, and where each keeps its
    conversations, is :func:`~creek.ingest._detection.claude_conversations`'
    question.

    Args:
        data: The parsed JSON data from a Claude export file.

    Returns:
        A list of normalized conversation dicts with ``uuid``, ``name``,
        ``created_at``, and ``messages`` keys.
    """
    return [_normalize_single(c) for c in claude_conversations(data) or []]


def _normalize_single(conv: dict[str, Any]) -> dict[str, Any]:
    """Normalize a single conversation dict to a canonical form.

    Maps variant field names (``conversation_id`` vs ``uuid``, ``title``
    vs ``name``, ``create_time`` vs ``created_at``, ``timestamp`` vs
    ``created_at`` on messages) to a consistent schema.

    Args:
        conv: A raw conversation dict from the export.

    Returns:
        A normalized conversation dict.
    """
    uuid = conv.get("uuid") or conv.get("conversation_id") or "unknown"
    name = conv.get("name") or conv.get("title") or "Untitled"
    created_at = conv.get("created_at") or conv.get("create_time") or ""
    model = conv.get("model")
    messages = _normalize_messages(
        conv.get(CLAUDE_MESSAGES_KEY) or conv.get("messages") or []
    )

    result: dict[str, Any] = {
        "uuid": uuid,
        "name": name,
        "created_at": created_at,
        "messages": messages,
    }
    if model:
        result["model"] = model
    return result


def _normalize_messages(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize message dicts to use consistent field names.

    Maps ``timestamp`` to ``created_at``, and claude.ai's ``sender`` to
    ``role``, when the canonical name is absent. A claude.ai message carries
    its words twice, as typed ``content`` parts and as a flat ``text`` that
    also names the tools a reply used; the parts are read, and ``text`` only
    when they hold no words, as in exports from before there were parts. The
    names of the files sent with a message follow its words, and the words
    alone are kept under :data:`_WORDS_ALONE`, as an older Creek filed them.

    Args:
        messages: List of raw message dicts.

    Returns:
        List of normalized message dicts.
    """
    normalized: list[dict[str, Any]] = []
    for msg in messages:
        m: dict[str, Any] = msg.copy()
        if "created_at" not in m and "timestamp" in m:
            m["created_at"] = m["timestamp"]
        if "role" not in m and "sender" in m:
            m["role"] = m["sender"]
        if not _extract_text(m.get("content", "")) and m.get("text"):
            m["content"] = m["text"]
        words = _extract_text(m.get("content", ""))
        if files := _sent_with(m):
            m["content"] = "\n".join([words, *files] if words.strip() else files)
        m[_WORDS_ALONE] = words
        normalized.append(m)
    return normalized


# ---- Turn Pairing ----


def _message_role(msg: dict[str, Any]) -> str:
    """Return a normalized message's role, or ``""`` when it has none.

    Args:
        msg: A normalized message dict.

    Returns:
        The ``role`` field as a string.
    """
    return str(msg.get("role", ""))


def _collapse_run(
    run: list[dict[str, Any]],
    carrier: dict[str, Any],
) -> dict[str, Any]:
    """Collapse a same-role run into one message dict (#1333).

    Args:
        run: The consecutive same-role messages of one turn side.
        carrier: The message of *run* whose non-content fields survive.
            Which one that is matters: :func:`_resolve_timestamp` and
            :func:`_resolve_authored_at` read ``created_at`` off the
            human dict, and both fragments of the turn are stamped from
            it, so the human carrier is the run's **last** message —
            what the pre-#1333 code already used. Anything else would
            re-stamp, and therefore re-mint the id of, the AI fragment
            whose text has not changed at all.

    Returns:
        A copy of *carrier* whose ``content`` is the merged run text.
    """
    merged = carrier.copy()
    merged["content"] = merge_turn_texts(
        [_extract_text(msg.get("content", "")) for msg in run]
    )
    merged[_WORDS_ALONE] = merge_turn_texts(
        [str(msg.get(_WORDS_ALONE, "")) for msg in run]
    )
    return merged


def _pair_turns(
    messages: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Pair human turns with their corresponding assistant responses.

    Skips system prompts. **Consecutive human messages are merged** into
    one human turn, and consecutive assistant messages into one assistant
    turn, joined by :data:`~creek.ingest.turns.TURN_TEXT_SEPARATOR`. A
    trailing human message without an assistant response is a turn with no
    answer (#2506).

    Until #1333 this function kept only *one* message per run — the last
    human, the first assistant — and dropped the others without a word.
    Sending a thought in two messages before the model replies is
    ordinary usage, so the first half of the operator's own prose never
    reached a fragment, and therefore never reached the voice corpus,
    which is built from ``source.author=self`` fragments. The docstring
    said "merged (only the last is kept)"; those are two different
    behaviours and the code did the second.

    Merging the assistant side does not fight
    :meth:`creek.clean.filters.chatbot.ChatbotFilter._collapse_regenerations`,
    which reduces an assistant run to its last message on the theory that
    the earlier ones are regenerations. That filter runs *before* pairing
    (:meth:`ClaudeIngestor._parse_conversation`), so when it is
    configured a set of regenerations arrives as one message and is
    returned byte-identically; the messages still in a run are the
    distinct responses that filter kept (#1427). When it is not
    configured, ingest has no evidence about which of two assistant
    messages the operator meant to keep, and preserving both is the only
    non-lossy answer.

    Args:
        messages: List of normalized message dicts.

    Returns:
        List of (human_message, assistant_message) tuples, one per turn,
        each carrying its run's merged text. The last one's assistant message
        is ``None`` when the model never answered.
    """
    runs = group_turn_runs(
        messages,
        role_of=_message_role,
        human_role="human",
        assistant_role="assistant",
    )
    return [
        (
            _collapse_run(human_run, human_run[-1]),
            _collapse_run(assistant_run, assistant_run[0]) if assistant_run else None,
        )
        for human_run, assistant_run in runs
    ]


# ---- Timestamp Resolution ----


def _resolve_timestamp(msg: dict[str, Any], fallback: str) -> str:
    """Resolve the timestamp for a message, falling back to a default.

    Args:
        msg: The message dict that may contain a ``created_at`` field.
        fallback: Fallback timestamp string to use if the message has none.

    Returns:
        A timestamp string.
    """
    ts = msg.get("created_at")
    if ts:
        return str(ts)
    return fallback or "2000-01-01T00:00:00Z"


def _resolve_authored_at(
    msg: dict[str, Any],
    conv_created_at: str,
) -> datetime | None:
    """Resolve a Claude turn's ``authored_at`` (FEAT-031).

    Precedence: per-message ``created_at`` first, then the
    conversation-level ``created_at`` as fallback. Unparseable values
    are logged and yield ``None`` so the downstream contract — never
    guess a date — is preserved.

    Args:
        msg: The human-side message dict for the turn.
        conv_created_at: The enclosing conversation's ``created_at``
            string. Empty string means "no conversation timestamp"
            and the result is ``None``.

    Returns:
        A tz-aware datetime or ``None``.
    """
    candidates: tuple[object, ...] = (msg.get("created_at"), conv_created_at)
    for candidate in candidates:
        if not candidate:
            continue
        try:
            parsed = parse_authored_at(candidate)
        except ValueError:
            logger.warning("Claude turn has unparseable created_at %r", candidate)
            continue
        if parsed is not None:
            return parsed
    return None


def _has_words(fragment: ParsedFragment) -> bool:
    """Say whether one half of a turn holds anything to read."""
    return bool(fragment.content.strip())


def _title_of(fragment: ParsedFragment) -> str:
    """Return the title of one half of a turn.

    Args:
        fragment: The half, with its conversation's name in its metadata.

    Returns:
        The conversation's name, the turn, and whether the model wrote it.
    """
    meta = fragment.metadata
    is_ai = meta.get("author_role", _ROLE_SELF) == _ROLE_AI
    name = meta.get("conversation_name", "Untitled")
    return f"{name} (turn {meta.get('turn_index', 0)}{', AI' if is_ai else ''})"


# ---- Claude Ingestor ----


class ClaudeIngestor(ExportIngestor):
    """Ingestor for Claude (claude.ai) conversation JSON exports.

    Reads Claude export files (JSON) and produces one ``ParsedFragment``
    per human+assistant turn pair. System prompts are skipped. Timestamps
    are normalized to America/Los_Angeles.

    The ingestor supports claude.ai's own ``conversations.json``, the
    multi-conversation wrapper format (``{"conversations": [...]}``) and the
    single-conversation format (``{"conversation_id": ..., "messages": [...]}``).

    An optional :class:`ChatbotFilter` can be provided to filter noise
    (system prompts, tool outputs, regenerations) before turn pairing.
    """

    def __init__(
        self,
        *,
        chatbot_filter: ChatbotFilter | None = None,
    ) -> None:
        """Initialise the Claude ingestor with an optional chatbot filter.

        Args:
            chatbot_filter: Optional pre-ingestion filter for noise removal.
                If ``None``, no filtering is applied.
        """
        self._chatbot_filter = chatbot_filter
        self._without_words = 0

    def left_out(self) -> list[str]:
        """Say how many halves of a turn held nothing to read (#2521).

        Returns:
            One sentence, or nothing when there were none.
        """
        count, self._without_words = self._without_words, 0
        if not count:
            return []
        return [
            f"Left out {count} Claude note(s) with nothing to read: a message the "
            "export gives no words for, or an answer that was only the use of a tool."
        ]

    def discover_tree(self, root: Path) -> list[RawDocument]:
        """Find every Claude export JSON file in a folder and those below it.

        Args:
            root: The folder to look in.

        Returns:
            One ``RawDocument`` per file that holds Claude conversations (see
            :func:`~creek.ingest._detection.claude_conversations`).
        """
        return [
            document
            for directory in export_directories(root)
            for json_path in sorted(directory.glob("*.json"))
            for document in self.discover_file(json_path)
        ]

    def discover_file(self, file_path: Path) -> list[RawDocument]:
        """Read one JSON file, when it is a Claude export.

        Args:
            file_path: The file.

        Returns:
            The document, or nothing when the file is something else.
        """
        raw = self._try_read_export(file_path)
        return [] if raw is None else [raw]

    def parse(self, raw: RawDocument) -> list[ParsedFragment]:
        """Extract conversation turn pairs from a Claude export document.

        Each human+assistant turn pair becomes one ``ParsedFragment``.
        System messages are skipped. A trailing human turn without an
        assistant response is filed alone.

        Args:
            raw: A ``RawDocument`` containing Claude export JSON bytes.

        Returns:
            A list of ``ParsedFragment`` objects, one per turn pair.
        """
        data = json.loads(raw.content.decode(raw.detected_encoding))
        conversations = _normalize_conversations(data)
        fragments: list[ParsedFragment] = []

        for conv in conversations:
            conv_fragments = self._parse_conversation(conv, str(raw.path))
            fragments.extend(conv_fragments)

        return fragments

    def convert_to_markdown(self, fragment: ParsedFragment) -> str:
        """Convert a single-turn parsed fragment to Markdown.

        Each conversation turn is its own fragment. The
        human turn — the owner's own words — is rendered as a blockquote
        (each line prefixed with ``>``); the AI turn is rendered as plain
        text, matching the prior merged formatting per role.

        Args:
            fragment: A parsed fragment carrying one turn's ``turn_text``
                and ``author_role``.

        Returns:
            A Markdown-formatted string for that single turn.
        """
        return _as_note(
            str(fragment.metadata.get("turn_text", "")),
            fragment.metadata.get("author_role", _ROLE_SELF),
        )

    def generate_frontmatter(self, fragment: ParsedFragment) -> dict[str, Any]:
        """Generate YAML frontmatter metadata for a Claude conversation fragment.

        Produces a dict with:

        - ``title``: Conversation name with turn index
        - ``created``: ISO timestamp in America/Los_Angeles
        - ``source.platform``: ``"claude"``
        - ``source.conversation_id``: The conversation UUID
        - ``source.original_file``: Path to the source export file
        - ``source.model``: The model used (if available)

        Args:
            fragment: A parsed fragment with conversation metadata.

        Returns:
            A dict of frontmatter key-value pairs.
        """
        meta = fragment.metadata
        conv_id = meta.get("conversation_id", "unknown")
        model = meta.get("model")
        is_ai = meta.get("author_role", _ROLE_SELF) == _ROLE_AI

        source: dict[str, Any] = {
            "platform": "claude",
            "conversation_id": conv_id,
            "original_file": fragment.source_path,
        }
        if model is not None:
            source["model"] = model
        if is_ai:
            # The AI turn is AI-authored, so it can never feed the voice proxy
            # (``source.author=ai`` makes ``voice_proxy_eligible`` False); zero
            # weight is belt-and-braces against future selectors. The voice
            # corpus enforces the authorship half in
            # ``creek.generate.voice._eligible_register`` (#1213); before that
            # it read only the weight, and this comment described a mechanism
            # nothing consulted.
            source["author"] = _ROLE_AI

        frontmatter_dict: dict[str, Any] = {
            "title": _title_of(fragment),
            "created": fragment.timestamp.isoformat(),
            "source": source,
        }
        if is_ai:
            frontmatter_dict["voice_weight"] = 0.0
        authored_at: datetime | None = meta.get("authored_at")
        if authored_at is not None:
            frontmatter_dict["authored_at"] = authored_at.isoformat()
        return frontmatter_dict

    # ---- Private Helpers ----

    def _try_read_export(self, json_path: Path) -> RawDocument | None:
        """Attempt to read and validate a JSON file as a Claude export.

        Args:
            json_path: Path to a candidate JSON file.

        Returns:
            A ``RawDocument`` if the file is a valid Claude export,
            or ``None`` if it is not.
        """
        try:
            content = json_path.read_bytes()
            data = json.loads(content)
        except (ValueError, OSError):
            logger.debug("Skipping non-JSON or unreadable file: %s", json_path)
            return None

        if claude_conversations(data) is None:
            return None

        _, detected = normalize_encoding(content)
        return RawDocument(
            path=json_path,
            content=content,
            metadata={},
            detected_encoding=detected,
        )

    def _parse_conversation(
        self,
        conv: dict[str, Any],
        source_path: str,
    ) -> list[ParsedFragment]:
        """Parse a single normalized conversation into fragments.

        Applies the chatbot filter to remove noise before pairing turns.

        Args:
            conv: A normalized conversation dict.
            source_path: The original file path string.

        Returns:
            A list of ParsedFragment objects.
        """
        messages = conv.get("messages", [])
        if self._chatbot_filter is not None:
            filter_result = self._chatbot_filter.filter_conversation(
                messages, platform="claude"
            )
            messages = filter_result.messages
        pairs = _pair_turns(messages)
        fallback_ts = conv.get("created_at", "2000-01-01T00:00:00Z")
        conv_id = conv.get("uuid", "unknown")
        conv_name = conv.get("name", "Untitled")
        model = conv.get("model")

        fragments: list[ParsedFragment] = []
        for idx, (human_msg, assistant_msg) in enumerate(pairs):
            fragments.extend(
                self._build_turn_fragments(
                    human_msg=human_msg,
                    assistant_msg=assistant_msg,
                    turn_index=idx,
                    conv_id=conv_id,
                    conv_name=conv_name,
                    model=model,
                    fallback_ts=fallback_ts,
                    source_path=source_path,
                )
            )

        filed = [fragment for fragment in fragments if _has_words(fragment)]
        self._without_words += len(fragments) - len(filed)
        return filed

    def _build_turn_fragments(
        self,
        *,
        human_msg: dict[str, Any],
        assistant_msg: dict[str, Any] | None,
        turn_index: int,
        conv_id: str,
        conv_name: str,
        model: str | None,
        fallback_ts: str,
        source_path: str,
    ) -> list[ParsedFragment]:
        """Build the human and AI fragments for one conversation turn.

        The human turn and the AI turn are genuinely different authors, so
        they become two separately-attributed fragments rather
        than one merged fragment. Both share the conversation id, turn index,
        and timestamp so threading/linking still works; ``author_role`` tags
        each for the convert/frontmatter stages.

        Args:
            human_msg: The human message dict.
            assistant_msg: The assistant message dict, or ``None`` when the
                model never answered.
            turn_index: Zero-based index of this turn pair.
            conv_id: Conversation UUID.
            conv_name: Conversation name/title.
            model: Model used for the conversation.
            fallback_ts: Fallback timestamp if messages lack timestamps.
            source_path: Original file path.

        Returns:
            ``[human_fragment, ai_fragment]`` for this turn, or the first
            alone.
        """
        ts_string = _resolve_timestamp(human_msg, fallback_ts)
        timestamp = normalize_timestamp(ts_string, source_tz=None)
        # FEAT-031: ``authored_at`` preserves the source's tz; falls
        # back to the conversation-level ``created_at`` and finally to
        # ``None`` when no real source date exists.
        authored_at = _resolve_authored_at(human_msg, fallback_ts)

        base: dict[str, Any] = {
            "conversation_id": conv_id,
            "conversation_name": conv_name,
            "turn_index": turn_index,
            "authored_at": authored_at,
        }
        if model is not None:
            base["model"] = model

        said = [(_ROLE_SELF, human_msg)]
        if assistant_msg is not None:
            said.append((_ROLE_AI, assistant_msg))
        fragments: list[ParsedFragment] = []
        for role, msg in said:
            text = _extract_text(msg.get("content", ""))
            fragment = ParsedFragment(
                content=text,
                metadata=base | {"author_role": role, "turn_text": text},
                source_path=source_path,
                timestamp=timestamp,
            )
            if text != msg[_WORDS_ALONE]:
                fragment.metadata[EARLIER_FORM_KEY] = EarlierForm(
                    body=_as_note(msg[_WORDS_ALONE], role),
                    title=_title_of(fragment),
                    authored_at=authored_at,
                )
            fragments.append(fragment)
        return fragments
