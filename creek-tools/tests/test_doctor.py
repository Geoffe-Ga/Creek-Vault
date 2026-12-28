"""``creek doctor`` tells a person whether Creek works here, and what to do.

The assistant check is run for real once, against the real server started from
another directory; everything else that would depend on this machine (a local
Ollama, a cloud key) is pinned by the vault's own settings file or a transport
double, so the answers are the same on every computer.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from creek import __version__, doctor
from creek.classify.llm.answer_schema import CLASSIFICATION_SCHEMA
from creek.cli import app
from creek.scaffold import scaffold_vault
from creek_mcp.audit import MCP_AUDIT_RELPATH

runner = CliRunner()

_CONFIG = "00-Creek-Meta/creek_config.yaml"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a vault as ``creek init`` makes it."""
    root = tmp_path / "vault"
    scaffold_vault(root)
    if not (root / _CONFIG).exists():
        result = runner.invoke(app, ["init", "--vault", str(root)])
        assert result.exit_code == 0, result.output
    return root


def _set_llm(vault: Path, **values: str) -> None:
    """Change the vault's default model settings."""
    path = vault / _CONFIG
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    config["llm"] = values
    path.write_text(yaml.safe_dump(config), encoding="utf-8")


def _ollama_holds(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Make the local Ollama answer with an inventory of *names*."""
    body = {"models": [{"name": name, "digest": "a" * 64} for name in names]}

    def answer(*_args: object, **_kwargs: object) -> httpx.Response:
        return httpx.Response(200, json=body)

    monkeypatch.setattr("creek.classify.llm.local_boundary.ollama_get", answer)
    _ollama_answers(monkeypatch, httpx.Response(200, json={"response": "{"}))


def _ollama_answers(
    monkeypatch: pytest.MonkeyPatch, answer: httpx.Response | httpx.HTTPError
) -> list[dict[str, Any]]:
    """Make the model answer with *answer*, and return the questions it gets."""
    asked: list[dict[str, Any]] = []

    def post(_config: object, _path: str, **kwargs: Any) -> httpx.Response:
        asked.append(kwargs["payload"])
        if isinstance(answer, httpx.HTTPError):
            raise answer
        answer.request = httpx.Request("POST", "http://localhost:11434")
        return answer

    monkeypatch.setattr("creek.classify.llm.providers.ollama_post", post)
    return asked


def _assistant_answers(monkeypatch: pytest.MonkeyPatch, *, available: bool) -> None:
    """Stand in for the server's handshake."""

    async def handshake(_vault: Path) -> dict[str, Any]:
        return {"available": available}

    monkeypatch.setattr(doctor, "_handshake", handshake)


def _by_name(vault: Path | None) -> dict[str, doctor.Check]:
    """Run the checks and key them by name."""
    return {check.name: check for check in doctor.run_checks(vault)}


def test_without_a_vault_only_the_install_is_checked() -> None:
    """The installer runs this before any vault exists, so it must pass."""
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert f"ok  Creek: {__version__} on Python" in result.output
    assert "Vault" not in result.output


def test_a_working_setup_passes(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Everything in place is all ``ok`` and exit code zero."""
    _ollama_holds(monkeypatch, "mistral:latest")
    _assistant_answers(monkeypatch, available=True)
    result = runner.invoke(app, ["doctor", "--vault", str(vault)])
    assert result.exit_code == 0, result.output
    assert "ok  AI model: mistral, on this computer" in result.output
    assert "NO " not in result.output
    assert "To fix" not in result.output


def test_a_problem_prints_its_fix_and_fails(tmp_path: Path) -> None:
    """A missing vault is named once, with the command that makes it."""
    missing = tmp_path / "nowhere"
    result = runner.invoke(app, ["doctor", "--vault", str(missing)])
    assert result.exit_code == 1
    assert f"NO  Vault: no Creek vault at {missing}" in result.output
    assert f'     To fix: creek init --vault "{missing}"' in result.output
    assert "AI model" not in result.output


def test_a_vault_without_settings_is_reported(vault: Path) -> None:
    """A vault whose settings file is gone is not called healthy."""
    (vault / _CONFIG).unlink()
    check = _by_name(vault)["Vault"]
    assert not check.ok
    assert "no settings file" in check.detail


def test_a_vault_creek_may_not_write_to_is_reported(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-only vault fails here rather than at the first save."""
    monkeypatch.setattr(doctor.os, "access", lambda *_args: False)
    check = _by_name(vault)["Vault"]
    assert not check.ok
    assert "may not write" in check.detail


def test_settings_that_do_not_load_are_reported(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken settings file is a line in the report, not a traceback."""
    _assistant_answers(monkeypatch, available=True)
    (vault / _CONFIG).write_text("no_such_key: 1\n", encoding="utf-8")
    checks = _by_name(vault)
    assert not checks["Settings"].ok
    assert "AI model" not in checks


def test_ollama_not_running_is_reported(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commonest first-day problem names Ollama and where to get it."""
    _assistant_answers(monkeypatch, available=True)
    _set_llm(vault, provider="ollama", ollama_url="http://127.0.0.1:9")
    check = _by_name(vault)["AI model"]
    assert not check.ok
    assert check.detail == "Ollama does not answer"
    assert "https://ollama.com" in check.fix


def test_a_model_that_was_never_pulled_is_reported(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ollama running without the model is a different fix from not running."""
    _assistant_answers(monkeypatch, available=True)
    _ollama_holds(monkeypatch, "another:latest")
    check = _by_name(vault)["AI model"]
    assert not check.ok
    assert check.fix == "ollama pull mistral"


def test_the_model_is_asked_one_question_in_the_shape_sorting_uses(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One call however many settings name the model, and no note in it (#2541)."""
    _assistant_answers(monkeypatch, available=True)
    _ollama_holds(monkeypatch, "mistral:latest")
    asked = _ollama_answers(monkeypatch, httpx.Response(200, json={"response": "{"}))
    assert _by_name(vault)["AI model"].ok
    [question] = asked
    assert question["format"] == CLASSIFICATION_SCHEMA
    assert question["prompt"] == "Is it raining?"
    assert question["options"]["num_predict"] == 1


@pytest.mark.parametrize(
    ("pages", "note"),
    [
        (16 * 2**18, "It has 16 GB of memory"),
        (32 * 2**18, ""),
        (ValueError("unrecognized configuration name"), ""),
    ],
)
def test_a_small_computer_is_shown_where_to_read_before_a_long_sort(
    vault: Path, monkeypatch: pytest.MonkeyPatch, pages: int | ValueError, note: str
) -> None:
    """Ollama's saved prompts filled a Mac with 16 GB, and nothing failed (#2571)."""

    def sysconf(name: str) -> int:
        if isinstance(pages, ValueError):
            raise pages
        return 4096 if name == "SC_PAGE_SIZE" else pages

    _assistant_answers(monkeypatch, available=True)
    _ollama_holds(monkeypatch, "mistral:latest")
    monkeypatch.setattr(doctor.os, "sysconf", sysconf)
    checks = _by_name(vault)
    check = checks["AI model"]

    assert check.ok
    assert note in check.detail
    assert ("GB of memory" in checks["Creek"].detail) is isinstance(pages, int)
    assert (doctor.SAVED_PROMPTS_HEADING in check.detail) is bool(note)


def test_the_guide_has_the_heading_the_doctor_names() -> None:
    """A pointer to the paragraph above it would leave out the remedy."""
    guide = Path(__file__).parents[1] / "docs" / "getting-started.md"
    [_, after] = guide.read_text(encoding="utf-8").split(
        f"**{doctor.SAVED_PROMPTS_HEADING}.**"
    )

    assert "LLAMA_ARG_CACHE_RAM" in after.split("\n## ", 1)[0]


@pytest.mark.parametrize(
    ("answer", "detail", "fix"),
    [
        (
            httpx.Response(400, json={"error": "failed to parse grammar"}),
            "Ollama refused mistral a question like the ones that sort your notes "
            "(HTTP 400)",
            "Update Ollama",
        ),
        (
            httpx.ReadTimeout("slow"),
            "mistral did not answer in 180 seconds",
            "smaller model",
        ),
        (
            httpx.RemoteProtocolError("gone"),
            "Ollama stopped while mistral was answering",
            "smaller model",
        ),
    ],
)
def test_a_model_that_is_there_but_does_not_answer_is_reported(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: httpx.Response | httpx.HTTPError,
    detail: str,
    fix: str,
) -> None:
    """Every check passed while every note failed to sort (#2539)."""
    _assistant_answers(monkeypatch, available=True)
    _ollama_holds(monkeypatch, "mistral:latest")
    _ollama_answers(monkeypatch, answer)
    check = _by_name(vault)["AI model"]
    assert not check.ok
    assert check.detail == detail
    assert fix in check.fix


def test_a_cloud_provider_is_judged_by_its_settings(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing key fails; a key and consent pass, with no call made."""
    _assistant_answers(monkeypatch, available=True)
    _set_llm(vault, provider="anthropic")
    for name in (
        "ANTHROPIC_API_KEY",
        "CREEK_CLOUD_CONSENT",
        "CREEK_ANTHROPIC_CONSENT",
    ):
        monkeypatch.delenv(name, raising=False)
    check = _by_name(vault)["AI model"]
    assert not check.ok
    assert "ANTHROPIC_API_KEY" in check.fix

    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("CREEK_CLOUD_CONSENT", "1")
    check = _by_name(vault)["AI model"]
    assert check.ok
    assert check.detail.endswith("from Anthropic")
    assert "not-a-real-key" not in repr(check)


def test_missing_linking_parts_are_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """An install without the embeddings stack says which parts are missing."""
    monkeypatch.setattr(doctor, "find_spec", lambda _name: None)
    check = _by_name(None)["Linking notes"]
    assert not check.ok
    assert "sentence_transformers" in check.detail


def test_the_real_server_finds_the_vault_from_another_directory(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wire an assistant uses, end to end, with a space in the path.

    ``creek init`` writes ``vault_path: .``, so a server that ignored
    ``--vault`` would look in the directory it was started from and answer
    ``available: false``. The audit line proves which vault answered.
    """
    monkeypatch.chdir(tmp_path)
    spaced = vault.rename(tmp_path / "My Vault")
    check = doctor._check_assistant(spaced)
    assert check.ok, check
    entry = json.loads(
        (spaced / MCP_AUDIT_RELPATH).read_text(encoding="utf-8").splitlines()[-1]
    )
    assert entry["tool"] == "creek.handshake"
    assert entry["consumer"] == "creek-doctor"


def test_a_server_that_does_not_find_the_vault_is_reported(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that starts and serves nothing is a failure, not a pass."""
    _assistant_answers(monkeypatch, available=False)
    check = doctor._check_assistant(vault)
    assert not check.ok
    assert "did not find the vault" in check.detail


def test_a_server_that_does_not_start_is_reported(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that dies at start-up is a line with a command to run."""
    monkeypatch.setattr(doctor.sys, "executable", os.devnull)
    check = doctor._check_assistant(vault)
    assert not check.ok
    assert f'creek-tools-mcp --vault "{vault}"' in check.fix
