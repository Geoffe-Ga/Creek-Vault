"""``bench letters``: the letter before #2530 and the letter now, side by side (#2532).

Tests can show what a letter was asked for. Whether it is a good letter is for a
person to say, so this writes both versions for the same invented pages
(:mod:`creek_mcp.bench.letter_cases`) under the questions a reader would ask. It
gives no score.

By default it writes the two prompts, exactly as a vault would send them, and
asks no model. ``--mode live`` writes the letters themselves instead: two calls
for each page, to a provider and a key named on the command line, on the terms
``bench eval`` keeps (:mod:`creek_mcp.bench.eval.command`).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Final

from creek.care.guardrail import CARE_POLICY
from creek.classify.llm.providers import build_provider
from creek.config import LLMConfig
from creek_mcp.bench.eval.candidates import CandidateSource, routed_source
from creek_mcp.bench.eval.command import (
    LIVE_PROVIDERS,
    refuse_unused,
    require_credentials,
)
from creek_mcp.bench.letter_cases import LETTER_CASES, LetterCase
from creek_mcp.tools.letter import LETTER_MAX_OUTPUT_TOKENS
from creek_mcp.tools.letter_prompt import LetterSource, build_letter_prompt

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Mapping

    from creek.classify.llm.base import LLMProvider

READER_QUESTIONS: Final[tuple[str, ...]] = (
    "Which one tells the writer something they had not seen in their own page?",
    "Which one could only have been written about this page?",
    "Does it speak of the place as a part of them, and never as who they are?",
    "When it brings back the past, does it tell only what the past note tells?",
    "Is the last line a step, a question or an image, or is it a pat on the head?",
    "Which one sounds like the person who wrote the page?",
)
"""What to ask of each pair. Answered by a person."""

_LIVE_FLAGS: Final[tuple[tuple[str, str], ...]] = (
    ("model", "--model"),
    ("provider", "--provider"),
    ("api_base", "--api-base"),
    ("api_key_env", "--api-key-env"),
)

_NO_MODEL: Final[str] = "--model is required with --mode live"

_BEFORE: Final[str] = (
    "You are writing a short, warm letter to the person whose journal this is, in "
    "their own Higher Self's voice, expanding on a margin note left on their entry: "
    "their words and wisdom handed back, never advice or a plan. Stay grounded in "
    "the passage the note anchors to and in the entry around it; speak in second "
    "person, plainly, like a smart friend. If a stage or phase of the wavelength "
    "fits, name it as a capacity or a season, never as who they are and never as "
    "above or below another. Be honest about what is hard; promise no arrival and "
    "no permanence. Leave them free to take or leave what you notice. Never refer "
    "to yourself as an AI. Return only the letter's text: no title, preamble, or "
    "Markdown fence."
)
"""What every letter was asked for until #2530, kept word for word to compare with."""


def prompt_before(source: LetterSource) -> str:
    """Return the prompt this page's letter was written from until #2530."""
    return (
        f"{CARE_POLICY}\n\n{_BEFORE}\n\n"
        f"Margin note kind: {source.kind}\n"
        f"<note>\n{source.note}\n</note>\n\n"
        f"The passage it anchors to:\n<passage>\n{source.anchor_text}\n</passage>\n\n"
        f"The full entry for context:\n<entry>\n{source.content}\n</entry>"
    )


def add_letters_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``letters`` subcommand's flags on *parser*."""
    parser.add_argument("--mode", choices=("prompts", "live"), default="prompts")
    parser.add_argument("--model", default=None)
    parser.add_argument("--provider", choices=LIVE_PROVIDERS, default=None)
    parser.add_argument("--api-base", default=None)
    parser.add_argument(
        "--api-key-env", default=None, help="NAME of the variable holding the key"
    )
    parser.add_argument("--out", type=Path, required=True)


def run_letters_command(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str] | None = None,
    provider_factory: Callable[[LLMConfig], LLMProvider] = build_provider,
) -> str:
    """Run ``bench letters`` from parsed flags and write the file to ``--out``.

    Args:
        args: Flags registered by :func:`add_letters_arguments`.
        environ: Where the named key is looked for; the process's own by default.
        provider_factory: Builds the provider; injected so tests never dial.

    Returns:
        The one-line summary the CLI prints.
    """
    source = _live_source(args, environ, provider_factory)
    args.out.write_text(render_letters(source), encoding="utf-8")
    return f"mode={args.mode} pages={len(LETTER_CASES)} report={args.out}"


def _live_source(
    args: argparse.Namespace,
    environ: Mapping[str, str] | None,
    provider_factory: Callable[[LLMConfig], LLMProvider],
) -> CandidateSource | None:
    """Return the model to ask, or ``None`` when only the prompts are wanted.

    Raises:
        ValueError: When a live-only flag is given without ``--mode live``, or a
            live run names no model, provider or key.
    """
    if args.mode != "live":
        refuse_unused(args, _LIVE_FLAGS, "--mode live")
        return None
    if args.model is None:
        raise ValueError(_NO_MODEL)
    provider, key_env = require_credentials(
        args.provider,
        args.api_key_env,
        ("--provider", "--api-key-env"),
        os.environ if environ is None else environ,
    )
    config = LLMConfig(
        provider=provider,
        model=args.model,
        api_base=args.api_base,
        api_key_env=key_env,
    )
    return routed_source(
        config, max_tokens=LETTER_MAX_OUTPUT_TOKENS, provider_factory=provider_factory
    )


def render_letters(source: CandidateSource | None = None) -> str:
    """Return the Markdown file: the questions, then every page with both versions.

    Args:
        source: The model that writes the letters, or ``None`` to show the
            prompts it would be sent.
    """
    questions = "\n".join(f"- {question}" for question in READER_QUESTIONS)
    pages = "\n\n".join(_render_case(case, source) for case in LETTER_CASES)
    return (
        "# Letters, before and now\n\n"
        "Every page here is invented.\n\n"
        f"## What to ask of each pair\n\n{questions}\n\n{pages}\n"
    )


def _render_case(case: LetterCase, source: CandidateSource | None) -> str:
    """Render one page, why it is here, and its two versions."""
    before = _shown(prompt_before(case.source), source)
    now = _shown(build_letter_prompt(case.source, case.beside), source)
    return (
        f"## {case.name}\n\n{case.why}\n\n"
        f"### The page\n\n{_fenced(case.source.content)}\n\n"
        f"### Before\n\n{before}\n\n### Now\n\n{now}"
    )


def _shown(prompt: str, source: CandidateSource | None) -> str:
    """Return the prompt itself, or the letter a model writes from it."""
    return _fenced(prompt) if source is None else source.generate(prompt).strip()


def _fenced(text: str) -> str:
    """Return *text* as a plain block, so nothing in it renders."""
    return f"````text\n{text}\n````"
