"""A note that Creek set aside is erased like any other (#2592)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.purge.engine import VAULT_PURGE_CONFIRMATION, PurgeEngine
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from pathlib import Path

    from creek.purge.engine import PurgeResult

WORDS = "The kettle was still warm when I got back."


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a vault whose one note was set aside when its source went."""
    for folder in ("00-Creek-Meta", "01-Fragments"):
        (tmp_path / folder).mkdir()
    (tmp_path / "00-Creek-Meta" / "creek_config.yaml").write_text("", encoding="utf-8")
    writer = VaultWriter(vault_path=tmp_path)
    source = FragmentSource(platform=SourcePlatform.MARKDOWN, original_file="tea.md")
    writer.write_fragment(Fragment(id="frag-tea", title="Tea", source=source), WORDS)
    assert writer.tomb_fragment("frag-tea") is not None
    return tmp_path


def _still_said(vault: Path) -> bool:
    return any(WORDS in p.read_text(encoding="utf-8") for p in vault.rglob("*.md"))


def _by_id(engine: PurgeEngine) -> PurgeResult:
    return engine.purge_fragment("frag-tea")


def _by_source(engine: PurgeEngine) -> PurgeResult:
    return engine.purge_source("markdown")


@pytest.mark.parametrize("purge", [_by_id, _by_source])
def test_a_note_set_aside_is_erased(vault: Path, purge) -> None:
    """Its words are gone, whether it is named or its source is."""
    result = purge(PurgeEngine(vault))
    assert result.affected_fragment_ids == ["frag-tea"]
    assert not _still_said(vault)


@pytest.mark.parametrize("purge", [_by_id, _by_source])
def test_a_dry_run_counts_it_and_keeps_it(vault: Path, purge) -> None:
    """Looking first says the same as erasing."""
    assert purge(PurgeEngine(vault, dry_run=True)).fragments_affected == 1
    assert _still_said(vault)


def test_erasing_the_whole_vault_counts_it(vault: Path) -> None:
    """The record of a full erase names every note that went."""
    result = PurgeEngine(vault).purge_vault(confirmation=VAULT_PURGE_CONFIRMATION)
    assert result.affected_fragment_ids == ["frag-tea"]
    assert not _still_said(vault)
