"""A file sent through an assistant obeys the vault's OCR settings (#2406)."""

from __future__ import annotations

import base64
import re
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
import yaml
from typer.testing import CliRunner

from creek.ingest.images import OCR_ENGINES, OCR_SETTINGS_REASON, OcrResult
from creek.main import app
from creek_mcp.api.models import ErrorCode
from creek_mcp.httpapi.upload import upload_refusal_code
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.ingest import ingest_tool
from creek_mcp.tools.upload import upload_tool
from tests.scanned_pdf_support import SCAN_PAGES, scanned_pdf

if TYPE_CHECKING:
    from pathlib import Path


class _Engine:
    """An OCR engine that reads the shared scan's words from any PDF."""

    calls: ClassVar[list[str]] = []

    def __init__(self, language: str = "eng") -> None:
        """Take the language the vault names."""
        self.language = language

    def is_available(self) -> bool:
        """Need no system binary."""
        return True

    def extract_text(self, image_path: Path) -> OcrResult:
        """Read a picture."""
        self.calls.append(image_path.name)
        return OcrResult(text="Words in a picture", confidence=0.9)

    def extract_pdf_pages(self, pdf_path: Path) -> list[OcrResult]:
        """Read a scan's pages."""
        self.calls.append(pdf_path.name)
        return [
            OcrResult(text=text, confidence=0.9, page=number)
            for number, text in enumerate(SCAN_PAGES, start=1)
        ]


@pytest.fixture(autouse=True)
def _engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Offer the engine under the name the vaults here use."""
    monkeypatch.setitem(OCR_ENGINES, "spy", _Engine)
    monkeypatch.setattr(_Engine, "calls", [])


def _vault(tmp_path: Path, **ocr: object) -> Path:
    """Return a new vault with these ``ocr`` settings.

    Args:
        tmp_path: pytest's per-test directory.
        **ocr: The settings.

    Returns:
        The vault.
    """
    vault = tmp_path / "vault"
    assert CliRunner().invoke(app, ["init", "--vault", str(vault)]).exit_code == 0
    config = vault / "00-Creek-Meta" / "creek_config.yaml"
    settings = yaml.safe_load(config.read_text(encoding="utf-8"))
    settings["ocr"] = {"engine": "spy", **ocr}
    config.write_text(yaml.safe_dump(settings), encoding="utf-8")
    return vault


def _upload(vault: Path, name: str, raw: bytes) -> dict[str, Any]:
    """Send one file as an assistant does."""
    return upload_tool(
        vault_path=vault,
        filename=name,
        content_base64=base64.b64encode(raw).decode(),
        external_id=f"upload:{name}",
        tier="open",
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )


def _bodies(vault: Path) -> str:
    """Return every note's text, joined."""
    notes = (vault / "01-Fragments").rglob("*.md")
    return "\n".join(note.read_text(encoding="utf-8") for note in sorted(notes))


def test_an_uploaded_scan_is_read(tmp_path: Path) -> None:
    """Every page's words arrive, where the note used to be empty."""
    vault = _vault(tmp_path)
    raw = scanned_pdf(tmp_path / "scan.pdf", pages=len(SCAN_PAGES)).read_bytes()

    result = _upload(vault, "scan.pdf", raw)

    assert result["status"] == "ok"
    assert all(page in _bodies(vault) for page in SCAN_PAGES)


def test_a_scan_ingested_from_the_inbox_is_read(tmp_path: Path) -> None:
    """``creek.ingest`` follows the same settings."""
    vault = _vault(tmp_path)
    inbox = vault / "00-Creek-Meta" / "Inbound"
    inbox.mkdir(exist_ok=True)
    scanned_pdf(inbox / "scan.pdf", pages=len(SCAN_PAGES))

    result = ingest_tool(
        vault_path=vault,
        source_type="document",
        input_path="00-Creek-Meta/Inbound",
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )

    assert result["written"] == len(SCAN_PAGES)


def test_ocr_switched_off_is_off_for_uploads_too(tmp_path: Path) -> None:
    """Neither a scan nor a picture is read, and neither passes as read."""
    vault = _vault(tmp_path, enabled=False)
    raw = scanned_pdf(tmp_path / "scan.pdf", pages=2).read_bytes()

    scan = _upload(vault, "scan.pdf", raw)
    picture = _upload(vault, "photo.png", b"\x89PNG\r\n\x1a\n")

    assert _Engine.calls == []
    assert scan["warnings"]
    assert picture["status"] == "refused"


def test_settings_creek_cannot_use_are_refused_plainly(tmp_path: Path) -> None:
    """A mistyped engine is an answer, not a crashed connection."""
    vault = _vault(tmp_path, engine="nonesuch")
    raw = scanned_pdf(tmp_path / "scan.pdf", pages=2).read_bytes()

    uploaded = _upload(vault, "scan.pdf", raw)
    ingested = ingest_tool(
        vault_path=vault,
        source_type="document",
        input_path="00-Creek-Meta",
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )

    assert uploaded["reason"] == ingested["reason"] == OCR_SETTINGS_REASON
    code = upload_refusal_code(OCR_SETTINGS_REASON)
    assert code is ErrorCode.TEMPORARILY_UNAVAILABLE


@pytest.mark.parametrize("broken", ["ocr: [unclosed", "no_such_setting: hunter2\n"])
def test_settings_that_cannot_load_say_nothing_of_the_file(
    tmp_path: Path, broken: str
) -> None:
    """Neither the path, the bad line nor the stray key reaches the caller."""
    vault = _vault(tmp_path)
    (vault / "00-Creek-Meta" / "creek_config.yaml").write_text(broken, encoding="utf-8")

    uploaded = _upload(vault, "note.md", b"# A note")
    ingested = ingest_tool(
        vault_path=vault,
        source_type="markdown",
        input_path="00-Creek-Meta",
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )

    for refused, prefix in ((uploaded, "upload"), (ingested, "ingest")):
        assert refused["status"] == "refused"
        assert re.fullmatch(rf"{prefix} unavailable: \w+", refused["reason"])
    code = upload_refusal_code(uploaded["reason"])
    assert code is ErrorCode.TEMPORARILY_UNAVAILABLE
