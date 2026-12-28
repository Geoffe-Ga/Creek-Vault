"""A citation keeps its link and a product its name (#2522, #2523, #2534).

Every chat here is made up, in the shape of an export whose references do not
repeat the citation they stand for.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from creek.ingest.chatgpt import ChatGPTIngestor
from creek.ingest.chatgpt_markup import count_sources_not_found, without_markup
from creek.ingest.chatgpt_sources import NOT_FOUND

if TYPE_CHECKING:
    from pathlib import Path


def _tag(*fields: str) -> str:
    """Return a hidden tag of *fields*."""
    return "\ue200" + "\ue202".join(fields) + "\ue201"


def _cite(*ids: str) -> str:
    """Return a citation of *ids*."""
    return _tag("cite", *ids)


def _ref(number: int, kind: str = "search") -> dict[str, Any]:
    """Return the id ``turn0<kind><number>`` the way an export spells it."""
    return {"turn_index": 0, "ref_type": kind, "ref_index": number}


def _page(title: object, url: object, *refs: dict[str, Any]) -> dict[str, Any]:
    """Return a page that a reference lists."""
    return {"title": title, "url": url, "refs": list(refs)}


_WEIR = "https://weirs.example/low"
_HERON = "https://herons.example/"
_METADATA: dict[str, Any] = {
    "content_references": [
        {
            "type": "grouped_webpages",
            "alt": f"([weirs.example]({_WEIR}))",
            "items": [_page("Low weirs", _WEIR, _ref(1))],
        },
        {
            "type": "grouped_webpages",
            "alt": None,
            "items": [
                _page("Herons [new]", _HERON, _ref(2)),
                _page(" ", "https://otters.example/", _ref(3, "news")),
            ],
        },
        {
            "type": "grouped_webpages",
            "refs": [_ref(5), _ref(6)],
            "alt": "([eels.example](https://eels.example/))",
        },
        {
            "type": "grouped_webpages",
            "refs": [_ref(7)],
            "fallback_items": [_page("Trout", "https://trout.example/")],
        },
        {"type": "grouped_webpages", "items": [_page("No page", None, _ref(8))]},
        {
            "type": "grouped_webpages",
            "alt": "()",
            "items": [
                _page("Ten", "https://ten.example/", _ref(10)),
                _page("Eleven", "https://eleven.example/", _ref(11)),
            ],
        },
        {
            "type": "grouped_webpages",
            "alt": "([Lost weirs]())",
            "items": [_page("Lost weirs", "", _ref(12))],
        },
        {"type": "hidden", "refs": [{"turn_index": 0}, "odd"]},
        "odd",
    ],
    "search_result_groups": [
        {
            "entries": [
                {
                    "title": "Mills",
                    "url": "https://mills.example/",
                    "ref_id": _ref(4),
                }
            ]
        }
    ],
}
_LOW = f"[Low weirs]({_WEIR})"
_TWO = "[Ten](https://ten.example/), [Eleven](https://eleven.example/)"
_EELS = "[eels.example](https://eels.example/)"


@pytest.mark.parametrize(
    ("ids", "shown", "missing"),
    [
        (["turn0search1"], f"([weirs.example]({_WEIR}))", 0),
        (
            ["turn0search2", "turn0news3"],
            f"([Herons (new)]({_HERON}), <https://otters.example/>)",
            0,
        ),
        (["turn0news3"], "(<https://otters.example/>)", 0),
        (
            ["turn0search1", "turn0search4"],
            f"({_LOW}, [Mills](https://mills.example/))",
            0,
        ),
        (["turn0search6", "turn0search5"], f"({_EELS})", 0),
        (["turn0search5"], f"({_EELS})", 0),
        (["turn0search7"], "([Trout](https://trout.example/))", 0),
        (["turn0search8"], f"(No page: {NOT_FOUND})", 1),
        (["turn9search9", "turn0search1"], f"({_LOW}, {NOT_FOUND})", 1),
        (["turn9search8", "turn9search9"], f"({NOT_FOUND})", 1),
        (["turn0search1\ue205L5-L9"], f"([weirs.example]({_WEIR}))", 0),
        (["turn0search1", "L5-L9"], f"([weirs.example]({_WEIR}))", 0),
        (["turn9view0\ue205L5-L9"], f"({NOT_FOUND})", 1),
        (["turn9"], f"({NOT_FOUND})", 1),
        (["turn0search1", "turn"], f"({_LOW}, {NOT_FOUND})", 1),
        (["turn0search10", "turn0search11"], f"({_TWO})", 0),
        (["turn0search12"], f"(Lost weirs: {NOT_FOUND})", 1),
        (["turn0search12", "turn9"], f"(Lost weirs: {NOT_FOUND}, {NOT_FOUND})", 2),
    ],
)
def test_a_citation_is_the_links_its_ids_lead_to(
    ids: list[str], shown: str, missing: int
) -> None:
    """And says so, in the note and in the count, where one leads nowhere."""
    text = f"A weir is a low dam {_cite(*ids)}."

    assert without_markup(text, _METADATA) == f"A weir is a low dam {shown}."
    assert count_sources_not_found(text, _METADATA) == missing


def test_a_cited_file_is_not_dropped_without_a_word() -> None:
    """Its line numbers are no source."""
    text = f"As you wrote {_tag('filecite', 'turn0file1', 'L3-L9')}."

    assert without_markup(text, _METADATA) == f"As you wrote ({NOT_FOUND})."
    assert count_sources_not_found(text, _METADATA) == 1


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        [],
        {"content_references": 3, "search_result_groups": "x"},
        {"content_references": [{"items": 1, "refs": 2, "alt": 3}]},
        {"content_references": [_page("Script", "javascript:x", _ref(1))]},
    ],
)
def test_metadata_of_another_shape_holds_no_source(metadata: object) -> None:
    """Nor does it stop the import."""
    shown = without_markup(f"A {_cite('turn0search1')}", metadata)

    assert shown == f"A ({NOT_FOUND})"


@pytest.mark.parametrize("alt", ["()", "([Name]())"])
def test_words_for_the_whole_tag_that_say_nothing_are_passed_over(alt: str) -> None:
    """The links that the ids lead to are used instead."""
    tag = _cite("turn0search1")
    references = [{"matched_text": tag, "alt": alt}, *_METADATA["content_references"]]

    shown = without_markup(f"A dam {tag}", {"content_references": references})

    assert shown == f"A dam ([weirs.example]({_WEIR}))"


@pytest.mark.parametrize(
    ("cited", "shown"),
    [
        ("turn0search1", f"([weirs.example]({_WEIR}))"),
        ("turn0search1\ue205L5-L9", f"([weirs.example]({_WEIR}))"),
        ("turn0sear", f"({NOT_FOUND})"),
    ],
)
def test_a_citation_whose_end_is_missing_is_read_too(cited: str, shown: str) -> None:
    """An answer that was stopped can end in one."""
    text = f"A dam \ue200cite\ue202{cited}"

    assert without_markup(text, _METADATA) == f"A dam {shown}"


@pytest.mark.parametrize("kind", ["product", "product_entity"])
@pytest.mark.parametrize(
    ("listed", "name"),
    [
        (['["turn0product1","Blue Kettle"]'], "Blue Kettle "),
        (['["kitchen_tool","Blue Kettle","a kettle"]'], "Blue Kettle "),
        (['{"id":"turn0product1","name":"Blue Kettle"}'], "Blue Kettle "),
        (["turn0product1", '"Blue Kettle"'], "Blue Kettle "),
        (['["turn0product1","kettle"]'], "kettle "),
        (['["turn0product1"]'], ""),
        (["[3, null]"], ""),
        (["not json"], ""),
        ([], ""),
    ],
)
def test_a_product_is_its_name(kind: str, listed: list[str], name: str) -> None:
    """In the middle of a sentence as well."""
    text = f"Get the {_tag(kind, *listed)} now"

    assert without_markup(text, None) == f"Get the {name}now"


def test_the_run_counts_the_sources_it_could_not_find(tmp_path: Path) -> None:
    """Once an answer and not once a reading, and nothing for the rest."""
    said = [
        ("user", "What is a weir?"),
        ("tool", f"For the model {_cite('turn8search8')}"),
        ("assistant", f"A dam {_cite('turn0search1')}{_cite('turn9search9')}"),
    ]
    mapping: dict[str, Any] = {"m0": {"parent": None, "message": None}}
    for at, (role, words) in enumerate(said, start=1):
        mapping[f"m{at}"] = {
            "parent": f"m{at - 1}",
            "message": {
                "author": {"role": role},
                "create_time": 1_700_000_000 + at,
                "content": {"content_type": "text", "parts": [words]},
                "metadata": _METADATA,
            },
        }
    talk = {"id": "c", "title": "Weirs", "create_time": 1_700_000_000}
    talk |= {"current_node": "m3", "mapping": mapping}
    path = tmp_path / "conversations.json"
    path.write_text(json.dumps([talk]), encoding="utf-8")
    ingestor = ChatGPTIngestor()

    [notice] = ingestor.ingest(tmp_path).notices

    assert notice.startswith("Left out 1 link(s) at citations")
    assert NOT_FOUND in notice
    assert not ingestor.left_out()


@pytest.mark.parametrize(
    ("fields", "shown"),
    [
        (
            ("image_group", '{"layout": "row", "query": ["red kite", "a\\nheron", 3]}'),
            "(ChatGPT showed pictures: red kite, a heron)",
        ),
        (("image_group", "not json"), "(ChatGPT showed pictures)"),
        (("i", "turn0image1", "turn0image4"), "(ChatGPT showed pictures)"),
        (("map",), "(ChatGPT showed a map)"),
        (
            ("products", '{"selections": [["p1", "Kite"], ["p2", "Reel"], ["p3"]]}'),
            "(ChatGPT showed products: Kite, Reel)",
        ),
        (("products", "[1]"), "(ChatGPT showed products)"),
        (("navlist", "turn0news1"), "(ChatGPT showed a list of links)"),
        (
            ("navlist", "More on weirs", " "),
            "(ChatGPT showed a list of links: More on weirs)",
        ),
        (
            ("filenavlist", "Plans", "\ue205weir.pdf\ue206"),
            "(ChatGPT showed a list of files)",
        ),
    ],
)
def test_a_card_says_what_stood_there(fields: tuple[str, ...], shown: str) -> None:
    """It used to leave nothing, and nobody was told (#2538)."""
    text = f"Look.\n{_tag(*fields)}\nThey nest here."

    assert without_markup(text, None) == f"Look.\n{shown}\nThey nest here."


def test_a_list_of_links_holds_its_links() -> None:
    """Under its title, and an id without a source is said to be missing (#2538)."""
    metadata = {
        "content_references": [
            {"items": [_page("Weirs", "https://weirs.example", _ref(1, "news"))]}
        ]
    }
    text = _tag("navlist", "More on weirs", "turn0news1, turn0news2")

    link = "[Weirs](https://weirs.example)"
    assert without_markup(text, metadata) == f"More on weirs ({link}, {NOT_FOUND})"
    assert count_sources_not_found(text, metadata) == 1
