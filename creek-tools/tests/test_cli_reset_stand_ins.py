"""``creek reset-stand-ins`` (#2163): dry run, confirm, apply, refuse."""

from __future__ import annotations

from typing import TYPE_CHECKING

from typer.testing import CliRunner

from creek.cli import app
from tests.test_mcp_content_mutation import (
    _content_lock_held_elsewhere,
    _shorten_lock_wait,
)
from tests.test_stand_in_reset import (
    _keyword_praxis_page,
    _rules_fragment,
    _voice_profile,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

runner = CliRunner()


def _vault(tmp_path: Path) -> Path:
    """A marker-bearing vault with one rules fragment and one keyword page."""
    root = tmp_path / "vault"
    marker = root / "00-Creek-Meta" / "creek_config.yaml"
    marker.parent.mkdir(parents=True)
    marker.write_text("vault_path: .\n", encoding="utf-8")
    _rules_fragment(root)
    _keyword_praxis_page(root)
    _voice_profile(root)
    return root


def _invoke(vault: Path, *args: str, stdin: str | None = None) -> tuple[int, str]:
    """Run the command; return its exit code and output."""
    result = runner.invoke(
        app, ["reset-stand-ins", "--vault", str(vault), *args], input=stdin
    )
    return result.exit_code, result.output


def test_dry_run_counts_and_changes_nothing(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    page = vault / "04-Praxis" / "Daily" / "morning.md"
    code, out = _invoke(vault, "--dry-run")
    assert code == 0
    assert "classifications: would clear 1, left unverified 0" in out
    assert "praxis-pages: would clear 1" in out
    assert "voice-profiles: would clear 1, left unverified 0" in out
    assert page.exists()
    assert "frag-rules" not in out


def test_declining_the_confirmation_changes_nothing(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    code, out = _invoke(vault, stdin="n\n")
    assert code == 0
    assert "Aborted." in out
    assert (vault / "04-Praxis" / "Daily" / "morning.md").exists()


def test_yes_applies_after_the_preview(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    code, out = _invoke(vault, "--yes")
    assert code == 0
    assert "praxis-pages: would clear 1" in out
    assert "praxis-pages: cleared 1" in out
    assert not (vault / "04-Praxis" / "Daily" / "morning.md").exists()
    assert not (vault / "07-Voice" / "analytical-profile.md").exists()
    code, out = _invoke(vault, "--yes")
    assert code == 0
    assert "praxis-pages: cleared 0" in out


def test_not_a_vault_exits_1(tmp_path: Path) -> None:
    code, out = _invoke(tmp_path, "--dry-run")
    assert code == 1
    assert "does not appear to be a Creek vault" in out


def test_busy_vault_exits_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = _vault(tmp_path)
    _shorten_lock_wait(monkeypatch, "creek.vault.mutations")
    with _content_lock_held_elsewhere(vault):
        code, out = _invoke(vault, "--yes")
    assert code == 1
    assert "busy" in out
    assert (vault / "04-Praxis" / "Daily" / "morning.md").exists()
