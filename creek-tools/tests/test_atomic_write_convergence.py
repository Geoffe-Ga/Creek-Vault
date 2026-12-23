"""The vault and redact writers share one atomic overwrite (#1405).

``creek/vault/writer.py`` and ``creek/redact/cli_commands.py`` each carried a
private copy of the tempfile-and-rename write that ``creek._fsio`` owns. The
mode tests were written against the private copies and passed there first:
every one of these rewrites already landed owner-only, so converging changes
no file's permissions, and a helper that started asking for 0o644 would widen
them.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

import creek
from creek.cli import app
from creek.ingest.pin_ids import _stamp_origin_key
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.vault.writer import INDEX_FILENAME, VaultWriter

_OWNER_ONLY = 0o600


def _mode(path: Path) -> int:
    """Return the permission bits of *path*."""
    return path.stat().st_mode & 0o777


def _fragment(frag_id: str = "frag-mode0001") -> Fragment:
    """Build a journal fragment with a fixed id and date."""
    return Fragment(
        id=frag_id,
        title="Day",
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        created=datetime(2026, 8, 9, tzinfo=UTC),
    )


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """The smallest vault :class:`VaultWriter` accepts."""
    vault = tmp_path / "vault"
    (vault / "00-Creek-Meta" / "Processing-Log").mkdir(parents=True)
    (vault / "01-Fragments").mkdir()
    return vault


# ---- Permissions, pinned before the copies were removed --------------------


def test_an_updated_fragment_lands_owner_only(vault: Path) -> None:
    """``update_fragment`` narrows a note to 0o600, whatever it was before."""
    writer = VaultWriter(vault_path=vault)
    path = writer.write_fragment(_fragment(), body="first")
    path.chmod(0o644)

    writer.update_fragment(_fragment(), "second")

    assert "second" in path.read_text(encoding="utf-8")
    assert _mode(path) == _OWNER_ONLY


def test_a_compacted_index_lands_owner_only(vault: Path) -> None:
    """The id index is rewritten through the same helper as the notes."""
    writer = VaultWriter(vault_path=vault)
    path = writer.write_fragment(_fragment(), body="body")
    index = path.parent / INDEX_FILENAME
    index.write_text(index.read_text(encoding="utf-8") * 5, encoding="utf-8")
    index.chmod(0o644)

    assert VaultWriter(vault_path=vault).compact_index(path.parent) > 0

    assert _mode(index) == _OWNER_ONLY


def test_a_pinned_fragment_lands_owner_only(vault: Path) -> None:
    """``--pin-source-ids`` stamps a note through the same helper."""
    writer = VaultWriter(vault_path=vault)
    path = writer.write_fragment(_fragment(), body="body")
    path.chmod(0o644)

    _stamp_origin_key(path, "notes/day.md")

    assert "origin_key: notes/day.md" in path.read_text(encoding="utf-8")
    assert _mode(path) == _OWNER_ONLY


def test_a_redacted_file_lands_owner_only(tmp_path: Path, vault: Path) -> None:
    """``creek redact --apply`` rewrites a source file owner-only."""
    source = tmp_path / "src"
    source.mkdir()
    target = source / "a.md"
    target.write_text("contact: 123-45-6789\n", encoding="utf-8")
    target.chmod(0o644)

    result = CliRunner().invoke(
        app,
        [
            "redact",
            "--apply",
            "--source",
            str(source),
            "--vault",
            str(vault),
            "--yes",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "123-45-6789" not in target.read_text(encoding="utf-8")
    assert _mode(target) == _OWNER_ONLY
    assert [p.name for p in source.iterdir()] == ["a.md"]


# ---- One implementation ----------------------------------------------------


@pytest.mark.parametrize("module", ["vault/writer.py", "redact/cli_commands.py"])
def test_the_converged_writers_stage_nothing_themselves(module: str) -> None:
    """Neither module may grow a private staged write again."""
    source = (Path(creek.__file__).parent / module).read_text(encoding="utf-8")
    called = {
        node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }

    assert called.isdisjoint({"mkstemp", "NamedTemporaryFile"})
