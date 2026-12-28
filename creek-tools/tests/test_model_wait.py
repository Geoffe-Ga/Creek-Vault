"""Creek waits long enough for a local model, and says when one fails (#2404, #2405)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest
from typer.testing import CliRunner

from creek.classify.llm import LLMClassifier, providers
from creek.classify.llm.local_boundary import LOOPBACK_ONLY_ENV
from creek.classify.llm.providers import OllamaProvider
from creek.config import LLMConfig
from creek.main import app

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _own_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run as a person's own computer does, unless a test says otherwise."""
    monkeypatch.delenv(LOOPBACK_ONLY_ENV, raising=False)


def _time_out(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Make Ollama reachable and every answer too slow.

    Args:
        monkeypatch: pytest's patcher.

    Returns:
        A list each call adds the wait it was given to.
    """
    waits: list[float] = []

    def post(
        _config: LLMConfig, _path: str, *, payload: object, timeout: float
    ) -> None:
        """Record the wait and give up as httpx does."""
        assert payload
        waits.append(timeout)
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(providers, "ollama_post", post)
    monkeypatch.setattr(providers, "check_ollama_available", lambda *_a, **_k: True)
    return waits


@pytest.mark.parametrize(
    ("setting", "managed", "expected"),
    [(None, False, 600.0), (None, True, 30.0), (45.0, False, 45.0), (45.0, True, 45.0)],
)
def test_the_wait_fits_where_the_model_runs(
    monkeypatch: pytest.MonkeyPatch,
    setting: float | None,
    managed: bool,
    expected: float,
) -> None:
    """Ten minutes at home, 30 seconds in a managed vault, or what the owner set."""
    if managed:
        monkeypatch.setenv(LOOPBACK_ONLY_ENV, "1")
    waits = _time_out(monkeypatch)
    provider = OllamaProvider(LLMConfig(request_timeout_seconds=setting))

    with pytest.raises(httpx.ReadTimeout, match="request_timeout_seconds"):
        provider.complete("hello")

    assert waits == [expected]


@pytest.mark.parametrize("seconds", [0, -1])
def test_a_wait_must_be_positive(seconds: float) -> None:
    """A wait of nothing would fail every note."""
    with pytest.raises(ValueError, match="request_timeout_seconds"):
        LLMConfig(request_timeout_seconds=seconds)


def test_a_slow_model_is_asked_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three waits of ten minutes for one note would answer nothing sooner."""
    waits = _time_out(monkeypatch)
    from creek.models import Fragment, FragmentSource, SourcePlatform

    fragment = Fragment(
        id="frag-000000000001",
        title="A note",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )

    result = LLMClassifier(LLMConfig()).classify_with_reasoning(fragment, "words")

    assert not result.succeeded
    assert "gave no answer in 600 seconds" in result.failure
    assert len(waits) == 1


def _vault_with_a_note(tmp_path: Path) -> tuple[Path, Path]:
    """Return a new vault and a folder holding one note.

    Args:
        tmp_path: pytest's per-test directory.

    Returns:
        ``(vault, source)``.
    """
    vault, source = tmp_path / "vault", tmp_path / "notes"
    assert CliRunner().invoke(app, ["init", "--vault", str(vault)]).exit_code == 0
    source.mkdir()
    (source / "note.md").write_text("# A note\n\nI planted beans.", encoding="utf-8")
    return vault, source


def test_process_fails_when_the_model_answers_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The note is kept, and the run says what went wrong and ends 1."""
    vault, source = _vault_with_a_note(tmp_path)
    _time_out(monkeypatch)
    monkeypatch.setattr("creek.pipeline.Pipeline._run_linking", lambda *_a: [])

    result = CliRunner().invoke(
        app, ["process", "--source", str(source), "--vault", str(vault), "--yes"]
    )

    said = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert "gave no verdict on 1 of 1 note(s)" in said
    assert "llm.request_timeout_seconds" in said
    assert len(list((vault / "01-Fragments").rglob("*.md"))) == 1


def test_classify_fails_the_same_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek classify`` ends 1 too, so a script stops there."""
    vault, source = _vault_with_a_note(tmp_path)
    args = [
        "--type",
        "markdown",
        "--input",
        str(source),
        "--vault",
        str(vault),
        "--yes",
    ]
    assert CliRunner().invoke(app, ["ingest", *args]).exit_code == 0
    _time_out(monkeypatch)

    result = CliRunner().invoke(app, ["classify", "--vault", str(vault)])

    assert result.exit_code == 1, result.output
    said = " ".join(result.output.split())
    assert "gave no verdict on 1 of 1 note(s)" in said
    assert "llm.request_timeout_seconds" in said


def test_a_command_says_in_one_line_that_no_answer_came(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``creek draft`` printed a screen of code around it (#2565)."""

    def no_answer(*_: object) -> None:
        raise httpx.ReadTimeout("mistral gave no answer in 600 seconds.")

    monkeypatch.setattr("creek.cli._resolve_vault", no_answer)

    result = CliRunner().invoke(app, ["draft"])

    assert result.exit_code == 1
    assert result.output == "mistral gave no answer in 600 seconds.\n"
