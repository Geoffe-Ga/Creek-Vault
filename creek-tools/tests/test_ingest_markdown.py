"""Tests for creek.ingest.markdown — Markdown file ingestor.

Covers discovery, parsing (with and without frontmatter), content normalization,
frontmatter generation with merge strategy,
platform inference, edge cases (empty files, merge conflicts), and
INGESTOR_REGISTRY registration.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from creek.ingest.base import (
    IngestResult,
    ParsedFragment,
    RawDocument,
    assemble_ingested_fragment,
)
from creek.ingest.markdown import (
    MarkdownIngestor,
    _infer_platform,
    _merge_frontmatter,
)
from creek.models import SourcePlatform

LA_TZ = ZoneInfo("America/Los_Angeles")


# ---- Fixtures ----


@pytest.fixture()
def md_ingestor() -> MarkdownIngestor:
    """Create a MarkdownIngestor instance for testing."""
    return MarkdownIngestor()


@pytest.fixture()
def tmp_md_dir(tmp_path: Path) -> Path:
    """Create a temporary directory with sample markdown files.

    Returns:
        Path to the temporary directory.
    """
    # File with frontmatter
    with_fm = tmp_path / "with_frontmatter.md"
    with_fm.write_text(
        "---\n"
        "title: Existing Title\n"
        "tags:\n"
        "  - python\n"
        "  - testing\n"
        "---\n"
        "\n"
        "# Existing Title\n"
        "\n"
        "Some content about Python testing.\n",
        encoding="utf-8",
    )

    # File without frontmatter
    without_fm = tmp_path / "without_frontmatter.md"
    without_fm.write_text(
        "# My Notes\n\nSome plain markdown content.\n",
        encoding="utf-8",
    )

    # Nested file
    subdir = tmp_path / "sub"
    subdir.mkdir()
    nested = subdir / "nested.md"
    nested.write_text("# Nested\n\nNested content.\n", encoding="utf-8")

    # Empty file
    empty = tmp_path / "empty.md"
    empty.write_text("", encoding="utf-8")

    # Non-markdown file (should be ignored)
    txt = tmp_path / "not_markdown.txt"
    txt.write_text("This is not markdown.", encoding="utf-8")

    return tmp_path


@pytest.fixture()
def journal_md(tmp_path: Path) -> Path:
    """Create a journal-style markdown file.

    Returns:
        Path to the temporary directory.
    """
    journal = tmp_path / "journal.md"
    journal.write_text(
        "# 2024-01-15\n\n"
        "Today I reflected on my progress.\n"
        "Dear diary, things are going well.\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture()
def essay_md(tmp_path: Path) -> Path:
    """Create an essay-style markdown file.

    Returns:
        Path to the temporary directory.
    """
    essay = tmp_path / "essay.md"
    essay.write_text(
        "# The Nature of Knowledge\n\n"
        "## Introduction\n\n"
        "In this essay, I argue that knowledge is best understood as a "
        "network of interconnected fragments.\n\n"
        "## Thesis\n\n"
        "My thesis is that systematic organization leads to deeper insights.\n\n"
        "## Conclusion\n\n"
        "Therefore, we should embrace structured thinking.\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture()
def technical_md(tmp_path: Path) -> Path:
    """Create a technical-style markdown file.

    Returns:
        Path to the temporary directory.
    """
    tech = tmp_path / "technical.md"
    tech.write_text(
        "# API Reference\n\n"
        "```python\ndef foo() -> None:\n    pass\n```\n\n"
        "## Configuration\n\n"
        "```yaml\nkey: value\n```\n",
        encoding="utf-8",
    )
    return tmp_path


# ---- Discovery Tests ----


class TestMarkdownIngestorDiscover:
    """Tests for MarkdownIngestor.discover()."""

    def test_discovers_md_files(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should discover all .md files in the source directory."""
        docs = md_ingestor.discover(tmp_md_dir)
        md_paths = {str(doc.path.name) for doc in docs}
        assert "with_frontmatter.md" in md_paths
        assert "without_frontmatter.md" in md_paths
        assert "empty.md" in md_paths

    def test_discovers_recursively(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should discover .md files in subdirectories."""
        docs = md_ingestor.discover(tmp_md_dir)
        nested_paths = [doc for doc in docs if "nested" in str(doc.path)]
        assert len(nested_paths) == 1

    def test_ignores_non_md_files(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should not discover non-markdown files."""
        docs = md_ingestor.discover(tmp_md_dir)
        txt_paths = [doc for doc in docs if str(doc.path).endswith(".txt")]
        assert len(txt_paths) == 0

    def test_returns_raw_documents(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should return a list of RawDocument objects."""
        docs = md_ingestor.discover(tmp_md_dir)
        assert all(isinstance(doc, RawDocument) for doc in docs)

    def test_raw_document_has_content(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Discovered documents should have byte content."""
        docs = md_ingestor.discover(tmp_md_dir)
        non_empty = [doc for doc in docs if doc.path.name != "empty.md"]
        assert all(len(doc.content) > 0 for doc in non_empty)

    def test_raw_document_has_encoding(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Discovered documents should have encoding detected."""
        docs = md_ingestor.discover(tmp_md_dir)
        non_empty = [doc for doc in docs if doc.path.name != "empty.md"]
        assert all(doc.detected_encoding != "" for doc in non_empty)

    def test_empty_directory(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path
    ) -> None:
        """Should return empty list for directory with no .md files."""
        docs = md_ingestor.discover(tmp_path)
        assert docs == []

    def test_single_file_source(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should handle a single file path as source."""
        single_file = tmp_md_dir / "with_frontmatter.md"
        docs = md_ingestor.discover(single_file)
        assert len(docs) == 1
        assert docs[0].path == single_file


# ---- Parse Tests ----


class TestMarkdownIngestorParse:
    """Tests for MarkdownIngestor.parse()."""

    def test_parse_with_frontmatter(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should detect and preserve existing YAML frontmatter."""
        docs = md_ingestor.discover(tmp_md_dir)
        fm_doc = next(d for d in docs if d.path.name == "with_frontmatter.md")
        fragments = md_ingestor.parse(fm_doc)
        assert len(fragments) == 1
        assert fragments[0].metadata.get("existing_frontmatter", {}).get("title") == (
            "Existing Title"
        )

    def test_parse_preserves_existing_tags(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should preserve existing frontmatter tags."""
        docs = md_ingestor.discover(tmp_md_dir)
        fm_doc = next(d for d in docs if d.path.name == "with_frontmatter.md")
        fragments = md_ingestor.parse(fm_doc)
        existing_fm = fragments[0].metadata.get("existing_frontmatter", {})
        assert existing_fm.get("tags") == ["python", "testing"]

    def test_obsidian_frontmatter_tags_reach_the_fragment_normalised(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path
    ) -> None:
        """An Obsidian ``tags:`` block survives the full ingest, lowercased.

        Issue #878. ``parse`` already preserved the raw list (see
        :meth:`test_parse_preserves_existing_tags` above) and
        ``_merge_frontmatter`` already carried it through — but nothing
        ever normalised it, so a vault whose notes say ``Recovery`` and
        ``recovery`` would grow two Tag Garden entries for one tag. The
        normalisation happens at the shared ingest chokepoint
        (``assemble_ingested_fragment``), so this test drives the whole
        four-stage pipeline rather than a single stage.

        The source note carries **no** body hashtag on purpose: that
        isolates the frontmatter path from the extraction path.
        """
        (tmp_path / "obsidian.md").write_text(
            "---\ntags: [Recovery, Writing]\n---\n\n# Morning\n\nPlain prose.\n",
            encoding="utf-8",
        )

        result = md_ingestor.ingest(tmp_path)

        assert len(result.fragments) == 1
        ingested = assemble_ingested_fragment(result.fragments[0])
        assert ingested.fragment.tags == ["recovery", "writing"]

    def test_parse_without_frontmatter(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should handle files without frontmatter."""
        docs = md_ingestor.discover(tmp_md_dir)
        plain_doc = next(d for d in docs if d.path.name == "without_frontmatter.md")
        fragments = md_ingestor.parse(plain_doc)
        assert len(fragments) == 1
        assert fragments[0].metadata.get("existing_frontmatter") == {}

    def test_parse_extracts_content(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should extract markdown content body (without frontmatter delimiters)."""
        docs = md_ingestor.discover(tmp_md_dir)
        plain_doc = next(d for d in docs if d.path.name == "without_frontmatter.md")
        fragments = md_ingestor.parse(plain_doc)
        assert "# My Notes" in fragments[0].content
        assert "Some plain markdown content." in fragments[0].content

    def test_parse_content_excludes_frontmatter_delimiters(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Content should not include YAML frontmatter delimiters."""
        docs = md_ingestor.discover(tmp_md_dir)
        fm_doc = next(d for d in docs if d.path.name == "with_frontmatter.md")
        fragments = md_ingestor.parse(fm_doc)
        # Content should not start with ---
        assert not fragments[0].content.startswith("---")

    def test_parse_sets_source_path(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should set source_path to the original file path."""
        docs = md_ingestor.discover(tmp_md_dir)
        doc = docs[0]
        fragments = md_ingestor.parse(doc)
        assert fragments[0].source_path == str(doc.path)

    def test_parse_sets_timestamp(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should set a timestamp on parsed fragments."""
        docs = md_ingestor.discover(tmp_md_dir)
        doc = next(d for d in docs if d.path.name == "with_frontmatter.md")
        fragments = md_ingestor.parse(doc)
        assert isinstance(fragments[0].timestamp, datetime)

    def test_parse_empty_file(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should handle empty markdown files gracefully."""
        docs = md_ingestor.discover(tmp_md_dir)
        empty_doc = next(d for d in docs if d.path.name == "empty.md")
        fragments = md_ingestor.parse(empty_doc)
        assert len(fragments) == 1
        assert fragments[0].content == ""

    def test_parse_returns_parsed_fragments(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should return a list of ParsedFragment objects."""
        docs = md_ingestor.discover(tmp_md_dir)
        fragments = md_ingestor.parse(docs[0])
        assert all(isinstance(f, ParsedFragment) for f in fragments)


# ---- Platform Tests: only what the owner said (#2606) ----

_PROSE_THE_OLD_PATTERNS_CAUGHT = {
    "journal": "Today I cooked, reflecting on salt.\n",
    "dated journal": "2024-01-15\n\nDear diary, things are going well.\n",
    "essay": (
        "## Introduction\n\nIn this essay my thesis is that rivers remember.\n\n"
        "## Conclusion\n\nThey do.\n"
    ),
    "technical": "The function of grief is an api to the soul.\n",
    "code block": (
        "```python\ndef foo() -> None:\n    pass\n```\n\nIts configuration.\n"
    ),
    "none": "I woke up crying and wrote until the light came.\n",
    "empty": "",
}
"""Bodies the deleted regexes sorted by their words, and one they could not."""


def _platform_of(ingestor: MarkdownIngestor, path: Path, text: str) -> str:
    """Run one note through the ingestor and return the platform it is given."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    parsed = ingestor.parse(ingestor.discover(path)[0])[0]
    return str(ingestor.generate_frontmatter(parsed)["source"]["platform"])


class TestPlatformIsWhatTheOwnerSaid:
    """A note's words never pick its platform; its folder and header do."""

    @pytest.mark.parametrize("body", _PROSE_THE_OLD_PATTERNS_CAUGHT.values())
    def test_words_never_pick_the_platform(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path, body: str
    ) -> None:
        """Outside a named folder, every body makes a plain note."""
        platform = _platform_of(md_ingestor, tmp_path / "misc" / "note.md", body)
        assert platform == SourcePlatform.MARKDOWN

    @pytest.mark.parametrize("body", _PROSE_THE_OLD_PATTERNS_CAUGHT.values())
    def test_words_never_override_the_folder(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path, body: str
    ) -> None:
        """In a journal folder every body is a journal entry."""
        platform = _platform_of(md_ingestor, tmp_path / "journal" / "note.md", body)
        assert platform == SourcePlatform.JOURNAL

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/notes/daily/2024-01-15.md", SourcePlatform.JOURNAL),
            ("/journal/entry.md", SourcePlatform.JOURNAL),
            ("journal/entry.md", SourcePlatform.JOURNAL),
            ("/Diary/2024/entry.md", SourcePlatform.JOURNAL),
            ("/essays/rivers.md", SourcePlatform.ESSAY),
            ("/writing/rivers.md", SourcePlatform.ESSAY),
            ("/notes/misc.md", SourcePlatform.MARKDOWN),
            ("/docs/api.md", SourcePlatform.MARKDOWN),
        ],
    )
    def test_folder_names(self, path: str, expected: SourcePlatform) -> None:
        """The owner's folder names are read, and nothing else is guessed."""
        assert _infer_platform(Path(path)) == expected

    @pytest.mark.parametrize("name", ["essay-marking-rota.md", "journal.md"])
    def test_a_file_name_is_not_a_folder(self, name: str) -> None:
        """A file name that starts like a genre folder says nothing."""
        assert _infer_platform(Path("/notes") / name) == SourcePlatform.MARKDOWN

    @pytest.mark.parametrize("platform", ["journal", "essay", "code"])
    def test_front_matter_wins(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path, platform: str
    ) -> None:
        """A platform the owner wrote in the header beats the folder."""
        text = f"---\nsource:\n  platform: {platform}\n---\nPlain words.\n"
        path = tmp_path / "writing" / "note.md"
        assert _platform_of(md_ingestor, path, text) == platform


# ---- Frontmatter Merge Tests ----


class TestFrontmatterMerge:
    """Tests for _merge_frontmatter helper function."""

    def test_creek_defaults_when_no_existing(self) -> None:
        """Creek fields should be used when no existing frontmatter exists."""
        creek_fm: dict[str, Any] = {"type": "fragment", "source": {"platform": "other"}}
        existing: dict[str, Any] = {}
        merged = _merge_frontmatter(creek_fm, existing)
        assert merged["type"] == "fragment"

    def test_existing_takes_priority(self) -> None:
        """Existing frontmatter fields should take priority over Creek defaults."""
        creek_fm: dict[str, Any] = {"title": "Creek Title", "type": "fragment"}
        existing: dict[str, Any] = {"title": "Original Title"}
        merged = _merge_frontmatter(creek_fm, existing)
        assert merged["title"] == "Original Title"

    def test_creek_fields_added_as_defaults(self) -> None:
        """Creek fields not present in existing should be added."""
        creek_fm: dict[str, Any] = {"type": "fragment", "source": {"platform": "other"}}
        existing: dict[str, Any] = {"title": "My Title"}
        merged = _merge_frontmatter(creek_fm, existing)
        assert merged["title"] == "My Title"
        assert merged["type"] == "fragment"

    def test_empty_both(self) -> None:
        """Merging two empty dicts should return an empty dict."""
        merged = _merge_frontmatter({}, {})
        assert merged == {}

    def test_nested_dicts_are_not_deep_merged(self) -> None:
        """Nested dicts should be replaced entirely, not deep-merged."""
        creek_fm: dict[str, Any] = {"source": {"platform": "other", "file": "a.md"}}
        existing: dict[str, Any] = {"source": {"platform": "journal"}}
        merged = _merge_frontmatter(creek_fm, existing)
        # Existing takes priority at the top-level key
        assert merged["source"] == {"platform": "journal"}


# ---- convert_to_markdown Tests ----


class TestMarkdownIngestorConvertToMarkdown:
    """Tests for MarkdownIngestor.convert_to_markdown()."""

    def test_preserves_content(self, md_ingestor: MarkdownIngestor) -> None:
        """Should return the content as-is since it is already markdown."""
        fragment = ParsedFragment(
            content="# Hello\n\nWorld.\n",
            metadata={},
            source_path="/fake/test.md",
            timestamp=datetime(2024, 1, 15, tzinfo=LA_TZ),
        )
        result = md_ingestor.convert_to_markdown(fragment)
        assert result == "# Hello\n\nWorld.\n"

    def test_preserves_formatting(self, md_ingestor: MarkdownIngestor) -> None:
        """Should preserve existing markdown formatting (bold, italic, etc.)."""
        content = "**bold** and *italic* and `code`\n\n- list item\n"
        fragment = ParsedFragment(
            content=content,
            metadata={},
            source_path="/fake/test.md",
            timestamp=datetime(2024, 1, 15, tzinfo=LA_TZ),
        )
        result = md_ingestor.convert_to_markdown(fragment)
        assert result == content

    def test_empty_content(self, md_ingestor: MarkdownIngestor) -> None:
        """Should handle empty content gracefully."""
        fragment = ParsedFragment(
            content="",
            metadata={},
            source_path="/fake/test.md",
            timestamp=datetime(2024, 1, 15, tzinfo=LA_TZ),
        )
        result = md_ingestor.convert_to_markdown(fragment)
        assert result == ""


# ---- generate_frontmatter Tests ----


class TestMarkdownIngestorGenerateFrontmatter:
    """Tests for MarkdownIngestor.generate_frontmatter()."""

    def test_generates_type_field(self, md_ingestor: MarkdownIngestor) -> None:
        """Should include 'type: fragment' in generated frontmatter."""
        fragment = ParsedFragment(
            content="# Hello\n\nWorld.\n",
            metadata={"existing_frontmatter": {}},
            source_path="/fake/test.md",
            timestamp=datetime(2024, 1, 15, tzinfo=LA_TZ),
        )
        fm = md_ingestor.generate_frontmatter(fragment)
        assert fm["type"] == "fragment"

    def test_generates_source_platform(self, md_ingestor: MarkdownIngestor) -> None:
        """Should include source.platform in generated frontmatter."""
        fragment = ParsedFragment(
            content="# Hello\n\nWorld.\n",
            metadata={"existing_frontmatter": {}},
            source_path="/fake/test.md",
            timestamp=datetime(2024, 1, 15, tzinfo=LA_TZ),
        )
        fm = md_ingestor.generate_frontmatter(fragment)
        assert "source" in fm
        assert "platform" in fm["source"]

    def test_generates_original_file(self, md_ingestor: MarkdownIngestor) -> None:
        """Should include source.original_file in generated frontmatter."""
        fragment = ParsedFragment(
            content="# Hello\n\nWorld.\n",
            metadata={"existing_frontmatter": {}},
            source_path="/fake/test.md",
            timestamp=datetime(2024, 1, 15, tzinfo=LA_TZ),
        )
        fm = md_ingestor.generate_frontmatter(fragment)
        assert fm["source"]["original_file"] == "/fake/test.md"

    def test_merges_with_existing_frontmatter(
        self, md_ingestor: MarkdownIngestor
    ) -> None:
        """Should merge Creek defaults with existing frontmatter."""
        fragment = ParsedFragment(
            content="# Hello\n\nWorld.\n",
            metadata={
                "existing_frontmatter": {"title": "My Custom Title", "tags": ["foo"]},
            },
            source_path="/fake/test.md",
            timestamp=datetime(2024, 1, 15, tzinfo=LA_TZ),
        )
        fm = md_ingestor.generate_frontmatter(fragment)
        # Existing title takes priority
        assert fm["title"] == "My Custom Title"
        # Existing tags take priority
        assert fm["tags"] == ["foo"]
        # Creek type is still added
        assert fm["type"] == "fragment"

    def test_generates_created_timestamp(self, md_ingestor: MarkdownIngestor) -> None:
        """Should include a 'created' timestamp."""
        fragment = ParsedFragment(
            content="# Hello\n\nWorld.\n",
            metadata={"existing_frontmatter": {}},
            source_path="/fake/test.md",
            timestamp=datetime(2024, 1, 15, 10, 0, 0, tzinfo=LA_TZ),
        )
        fm = md_ingestor.generate_frontmatter(fragment)
        assert "created" in fm

    def test_existing_frontmatter_priority_over_creek_defaults(
        self, md_ingestor: MarkdownIngestor
    ) -> None:
        """Existing frontmatter should override Creek-generated defaults."""
        fragment = ParsedFragment(
            content="# Hello\n\nWorld.\n",
            metadata={
                "existing_frontmatter": {
                    "type": "custom_type",
                    "source": {"platform": "journal"},
                },
            },
            source_path="/fake/test.md",
            timestamp=datetime(2024, 1, 15, tzinfo=LA_TZ),
        )
        fm = md_ingestor.generate_frontmatter(fragment)
        assert fm["type"] == "custom_type"
        assert fm["source"] == {"platform": "journal"}


class TestMarkdownIngestorAuthoredAtExtraction:
    """FEAT-031: ``authored_at`` is parsed from frontmatter date fields.

    Precedence: ``published`` > ``date`` > ``created``. The filesystem
    mtime is *never* a substitute — ``None`` is the honest answer when
    no parseable frontmatter date exists.
    """

    def _parse_one(
        self,
        md_ingestor: MarkdownIngestor,
        tmp_path: Path,
        body: str,
    ) -> ParsedFragment:
        """Write *body* to a temp ``.md`` file and parse it through the ingestor.

        Centralises the ``write → discover → parse`` boilerplate so each
        test reads as a single behavioural assertion.
        """
        path = tmp_path / "note.md"
        path.write_text(body, encoding="utf-8")
        docs = md_ingestor.discover(path)
        assert len(docs) == 1
        parsed = md_ingestor.parse(docs[0])
        assert len(parsed) == 1
        return parsed[0]

    def test_published_field_wins_over_date_and_created(
        self,
        md_ingestor: MarkdownIngestor,
        tmp_path: Path,
    ) -> None:
        """``published`` is the truest source date and wins the chain."""
        body = (
            "---\n"
            "published: 2024-03-15\n"
            "date: 2024-04-01\n"
            "created: 2024-05-01\n"
            "---\n"
            "# Old essay\n"
        )
        parsed = self._parse_one(md_ingestor, tmp_path, body)
        authored = parsed.metadata["authored_at"]
        assert authored is not None
        assert authored.date() == date(2024, 3, 15)
        assert authored.tzinfo is not None  # never naive

    def test_date_field_used_when_no_published(
        self,
        md_ingestor: MarkdownIngestor,
        tmp_path: Path,
    ) -> None:
        """Without ``published``, ``date`` wins over ``created``."""
        body = "---\ndate: 2024-04-01\ncreated: 2024-05-01\n---\n# Essay\n"
        parsed = self._parse_one(md_ingestor, tmp_path, body)
        authored = parsed.metadata["authored_at"]
        assert authored is not None
        assert authored.date() == date(2024, 4, 1)

    def test_created_field_used_when_no_published_or_date(
        self,
        md_ingestor: MarkdownIngestor,
        tmp_path: Path,
    ) -> None:
        """Last in the chain: ``created`` is honoured as authored_at."""
        body = "---\ncreated: 2024-05-01\n---\n# Essay\n"
        parsed = self._parse_one(md_ingestor, tmp_path, body)
        authored = parsed.metadata["authored_at"]
        assert authored is not None
        assert authored.date() == date(2024, 5, 1)

    def test_no_date_fields_yields_none(
        self,
        md_ingestor: MarkdownIngestor,
        tmp_path: Path,
    ) -> None:
        """When no parseable date is present, ``authored_at`` is ``None``.

        The mtime is *not* used as a substitute — FEAT-031 forbids
        guessing. The mtime still drives ``ParsedFragment.timestamp``
        (the ID-hash input) but does not pretend to be an authored date.
        """
        body = "# A note with no frontmatter\n\nJust a thought.\n"
        parsed = self._parse_one(md_ingestor, tmp_path, body)
        assert parsed.metadata["authored_at"] is None

    def test_unparseable_date_field_is_skipped(
        self,
        md_ingestor: MarkdownIngestor,
        tmp_path: Path,
    ) -> None:
        """Garbage in a date field is logged and falls through, never crashes."""
        body = "---\npublished: not-a-real-date\ndate: 2024-04-01\n---\n# Essay\n"
        parsed = self._parse_one(md_ingestor, tmp_path, body)
        authored = parsed.metadata["authored_at"]
        # Falls through to the next valid candidate (``date``).
        assert authored is not None
        assert authored.date() == date(2024, 4, 1)

    def test_authored_at_round_trips_into_frontmatter_dict(
        self,
        md_ingestor: MarkdownIngestor,
        tmp_path: Path,
    ) -> None:
        """Generated frontmatter carries ``authored_at`` for Pydantic to load."""
        body = "---\npublished: 2024-03-15\n---\n# Old\n"
        parsed = self._parse_one(md_ingestor, tmp_path, body)
        fm = md_ingestor.generate_frontmatter(parsed)
        assert "authored_at" in fm
        assert fm["authored_at"].startswith("2024-03-15")

    def test_no_authored_at_omits_key_from_frontmatter(
        self,
        md_ingestor: MarkdownIngestor,
        tmp_path: Path,
    ) -> None:
        """When no source date exists, ``authored_at`` is absent from the dict.

        Pydantic's ``Fragment.authored_at`` defaults to ``None``, so
        omitting the key keeps re-ingested vault files terse instead of
        carrying redundant ``authored_at: null`` lines.
        """
        body = "# Plain note\n\nBody.\n"
        parsed = self._parse_one(md_ingestor, tmp_path, body)
        fm = md_ingestor.generate_frontmatter(parsed)
        assert "authored_at" not in fm


# ---- Full Pipeline Integration Tests ----


class TestMarkdownIngestorFullPipeline:
    """Tests for the full MarkdownIngestor.ingest() pipeline."""

    def test_ingest_returns_result(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Full ingest pipeline should return an IngestResult."""
        result = md_ingestor.ingest(tmp_md_dir)
        assert isinstance(result, IngestResult)

    def test_ingest_finds_all_md_files(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should process all markdown files in the directory."""
        result = md_ingestor.ingest(tmp_md_dir)
        # 4 md files: with_frontmatter, without_frontmatter, nested, empty
        assert len(result.fragments) == 4

    def test_ingest_has_provenance(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Should generate provenance entries for all processed files."""
        result = md_ingestor.ingest(tmp_md_dir)
        assert len(result.provenance) == 4

    def test_ingest_provenance_names_ingestor(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Provenance should identify MarkdownIngestor as the processing class."""
        result = md_ingestor.ingest(tmp_md_dir)
        assert all(p.ingestor_name == "MarkdownIngestor" for p in result.provenance)

    def test_ingest_no_errors(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """Full pipeline should complete without errors for valid files."""
        result = md_ingestor.ingest(tmp_md_dir)
        assert result.errors == []

    def test_ingest_fragments_have_frontmatter(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """All fragments should have frontmatter generated."""
        result = md_ingestor.ingest(tmp_md_dir)
        for frag in result.fragments:
            assert "frontmatter" in frag.metadata

    def test_ingest_fragments_have_markdown(
        self, md_ingestor: MarkdownIngestor, tmp_md_dir: Path
    ) -> None:
        """All fragments should have markdown content."""
        result = md_ingestor.ingest(tmp_md_dir)
        for frag in result.fragments:
            assert "markdown" in frag.metadata


# ---- Registry Tests ----


class TestMarkdownIngestorRegistry:
    """Tests for MarkdownIngestor registration in INGESTOR_REGISTRY."""

    def test_registered_in_registry(self) -> None:
        """MarkdownIngestor should be registered in INGESTOR_REGISTRY."""
        from creek.ingest import INGESTOR_REGISTRY

        assert "markdown" in INGESTOR_REGISTRY

    def test_registry_maps_to_class(self) -> None:
        """Registry entry should map to the MarkdownIngestor class."""
        from creek.ingest import INGESTOR_REGISTRY

        assert INGESTOR_REGISTRY["markdown"] is MarkdownIngestor


# ---- Edge Case Tests ----


class TestMarkdownIngestorEdgeCases:
    """Tests for edge cases in MarkdownIngestor."""

    def test_file_with_only_frontmatter(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path
    ) -> None:
        """Should handle files that contain only frontmatter and no body."""
        only_fm = tmp_path / "only_fm.md"
        only_fm.write_text(
            "---\ntitle: Only Frontmatter\n---\n",
            encoding="utf-8",
        )
        docs = md_ingestor.discover(tmp_path)
        fragments = md_ingestor.parse(docs[0])
        assert len(fragments) == 1
        assert fragments[0].content.strip() == ""

    def test_frontmatter_with_creek_fields(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path
    ) -> None:
        """Should preserve Creek-compatible fields from existing frontmatter."""
        creek_fm = tmp_path / "creek_fm.md"
        creek_fm.write_text(
            "---\n"
            "type: fragment\n"
            "title: Creek Fragment\n"
            "source:\n"
            "  platform: claude\n"
            "  conversation_id: conv-001\n"
            "---\n\n"
            "# Creek Fragment\n\nSome content.\n",
            encoding="utf-8",
        )
        docs = md_ingestor.discover(tmp_path)
        fragments = md_ingestor.parse(docs[0])
        fm = md_ingestor.generate_frontmatter(fragments[0])
        # Existing Creek fields should take priority
        assert fm["type"] == "fragment"
        assert fm["title"] == "Creek Fragment"
        assert fm["source"]["platform"] == "claude"
        assert fm["source"]["conversation_id"] == "conv-001"

    def test_malformed_frontmatter(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path
    ) -> None:
        """Should handle files with malformed frontmatter gracefully."""
        bad_fm = tmp_path / "bad_fm.md"
        bad_fm.write_text(
            "---\ntitle: [invalid yaml\n---\n\n# Content\n",
            encoding="utf-8",
        )
        docs = md_ingestor.discover(tmp_path)
        # Should not raise
        fragments = md_ingestor.parse(docs[0])
        assert len(fragments) == 1

    def test_nonexistent_directory(self, md_ingestor: MarkdownIngestor) -> None:
        """Should return empty list for non-existent directory."""
        docs = md_ingestor.discover(Path("/nonexistent/path"))
        assert docs == []

    def test_timestamp_from_frontmatter_date(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path
    ) -> None:
        """Should extract timestamp from frontmatter 'date' field."""
        dated = tmp_path / "dated.md"
        dated.write_text(
            "---\ndate: 2024-06-15\n---\n\n# Dated\n",
            encoding="utf-8",
        )
        docs = md_ingestor.discover(tmp_path)
        fragments = md_ingestor.parse(docs[0])
        assert fragments[0].timestamp.year == 2024
        # Date-only timestamps are midnight UTC, which normalizes
        # to the previous evening in LA timezone
        assert fragments[0].timestamp.tzinfo is not None

    def test_timestamp_from_frontmatter_created(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path
    ) -> None:
        """Should extract timestamp from frontmatter 'created' field."""
        created = tmp_path / "created.md"
        created.write_text(
            "---\ncreated: 2024-03-20T12:00:00\n---\n\n# Created\n",
            encoding="utf-8",
        )
        docs = md_ingestor.discover(tmp_path)
        fragments = md_ingestor.parse(docs[0])
        assert fragments[0].timestamp.year == 2024
        assert fragments[0].timestamp.month == 3

    def test_invalid_frontmatter_timestamp_falls_back(
        self, md_ingestor: MarkdownIngestor, tmp_path: Path
    ) -> None:
        """Should fall back to file timestamp when frontmatter date is invalid."""
        invalid_date = tmp_path / "invalid_date.md"
        invalid_date.write_text(
            "---\ndate: not-a-real-date\n---\n\n# Content\n",
            encoding="utf-8",
        )
        docs = md_ingestor.discover(tmp_path)
        fragments = md_ingestor.parse(docs[0])
        # Should still get a valid timestamp (from filesystem)
        assert isinstance(fragments[0].timestamp, datetime)
        assert fragments[0].timestamp.tzinfo is not None
