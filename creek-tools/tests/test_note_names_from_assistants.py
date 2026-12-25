"""What an assistant sends is filed under a name its owner knows (#2424, #2425).

Both tools stage what they are sent under a name built from the caller's id, and
every ingestor titles a note after the file it reads.
"""

from __future__ import annotations

import base64
import re
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from creek.ingest.markdown import MarkdownIngestor
from creek.ingest.pipeline import run_ingest, unpinned_vault_warning
from creek.main import app
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.journal import journal_ingest_tool
from creek_mcp.tools.upload import upload_tool

if TYPE_CHECKING:
    from pathlib import Path

_CSV = b"plant,note\nQuince,The fruit is late this year\n"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A freshly initialised vault."""
    root = tmp_path / "vault"
    result = CliRunner().invoke(app, ["init", "--vault", str(root)])
    assert result.exit_code == 0, result.output
    return root


def _upload(vault: Path, filename: str, content: bytes) -> None:
    """Send one file as an assistant does."""
    sent = upload_tool(
        vault_path=vault,
        filename=filename,
        content_base64=base64.b64encode(content).decode(),
        external_id=f"chat-7f3a:{filename}",
        tier="personal",
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )
    assert sent["status"] == "ok", sent


def _titles(vault: Path) -> list[str]:
    """The title of every note."""
    notes = (vault / "01-Fragments").rglob("*.md")
    texts = [note.read_text(encoding="utf-8") for note in notes]
    return [re.findall(r"^title: '?(.*?)'?$", text, re.M)[0] for text in texts]


@pytest.mark.parametrize(
    ("filename", "content", "title"),
    [
        ("Letter to Ines.txt", b"The herons came back this morning.", "Letter to Ines"),
        ("plants.csv", _CSV, "plants"),
        ("lantern.go", b"package orchard", "lantern.go"),
        ("notes.md", b"No heading, only a line.", "notes"),
        ("notes.md", b"# What the river said\n\nA line.", "What the river said"),
        ("../../etc/plain.txt", b"The herons came back this morning.", "plain"),
    ],
)
def test_an_upload_keeps_its_name(
    vault: Path, filename: str, content: bytes, title: str
) -> None:
    """A document that names itself is left alone; the rest take the file's name."""
    _upload(vault, filename, content)

    assert _titles(vault) == [title]


@pytest.mark.parametrize(
    ("timestamp", "title"),
    [
        ("2026-12-24T23:30:00-08:00", "Journal 2026-12-24"),
        ("2026-12-24", "Journal 2026-12-24"),
        (None, r"Journal \d{4}-\d\d-\d\d"),
    ],
)
def test_a_journal_entry_is_named_by_its_day(
    vault: Path, timestamp: str | None, title: str
) -> None:
    """The title says when, and quotes nothing of what was written."""
    sent = journal_ingest_tool(
        vault_path=vault,
        content="I felt lighter than I have all week.",
        external_id="adept-9f31",
        tier="personal",
        timestamp=timestamp,
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )

    assert sent["status"] == "ok", sent
    [found] = _titles(vault)
    assert re.fullmatch(title, found)


def test_a_new_vault_is_not_told_to_migrate(vault: Path, tmp_path: Path) -> None:
    """An upload and ``creek process`` leave no markdown ledger behind (#2426)."""
    _upload(vault, "plants.csv", _CSV)
    page = tmp_path / "page.md"
    page.write_text("# A page\n\nA line.\n", encoding="utf-8")

    result = run_ingest(
        ingestor_cls=MarkdownIngestor,
        source_type="markdown",
        input_path=page,
        vault_path=vault,
    )

    assert result.warnings == []


@pytest.mark.parametrize(
    ("ingested", "warned"),
    [
        ("ingested: '2026-08-10T12:00:00-07:00'\n", True),
        ("ingested: '2026-08-12T12:00:00-07:00'\n", False),
        ("ingested: '2026-08-10'\n", True),
        ("ingested: soon\n", True),
        ('ingested: "2026-08-12T12:00:00-07:00" # by hand\n', False),
        ("ingested: 2026-08-12 12:00:00\n", False),
        ("", True),
    ],
)
def test_only_a_note_from_before_the_rule_changed_calls_for_it(
    vault: Path, ingested: str, warned: bool
) -> None:
    """A note that doesn't say when it was filed is taken to be an old one."""
    note = vault / "01-Fragments" / "Notes" / "old.md"
    note.write_text(f"---\nid: frag-0ldc0ffee123\n{ingested}---\nA note.\n", "utf-8")

    assert (unpinned_vault_warning("markdown", vault) is not None) is warned


def test_asking_how_old_the_notes_are_parses_none_of_them(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parsing 35,000 headers takes most of a minute, to print nothing (#2438)."""
    _upload(vault, "Letter to Ines.txt", b"The herons came back this morning.")
    monkeypatch.setattr("creek.vault.links.yaml.safe_load", pytest.fail)

    assert unpinned_vault_warning("markdown", vault) is None
