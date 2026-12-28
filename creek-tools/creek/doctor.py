"""Check that an installed Creek works, and say what to do when it doesn't.

``creek doctor`` is the last step of an install and the first step of a support
request. Each check answers one plain question about this computer, and a
failed one carries the next thing to do.

It reads settings and asks local programs whether they answer. It sends no
note anywhere: a local model is asked one made-up question in the shape sorting
uses, and a cloud provider is judged by its settings without a call. The
assistant check starts the real ``creek-tools-mcp`` the way Claude Desktop does,
from a directory that is not the vault, and that server records the one
handshake in the vault's audit log like any other call.
"""

from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import anyio
import httpx

from creek import __version__
from creek.config import CONFIG_LOAD_FAILURES, load_vault_config

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from creek.config import LLMConfig

_VAULT_MARKER: Final = "00-Creek-Meta"
"""The directory ``creek init`` creates, whose presence means "a vault"."""

_CONFIG_RELPATH: Final = Path(_VAULT_MARKER) / "creek_config.yaml"

_EMBEDDING_MODULES: Final[tuple[str, ...]] = (
    "sentence_transformers",
    "numpy",
    "pyarrow",
)
"""What ``creek link`` needs to compare notes on this computer."""

_OLLAMA_TIMEOUT: Final = 5.0
_ANSWER_TIMEOUT: Final = 180.0
"""How long a model may take to load and say one word."""

_SMALL_MEMORY_GIB: Final = 24
"""Below this, Ollama's saved prompts and a model may not fit side by side."""

SAVED_PROMPTS_HEADING: Final = "Turn off Ollama's saved prompts on a small computer"
"""The heading in ``docs/getting-started.md`` that says how."""

_SERVER_TIMEOUT: Final = 60.0
_CONSUMER: Final = "creek-doctor"


@dataclass(frozen=True)
class Check:
    """The answer to one question about this install.

    Attributes:
        name: What was checked, in a word or two.
        ok: Whether it works.
        detail: What was found, in one line.
        fix: The next thing to do. Empty exactly when *ok*.
    """

    name: str
    ok: bool
    detail: str
    fix: str = ""


def _check_install() -> Check:
    """Report what a support request needs first: the version and the memory."""
    size = _memory_gib()
    memory = "" if size is None else f", {size} GB of memory"
    return Check(
        "Creek",
        ok=True,
        detail=f"{__version__} on Python {platform.python_version()}{memory}",
    )


def _check_linking() -> Check:
    """Check that the parts ``creek link`` needs are installed."""
    missing = [name for name in _EMBEDDING_MODULES if find_spec(name) is None]
    if missing:
        return Check(
            "Linking notes",
            ok=False,
            detail=f"not installed: {', '.join(missing)}",
            fix="Run Creek's installer again; it adds these.",
        )
    return Check("Linking notes", ok=True, detail="installed")


def _check_vault(vault: Path) -> Check:
    """Check that *vault* is a scaffolded, writable vault."""
    scaffold = f'creek init --vault "{vault}"'
    if not (vault / _VAULT_MARKER).is_dir():
        return Check(
            "Vault", ok=False, detail=f"no Creek vault at {vault}", fix=scaffold
        )
    if not os.access(vault / _VAULT_MARKER, os.W_OK):
        return Check(
            "Vault",
            ok=False,
            detail=f"Creek may not write to {vault}",
            fix="Give your user write permission on that folder.",
        )
    if not (vault / _CONFIG_RELPATH).is_file():
        return Check(
            "Vault",
            ok=False,
            detail=f"no settings file at {vault / _CONFIG_RELPATH}",
            fix=scaffold,
        )
    return Check("Vault", ok=True, detail=str(vault))


def _check_ollama(config: LLMConfig) -> Check:
    """Check that the local model runner is up and holds the configured model."""
    from creek.classify.llm.local_boundary import NonLoopbackOllamaError, ollama_get
    from creek.classify.llm.providers import build_provider, ollama_model_digest

    model = build_provider(config).model
    try:
        inventory: object = ollama_get(
            config, "/api/tags", timeout=_OLLAMA_TIMEOUT
        ).json()
    except (httpx.HTTPError, NonLoopbackOllamaError, ValueError):
        return Check(
            "AI model",
            ok=False,
            detail="Ollama does not answer",
            fix=(
                "Install Ollama from https://ollama.com and open it. If it runs "
                "somewhere else, correct ollama_url in the vault's settings."
            ),
        )
    if ollama_model_digest(inventory, model) is None:
        return Check(
            "AI model",
            ok=False,
            detail=f"Ollama is running without the model {model}",
            fix=f"ollama pull {model}",
        )
    return _ask_ollama(config, model)


def _ask_ollama(config: LLMConfig, model: str) -> Check:
    """Check that the local model answers a question in the shape sorting uses.

    A model that is there can still refuse every note: Ollama 0.30.11 took one
    limit in that shape for too high (#2539). One word of an answer is enough
    to know, so the wait is mostly the model being loaded.
    """
    from creek.classify.llm.answer_schema import CLASSIFICATION_SCHEMA
    from creek.classify.llm.providers import build_provider
    from creek.classify.structured import complete_json

    wait = min(config.request_timeout_seconds or _ANSWER_TIMEOUT, _ANSWER_TIMEOUT)
    provider = build_provider(
        config.model_copy(update={"request_timeout_seconds": wait})
    )
    try:
        complete_json(
            provider, "Is it raining?", schema=CLASSIFICATION_SCHEMA, max_tokens=1
        )
    except httpx.TimeoutException:
        return Check(
            "AI model",
            ok=False,
            detail=f"{model} did not answer in {wait:g} seconds",
            fix="Close other programs to free memory, or use a smaller model.",
        )
    except httpx.HTTPStatusError as exc:
        return Check(
            "AI model",
            ok=False,
            detail=(
                f"Ollama refused {model} a question like the ones that sort your "
                f"notes (HTTP {exc.response.status_code})"
            ),
            fix="Update Ollama and Creek, or set another model in the settings.",
        )
    except (httpx.HTTPError, ValueError):
        return Check(
            "AI model",
            ok=False,
            detail=f"Ollama stopped while {model} was answering",
            fix="Open Ollama again. If it stops again, use a smaller model.",
        )
    return Check(
        "AI model", ok=True, detail=f"{model}, on this computer{_memory_note()}"
    )


def _memory_gib() -> int | None:
    """Return this computer's memory in GiB, or ``None`` where Python can't say."""
    try:
        size = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return None
    return round(size / 2**30)


def _memory_note() -> str:
    """Return where to read on when a long sort could fill this computer's memory.

    Ollama keeps up to 8 GB of old prompts beside the model, which filled a Mac
    with 16 GB (#2571). It doesn't say whether that is switched off, so this is
    a pointer and never a failure.
    """
    memory = _memory_gib()
    if memory is None or memory >= _SMALL_MEMORY_GIB:
        return ""
    return (
        f". It has {memory} GB of memory, so before a long sort read "
        f'"{SAVED_PROMPTS_HEADING}" in the getting started guide'
    )


def _check_provider(config: LLMConfig) -> Check:
    """Check a provider other than Ollama by its settings, without calling it."""
    from creek.classify.llm.providers import build_provider, provider_display_name

    name = provider_display_name(config.provider)
    try:
        provider = build_provider(config)
    except (RuntimeError, ValueError) as exc:
        return Check("AI model", ok=False, detail=f"{name} is not set up", fix=str(exc))
    return Check("AI model", ok=True, detail=f"{provider.model}, from {name}")


def _check_models(vault: Path) -> list[Check]:
    """Check the settings file, then each distinct model it names."""
    try:
        config = load_vault_config(vault)
    except CONFIG_LOAD_FAILURES as exc:
        return [
            Check(
                "Settings",
                ok=False,
                detail=f"Creek cannot read them ({type(exc).__name__})",
                fix=f"Correct {vault / _CONFIG_RELPATH}, or restore a copy.",
            )
        ]
    stages = {
        stage.model_dump_json(): stage for _, stage in config.llm.iter_stage_configs()
    }
    checks = [
        _check_ollama(stage) if stage.provider == "ollama" else _check_provider(stage)
        for stage in stages.values()
    ]
    return list(dict.fromkeys(checks))


async def _handshake(vault: Path) -> dict[str, Any]:
    """Start ``creek-tools-mcp`` for *vault* and return its handshake.

    Started from the system's temporary directory on purpose: an assistant
    starts the server from wherever it likes, so a server that only finds its
    vault from inside the vault has to fail here.

    Args:
        vault: The vault to serve.

    Returns:
        The decoded ``creek.handshake`` answer.
    """
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "creek_mcp.server", "--vault", str(vault)],
        cwd=tempfile.gettempdir(),
        env={"CREEK_MCP_CONSUMER": _CONSUMER},
    )
    with (
        Path(os.devnull).open("w", encoding="utf-8") as quiet,
        anyio.fail_after(_SERVER_TIMEOUT),
    ):
        async with (
            stdio_client(server, errlog=quiet) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            answer = await session.call_tool("creek.handshake", {})
    decoded: dict[str, Any] = json.loads(getattr(answer.content[0], "text", ""))
    return decoded


def _check_assistant(vault: Path) -> Check:
    """Check that an assistant can start Creek's server and reach this vault."""
    try:
        answer = anyio.run(_handshake, vault)
    except Exception as exc:
        # The server's whole start-up is under test, so any failure is an
        # answer rather than a crash: a missing module, a refused setting, a
        # timeout, or the SDK's own exception group around one of them.
        return Check(
            "Assistants",
            ok=False,
            detail=f"Creek's server did not start ({type(exc).__name__})",
            fix=f'Run creek-tools-mcp --vault "{vault}" to see why.',
        )
    if not answer.get("available"):
        return Check(
            "Assistants",
            ok=False,
            detail="Creek's server started but did not find the vault",
            fix=f'creek init --vault "{vault}"',
        )
    return Check(
        "Assistants",
        ok=True,
        detail="Creek's server starts and finds the vault",
    )


def run_checks(vault: Path | None) -> list[Check]:
    """Run every check that applies and return the answers in reading order.

    Without a vault, only the install itself is checked. A vault that is not
    there stops the checks that need one, so the first problem is the only one
    reported about it.

    Args:
        vault: The vault to check, or ``None``.

    Returns:
        The checks, in the order to read them.
    """
    checks = [_check_install(), _check_linking()]
    if vault is None:
        return checks
    root = vault.expanduser().resolve()
    found = _check_vault(root)
    checks.append(found)
    if found.ok:
        checks += [*_check_models(root), _check_assistant(root)]
    return checks


def print_checks(checks: Sequence[Check], write: Callable[[str], object]) -> None:
    """Write *checks* as plain lines, each failure followed by its fix.

    Args:
        checks: The answers to show.
        write: Where each line goes.
    """
    for check in checks:
        write(f"{'ok ' if check.ok else 'NO '} {check.name}: {check.detail}")
        if check.fix:
            write(f"     To fix: {check.fix}")
