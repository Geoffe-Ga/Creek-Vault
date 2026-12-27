"""``bench letters``: both versions of a letter, for the same invented pages (#2532).

Hermetic by assertion: sockets and the provider factory are poisoned, and a live
run is driven only through an injected provider.
"""

from __future__ import annotations

import argparse
import socket
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek.classify.llm.completion import Completion
from creek_mcp.bench import cli, letters
from creek_mcp.bench.letter_cases import LETTER_CASES
from creek_mcp.bench.letters import (
    READER_QUESTIONS,
    add_letters_arguments,
    prompt_before,
    render_letters,
    run_letters_command,
)
from creek_mcp.tools.letter import LETTER_MAX_OUTPUT_TOKENS
from creek_mcp.tools.letter_prompt import CAREFUL_LETTER, build_letter_prompt

if TYPE_CHECKING:
    from pathlib import Path

    from creek.config import LLMConfig

_KEY_ENV: Final[str] = "CREEK_BENCH_LETTERS_TEST_KEY_2532"
_LIVE: Final[tuple[str, ...]] = (
    "--mode=live",
    "--provider=openai",
    "--model=some-model",
    f"--api-key-env={_KEY_ENV}",
)


@pytest.fixture(autouse=True)
def _sealed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if anything opens a socket or builds a real provider."""

    def _refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the letters bench reached for the network")

    monkeypatch.setattr(socket.socket, "connect", _refuse)
    monkeypatch.setattr(letters, "build_provider", _refuse)
    monkeypatch.delenv(_KEY_ENV, raising=False)


def _args(out: Path, *flags: str) -> argparse.Namespace:
    """Parse one command line."""
    parser = argparse.ArgumentParser()
    add_letters_arguments(parser)
    return parser.parse_args([*flags, f"--out={out}"])


def test_the_file_shows_every_page_with_both_prompts(tmp_path: Path) -> None:
    """Exactly what a vault would send, then and now, under the questions."""
    out = tmp_path / "letters.md"

    assert cli.main(["letters", "--out", str(out)]) == cli.EXIT_OK

    written = out.read_text(encoding="utf-8")
    for question in READER_QUESTIONS:
        assert question in written
    for case in LETTER_CASES:
        assert f"## {case.name}\n\n{case.why}" in written
        assert prompt_before(case.source) in written
        assert build_letter_prompt(case.source, case.beside) in written


def test_the_pages_cover_what_a_letter_can_get_wrong() -> None:
    """Both doses, several Frequencies, no place at all, and one page for care."""
    placed = [case.beside.position for case in LETTER_CASES]
    careful = [case for case in LETTER_CASES if case.source.careful]

    assert {"medicine", "toxic", "unclassified"} == {one.dosage for one in placed}
    assert len({one.frequency for one in placed}) >= 5
    assert any(case.beside.past for case in LETTER_CASES)
    assert any(case.beside.course for case in LETTER_CASES)
    assert len(careful) == 1
    assert CAREFUL_LETTER in build_letter_prompt(careful[0].source, careful[0].beside)
    assert len({case.name for case in LETTER_CASES}) == len(LETTER_CASES)


class _Provider:
    """Answers every prompt with a numbered letter."""

    available = True

    def __init__(self) -> None:
        """Start with nothing asked."""
        self.asked: list[tuple[str, int]] = []

    def complete(self, prompt: str, *, max_tokens: int, **_more: Any) -> Completion:
        """Record *prompt* and answer it."""
        self.asked.append((prompt, max_tokens))
        return Completion(text=f" zz-letter-{len(self.asked)} ")


def test_a_live_run_writes_the_letters_themselves(tmp_path: Path) -> None:
    """Two calls for each page, each under a letter's own output limit."""
    provider = _Provider()
    configs: list[LLMConfig] = []

    def _build(config: LLMConfig) -> Any:
        configs.append(config)
        return provider

    out = tmp_path / "letters.md"
    line = run_letters_command(
        _args(out, *_LIVE), environ={_KEY_ENV: "k"}, provider_factory=_build
    )

    assert line == f"mode=live pages={len(LETTER_CASES)} report={out}"
    assert [prompt for prompt, _limit in provider.asked] == [
        prompt
        for case in LETTER_CASES
        for prompt in (
            prompt_before(case.source),
            build_letter_prompt(case.source, case.beside),
        )
    ]
    assert {limit for _prompt, limit in provider.asked} == {LETTER_MAX_OUTPUT_TOKENS}
    assert [config.model for config in configs] == ["some-model"]
    assert f"### Now\n\nzz-letter-{len(provider.asked)}" in out.read_text("utf-8")


@pytest.mark.parametrize(
    ("flags", "named"),
    [
        (("--model=m",), "--model"),
        (("--provider=openai",), "--provider"),
        ((f"--api-key-env={_KEY_ENV}",), "--api-key-env"),
        (("--mode=live",), "--model"),
        (("--mode=live", "--model=m"), "--provider"),
        (("--mode=live", "--model=m", "--provider=openai"), "--api-key-env"),
        (_LIVE, "--api-key-env"),
    ],
)
def test_a_flag_that_would_mislead_or_is_missing_is_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    named: str,
) -> None:
    """Before anything is asked or written; the message names the flag."""
    out = tmp_path / "letters.md"

    assert cli.main(["letters", *flags, "--out", str(out)]) == cli.EXIT_REFUSED

    assert named in capsys.readouterr().err
    assert not out.exists()


def test_the_prompts_need_no_model() -> None:
    """Rendering twice gives the same file."""
    assert render_letters() == render_letters()
