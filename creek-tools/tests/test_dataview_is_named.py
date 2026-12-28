"""A page with a live list says which plugin draws it (#2557)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from typer.testing import CliRunner

from creek.generate.dataview import DATAVIEW_NOTE
from creek.main import app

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
