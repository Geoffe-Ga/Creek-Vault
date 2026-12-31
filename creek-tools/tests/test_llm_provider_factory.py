"""Tests for the provider factory + OllamaProvider seam (#605).

Locks the refactor that collapsed the scattered ``provider == "anthropic"``
branching into one :func:`build_provider` registry and routed both consumers
(classifier + author desk) through the :class:`LLMProvider` Protocol. Covers:

- :func:`build_provider` returns the right class per provider string and
  raises a clear ``ValueError`` for an unknown provider;
- :class:`OllamaProvider` implements the protocol (``model`` / ``available`` /
  ``complete`` / ``is_cloud``) and wraps the existing Ollama HTTP helpers;
- :func:`provider_is_cloud` reports cloud egress *without* instantiating
  (so the classifier can warn at construction even with no API key set);
- the Anthropic path keeps ``is_cloud=True``.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from creek.classify.llm import providers as providers_module
from creek.classify.llm.base import LLMProvider
from creek.classify.llm.completion import Completion
from creek.classify.llm.orchestrator import LLMClassifier
from creek.classify.llm.providers import (
    DEFAULT_MODELS,
    AnthropicProvider,
    GeminiProvider,
    OllamaProvider,
    OpenAIProvider,
    build_provider,
    known_providers,
    provider_egresses,
    provider_is_cloud,
    stage_egresses,
)
from creek.config import LLMConfig
from creek.models import Fragment, FragmentSource, SourcePlatform


@pytest.fixture
def anthropic_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the API key and consent so an ``AnthropicProvider`` constructs."""
    monkeypatch.setenv(AnthropicProvider.API_KEY_ENV, "sk-test-not-real")
    monkeypatch.setenv(AnthropicProvider.CONSENT_ENV, "1")


def test_build_provider_returns_ollama_by_default() -> None:
    """The default ``ollama`` provider builds an ``OllamaProvider``."""
    provider = build_provider(LLMConfig())
    assert isinstance(provider, OllamaProvider)
    assert isinstance(provider, LLMProvider)


def test_build_provider_returns_anthropic(anthropic_env: None) -> None:
    """``provider="anthropic"`` builds an ``AnthropicProvider``."""
    provider = build_provider(LLMConfig(provider="anthropic"))
    assert isinstance(provider, AnthropicProvider)
    assert isinstance(provider, LLMProvider)


def test_build_provider_unknown_raises_valueerror() -> None:
    """``build_provider`` guards unknown providers (defense-in-depth, #620).

    ``LLMConfig`` now validates at construction, so bypass it with
    ``model_construct`` to exercise the factory's own guard directly.
    """
    bad = LLMConfig.model_construct(provider="frobnicate")
    with pytest.raises(ValueError, match="unknown LLM provider 'frobnicate'"):
        build_provider(bad)


def test_build_provider_valueerror_lists_known_providers() -> None:
    """The error names the supported providers so the operator can self-serve."""
    bad = LLMConfig.model_construct(provider="nope")
    with pytest.raises(ValueError, match=r"anthropic.*ollama|ollama.*anthropic"):
        build_provider(bad)


def test_llmconfig_rejects_unknown_provider_at_construction() -> None:
    """A typo'd provider fails fast at config-load, not at first classify call."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="unknown LLM provider 'anthropics'"):
        LLMConfig(provider="anthropics")


def test_llmconfig_accepts_every_registered_provider() -> None:
    """Every registered provider name is a valid ``LLMConfig.provider``."""
    for name in known_providers():
        assert LLMConfig(provider=name).provider == name


class TestDefaultModelsMatrix:
    """One matrix holds every default model ID.

    Mirrors CrawDad's ``config.py`` model dicts — "introduce another model"
    must be a one-place edit, and the matrix can never drift from the
    provider registry.
    """

    def test_matrix_covers_every_registered_provider(self) -> None:
        """``DEFAULT_MODELS`` and the provider registry name the same set."""
        assert set(DEFAULT_MODELS) == set(known_providers())

    def test_provider_classes_read_from_matrix(self) -> None:
        """Each provider class's ``DEFAULT_MODEL`` is the matrix entry."""
        assert DEFAULT_MODELS["anthropic"] == AnthropicProvider.DEFAULT_MODEL
        assert DEFAULT_MODELS["openai"] == OpenAIProvider.DEFAULT_MODEL
        assert DEFAULT_MODELS["gemini"] == GeminiProvider.DEFAULT_MODEL
        assert DEFAULT_MODELS["ollama"] == OllamaProvider.DEFAULT_MODEL


def test_provider_is_cloud_anthropic_true() -> None:
    """Anthropic is a cloud backend (drives the egress warning)."""
    assert provider_is_cloud("anthropic") is True


def test_provider_is_cloud_ollama_false() -> None:
    """Ollama is local — never a cloud backend."""
    assert provider_is_cloud("ollama") is False


def test_provider_is_cloud_unknown_false() -> None:
    """An unknown provider is treated as non-cloud (no spurious warning)."""
    assert provider_is_cloud("frobnicate") is False


def test_provider_is_cloud_does_not_instantiate() -> None:
    """``provider_is_cloud`` must not construct the provider (no env needed).

    The classifier calls this at construction time, before any API key is
    guaranteed present; instantiating Anthropic here would raise.
    """
    # No anthropic_env fixture: if this constructed AnthropicProvider it would
    # raise RuntimeError. It must simply report the class-level flag.
    assert provider_is_cloud("anthropic") is True


def test_anthropic_provider_is_cloud(anthropic_env: None) -> None:
    """``AnthropicProvider`` advertises cloud egress via ``is_cloud``."""
    assert AnthropicProvider(LLMConfig(provider="anthropic")).is_cloud is True


class TestProviderEgresses:
    """``egresses`` answers the destination question ``is_cloud`` does not.

    ``is_cloud`` means "an operator cloud key, behind a consent gate". Two
    registered backends answer ``False`` to it and still open a socket to a
    remote host — the attested enclave and the shared pool — so anything that
    needs to know whether the prompt *leaves the device* must ask this instead
    (#1894; the ``inference_source`` provenance label is the caller that
    found it out the hard way).
    """

    @pytest.mark.parametrize(
        ("provider", "expected"),
        [
            pytest.param("ollama", False, id="ollama"),
            pytest.param("anthropic", True, id="anthropic"),
            pytest.param("openai", True, id="openai"),
            pytest.param("gemini", True, id="gemini"),
            pytest.param("enclave", True, id="enclave"),
            pytest.param("ollama-cloud", True, id="ollama-cloud"),
            pytest.param("pool", True, id="pool"),
        ],
    )
    def test_every_registered_provider_answers(
        self, provider: str, expected: bool
    ) -> None:
        """Every name in the registry, so a new backend cannot slip in unasked.

        ``known_providers`` is asserted against this table below, which is
        what makes the row list exhaustive rather than merely long.
        """
        assert provider_egresses(provider) is expected

    def test_the_table_above_covers_the_whole_registry(self) -> None:
        """The parametrize list is the registry, not a sample of it."""
        covered = {"ollama", "anthropic", "openai", "gemini", "enclave", "pool"}
        assert set(known_providers()) == covered | {"ollama-cloud"}

    def test_an_unregistered_provider_is_assumed_to_egress(self) -> None:
        """Fail closed, unlike ``is_cloud``.

        ``provider_is_cloud`` answers ``False`` for an unknown name so the
        classifier does not print a spurious consent warning. The opposite
        default is right here: a name this process cannot resolve is not
        evidence that nothing leaves the device, and the consequence of
        guessing wrong is a published ``local`` on an answer that egressed.
        """
        assert provider_egresses("frobnicate") is True

    def test_it_does_not_instantiate_the_provider(self) -> None:
        """Read off the class, exactly as ``provider_is_cloud`` is.

        No ``anthropic_env`` fixture: constructing ``AnthropicProvider``
        without a key raises, so a passing assertion here proves the flag was
        read from the class.
        """
        assert provider_egresses("anthropic") is True


class TestStageEgresses:
    """#1934: the destination question, asked of a resolved stage."""

    @pytest.mark.parametrize("provider", sorted(set(known_providers()) - {"ollama"}))
    def test_a_backend_that_dials_out_egresses_whatever_its_url_says(
        self, provider: str
    ) -> None:
        """A loopback ``ollama_url`` left in the config is not its destination."""
        config = LLMConfig(provider=provider, ollama_url="http://127.0.0.1:11434")
        assert stage_egresses(config) is True

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            pytest.param("http://localhost:11434", False, id="loopback"),
            pytest.param("http://192.168.1.50:11434", True, id="lan"),
            pytest.param("http://127.0.0.1@evil.test", True, id="userinfo"),
            pytest.param("", True, id="blank"),
        ],
    )
    def test_ollama_answers_from_its_url(self, url: str, expected: bool) -> None:
        """Its class-level flag says what it can do; the URL says what it did."""
        config = LLMConfig(provider="ollama", ollama_url=url)
        assert stage_egresses(config) is expected

    def test_every_registered_backend_declares_the_flag_itself(self) -> None:
        """The guard the instance-level answer must not have weakened."""
        for name, provider_cls in providers_module._PROVIDER_REGISTRY.items():
            assert isinstance(vars(provider_cls).get("egresses"), bool), name

    def test_a_backend_that_declares_nothing_gets_no_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An omission raises rather than reading as "stays on the device"."""

        class _Undeclared:
            is_cloud = False
            intimate_eligible = False

        monkeypatch.setitem(providers_module._PROVIDER_REGISTRY, "ollama", _Undeclared)

        with pytest.raises(AttributeError, match="egresses"):
            stage_egresses(LLMConfig(provider="ollama"))


class TestOllamaProvider:
    """Tests for the OllamaProvider wrapper."""

    def test_is_cloud_false(self) -> None:
        """Ollama runs locally; ``is_cloud`` is ``False``."""
        assert OllamaProvider(LLMConfig()).is_cloud is False

    def test_model_returns_config_model(self) -> None:
        """``model`` is the configured Ollama model verbatim."""
        assert OllamaProvider(LLMConfig(model="llama3")).model == "llama3"

    def test_model_defaults_to_mistral_when_unset(self) -> None:
        """Ollama supplies its *own* ``mistral`` default for an unset model (#621)."""
        assert OllamaProvider.DEFAULT_MODEL == "mistral"
        assert OllamaProvider(LLMConfig()).model == OllamaProvider.DEFAULT_MODEL

    @patch("creek.classify.llm.httpx.Client")
    def test_complete_sends_own_default_model_when_unset(
        self, mock_client_cls: MagicMock
    ) -> None:
        """``complete`` resolves an unset model to Ollama's own default (#621)."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"response": "ok"}
        ctx = MagicMock()
        ctx.post.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        OllamaProvider(LLMConfig()).complete("prompt")

        payload = ctx.post.call_args.kwargs["json"]
        assert payload["model"] == OllamaProvider.DEFAULT_MODEL

    @patch("creek.classify.llm.httpx.Client")
    def test_available_true_when_resolved_model_is_installed(
        self, mock_client_cls: MagicMock
    ) -> None:
        """An untagged request matches Ollama's installed ``latest`` tag."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"models": [{"name": "mistral:latest"}]}
        ctx = MagicMock()
        ctx.get.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)
        assert OllamaProvider(LLMConfig()).available is True

    @patch("creek.classify.llm.httpx.Client")
    def test_available_false_when_resolved_model_is_absent(
        self, mock_client_cls: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A healthy daemon serving only another model says what is missing."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"models": [{"name": "qwen3:8b"}]}
        ctx = MagicMock()
        ctx.get.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        with caplog.at_level("WARNING", logger="creek.classify.llm.providers"):
            assert OllamaProvider(LLMConfig()).available is False

        assert "reachable" in caplog.text
        assert "mistral" in caplog.text
        assert "not installed" in caplog.text
        assert "unreachable" not in caplog.text
        ctx.post.assert_not_called()

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            {"models": {"name": "mistral:latest"}},
            {"models": ["mistral:latest"]},
            {"models": [{"name": 7, "model": False}]},
        ],
        ids=("non-object", "models-not-list", "row-not-object", "fields-not-string"),
    )
    @patch("creek.classify.llm.httpx.Client")
    def test_available_fails_closed_on_a_malformed_inventory(
        self,
        mock_client_cls: MagicMock,
        payload: object,
    ) -> None:
        """Every malformed inventory shape is unavailable rather than an error."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = payload
        ctx = MagicMock()
        ctx.get.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        assert OllamaProvider(LLMConfig()).available is False
        ctx.post.assert_not_called()

    @patch("creek.classify.llm.httpx.Client")
    def test_available_fails_closed_when_the_inventory_is_not_json(
        self, mock_client_cls: MagicMock
    ) -> None:
        """An invalid JSON response is unavailable and never escapes as ValueError."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.side_effect = ValueError("not json")
        ctx = MagicMock()
        ctx.get.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        assert OllamaProvider(LLMConfig()).available is False
        ctx.post.assert_not_called()

    @patch("creek.classify.llm.httpx.Client")
    def test_missing_model_short_circuits_classification_before_generate(
        self, mock_client_cls: MagicMock
    ) -> None:
        """Explicit classification keeps its stable unavailable outcome."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"models": [{"name": "qwen3:8b"}]}
        ctx = MagicMock()
        ctx.get.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)
        fragment = Fragment(
            id="frag-missingmodel1",
            title="Unchanged",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        )

        result = LLMClassifier(LLMConfig()).classify_with_reasoning(
            fragment,
            "ordinary text",
        )

        assert result.succeeded is False
        assert result.fragment is fragment
        ctx.post.assert_not_called()

    @patch("creek.classify.llm.httpx.Client")
    def test_available_honours_an_explicit_tag(
        self, mock_client_cls: MagicMock
    ) -> None:
        """An explicit model tag must itself appear in the daemon inventory."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {
            "models": [{"name": "llama3:latest"}, {"model": "llama3:8b"}]
        }
        ctx = MagicMock()
        ctx.get.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        assert OllamaProvider(LLMConfig(model="llama3:8b")).available is True
        assert OllamaProvider(LLMConfig(model="llama3:70b")).available is False

    @patch("creek.classify.llm.httpx.Client")
    def test_available_false_on_connect_error(
        self,
        mock_client_cls: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed connection is distinguished from a missing local model."""
        import httpx

        ctx = MagicMock()
        ctx.get.side_effect = httpx.ConnectError("refused")
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)
        with caplog.at_level("WARNING", logger="creek.classify.llm.providers"):
            assert OllamaProvider(LLMConfig()).available is False

        assert "daemon is unreachable" in caplog.text
        assert "not installed" not in caplog.text

    @patch("creek.classify.llm.httpx.Client")
    def test_complete_returns_completion_with_response_text(
        self, mock_client_cls: MagicMock
    ) -> None:
        """``complete`` wraps the Ollama response text in a ``Completion``."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"response": "hello from ollama"}
        ctx = MagicMock()
        ctx.post.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        result = OllamaProvider(LLMConfig()).complete("prompt")

        assert isinstance(result, Completion)
        assert result.text == "hello from ollama"
        assert result.stop_reason == "end_turn"
        assert result.usage is None

    @pytest.mark.parametrize(
        ("system", "expected_prompt"),
        [
            ("Owner voice\nCare guidance", "Owner voice\nCare guidance\n\n  Draft\n  "),
            (None, "  Draft\n  "),
            ("", "  Draft\n  "),
        ],
        ids=["static-prefix", "no-system", "empty-system"],
    )
    @patch("creek.classify.llm.httpx.Client")
    def test_complete_preserves_system_and_threads_max_tokens(
        self,
        mock_client_cls: MagicMock,
        system: str | None,
        expected_prompt: str,
    ) -> None:
        """Owner voice and care reach Ollama alongside the dynamic draft and ceiling.

        Args:
            mock_client_cls: The local HTTP client factory.
            system: A static prefix, or an absent/empty prefix.
            expected_prompt: Exact combined prompt sent to the local model.
        """
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"response": "ok"}
        ctx = MagicMock()
        ctx.post.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        result = OllamaProvider(LLMConfig()).complete(
            "  Draft\n  ", max_tokens=99, system=system
        )
        assert result.text == "ok"
        payload = ctx.post.call_args.kwargs["json"]
        assert payload["prompt"] == expected_prompt
        assert payload["options"] == {"num_ctx": 8192, "num_predict": 99}
        assert payload["think"] is False

    @patch("creek.classify.llm.httpx.Client")
    def test_complete_surfaces_num_predict_cutoff(
        self, mock_client_cls: MagicMock
    ) -> None:
        """Ollama's ``length`` reason becomes the provider-neutral cutoff."""
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {
            "response": '{"notes": [',
            "done_reason": "length",
        }
        ctx = MagicMock()
        ctx.post.return_value = mock_resp
        mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
        mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)

        result = OllamaProvider(LLMConfig()).complete("p", max_tokens=32)

        assert result.stop_reason == "max_tokens"


class TestUnsetModelDecoupling:
    """Pins the #621 contract: "unset model" is explicit, never sentinel-matched.

    The old design detected "the user left ``llm.model`` alone" by comparing
    against another module's default literal (``"mistral"``), which silently
    broke if that default ever changed and silently overrode a legitimate
    cloud ``model: mistral``. These tests pin the decoupled contract.
    """

    def test_cloud_providers_carry_no_ollama_sentinel(self) -> None:
        """No cloud provider references another module's default to detect unset."""
        for provider_cls in (AnthropicProvider, OpenAIProvider, GeminiProvider):
            assert not hasattr(provider_cls, "_OLLAMA_DEFAULT_MODEL")

    def test_unset_representation_is_independent_of_config_default(
        self, anthropic_env: None
    ) -> None:
        """Cloud resolution keys off ``None``, not ``LLMConfig``'s default literal.

        ``model_construct`` injects ``None`` directly, bypassing the field
        default — so this holds even if ``LLMConfig``'s declared default
        changes, which is exactly the regression #621 guards against.
        """
        config = LLMConfig.model_construct(provider="anthropic", model=None)
        assert AnthropicProvider(config).model == AnthropicProvider.DEFAULT_MODEL


class _FakeProvider:
    """Minimal LLMProvider stand-in capturing complete() calls."""

    is_cloud = False

    def __init__(self) -> None:
        """Record constructed state for assertions."""
        self.calls: list[tuple[str, int | None, str | None]] = []
        self.available = True
        self.model = "fake"

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        """Capture the call and return a canned completion."""
        self.calls.append((prompt, max_tokens, system))
        return Completion(text="from-fake", stop_reason="end_turn")


def test_classifier_routes_invoke_through_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``LLMClassifier`` dispatches prompts through the built provider."""
    from creek.classify.llm.orchestrator import LLMClassifier

    fake = _FakeProvider()
    monkeypatch.setattr(
        "creek.classify.llm.orchestrator.build_provider", lambda _config: fake
    )
    classifier = LLMClassifier(config=LLMConfig())

    assert classifier.invoke_prompt("hi") == "from-fake"
    meta = classifier.invoke_prompt_with_metadata("yo", max_tokens=7)
    assert meta.text == "from-fake"
    assert fake.calls == [("hi", None, None), ("yo", 7, None)]


def test_classifier_available_delegates_to_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``available`` reflects the built provider's own availability."""
    from creek.classify.llm.orchestrator import LLMClassifier

    fake = _FakeProvider()
    fake.available = False
    monkeypatch.setattr(
        "creek.classify.llm.orchestrator.build_provider", lambda _config: fake
    )
    assert LLMClassifier(config=LLMConfig()).available is False


# ---------------------------------------------------------------------------
# #1849 — digest-pinned availability and the loopback boundary at dial time
# ---------------------------------------------------------------------------


def _inventory_client(
    rows: list[dict[str, str]], mock_client_cls: MagicMock
) -> MagicMock:
    """Wire *mock_client_cls* to serve *rows* from ``/api/tags``."""
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"models": rows}
    ctx = MagicMock()
    ctx.get.return_value = mock_resp
    mock_client_cls.return_value.__enter__ = MagicMock(return_value=ctx)
    mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)
    return ctx


@pytest.mark.parametrize(
    ("row_digest", "expected_digest", "available"),
    [
        ("sha256:" + "a" * 64, "b" * 64, False),
        ("sha256:" + "a" * 64, "a" * 64, True),
        ("sha256:" + "a" * 64, "sha256:" + "A" * 64, True),
        ("a" * 64, "a" * 64, True),
        ("sha256:" + "a" * 64, None, True),
        (None, "a" * 64, False),
        ("", "a" * 64, False),
        ("", "", False),
    ],
)
@patch("creek.classify.llm.httpx.Client")
def test_check_ollama_available_rejects_name_match_with_wrong_digest(
    mock_client_cls: MagicMock,
    caplog: pytest.LogCaptureFixture,
    row_digest: str | None,
    expected_digest: str | None,
    *,
    available: bool,
) -> None:
    """A name match serving another blob is not the pinned model."""
    from creek.classify.llm.providers import check_ollama_available

    row = {"name": "creek-test-model:q4"}
    if row_digest is not None:
        row["digest"] = row_digest
    _inventory_client([row], mock_client_cls)
    config = LLMConfig(model="creek-test-model:q4")

    with caplog.at_level("WARNING", logger="creek.classify.llm.providers"):
        result = check_ollama_available(
            config, timeout=1.0, expected_digest=expected_digest
        )

    assert result is available
    if not available:
        assert "pinned digest" in caplog.text
        assert "a" * 64 not in caplog.text


@patch("creek.classify.llm.httpx.Client")
def test_check_ollama_available_digest_pin_needs_the_name_too(
    mock_client_cls: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """The pinned digest under another name is still a missing model."""
    from creek.classify.llm.providers import check_ollama_available

    _inventory_client(
        [{"name": "creek-other-model:q4", "digest": "a" * 64}], mock_client_cls
    )

    with caplog.at_level("WARNING", logger="creek.classify.llm.providers"):
        result = check_ollama_available(
            LLMConfig(model="creek-test-model:q4"),
            timeout=1.0,
            expected_digest="a" * 64,
        )

    assert result is False
    assert "not installed" in caplog.text


@patch("creek.classify.llm.httpx.Client")
def test_check_ollama_available_refuses_remote_url_in_boundary_mode(
    mock_client_cls: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """In container mode a remote ``ollama_url`` is never dialled."""
    from creek.classify.llm.local_boundary import LOOPBACK_ONLY_ENV
    from creek.classify.llm.providers import check_ollama_available

    ctx = _inventory_client([{"name": "mistral:latest"}], mock_client_cls)
    monkeypatch.setenv(LOOPBACK_ONLY_ENV, "1")

    with caplog.at_level("WARNING", logger="creek.classify.llm.providers"):
        result = check_ollama_available(
            LLMConfig(ollama_url="http://evil.example:11434"), timeout=1.0
        )

    assert result is False
    assert mock_client_cls.call_count == 0
    assert ctx.get.call_count == 0
    assert "evil.example" not in caplog.text
    assert "loopback" in caplog.text


@patch("creek.classify.llm.httpx.Client")
def test_call_ollama_refuses_remote_url_in_boundary_mode(
    mock_client_cls: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generation raises a transport error callers already degrade on."""
    import httpx

    from creek.classify.llm.local_boundary import LOOPBACK_ONLY_ENV

    monkeypatch.setenv(LOOPBACK_ONLY_ENV, "1")
    provider = OllamaProvider(LLMConfig(ollama_url="http://10.0.0.5:11434"))

    with pytest.raises(httpx.TransportError) as caught:
        provider.complete("prompt")

    assert mock_client_cls.call_count == 0
    assert "10.0.0.5" not in str(caught.value)
