"""ChatGPT's hidden markup, turned into what ChatGPT shows (#2517).

ChatGPT marks citations, names and the like inside its own text. A tag opens
with U+E200 and ends with U+E201, and U+E202 parts its fields: the kind, then
what it points at. Two more characters stand around the words that a citation
covers. All are private-use characters, which show as nothing or as a box.
"""

from __future__ import annotations

import json
import re
from typing import Any, Final

_FIELD: Final = "\ue202"

_TAG: Final[re.Pattern[str]] = re.compile(
    "(?P<space>[ \t]*)\ue200(?P<fields>[^\ue200\ue201]*)\ue201"
)
"""One whole tag, with the space before it, which goes when the tag leaves none."""

_CUT_OFF: Final[re.Pattern[str]] = re.compile(
    "[ \t]*\ue200\\w+(?:(?:\ue202[\\w-]+)+|\ue202?\\Z)"
)
"""The start of a tag whose end is missing: its kind and the ids that follow.

A kind with nothing after it counts only where the text ends. Anywhere else the
word may be the text's own.
"""

_LEFTOVER: Final[re.Pattern[str]] = re.compile("[\ue200-\ue206]")
"""A mark standing alone. No other private-use character is ChatGPT's to use."""

_ENDS: Final[re.Pattern[str]] = re.compile("^\\s*\ue200|\ue201\\s*$")
"""The two ends of a tag, so that its fields can be compared."""


def without_markup(text: str, metadata: object) -> str:
    """Return *text* as ChatGPT shows it.

    Args:
        text: The words of one part of a message.
        metadata: That message's ``metadata``, which may say what stands for
            each tag.

    Returns:
        The text with every tag replaced by a name or a link, or by nothing
        where the export says neither. Unchanged when it holds no tag.
    """
    if _LEFTOVER.search(text) is None:
        return text
    shown = _what_is_shown(metadata)

    def instead(match: re.Match[str]) -> str:
        fields = match["fields"]
        words = _own_words(fields.split(_FIELD)) or shown.get(fields, "")
        return f"{match['space']}{words}" if words else ""

    return _LEFTOVER.sub("", _CUT_OFF.sub("", _TAG.sub(instead, text)))


def _own_words(fields: list[str]) -> str:
    """Return the words a tag carries itself.

    Args:
        fields: The tag's kind, and what follows it.

    Returns:
        The name in ``entity["kind", "Name", "about"]``, or the title of a
        ``url`` tag with its address. Nothing for any other kind.
    """
    kind, *rest = fields
    if kind == "entity" and rest:
        return _entity_name(rest[0])
    if kind == "url" and rest:
        title, *addresses = rest
        address = next(
            (one for one in addresses if one.startswith(("http://", "https://"))), ""
        )
        return f"[{title}]({address})" if address else title
    return ""


def _entity_name(listed: str) -> str:
    """Return the name in an entity tag's list, or nothing when it has none."""
    try:
        said = json.loads(listed)
    except ValueError:
        return ""
    if not isinstance(said, list) or len(said) < 2:
        return ""
    return said[1] if isinstance(said[1], str) else ""


def _what_is_shown(metadata: object) -> dict[str, str]:
    """Return what the export says stands for each of a message's tags.

    Args:
        metadata: The message's ``metadata``. Its ``content_references`` name
            a tag in ``matched_text`` and the Markdown for it in ``alt``.

    Returns:
        ``{a tag's fields: its Markdown}``.
    """
    listed: Any = (
        metadata.get("content_references") if isinstance(metadata, dict) else None
    )
    shown: dict[str, str] = {}
    for one in listed if isinstance(listed, list) else []:
        if not isinstance(one, dict):
            continue
        tag, words = one.get("matched_text"), one.get("alt")
        if isinstance(tag, str) and isinstance(words, str):
            shown[_ENDS.sub("", tag)] = _LEFTOVER.sub("", words).strip()
    return shown


__all__ = ["without_markup"]
