"""Tests for ``creek.generate.compost_verifier`` (FEAT-018 stage 2).

Covers what the model is asked, how its answer is read, and that an answer
which can't be read is no verdict at all (#2479). :class:`LLMCompostVerifier` is
**provider-neutral** (#667): it drives any
:class:`creek.classify.llm.base.LLMProvider`. The provider is stubbed with a minimal
fake that conforms to the protocol, keeping the unit test free of network and env-var
prerequisites. The ``_build_compost_verifier`` CLI builder is exercised for its
available / unavailable degradation paths.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import httpx
import pytest

from creek.classify.llm.completion import Completion
from creek.cli import _build_compost_verifier
from creek.config import CreekConfig
from creek.generate.compost_verifier import (
    CompostNotJudgedError,
    CompostVerdict,
    CompostVerifierResult,
    LLMCompostVerifier,
)
from creek.generate.liminal_judge import MAX_EXCERPT_CHARS, MAX_REASON_CHARS

if TYPE_CHECKING:
    from creek.classify.llm.base import LLMProvider
    from creek.classify.structured import JSONSchema


def _answer(
    *,
    plan: str = "a zine",
    happened: str = "They let the zine go.",
    finished: str = "no",
    going_back: str = "no",
    dropped: str = "yes",
) -> str:
    """Return a whole answer in the shape the prompt asks for: a plan given up."""
    return json.dumps(
        {
            "plan": plan,
            "happened": happened,
            "finished": finished,
            "going_back": going_back,
            "dropped": dropped,
        }
    )


_DEFAULT_RESPONSE = _answer()


class _FakeProvider:
    """A minimal :class:`LLMProvider` conformer — no network, no env vars."""

    is_cloud = False

    def __init__(
        self, response: str = _DEFAULT_RESPONSE, *, available: bool = True
    ) -> None:
        """Capture the canned completion text and the availability to report."""
        self._response = response
        self._available = available
        self.prompts: list[str] = []

    @property
    def model(self) -> str:
        """The resolved model identifier (constant for the fake)."""
        return "fake-model"

    @property
    def available(self) -> bool:
        """Whether the fake reports its prerequisites as met."""
        return self._available

    def complete(
        self, prompt: str, *, max_tokens: int | None = None, system: str | None = None
    ) -> Completion:
        """Record the prompt and return the canned completion."""
        _ = (max_tokens, system)
        self.prompts.append(prompt)
        return Completion(text=self._response)


def _as_provider(fake: _FakeProvider) -> LLMProvider:
    """Bind the fake to the protocol type (it conforms structurally)."""
    return fake


class _FailingProvider(_FakeProvider):
    """A provider whose every call times out."""

    def complete(
        self, prompt: str, *, max_tokens: int | None = None, system: str | None = None
    ) -> Completion:
        """Fail the way a slow local model does."""
        _ = (prompt, max_tokens, system)
        raise httpx.ReadTimeout("too slow")


class _ShapedProvider(_FakeProvider):
    """A provider that can be held to a JSON schema, and records it."""

    schema: JSONSchema | None = None

    def complete_json(
        self, prompt: str, *, schema: JSONSchema, max_tokens: int | None = None
    ) -> Completion:
        """Record the schema and answer."""
        self.schema = schema
        return self.complete(prompt, max_tokens=max_tokens)


def _verify(
    response: str, *, title: str = "Letting go", body: str = "It's over."
) -> CompostVerifierResult:
    """Return what the verifier makes of *response*."""
    verifier = LLMCompostVerifier(_as_provider(_FakeProvider(response)))
    return verifier.verify(title=title, body=body)


class TestLLMCompostVerifier:
    """End-to-end behaviour of the provider-neutral verifier."""

    @pytest.mark.parametrize(
        ("finished", "going_back", "dropped", "verdict"),
        [
            ("no", "no", "yes", CompostVerdict.YES),
            ("no", "not said", "yes", CompostVerdict.YES),
            ("no", "yes", "yes", CompostVerdict.AMBIGUOUS),
            ("yes", "no", "yes", CompostVerdict.AMBIGUOUS),
            ("yes", "yes", "yes", CompostVerdict.AMBIGUOUS),
            ("yes", "not said", "yes", CompostVerdict.AMBIGUOUS),
            ("no", "no", "no", CompostVerdict.AMBIGUOUS),
            ("no", "yes", "no", CompostVerdict.NO),
            ("no", "not said", "no", CompostVerdict.NO),
            ("yes", "no", "no", CompostVerdict.NO),
            ("yes", "yes", "no", CompostVerdict.NO),
            ("yes", "not said", "no", CompostVerdict.NO),
        ],
    )
    def test_the_verdict_follows_from_the_answers(
        self, finished: str, going_back: str, dropped: str, verdict: CompostVerdict
    ) -> None:
        """Answers that agree decide; answers that don't go to the writer."""
        answer = _answer(finished=finished, going_back=going_back, dropped=dropped)
        assert _verify(answer) == CompostVerifierResult(
            verdict=verdict, reasoning="They let the zine go."
        )

    @pytest.mark.parametrize("plan", ["none", "None.", "", " none "])
    def test_a_note_about_no_plan_gave_nothing_up(self, plan: str) -> None:
        """There is nothing to let go of, whatever else was answered."""
        assert _verify(_answer(plan=plan)).verdict == CompostVerdict.NO

    def test_an_answer_wrapped_in_prose_is_read(self) -> None:
        """A model that can't be held to a shape may talk around its answer."""
        assert _verify(f"Sure!\n```json\n{_answer()}\n```").verdict == "yes"

    @pytest.mark.parametrize(
        ("happened", "kept"),
        [
            ("They let the zine go.", "They let the zine go."),
            ("", "a zine"),
            ("Two\n  lines", "Two lines"),
            ("x" * 900, "x" * MAX_REASON_CHARS),
        ],
    )
    def test_the_reason_is_one_line_or_the_plan(self, happened: str, kept: str) -> None:
        """A note in the vault always says something of why it is there."""
        assert _verify(_answer(happened=happened)).reasoning == kept

    @pytest.mark.parametrize(
        "response",
        [
            "hello there friend",
            "",
            _answer()[:-20],
            _answer(finished="maybe"),
            _answer(going_back=""),
            '{"plan": "a zine", "happened": "They let it go."}',
            '{"plan": "a zine", "finished": ["no"], "going_back": "no"}',
        ],
    )
    def test_an_answer_that_cannot_be_read_is_no_verdict(self, response: str) -> None:
        """Every note is asked about, so a guess here would fill the vault."""
        with pytest.raises(CompostNotJudgedError):
            _verify(response)

    def test_a_failed_call_is_no_verdict(self) -> None:
        """The caller learns the kind of failure and nothing of the note."""
        verifier = LLMCompostVerifier(_as_provider(_FailingProvider()))
        with pytest.raises(CompostNotJudgedError, match="ReadTimeout"):
            verifier.verify(title="Letting go", body="It's over.")

    def test_the_prompt_carries_the_title_and_the_start_of_the_body(self) -> None:
        """A long document is cut, as in the other reports."""
        provider = _FakeProvider()
        LLMCompostVerifier(_as_provider(provider)).verify(
            title="My title", body="My  body\ntext. " + "z" * 9000
        )
        (sent,) = provider.prompts
        assert "Title: My title\nMy body text. zzz" in sent
        assert sent.count("z") < MAX_EXCERPT_CHARS + 20

    def test_an_empty_title_is_replaced(self) -> None:
        """An empty title is replaced with a placeholder so the prompt is valid."""
        provider = _FakeProvider()
        LLMCompostVerifier(_as_provider(provider)).verify(title=" ", body="body")
        assert "(untitled)" in provider.prompts[0]

    def test_a_model_that_can_be_held_to_a_shape_is(self) -> None:
        """The answers the schema allows are exactly the ones that can be read."""
        provider = _ShapedProvider()
        LLMCompostVerifier(_as_provider(provider)).verify(title="t", body="b")
        assert provider.schema is not None
        properties = provider.schema["properties"]
        assert isinstance(properties, dict)
        assert list(properties) == [
            "plan",
            "happened",
            "finished",
            "going_back",
            "dropped",
        ]
        assert properties["happened"]["maxLength"] == MAX_REASON_CHARS
        assert properties["finished"]["enum"] == ["yes", "no"]
        assert properties["going_back"]["enum"] == ["yes", "no", "not said"]
        assert properties["dropped"]["enum"] == ["yes", "no"]


class TestBuildCompostVerifier:
    """``_build_compost_verifier`` is provider-neutral and degrades gracefully."""

    def test_returns_verifier_when_provider_available(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An available (non-Anthropic) provider yields a working verifier."""
        fake = _FakeProvider(_answer(dropped="no", finished="yes"))
        monkeypatch.setattr("creek.classify.llm.build_provider", lambda _c: fake)

        verifier = _build_compost_verifier(CreekConfig())

        assert isinstance(verifier, LLMCompostVerifier)
        # Drives the configured provider through the neutral ``complete`` path.
        assert verifier.verify(title="t", body="b").verdict == CompostVerdict.NO
        assert fake.prompts

    def test_none_when_build_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A cloud provider that raises (no key) degrades to embedding-only."""

        def _raise(_c: object) -> _FakeProvider:
            msg = "ANTHROPIC_API_KEY not set"
            raise RuntimeError(msg)

        monkeypatch.setattr("creek.classify.llm.build_provider", _raise)
        assert _build_compost_verifier(CreekConfig()) is None

    def test_none_when_provider_unavailable(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A local provider that is unreachable or model-less gives an honest hint."""
        fake = _FakeProvider(available=False)
        monkeypatch.setattr("creek.classify.llm.build_provider", lambda _c: fake)
        assert _build_compost_verifier(CreekConfig()) is None
        output = capsys.readouterr().out
        assert "local host unreachable" in output
        assert "configured model not installed" in output

    @patch("creek.classify.llm.providers.httpx.Client")
    def test_none_when_ollama_lacks_the_configured_model(
        self, mock_client_cls: MagicMock
    ) -> None:
        """A partial Ollama install keeps calibration embedding-only."""
        response = MagicMock(status_code=200)
        response.json.return_value = {"models": [{"name": "qwen3:8b"}]}
        http = MagicMock()
        http.get.return_value = response
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=http)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        assert _build_compost_verifier(CreekConfig()) is None
        http.post.assert_not_called()
