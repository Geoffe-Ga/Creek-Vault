"""A note reads like the document it came from, not like its file format.

Found by reading the notes of a freshly filled vault: an RTF file was kept as
its codes (#2433), Substack posts had lost their title and date (#2434), and a
practice page was named after an embed (#2435).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from creek.classify.praxis_writer import praxis_title
from creek.ingest.documents import DocumentIngestor
from creek.ingest.pipeline import run_ingest
from creek.ingest.rtf import rtf_to_text
from creek.ingest.substack import SubstackIngestor
from creek.main import app
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.vault.reader import iter_vault_fragments
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from pathlib import Path

_TEXTEDIT = (
    rb"{\rtf1\ansi\ansicpg1252\cocoartf2761"
    b"\n"
    rb"\cocoatextscaling0{\fonttbl\f0\fswiss\fcharset0 Helvetica;}"
    b"\n"
    rb"{\colortbl;\red255\green255\blue255;}{\*\expandedcolortbl;;}"
    b"\n"
    rb"\paperw11900\f0\fs24 \cf0 Caf\'e9 with \b Ines\b0 .\ "
    b"\\\n"
    rb"It\'92s late\uc0\u8232 and \u8220 quiet\u8221 ."
    b"\\\n}"
)
"""What a Mac saves by default."""


@pytest.mark.parametrize(
    ("raw", "words"),
    [
        (_TEXTEDIT, "Café with Ines.\n\nIt\u2019s late\nand “quiet”."),
        (rb"{\rtf1 One.\par\par\par Two.\line Three.}", "One.\n\nTwo.\nThree."),
        (rb"{\rtf1\ansicpg932 \'93\'fa\'96\'7b}", "日本"),
        (rb"{\rtf1\ansicpg99999 caf\'e9}", "café"),
        (rb"{\rtf1 a\u-10179 ?\u-8704 ? b}", "a😀 b"),
        (rb"{\rtf1 a\uc2\u233 \'c3\'a9b{\uc1\u233 xc}}", "aébéc"),
        (rb"{\rtf1 a{\pict\bin5 }}{}}} b{\*\new c} d}", "a b d"),
        (rb"{\rtf1{\header Page 1}{\info{\title T}}Body}", "Body"),
        (rb"{\rtf1 \{a\\b\} c\~d\_e\emdash f\q}", "{a\\b} c\u00a0d\u2011e—f"),
        (rb"{\rtf1{\listtext\tab\u8226 ?\tab}One\par{\listtext\'95\tab}Two}", None),
        (rb"{\rtf1 cut off}}} but read", "cut off but read"),
        (b"{\\rtf1}", ""),
    ],
)
def test_an_rtf_file_reads_as_its_words(raw: bytes, words: str | None) -> None:
    """Its codes, tables and pictures are not text; its letters all are."""
    assert rtf_to_text(raw) == (words if words is not None else "- One\n\n- Two")


def test_a_file_that_only_claims_to_be_rtf_is_kept_as_it_is(tmp_path: Path) -> None:
    """Some programs save plain text under the name."""
    page = tmp_path / "page.rtf"
    page.write_text("Plain after all.", encoding="utf-8")

    [parsed] = DocumentIngestor().ingest(page).fragments

    assert parsed.metadata["markdown"].strip() == "Plain after all."


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A freshly initialised vault."""
    root = tmp_path / "vault"
    assert CliRunner().invoke(app, ["init", "--vault", str(root)]).exit_code == 0
    return root


_CSV_HEAD = "post_id,post_date,is_published,title\n"


def _export(root: Path, post_id: str) -> Path:
    """A Substack export of one post, whose manifest names it *post_id*."""
    (root / "posts").mkdir(parents=True)
    row = f"{post_id},2026-09-01T10:00:00.000Z,true,On lanterns\n"
    (root / "posts.csv").write_text(_CSV_HEAD + row, encoding="utf-8-sig")
    post = root / "posts" / "171234567.on-lanterns.html"
    post.write_text("<p>A small light.</p>", encoding="utf-8")
    return root


def _import(vault: Path, export: Path) -> list[Fragment]:
    """Import *export* and return every note in the vault."""
    run_ingest(
        ingestor_cls=SubstackIngestor,
        source_type="substack",
        input_path=export,
        vault_path=vault,
    )
    return [note for _p, note, _b, _r in iter_vault_fragments(vault / "01-Fragments")]


@pytest.mark.parametrize("post_id", ["171234567.on-lanterns", "171234567"])
def test_a_post_keeps_its_title_and_date(
    vault: Path, tmp_path: Path, post_id: str
) -> None:
    """Substack writes the whole file stem in ``post_id``."""
    [post] = _import(vault, _export(tmp_path / "export", post_id))

    assert post.title == "On lanterns"
    assert post.authored_at is not None
    assert post.authored_at.date().isoformat() == "2026-09-01"


@pytest.mark.parametrize(
    ("file", "notes"),
    [("171234567.on-lanterns.html", 1), ("171230000.another-post.html", 2)],
)
def test_a_post_filed_without_its_date_is_not_filed_twice(
    vault: Path, tmp_path: Path, file: str, notes: int
) -> None:
    """The vault holds it as an earlier Creek left it. Another post is another."""
    old = Fragment(
        id="frag-0ldc0ffee123",
        title="171234567.on-lanterns",
        source=FragmentSource(
            platform=SourcePlatform.SUBSTACK,
            original_file=f"an/earlier/export/posts/{file}",
        ),
    )
    VaultWriter(vault_path=vault).write_fragment(old, body="A small light.")

    found = _import(vault, _export(tmp_path / "export", "171234567.on-lanterns"))

    assert len(found) == notes
    assert "frag-0ldc0ffee123" in {note.id for note in found}


@pytest.mark.parametrize(
    ("body", "title"),
    [
        ("![[scan2.pdf#page=1]]\n\nLight the lamp. Then sit.", "Light the lamp."),
        ("**Function**: `lantern` (lantern.py:3)", "Function: lantern (lantern.py:3)"),
        ("![[photo.png]]\n\n", "photo"),
    ],
)
def test_a_practice_is_named_in_words(body: str, title: str) -> None:
    """The first sentence, not the picture or the codes above it."""
    source = FragmentSource(platform=SourcePlatform.IMAGE_OCR)

    note = Fragment(id="frag-a", title="photo", source=source)

    assert praxis_title(note, body) == title
