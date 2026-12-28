"""A page with a live list says which plugin draws it (#2557)."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

from typer.testing import CliRunner

from creek.main import app
from creek.models import Eddy, Thread
from creek.vault.dataview import DATAVIEW_NOTE
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from pathlib import Path


def test_every_index_names_the_plugin(tmp_path: Path) -> None:
    """Fourteen index pages showed code to anyone without Dataview."""
    vault = tmp_path / "vault"
    for command in ("init", "index"):
        result = CliRunner().invoke(app, [command, "--vault", str(vault)])
        assert result.exit_code == 0, result.output

    pages = [
        text
        for page in vault.rglob("*.md")
        if "00-Creek-Meta/Ontology" not in page.as_posix()
        and "\n```dataview\n" in (text := page.read_text(encoding="utf-8"))
    ]

    assert len(pages) == 14
    assert all(DATAVIEW_NOTE in page for page in pages)


def test_a_group_page_lists_its_notes(tmp_path: Path) -> None:
    """A thread or an eddy said how many notes it holds and showed none (#2551)."""
    day = date(2026, 12, 1)
    CliRunner().invoke(app, ["init", "--vault", str(tmp_path / "vault")])
    writer = VaultWriter(tmp_path / "vault")
    for page, field in (
        (
            writer.write_thread(
                Thread(title="Tomatoes", first_seen=day, last_seen=day)
            ),
            "threads",
        ),
        (writer.write_eddy(Eddy(title="Lanterns", formed=day)), "eddies"),
    ):
        text = page.read_text(encoding="utf-8")
        assert f"{DATAVIEW_NOTE}\n\n```dataview\nLIST\n" in text
        assert f"contains({field}, this.file.link)" in text
