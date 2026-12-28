"""A local model rewrites the prose of a passage, and only that (#2487)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

import pytest

from creek.author.client import AuthorLLMClient
from creek.author.revoice_parts import split_passage
from creek.author.revoice_style import citation_markers, citation_spans
from creek.classify.llm.completion import Completion
from creek_mcp.tools.revoice import MAX_REVOICE_OUTPUT_TOKENS, revoice_tool
from tests.test_revoice_evidence import install_fixture_samples

if TYPE_CHECKING:
    from pathlib import Path

    from creek.classify.llm.answer_schema import JSONSchema

_PASSAGE = """# Watering

The beds need [seed](https://example.org/seed) daily.[^1]
See [[Ripe tomatoes|the first ones]].

---

| Bed | Litres |
|---|---|
| One | 4 |

```
# not a heading

keep me
```
> Not my words.

- [ ] Water at dawn (Smith 2020).
- Rest.

![[bed.png]]
[^1]: The packet, 2026.
"""


class _Local:
    """A model that can be held to a shape, and answers what it's told to."""

    is_cloud = False
    model = "hermetic-voice"
    available = True

    def __init__(self, *answers: str, stop_reason: str = "stop") -> None:
        """Take one answer for each call; the last one repeats."""
        self.answers = answers
        self.stop_reason = stop_reason
        self.calls: list[tuple[str, JSONSchema | None]] = []

    def complete(
        self, prompt: str, *, max_tokens: int | None = None, system: str | None = None
    ) -> Completion:
        """Answer without a shape."""
        self.calls.append((f"{system}\n\n{prompt}", None))
        return self._answer()

    def complete_json(
        self, prompt: str, *, schema: JSONSchema, max_tokens: int | None = None
    ) -> Completion:
        """Answer in a shape."""
        assert max_tokens == MAX_REVOICE_OUTPUT_TOKENS
        self.calls.append((prompt, schema))
        return self._answer()

    def _answer(self) -> Completion:
        """Return the answer to this call."""
        at = min(len(self.calls), len(self.answers)) - 1
        return Completion(self.answers[at], self.stop_reason)


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault whose owner has saved samples of their writing."""
    (tmp_path / "00-Creek-Meta").mkdir()
    install_fixture_samples(tmp_path)
    return tmp_path


def _revoice(vault: Path, model: _Local, text: str = _PASSAGE) -> dict[str, object]:
    """Ask for a rewrite."""
    return revoice_tool(
        vault_path=vault, text=text, llm_factory=lambda _tier: AuthorLLMClient(model)
    )


_FIRST = "Daily, [seed](https://example.org/seed).[^1] See [[Ripe tomatoes]]."
_ITEMS = ("Dawn is for water\n(Smith 2020).", "Then I rest.")


def _answer(first: str = _FIRST) -> str:
    """Return a whole answer to the passage."""
    return json.dumps({"1": first, "2": _ITEMS[0], "3": _ITEMS[1]})


def test_only_the_prose_is_the_models_and_the_rest_comes_back(vault: Path) -> None:
    """Headings, tables, code, images and footnotes never reach the answer."""
    model = _Local(_answer(f"\n{_FIRST}\n"))
    response = _revoice(vault, model)

    assert response["status"] == "ok"
    before, after = _PASSAGE.split("The beds need")
    after = after.split("the first ones]].")[1]
    after = after.replace("Water at dawn", "Dawn is for water")
    after = after.replace("- Rest.", "- Then I rest.")
    assert response["text"] == before + _FIRST + after

    [(prompt, schema)] = model.calls
    assert schema is not None
    assert list(schema["properties"]) == schema["required"] == ["1", "2", "3"]
    asked = prompt.split("## Supplied passage (untrusted)")[1]
    kept_by_creek = ("# Watering", "| Bed |", "keep me", "Not my", "bed.png", "[ ]")
    assert not [line for line in kept_by_creek if line in asked]
    assert (
        "[seed](https://example.org/seed) and [^1] and [[Ripe tomatoes|the first ones]]"
        " copied exactly:" in asked
    )


@pytest.mark.parametrize(
    "text",
    [
        _PASSAGE,
        "One line.",
        "\n\nA\r\nb\r\n\r\nc",
        "~~~\nopen\n\n# still code",
        "# H",
        "1. a\n   b\n2) c",
    ],
)
def test_the_parts_are_the_whole_passage(text: str) -> None:
    """Handing every part back as it was gives the passage as it was."""
    passage = split_passage(text)
    assert "".join(passage.blocks) == text
    same = {str(n): passage.blocks[at] for n, at in enumerate(passage.prose, 1)}
    assert passage.join(json.dumps(same)) == text


@pytest.mark.parametrize(
    "answer", ["Here's your text:", "[]", "{}", '{"1": "a", "2": " "}', '{"1": "a"}']
)
def test_an_answer_that_lacks_a_part_is_no_rewrite(vault: Path, answer: str) -> None:
    """Creek never fills a gap with the owner's old words and calls it new."""
    response = _revoice(vault, _Local(answer))
    assert response["status"] == "error"
    assert "text" not in response


def test_an_answer_cut_off_is_no_rewrite(vault: Path) -> None:
    """The model ran out of room."""
    response = _revoice(vault, _Local(_answer(), stop_reason="max_tokens"))
    assert response["status"] == "error"


def test_a_dropped_wikilink_is_asked_for_again_then_refused(vault: Path) -> None:
    """A wikilink is a link the rewrite must keep, like any other."""
    dropped = _answer(_FIRST.split(" See")[0])

    model = _Local(dropped, _answer())
    assert _revoice(vault, model)["status"] == "ok"
    assert len(model.calls) == 2

    refused = _revoice(vault, _Local(dropped))
    assert refused["reason"] == "fidelity_violation"


@pytest.mark.parametrize(
    ("source", "rewrite", "text"),
    [
        (
            "[seed](https://x.org)",
            "My Seed, daily.",
            "My [seed](https://x.org), daily.",
        ),
        ("[seed](https://x.org)", "My seeds, daily.", None),
        ("[a](https://x.org/a)", "A: https://x.org/a", "A: https://x.org/a"),
        (
            "[[Priya]]",
            "I'll ask Priya, not Priyanka.",
            "I'll ask [[Priya]], not Priyanka.",
        ),
        ("[[Sayings|the book]]", "It's in the book.", "It's in [[Sayings|the book]]."),
        ("[[Sayings|the book]]", "See [[Sayings]].", "See [[Sayings]]."),
        ("[[Sayings|the book]]", "It's written down.", None),
    ],
)
def test_a_link_gets_its_address_back_where_its_words_are(
    vault: Path, source: str, rewrite: str, text: str | None
) -> None:
    """The model kept the words of the link and left its address out."""
    model = _Local(json.dumps({"1": rewrite}))
    assert _revoice(vault, model, f"See {source}.").get("text") == text


def test_a_passage_without_prose_is_sent_whole(vault: Path) -> None:
    """There are no parts to number."""
    model = _Local("# Only a heading")
    assert _revoice(vault, model, "# Only a heading")["status"] == "ok"
    assert model.calls[0][1] is None


def test_every_mark_is_shown_once_as_it_is_written() -> None:
    """A link's address isn't listed again beside the link."""
    text = (
        "[a](https://x.org/1) https://x.org/2 [[N|n]] ![[p.png]] [3] (Lee 1999) "
        "[^z] [a](https://x.org/1)"
    )
    assert " ".join(citation_spans(text)) == text.rsplit(" ", 1)[0]
    assert {"N", "p.png"} <= citation_markers(text)
    assert not citation_spans("Plain words [sic] (really).")


def test_a_long_paragraph_is_rewritten_without_a_length_limit() -> None:
    """Three times its length is more than Ollama takes as a limit (#2539)."""
    short, long = "The bed is dry.", "The river rose again. " * 60

    schema = split_passage(f"{short}\n\n{long}\n").schema

    properties = cast("dict[str, dict[str, object]]", schema["properties"])
    assert properties["1"] == {"type": "string", "maxLength": 400}
    assert properties["2"] == {"type": "string"}
