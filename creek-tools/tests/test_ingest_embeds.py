"""What a page embeds leaves a trace in the note (#2499).

The boxes below have the shape Substack writes them in; the words are made up.
"""

from __future__ import annotations

import json
from html import escape
from typing import Any

import pytest

from creek.ingest.embeds import embeds_as_links
from creek.ingest.html import parse_html_to_markdown

_POST = "https://example.substack.com/p/tides"


def _box(kind: str, said: object, inside: str = "", tag: str = "div") -> str:
    """Return one box as Substack writes it."""
    attrs = escape(said if isinstance(said, str) else json.dumps(said))
    return f'<{tag} class="{kind}" data-attrs="{attrs}">{inside}</{tag}>'


def _read(html: str) -> str:
    """Return the Markdown of a page with *html* in its middle."""
    return parse_html_to_markdown(f"<p>Before.</p>{html}<p>After.</p>").strip()


@pytest.mark.parametrize(
    ("html", "words"),
    [
        (
            '<iframe src="https://maps.example.com/embed?x=1"></iframe>',
            "[Embedded from maps.example.com](https://maps.example.com/embed?x=1)",
        ),
        (
            '<iframe title="A map" src="//maps.example.com/e"></iframe>',
            "[A map](https://maps.example.com/e)",
        ),
        (
            _box(
                "youtube-wrap",
                {"videoId": "abc123"},
                '<div><iframe src="https://www.youtube-nocookie.com/embed/abc123">'
                "</iframe></div>",
            ),
            "[Embedded from www.youtube.com](https://www.youtube.com/watch?v=abc123)",
        ),
        (
            _box(
                "youtube-wrap",
                {"videoId": None},
                '<div><iframe src="https://www.youtube.com/embed/xyz"></iframe></div>',
            ),
            "[Embedded from www.youtube.com](https://www.youtube.com/embed/xyz)",
        ),
        (
            _box("vimeo-wrap", {"videoId": "77"}),
            "[Embedded from vimeo.com](https://vimeo.com/77)",
        ),
        (
            _box(
                "spotify-wrap podcast",
                {"title": "River songs", "url": "https://open.spotify.com/episode/1"},
                tag="iframe",
            ),
            "[River songs](https://open.spotify.com/episode/1)",
        ),
        (
            _box("digest-post-embed", {"title": "Tides", "canonical_url": _POST}),
            f"[Tides]({_POST})",
        ),
        (
            _box(
                "twitter-embed",
                {"name": "Wren", "url": "https://x.com/1", "full_text": "Low water."},
            ),
            "[Wren](https://x.com/1)\n\n> Low water.",
        ),
        (
            _box(
                "comment",
                {"url": _POST, "comment": {"name": "Wren", "body": "I was there."}},
            ),
            f"[Wren]({_POST})\n\n> I was there.",
        ),
        (_box("native-audio-embed", {"label": None}), "Audio: a recording"),
        (_box("native-audio-embed", {"label": "At dusk"}), "Audio: At dusk"),
        (_box("poll-embed", {"title": "Which boat?"}), "Which boat?"),
        (
            _box(
                "image-gallery-embed",
                {
                    "gallery": {
                        "images": [
                            {"src": "https://example.com/1.png"},
                            {"src": "https://example.com/2.png"},
                            {"src": ""},
                            "nonsense",
                        ],
                        "caption": "Two boats",
                    }
                },
            ),
            "![](https://example.com/1.png)\n\n![](https://example.com/2.png)\n\n"
            "Two boats",
        ),
    ],
)
def test_an_embed_becomes_words_where_it_stood(html: str, words: str) -> None:
    """Between the paragraph before it and the one after."""
    assert _read(html) == f"Before.\n\n{words}\n\nAfter."


def test_a_person_mentioned_keeps_their_name_in_the_sentence() -> None:
    """The name was missing from the middle of the sentence."""
    mention = _box("mention-wrap", {"name": "Wren Ferry", "url": None}, tag="span")

    page = f"<p>I rowed with {mention} that night.</p>"

    assert parse_html_to_markdown(page).strip() == "I rowed with Wren Ferry that night."


@pytest.mark.parametrize(
    "html",
    [
        _box("subscription-widget-wrap-editor", {"url": _POST, "text": "Subscribe"}),
        _box("directMessage button", {"userName": "Wren"}),
        _box("mystery-embed", {}),
        _box("mystery-embed", "not json"),
        _box("mystery-embed", [1]),
        _box("image-gallery-embed", {"gallery": {"images": None}}),
        "<iframe></iframe>",
        '<iframe src="about:blank"></iframe>',
    ],
)
def test_a_box_that_holds_nothing_of_the_post_leaves_nothing(html: str) -> None:
    """A subscribe button is not something the owner wrote."""
    assert _read(html) == "Before.\n\nAfter."


def test_a_box_inside_a_replaced_box_is_not_read_twice() -> None:
    """The outer one already says what both are."""
    inner = _box("digest-post-embed", {"title": "Inner", "url": _POST})

    page = _read(_box("digest-post-embed", {"title": "Outer", "url": _POST}, inner))

    assert page == f"Before.\n\n[Outer]({_POST})\n\nAfter."


@pytest.mark.parametrize(
    ("html", "words"),
    [
        (_box("button-wrapper", {"url": _POST}, f'<a href="{_POST}">Read</a>'), "Read"),
        (_box("pullquote", {}, "<p>Silt settles.</p>"), "Silt settles."),
        (_box("", {"alt": "x"}, tag="img"), ""),
    ],
)
def test_a_box_with_words_of_its_own_is_left_alone(html: str, words: str) -> None:
    """Markdown already has them."""
    assert words in _read(html)
    assert "Embedded from" not in _read(html)


def test_a_page_that_embeds_nothing_is_not_touched() -> None:
    """Not even its odd spacing."""
    page: Any = "<p>One</p>\n\n\n<P>two</P>"

    assert embeds_as_links(page) is page


def test_an_older_reading_can_still_be_had() -> None:
    """It is how a note filed before this is known."""
    page = '<p>Before.</p><iframe src="https://example.com/v"></iframe>'

    assert "example.com" not in parse_html_to_markdown(page, embeds=False)
