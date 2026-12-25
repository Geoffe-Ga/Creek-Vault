"""A local model is given room for the whole prompt (#2413)."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from creek.classify.llm import providers
from creek.classify.llm.local_boundary import LOOPBACK_ONLY_ENV
from creek.classify.llm.providers import OllamaProvider
from creek.config import LLMConfig


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Ollama's transport on a person's own computer, answering anything."""
    monkeypatch.delenv(LOOPBACK_ONLY_ENV, raising=False)
    post = MagicMock()
    post.return_value.json.return_value = {"response": "ok"}
    monkeypatch.setattr(providers, "ollama_post", post)
    return post


def _options(sent: MagicMock) -> object:
    """The options the last request carried, or ``None``."""
    return sent.call_args.kwargs["payload"].get("options")


@pytest.mark.parametrize(
    ("prompt", "max_tokens", "expected"),
    [
        ("a short note", None, {"num_ctx": 8_192}),
        # The longest classification prompt: the instructions and 8,000 characters.
        ("x" * 18_000, None, {"num_ctx": 8_192}),
        ("x" * 3 * 7_168, None, {"num_ctx": 8_192}),
        ("x" * 3 * 7_169, None, {"num_ctx": 16_384}),
        ("x" * 3 * 7_168, 2_048, {"num_ctx": 16_384, "num_predict": 2_048}),
        ("川" * 12_000, None, {"num_ctx": 16_384}),
    ],
)
def test_a_prompt_is_given_the_room_it_needs(
    sent: MagicMock,
    prompt: str,
    max_tokens: int | None,
    expected: dict[str, int],
) -> None:
    """The size covers the prompt and its answer, whatever the alphabet."""
    OllamaProvider(LLMConfig()).complete(prompt, max_tokens=max_tokens)

    assert _options(sent) == expected


def test_a_prompt_past_the_largest_size_is_said_to_be_cut(
    sent: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """The one case that can still lose words is no longer silent."""
    with caplog.at_level(logging.WARNING, logger=providers.__name__):
        OllamaProvider(LLMConfig()).complete("x" * 200_000)

    assert _options(sent) == {"num_ctx": 32_768}
    assert "llm.context_tokens" in caplog.text


def test_the_owner_can_set_the_size(sent: MagicMock) -> None:
    """A number in the settings is sent as it is, in a managed vault too."""
    OllamaProvider(LLMConfig(context_tokens=2_048)).complete("x" * 200_000)

    assert _options(sent) == {"num_ctx": 2_048}


def test_a_managed_vault_keeps_its_own_size(
    sent: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its container's memory was sized for the setting it already has."""
    monkeypatch.setenv(LOOPBACK_ONLY_ENV, "1")

    OllamaProvider(LLMConfig()).complete("x" * 200_000)

    assert _options(sent) is None


def test_a_size_must_be_positive() -> None:
    """Zero tokens is refused when the settings load."""
    with pytest.raises(ValueError, match="context_tokens"):
        LLMConfig(context_tokens=0)
