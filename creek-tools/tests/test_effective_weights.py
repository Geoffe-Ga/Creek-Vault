"""An operator can see the weight maps after the defaults are merged (#1949)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml

from creek.config import AIStyleConfig, VoiceAudienceWeightingConfig
from creek.effective_weights import main

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a vault whose config sets one weight in each section."""
    monkeypatch.delenv("CREEK_CONFIG", raising=False)
    meta = tmp_path / "00-Creek-Meta"
    meta.mkdir()
    (meta / "creek_config.yaml").write_text(
        "ai_style:\n"
        "  category_weights:\n"
        "    lexical: 3.0\n"
        "voice_audience_weighting:\n"
        "  privacy_tier_authority:\n"
        "    open: 2.0\n",
        encoding="utf-8",
    )
    return tmp_path


def test_it_prints_the_merged_maps_as_config_yaml(
    vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The set entries show, and so does every default that still applies."""
    assert main(["--vault", str(vault)]) == 0

    printed = yaml.safe_load(capsys.readouterr().out)
    assert printed["ai_style"]["category_weights"] == {
        **AIStyleConfig().category_weights,
        "lexical": 3.0,
    }
    assert printed["voice_audience_weighting"]["privacy_tier_authority"] == {
        **VoiceAudienceWeightingConfig().privacy_tier_authority,
        "open": 2.0,
    }


def test_it_prints_weight_maps_and_nothing_else(
    vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No path, provider or other setting reaches the output."""
    main(["--vault", str(vault)])

    printed = yaml.safe_load(capsys.readouterr().out)
    assert set(printed) == {"ai_style", "voice_audience_weighting"}
    for section in printed.values():
        assert all(isinstance(weights, dict) for weights in section.values())


def test_an_explicit_config_beats_the_vault(
    vault: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--config`` reads the file it names."""
    other = tmp_path / "other.yaml"
    other.write_text("ai_style:\n  category_weights:\n    lexical: 9.0\n")

    main(["--vault", str(vault), "--config", str(other)])

    printed = yaml.safe_load(capsys.readouterr().out)
    assert printed["ai_style"]["category_weights"]["lexical"] == 9.0


def test_a_config_that_cannot_load_exits_two_and_names_the_key(
    vault: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An operator tuning weights sees which entry is wrong."""
    (vault / "00-Creek-Meta" / "creek_config.yaml").write_text(
        "ai_style:\n  category_weights:\n    lexical: -1.0\n"
    )

    with pytest.raises(SystemExit) as caught:
        main(["--vault", str(vault)])

    assert caught.value.code == 2
    assert "lexical" in capsys.readouterr().err
