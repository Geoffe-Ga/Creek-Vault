"""A picture or a scan opens from its note, because the vault holds it (#2436)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.clean.hygiene import BrokenLinkScanner, OrphanScanner
from creek.config import CreekConfig, OCRConfig
from creek.ingest import images
from creek.ingest.documents import DocumentIngestor
from creek.ingest.images import ImageIngestor, OcrResult
from creek.ingest.kept_originals import KEPT_RELDIR, kept_relpath
from creek.ingest.pipeline import run_ingest
from creek.pipeline import Pipeline
from creek.purge.engine import PurgeEngine
from creek.scaffold import scaffold_vault
from tests.scanned_pdf_support import scanned_pdf

if TYPE_CHECKING:
    from pathlib import Path

    from creek.ingest.pipeline import IngestRunResult

_OCR = OCRConfig(enabled=True, engine="reader")
_INGESTORS = {"image": ImageIngestor, "document": DocumentIngestor}


class _Reader:
    """An OCR engine that reads the same words in every picture."""

    def __init__(self, language: str) -> None:
        """Take the language, and need none."""

    def is_available(self) -> bool:
        """Say yes."""
        return True

    def extract_text(self, image_path: Path) -> OcrResult:
        """Read a picture."""
        return OcrResult(text=f"Lamp oil, {image_path.parent.name}.", confidence=0.9)

    def extract_pdf_pages(self, pdf_path: Path) -> list[OcrResult]:
        """Read two pages."""
        return [
            OcrResult(
                text=f"Page {page} of {pdf_path.stem}.", confidence=0.9, page=page
            )
            for page in (1, 2)
        ]


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make a new vault, and an OCR engine that needs no Tesseract."""
    monkeypatch.setitem(images.OCR_ENGINES, "reader", _Reader)
    root = tmp_path / "vault"
    scaffold_vault(root)
    return root


def _import(vault: Path, source: Path, kind: str = "image") -> IngestRunResult:
    """Import a folder as ``creek ingest`` does."""
    return run_ingest(
        ingestor_cls=_INGESTORS[kind],
        source_type=kind,
        input_path=source,
        vault_path=vault,
        ocr=_OCR,
    )


def _picture(folder: Path, name: str = "photo.png", data: bytes = b"lamp") -> Path:
    """Put a picture in a folder outside the vault."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def _notes(vault: Path) -> list[Path]:
    """List the notes under ``01-Fragments``."""
    return sorted((vault / "01-Fragments").rglob("*.md"))


def _shown(note: Path) -> str:
    """Return the file a note opens with."""
    return frontmatter.load(str(note)).content.split("![[", 1)[1].split("]]", 1)[0]


def _copies(vault: Path) -> dict[str, bytes]:
    """Return every copy the vault holds."""
    folder = vault / KEPT_RELDIR
    return {path.name: path.read_bytes() for path in sorted(folder.glob("*"))}


@pytest.mark.parametrize("command", ["ingest", "process"])
def test_a_pictures_note_opens_with_the_picture(
    vault: Path, tmp_path: Path, command: str
) -> None:
    """Two pictures of one name are two copies, and neither link is broken."""
    for folder, data in (("spring", b"one"), ("autumn", b"two")):
        _picture(tmp_path / "in" / folder, data=data)
    if command == "ingest":
        assert not _import(vault, tmp_path / "in").errors
    else:
        config = CreekConfig(vault_path=vault, ocr=_OCR)
        done = Pipeline(config=config).run(tmp_path / "in", vault)
        assert not [error for error in done.errors if "[picture]" in error]

    seen = {
        frontmatter.load(str(note)).content.split("Lamp oil, ")[1]: _copies(vault)[
            _shown(note)
        ]
        for note in _notes(vault)
    }
    assert seen == {"spring.": b"one", "autumn.": b"two"}
    assert not BrokenLinkScanner().scan(vault).broken_links


def test_a_scan_is_kept_once_and_shown_page_by_page(
    vault: Path, tmp_path: Path
) -> None:
    """Every page's note opens the one copy at its own page."""
    (tmp_path / "in").mkdir()
    scan = scanned_pdf(tmp_path / "in" / "Lease #2 [signed].pdf", 2)

    _import(vault, scan.parent, "document")

    [(name, data)] = _copies(vault).items()
    assert data == scan.read_bytes()
    assert name.startswith("Lease 2 signed-")
    shown = {_shown(note) for note in _notes(vault)}
    assert shown == {f"{name}#page=1", f"{name}#page=2"}
    again = _import(vault, scan.parent, "document")
    assert (again.created, again.updated, again.unchanged) == (0, 0, 2)


def test_importing_again_leaves_a_right_copy_alone_and_mends_a_wrong_one(
    vault: Path, tmp_path: Path
) -> None:
    """A synced vault has nothing to send for a picture that hasn't changed."""
    picture = _picture(tmp_path / "in")
    _import(vault, picture.parent)
    [copy] = (vault / KEPT_RELDIR).iterdir()
    before = copy.stat().st_mtime_ns, copy.stat().st_ino
    _import(vault, picture.parent)
    assert (copy.stat().st_mtime_ns, copy.stat().st_ino) == before

    copy.write_bytes(b"cut")
    _import(vault, picture.parent)
    assert _copies(vault) == {copy.name: b"lamp"}


def test_a_note_filed_before_copies_were_kept_gets_one(
    vault: Path, tmp_path: Path
) -> None:
    """Importing the picture again gives its old note a picture to open."""
    picture = _picture(tmp_path / "in")
    _import(vault, picture.parent)
    [note] = _notes(vault)
    [copy] = (vault / KEPT_RELDIR).iterdir()
    text = note.read_text("utf-8")
    note.write_text(text.replace(copy.name, "photo.png") + "\nMine.\n", "utf-8")
    copy.unlink()

    assert _import(vault, picture.parent).created == 0

    assert _shown(note) == copy.name
    assert "Mine." in note.read_text("utf-8")
    assert _copies(vault) == {copy.name: b"lamp"}


@pytest.mark.parametrize("broken", ["note", "copy"])
def test_a_note_is_filed_even_when_something_is_in_the_way(
    vault: Path, tmp_path: Path, broken: str
) -> None:
    """A copy that can't be made is reported, and the next import makes it."""
    picture = _picture(tmp_path / "in")
    if broken == "copy":
        (vault / KEPT_RELDIR.parent).mkdir(parents=True, exist_ok=True)
        (vault / KEPT_RELDIR).write_text("a file where the folder goes")
        done = _import(vault, picture.parent)
        assert len(done.errors) == 1
        assert done.errors[0].startswith(
            "[picture] photo.png: its note can't show it yet"
        )
        assert str(tmp_path) not in done.errors[0]
        [note] = _notes(vault)
        assert _shown(note) == "photo.png"
        (vault / KEPT_RELDIR).unlink()
    else:
        _import(vault, picture.parent)
        [note] = _notes(vault)
        text = note.read_text("utf-8")
        note.write_text(text.replace("type: fragment", "type: [", 1), "utf-8")
    _import(vault, picture.parent)
    [(name, data)] = _copies(vault).items()
    assert data == b"lamp"
    if broken == "copy":
        assert _shown(note) == name


def test_a_picture_the_vault_holds_is_not_copied(vault: Path) -> None:
    """Its note opens it where it is."""
    _picture(vault / "09-Reference" / "Prints")
    _import(vault, vault / "09-Reference")
    [note] = _notes(vault)
    assert _shown(note) == "photo.png"
    assert not _copies(vault)


@pytest.mark.parametrize("dry_run", [True, False])
def test_erasing_a_note_erases_the_copy(
    vault: Path, tmp_path: Path, dry_run: bool
) -> None:
    """The copy holds what was erased, and the other picture's stays."""
    _picture(tmp_path / "in" / "spring", data=b"one")
    _picture(tmp_path / "in" / "autumn", data=b"two")
    _import(vault, tmp_path / "in")
    [note] = [n for n in _notes(vault) if "spring" in n.read_text("utf-8")]
    fragment_id = str(frontmatter.load(str(note))["id"])

    done = PurgeEngine(vault, dry_run=dry_run).purge_fragment(fragment_id)

    assert done.journal_staged_removed == 1
    left = sorted(_copies(vault).values())
    assert left == ([b"one", b"two"] if dry_run else [b"two"])


def test_erasing_a_scan_erases_its_copy_once(vault: Path, tmp_path: Path) -> None:
    """Both of its pages come from one file."""
    (tmp_path / "in").mkdir()
    scanned_pdf(tmp_path / "in" / "lease.pdf", 2)
    _import(vault, tmp_path / "in", "document")
    for dry_run in (True, False):
        done = PurgeEngine(vault, dry_run=dry_run).purge_source_path(
            "lease.pdf", match="substring"
        )
        assert (done.fragments_affected, done.journal_staged_removed) == (2, 1)
    assert not _copies(vault)


@pytest.mark.parametrize("dry_run", [True, False])
def test_erasing_one_page_leaves_the_other_without_a_dead_link(
    vault: Path, tmp_path: Path, dry_run: bool
) -> None:
    """The scan goes, since it holds the page; the other page keeps its text."""
    (tmp_path / "in").mkdir()
    scanned_pdf(tmp_path / "in" / "lease.pdf", 2)
    _import(vault, tmp_path / "in", "document")
    first, second = _notes(vault)
    fragment_id = str(frontmatter.load(str(first))["id"])

    done = PurgeEngine(vault, dry_run=dry_run).purge_fragment(fragment_id)

    assert (done.journal_staged_removed, done.wikilinks_removed) == (1, 1)
    left = frontmatter.load(str(second)).content
    if dry_run:
        assert left.startswith("![[")
        assert _copies(vault)
    else:
        assert left == "Page 2 of lease."
        assert not _copies(vault)
    assert not BrokenLinkScanner().scan(vault).broken_links


@pytest.mark.parametrize(
    ("original_file", "name"),
    [
        ("09-Reference/photo.png", None),
        ("external/0123456789abcdef/letter.txt", None),
        ("external/0123456789abcdef/#.PNG", "original-"),
        ("external/0123456789abcdef/" + "é" * 120 + ".jpg", "é" * 50 + "-"),
    ],
)
def test_a_copys_name_fits_a_disk_and_a_link(
    original_file: str, name: str | None
) -> None:
    """Only a picture or scan from outside the vault has a copy."""
    kept = kept_relpath(original_file)
    if name is None:
        assert kept is None
        return
    assert kept is not None
    assert kept.name.startswith(name)
    assert len(kept.name.encode()) < 200
    assert kept != kept_relpath(original_file.replace("0123", "3210"))


def test_only_a_file_obsidian_can_open_is_a_good_link(vault: Path) -> None:
    """``creek lint`` called every picture in a vault a broken link."""
    _picture(vault / "09-Reference")
    _picture(vault / ".trash", "gone.png")
    note = vault / "09-Reference" / "Lamps.md"
    note.write_text("![[photo.png]] ![[Photo.PNG|200]] ![[gone.png]] ![[photo]]")

    broken = BrokenLinkScanner().scan(vault).broken_links

    assert broken == {str(note): ["[[gone.png]]", "[[photo]]"]}


def test_a_picture_does_not_link_its_note_to_anything(
    vault: Path, tmp_path: Path
) -> None:
    """``creek clean orphans`` still finds a picture's note nobody links to."""
    _import(vault, _picture(tmp_path / "in").parent)
    [note] = _notes(vault)
    assert OrphanScanner(age_days=-1).scan(vault).orphan_paths == [str(note)]
