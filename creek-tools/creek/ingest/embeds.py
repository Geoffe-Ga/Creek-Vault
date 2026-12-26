"""Leave a link where a web page holds something Markdown has no word for (#2499).

A video, a song or a card for another post is an ``<iframe>``, or a box a page's
own script fills in later. Turned into Markdown, both leave nothing: the text
runs on as if nothing had stood there. Substack writes what such a box is for in
a ``data-attrs`` attribute, even a person's name in the middle of a sentence.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from bs4 import BeautifulSoup, Tag

_EMBED_MARK: Final[re.Pattern[str]] = re.compile(r"<iframe|data-attrs", re.IGNORECASE)
"""What a page with something to replace holds; any other is left untouched."""

_ADDRESS_KEYS: Final[tuple[str, ...]] = ("targetUrl", "canonical_url", "url")
"""Where Substack keeps an embed's address, the page before the player."""

_NAME_KEYS: Final[tuple[str, ...]] = ("title", "name", "label")
"""Where Substack keeps what an embed is called."""

_VIDEO_PAGES: Final[dict[str, str]] = {
    "youtube-wrap": "https://www.youtube.com/watch?v=",
    "vimeo-wrap": "https://vimeo.com/",
}
"""The page a video's id belongs to, by the class of its box."""

_WIDGETS: Final[frozenset[str]] = frozenset(
    {"button-wrapper", "directMessage", "subscription-widget-wrap-editor"}
)
"""Boxes that ask a reader to do something, and hold nothing of the post."""


def embeds_as_links(html: str) -> str:
    """Put a link in the place of each thing a page embeds.

    Args:
        html: The page.

    Returns:
        The page, unchanged when it embeds nothing.
    """
    if not _EMBED_MARK.search(html):
        return html
    from bs4 import BeautifulSoup

    page = BeautifulSoup(html, "html.parser")
    for box in page.select("[data-attrs]"):
        if box.decomposed or not _is_blank(box) or _WIDGETS & _classes(box):
            continue
        box.replace_with(*_said_by(page, box))
    for frame in page.find_all("iframe"):
        frame.replace_with(*_link(page, str(frame.get("title") or ""), _source(frame)))
    return str(page)


def _is_blank(box: Tag) -> bool:
    """Report whether a box leaves nothing in the text by itself."""
    return (
        box.name != "img"
        and not box.get_text(strip=True)
        and box.find(["img", "a"]) is None
    )


def _classes(box: Tag) -> set[str]:
    """Return the classes of a box."""
    return set(box.get_attribute_list("class"))


def _source(box: Tag) -> str:
    """Return the address of the frame a box is or holds, or nothing."""
    frame = box if box.name == "iframe" else box.find("iframe")
    return str(frame.get("src") or "") if frame is not None else ""


def _attributes(box: Tag) -> dict[str, Any]:
    """Return what Substack wrote about a box.

    Args:
        box: An element with a ``data-attrs`` attribute.

    Returns:
        The object in it, or an empty one when it holds something else.
    """
    try:
        said = json.loads(str(box.get("data-attrs")))
    except ValueError:
        return {}
    return said if isinstance(said, dict) else {}


def _first(said: dict[str, Any], keys: tuple[str, ...]) -> str:
    """Return the first of *keys* that holds words."""
    return next(
        (said[key] for key in keys if isinstance(said.get(key), str) and said[key]), ""
    )


def _said_by(page: BeautifulSoup, box: Tag) -> list[Tag]:
    """Return what stands for one box in the text.

    Args:
        page: The page, which makes new elements.
        box: A box that shows nothing by itself.

    Returns:
        A person's name, the pictures of a gallery, or a paragraph with a link
        and any words quoted from it. Nothing when the box says nothing.
    """
    said, classes = _attributes(box), _classes(box)
    if "mention-wrap" in classes:
        return [page.new_tag("span", string=_first(said, _NAME_KEYS))]
    if isinstance(gallery := said.get("gallery"), dict):
        return _pictures(page, gallery)
    if "native-audio-embed" in classes:
        label = _first(said, _NAME_KEYS)
        return [page.new_tag("p", string=f"Audio: {label or 'a recording'}")]
    address = _first(said, _ADDRESS_KEYS) or _source(box)
    if video := _first(said, ("videoId",)):
        for kind in _VIDEO_PAGES.keys() & classes:
            address = f"{_VIDEO_PAGES[kind]}{video}"
    comment = said.get("comment")
    quoted = comment if isinstance(comment, dict) else said
    words = _first(quoted, ("full_text", "body"))
    link = _link(page, _first(quoted, _NAME_KEYS), address)
    return [*link, page.new_tag("blockquote", string=words)] if words else link


def _pictures(page: BeautifulSoup, gallery: dict[str, Any]) -> list[Tag]:
    """Return the pictures of a gallery, each in a paragraph, and its caption."""
    listed = gallery.get("images")
    pictures = [
        str(one["src"])
        for one in (listed if isinstance(listed, list) else [])
        if isinstance(one, dict) and one.get("src")
    ]
    found: list[Tag] = []
    for source in pictures:
        paragraph = page.new_tag("p")
        paragraph.append(page.new_tag("img", src=source))
        found.append(paragraph)
    if caption := _first(gallery, ("caption",)):
        found.append(page.new_tag("p", string=caption))
    return found


def _link(page: BeautifulSoup, name: str, address: str) -> list[Tag]:
    """Return a paragraph linking to an address.

    Args:
        page: The page, which makes new elements.
        name: What it is called, or nothing.
        address: Where it is.

    Returns:
        The paragraph. The name alone when the address is not on the web, and
        nothing when there is neither.
    """
    address = f"https:{address}" if address.startswith("//") else address
    parts = urlsplit(address)
    paragraph = page.new_tag("p")
    if parts.scheme in {"http", "https"}:
        text = name or f"Embedded from {parts.hostname}"
        paragraph.append(page.new_tag("a", href=address, string=text))
    elif name:
        paragraph.string = name
    else:
        return []
    return [paragraph]


__all__ = ["embeds_as_links"]
