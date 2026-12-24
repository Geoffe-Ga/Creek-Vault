"""Link extraction skips code spans and fenced blocks (#1460).

A page that *documents* wiki-link syntax — the Ontology spec ``creek init``
deploys into every vault does — is not linking anything. Extraction used to
match link syntax anywhere in a file, so a backticked example was reported as
a broken link nothing an operator did could clear, and it credited pages it
never linked.

The purge engine is deliberately not part of this: a right-to-be-forgotten
sweep must still remove a name written inside a code fence, which the last
test here pins.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from creek.clean.filters.markdown import MarkdownFilter
from creek.clean.hygiene import (
    BrokenLinkScanner,
    OrphanScanner,
    _extract_relative_links,
)
from creek.purge.engine import PurgeEngine
from creek.vault.links import extract_wikilinks, iter_link_sources

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """An empty vault root."""
    root = tmp_path / "vault"
    root.mkdir()
    return root


def _write(vault: Path, relpath: str, text: str) -> Path:
    """Write *text* at *relpath* under *vault* and return the path."""
    path = vault / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param("Write `[[note-name]]` to link.", [], id="inline-span"),
        pytest.param("A ``[[a]] ` [[b]]`` span.", [], id="double-backtick-span"),
        pytest.param("```\n[[a]]\n```\n[[b]]", ["b"], id="backtick-fence"),
        pytest.param("~~~md\n[[a]]\n~~~\n[[b]]", ["b"], id="tilde-fence"),
        pytest.param("````\n```\n[[a]]\n````\n[[b]]", ["b"], id="longer-fence"),
        pytest.param("```\n[[a]]\n~~~\n[[b]]", [], id="other-char-does-not-close"),
        pytest.param("```\n[[a]]\n\n[[b]]", [], id="unclosed-fence-runs-to-the-end"),
        pytest.param("> ```\n> [[a]]\n> ```\n> [[b]]", ["b"], id="quoted-fence"),
        pytest.param("> ```\n> [[a]]\n\n[[b]]", ["b"], id="fence-ends-with-its-quote"),
        pytest.param("- ```\n  [[a]]\n  ```\n- [[b]]", ["b"], id="list-item-fence"),
        pytest.param("a `x` [[b]] `y` c", ["b"], id="link-between-spans"),
        pytest.param("a ` lone tick [[b]]", ["b"], id="unpaired-backtick"),
        pytest.param("a `` two [[b]] one ` c", ["b"], id="mismatched-runs"),
        pytest.param("don` [[a]]\n\ncan`t", ["a"], id="span-stops-at-a-blank-line"),
        pytest.param("- don` [[a]]\n- can`t", ["a"], id="span-stops-at-a-list-item"),
        pytest.param("# don` [[a]]\ncan`t", ["a"], id="span-stops-after-a-heading"),
        pytest.param("a `x\ny [[b]]` c", [], id="span-crosses-a-soft-break"),
        pytest.param(r"a \` [[b]] ` c", ["b"], id="escaped-backtick-opens-nothing"),
        pytest.param("[[Fix `foo` bug]]", ["Fix `foo` bug"], id="ticks-in-a-title"),
        pytest.param("[[it`s]] and [[that`s]]", ["it`s", "that`s"], id="lone-ticks"),
        pytest.param("```not a fence` [[b]]", ["b"], id="info-string-with-a-tick"),
        pytest.param("`[[` then [[b]]", ["b"], id="half-a-link-in-a-span"),
        pytest.param("- ```\n  [[a]]\n- [[b]]", ["b"], id="fence-ends-with-its-item"),
        pytest.param("|`[[a]]`|b`|\n|[[c]]|`|", ["c"], id="table-rows"),
        pytest.param("```\n> ```\n[[a]]\n```\n[[b]]", ["b"], id="quote-in-a-fence"),
        pytest.param("```\r\n[[a]]\r\n```\r\n[[b]]\r\n", ["b"], id="crlf"),
    ],
)
def test_wikilinks_in_code_are_not_links(content: str, expected: list[str]) -> None:
    """Only links outside code come back, in document order."""
    assert extract_wikilinks(content) == expected


def test_a_backtick_in_the_frontmatter_never_hides_a_link() -> None:
    """Frontmatter is YAML, so its backticks open nothing.

    The linkers store ``threads`` and ``eddies`` as wiki-links there; losing
    one because a title holds a stray backtick would report the page orphaned.
    """
    content = (
        "---\ntitle: the ` key\nthreads:\n- '[[Alpha]]'\nnote: '` [[Beta]]'\n---\n"
        "[[Gamma]] ` tail"
    )

    assert extract_wikilinks(content) == ["Alpha", "Beta", "Gamma"]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param("Write `[text](path.md)`.", [], id="inline-span"),
        pytest.param("```\n[a](a.md)\n```\n[b](b.md)", ["b.md"], id="fence"),
        pytest.param("[`foo.py`](src/foo.md)", ["src/foo.md"], id="code-as-text"),
        pytest.param("[note `[a](b.md)`", [], id="target-inside-a-span"),
    ],
)
def test_relative_links_in_code_are_not_links(
    content: str, expected: list[str]
) -> None:
    """Markdown links follow the same rule, and code as link text still links."""
    assert _extract_relative_links(content) == expected


def test_the_broken_link_scan_ignores_a_documented_example(vault: Path) -> None:
    """A syntax example is not reported; the same link used in prose is."""
    _write(
        vault,
        "01-Fragments/Notes/guide.md",
        "Use `[[example]]` like this:\n\n```\n[[example]]\n[x](gone.md)\n```\n",
    )
    used = _write(vault, "01-Fragments/Notes/used.md", "See [[example]].\n")

    result = BrokenLinkScanner().scan(vault)

    assert result.broken_links == {str(used): ["[[example]]"]}


def test_the_orphan_scan_does_not_credit_a_link_inside_a_fence(vault: Path) -> None:
    """Naming a page inside code connects nothing."""
    header = "---\ntype: fragment\ncreated: 2020-01-01T00:00:00+00:00\n---\n"
    lonely = _write(vault, "01-Fragments/Notes/lonely.md", f"{header}Alone.\n")
    _write(vault, "02-Threads/doc.md", "```\n[[lonely]]\n```\n")

    assert OrphanScanner().scan(vault).orphan_paths == [str(lonely)]

    _write(vault, "02-Threads/doc.md", "[[lonely]]\n")
    assert OrphanScanner().scan(vault).orphan_paths == []


def test_the_markdown_filter_does_not_warn_about_a_documented_example(
    vault: Path,
) -> None:
    """The pre-ingestion filter reads links through the same helper."""
    warnings = MarkdownFilter()._detect_broken_links(
        "`[[example]]` but really [[missing]]", vault
    )

    assert warnings == ["Broken wiki-link: [[missing]]"]


def test_the_ontology_folder_is_surveyed_again(vault: Path) -> None:
    """The carve-out existed only because extraction could not see code."""
    spec = _write(
        vault,
        "00-Creek-Meta/Ontology/creek_ontology_agent_prompt.md",
        "Generate wiki-links (`[[note-name]]`), and see [[missing]].\n",
    )

    assert iter_link_sources(vault) == [spec]
    assert BrokenLinkScanner().scan(vault).broken_links == {str(spec): ["[[missing]]"]}


def test_a_purge_still_removes_a_name_written_inside_code(vault: Path) -> None:
    """Right-to-be-forgotten matching stays greedy on purpose.

    The purge does not ask "is this a link?" but "does this file still name
    the purged page?", and a code fence is as readable as any other line.
    """
    _write(
        vault,
        "01-Fragments/Notes/frag-a.md",
        "---\nid: frag-a\ntype: fragment\ntitle: Secret Title\n"
        "source:\n  platform: other\n---\n\nbody\n",
    )
    survivor = _write(
        vault,
        "04-Praxis/keeper.md",
        "`[[Secret Title]]`\n\n```\n[[Secret Title]]\n```\nkept\n",
    )

    PurgeEngine(vault).purge_fragment("frag-a")

    assert "Secret Title" not in survivor.read_text(encoding="utf-8")
    assert "kept" in survivor.read_text(encoding="utf-8")
