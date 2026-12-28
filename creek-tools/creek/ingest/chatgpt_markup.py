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

from creek.ingest.chatgpt_sources import NOT_FOUND, is_worth_showing, sources_of

_FIELD: Final = "\ue202"

_TAG: Final[re.Pattern[str]] = re.compile(
    "(?P<space>[ \t]*)\ue200(?P<fields>[^\ue200\ue201]*)\ue201"
)
"""One whole tag, with the space before it, which goes when the tag leaves none."""

_CUT_OFF: Final[re.Pattern[str]] = re.compile(
    "(?P<space>[ \t]*)\ue200(?P<fields>\\w+(?:(?:\ue202[\\w\ue205-]+)+|\ue202?\\Z))"
)
"""The start of a tag whose end is missing: its kind and the ids that follow.

A kind with nothing after it counts only where the text ends. Anywhere else the
word may be the text's own.
"""

_LEFTOVER: Final[re.Pattern[str]] = re.compile("[\ue200-\ue206]")
"""A mark standing alone. No other private-use character is ChatGPT's to use."""

_CITATIONS: Final = frozenset({"cite", "filecite"})
"""The kinds that point at a source: a page, or a file sent to ChatGPT."""

_PRODUCTS: Final = frozenset({"product", "product_entity"})

_CARDS: Final = {
    "image_group": "pictures",
    "i": "pictures",
    "map": "a map",
    "products": "products",
    "navlist": "a list of links",
    "filenavlist": "a list of files",
}
"""The kinds that stand for a card in an answer, and what the card shows."""

_NAMES_UNDER: Final = {"image_group": "query", "products": "selections"}

_LINES: Final[re.Pattern[str]] = re.compile(r"L\d+(?:-L?\d+)?")
"""The lines of a page that were read, like ``L5-L9``."""

_AN_ID: Final[re.Pattern[str]] = re.compile(r"turn\d+[a-z_]+\d+")
_A_NAME: Final[re.Pattern[str]] = re.compile(r"[^\W\d_a-z]|\s")
"""A capital or a space, which a kind such as ``kitchen_tool`` has none of."""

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
        where the export says neither. A citation whose source is not in the
        export says so. Unchanged when it holds no tag.
    """
    return _read(text, metadata)[0]


def count_sources_not_found(text: str, metadata: object) -> int:
    """Count how often :func:`without_markup` says a source is not there (#2522).

    Args:
        text: The words of one part of a message.
        metadata: That message's ``metadata``.

    Returns:
        How many times the text it returns says so for a citation (#2534).
    """
    return _read(text, metadata)[1]


def _read(text: str, metadata: object) -> tuple[str, int]:
    """Return *text* without its tags, and how many sources were not found."""
    if _LEFTOVER.search(text) is None:
        return text, 0
    shown = _what_is_shown(metadata)
    sources = sources_of(metadata)
    not_found: list[int] = []

    def instead(match: re.Match[str]) -> str:
        fields = match["fields"]
        words = _own_words(fields.split(_FIELD)) or shown.get(fields, "")
        title, ids = _list_of_links(fields) or ("", _cited_ids(fields))
        if ids and not words:
            words = _LEFTOVER.sub("", f"{title} {sources.cited(ids)}").strip()
            not_found.append(words.count(NOT_FOUND))
        words = words or _card(fields.split(_FIELD))
        return f"{match['space']}{words}" if words else ""

    whole = _CUT_OFF.sub(instead, _TAG.sub(instead, text))
    return _LEFTOVER.sub("", whole), sum(not_found)


def _cited_ids(fields: str) -> list[str]:
    """Return the ids in a citation's fields, and none for another kind of tag.

    Args:
        fields: The tag's fields.

    Returns:
        What stands before a mark in each field, since the lines that were read
        follow one (#2534). An id cut short is kept, so that it can be said to
        lead nowhere. Lines in a field of their own are no id.
    """
    kind, *rest = fields.split(_FIELD)
    ids = [_LEFTOVER.split(one)[0].strip() for one in rest]
    if kind not in _CITATIONS:
        return []
    return [one for one in ids if one and not _LINES.fullmatch(one)]


def _list_of_links(fields: str) -> tuple[str, list[str]] | None:
    """Return the title of a list of links and the ids in it (#2538).

    Args:
        fields: The tag's fields.

    Returns:
        Both, or ``None`` for another kind of tag or a list without ids.
    """
    kind, *rest = fields.split(_FIELD)
    if kind != "navlist" or len(rest) < 2:
        return None
    ids = [one.strip() for listed in rest[1:] for one in listed.split(",")]
    return rest[0].strip(), [one for one in ids if one]


def _card(fields: list[str]) -> str:
    """Say which card ChatGPT showed where a tag stands (#2538).

    Args:
        fields: The tag's kind, and what follows it.

    Returns:
        A few words in brackets, with the names the tag carries. Nothing for a
        kind that shows no card.
    """
    kind, *rest = fields
    if kind not in _CARDS:
        return ""
    names = [
        " ".join(_LEFTOVER.sub(" ", name).split())
        for name in _names_in(kind, rest[0] if rest else "")
    ]
    if kind == "navlist" and len(rest) > 1:
        names = [rest[0].strip()]
    said = ", ".join(dict.fromkeys(filter(None, names)))
    return f"(ChatGPT showed {_CARDS[kind]}{': ' if said else ''}{said})"


def _names_in(kind: str, listed: str) -> list[str]:
    """Return the names in what a card's tag carries as JSON.

    Args:
        kind: The tag's kind.
        listed: What follows it: an object with the ``query`` of a group of
            pictures, or the ``selections`` of a list of products, each an id
            and a name.

    Returns:
        The names, or none when it holds something else.
    """
    try:
        said = json.loads(listed)
    except ValueError:
        return []
    found = said.get(_NAMES_UNDER.get(kind, "")) if isinstance(said, dict) else None
    return [
        name
        for one in (found if isinstance(found, list) else [])
        for name in (one[1:2] if isinstance(one, list) else [one])
        if isinstance(name, str)
    ]


def _own_words(fields: list[str]) -> str:
    """Return the words a tag carries itself.

    Args:
        fields: The tag's kind, and what follows it.

    Returns:
        The name in ``entity["kind", "Name", "about"]`` or in a product's
        tag (#2523), or the title of a ``url`` tag with its address. Nothing
        for any other kind.
    """
    kind, *rest = fields
    if kind == "entity" and rest:
        return _entity_name(rest[0])
    if kind in _PRODUCTS:
        return next(filter(None, map(_product_name, rest)), "")
    if kind == "url" and rest:
        title, *addresses = rest
        address = next(
            (one for one in addresses if one.startswith(("http://", "https://"))), ""
        )
        return f"[{title}]({address})" if address else title
    return ""


def _product_name(listed: str) -> str:
    """Return the name among what a product's tag lists, or nothing.

    Args:
        listed: JSON that holds the product's id, its name and perhaps more.

    Returns:
        The first text that reads as a name, or else the first that is no id.
    """
    try:
        said = json.loads(listed)
    except ValueError:
        return ""
    values = [*said.values()] if isinstance(said, dict) else said
    texts = [
        one
        for one in (values if isinstance(values, list) else [values])
        if isinstance(one, str) and one.strip() and not _AN_ID.fullmatch(one)
    ]
    return next(filter(_A_NAME.search, texts), texts[0] if texts else "")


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
        if isinstance(tag, str) and is_worth_showing(words):
            shown[_ENDS.sub("", tag)] = _LEFTOVER.sub("", words).strip()
    return shown


__all__ = ["count_sources_not_found", "without_markup"]
