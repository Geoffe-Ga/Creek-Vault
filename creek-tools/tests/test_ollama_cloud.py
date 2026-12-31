"""A model that Ollama runs on its own servers is a cloud model (#2667).

The daemon on this computer takes the call and forwards the text. The address says
``localhost``, so only the model's name tells the two apart.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import typer

from creek.author.client import AuthorLLMClient
from creek.classify.llm import providers
from creek.classify.llm.orchestrator import LLMClassifier
from creek.classify.llm.providers import build_provider, stage_egresses
from creek.classify.llm.router import IntimateRoutingError, ModelRouter
from creek.cli import _preflight_cloud_consent
from creek.config import AuthorConfig, CreekConfig, LLMConfig, LLMRoutingConfig
from creek.link.cluster_names import NamingRoute
from creek.models import PrivacyTier

if TYPE_CHECKING:
    from collections.abc import Callable

CLOUD_MODEL = "gpt-oss:120b-cloud"
LOCAL = LLMConfig(provider="ollama", model="qwen3:8b")
CLOUD = LLMConfig(provider="ollama", model=CLOUD_MODEL)


@pytest.fixture(name="consent")
def _consent(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Return a switch for cloud consent, off to begin with."""
    monkeypatch.delenv("CREEK_ANTHROPIC_CONSENT", raising=False)

    def switch(on: bool) -> None:
        monkeypatch.setenv("CREEK_CLOUD_CONSENT", "1" if on else "0")

    switch(False)
    return switch


@pytest.fixture(name="sent")
def _sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Answer every call to Ollama, and return what each one held."""
    seen: list[dict[str, Any]] = []

    def answer(_config: LLMConfig, _path: str, **kwargs: Any) -> httpx.Response:
        seen.append(kwargs["payload"])
        request = httpx.Request("POST", "http://localhost")
        return httpx.Response(200, json={"response": "ok"}, request=request)

    monkeypatch.setattr(providers, "ollama_post", answer)
    return seen


@pytest.mark.parametrize(
    ("model", "provider"),
    [
        (CLOUD_MODEL, "ollama-cloud"),
        ("qwen3-coder:480b-cloud", "ollama-cloud"),
        ("glm-4.6:cloud", "ollama-cloud"),
        ("glm-4.6:Cloud ", "ollama-cloud"),
        ("qwen3:8b", "ollama"),
        ("cloudy:8b", "ollama"),
        ("my-cloud:8b", "ollama"),
        ("", "ollama"),
        (None, "ollama"),
    ],
)
def test_the_models_name_says_which_route_it_is(
    model: str | None, provider: str
) -> None:
    """The owner writes ``provider: ollama`` for both."""
    config = LLMConfig(provider="ollama", model=model)

    assert config.provider == provider
    assert config.model == model


def test_a_written_config_reads_back_the_same() -> None:
    """The name Creek gives the route is one its own settings accept."""
    text = CLOUD.model_dump_json()

    assert LLMConfig.model_validate(json.loads(text)) == CLOUD


def test_another_providers_model_may_be_called_anything() -> None:
    """Only Ollama uses the ending this way."""
    config = LLMConfig(provider="openai", model="mine-cloud")

    assert config.provider == "openai"


@pytest.mark.parametrize("tier", [PrivacyTier.INTIMATE, None])
def test_an_intimate_note_stays_on_this_computer(tier: PrivacyTier | None) -> None:
    """It goes to the local default, and to nothing when that is Ollama's too."""
    here = ModelRouter(LLMRoutingConfig(default=LOCAL, classification=CLOUD))
    nowhere = ModelRouter(CLOUD)

    assert here.resolve("classification", tier) == LOCAL
    with pytest.raises(IntimateRoutingError):
        nowhere.resolve("classification", tier)
    assert here.resolve("classification", PrivacyTier.PERSONAL) == CLOUD


def test_nothing_is_sent_without_consent(
    consent: Callable[[bool], None], sent: list[dict[str, Any]]
) -> None:
    """Neither before the owner agrees, nor after they take it back."""
    with pytest.raises(RuntimeError, match="Ollama Cloud's servers"):
        build_provider(CLOUD)

    consent(True)
    provider = build_provider(CLOUD)
    assert provider.complete("Hello").text == "ok"
    assert sent[0]["model"] == CLOUD_MODEL

    consent(False)
    assert not provider.available
    with pytest.raises(RuntimeError, match="explicit consent"):
        provider.complete("Hello")
    assert len(sent) == 1


def test_a_local_model_needs_no_consent(
    consent: Callable[[bool], None], sent: list[dict[str, Any]]
) -> None:
    """Nothing changes for a model on this computer."""
    del consent
    assert build_provider(LOCAL).complete("Hello").text == "ok"
    assert sent[0]["model"] == "qwen3:8b"


def test_the_route_can_be_named_outright(
    consent: Callable[[bool], None], sent: list[dict[str, Any]]
) -> None:
    """Without a model it asks for one that Ollama does run on its servers."""
    consent(True)
    build_provider(LLMConfig(provider="ollama-cloud")).complete("Hello")

    assert sent[0]["model"] == CLOUD_MODEL


def test_the_owner_is_told_before_a_pass(
    consent: Callable[[bool], None],
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``creek classify`` stops for consent, and a classifier warns once it has it."""
    with pytest.raises(typer.Exit):
        _preflight_cloud_consent(CreekConfig(llm=LLMRoutingConfig(default=CLOUD)))
    assert "Ollama Cloud" in capsys.readouterr().out

    consent(True)
    LLMClassifier(CLOUD)
    assert "sent to Ollama Cloud's servers" in caplog.text


def test_an_answer_from_ollamas_servers_is_not_called_local() -> None:
    """The address is this computer's, and the words still left."""
    assert stage_egresses(CLOUD)
    assert not stage_egresses(LOCAL)


def test_a_cluster_with_an_intimate_note_isnt_named_there() -> None:
    """The naming step reads the provider's name, like every other gate."""
    route = NamingRoute(provider=object(), provider_name=CLOUD.provider)  # type: ignore[arg-type]

    assert not route.admits_tier(PrivacyTier.INTIMATE)
    assert route.admits_tier(PrivacyTier.PERSONAL)


@pytest.mark.parametrize(
    ("tier", "model"),
    [(PrivacyTier.INTIMATE, "qwen3:8b"), (PrivacyTier.PERSONAL, CLOUD_MODEL)],
)
def test_a_voice_model_cant_carry_an_intimate_note_off(
    consent: Callable[[bool], None],
    sent: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
    tier: PrivacyTier,
    model: str,
) -> None:
    """The role's own model is here, and the older ``voice_model`` setting isn't."""
    consent(True)
    client = AuthorLLMClient.for_role(
        ModelRouter(LOCAL),
        "voice_drafter",
        author=AuthorConfig(voice_model=CLOUD_MODEL),
        tier=tier,
    )
    client.complete("Hello")

    assert sent[0]["model"] == model
    said = "voice_drafter role keeps its own model" in caplog.text
    assert said is (tier is PrivacyTier.INTIMATE)


def test_another_model_is_checked_like_the_first(
    consent: Callable[[bool], None],
) -> None:
    """Swapping only the model can't keep the local provider's name."""
    assert LOCAL.with_model(CLOUD_MODEL) == CLOUD
    assert LOCAL.with_model("llama3").provider == "ollama"
    with pytest.raises(RuntimeError, match="explicit consent"):
        AuthorLLMClient.from_config(LOCAL, model=CLOUD_MODEL)
    del consent
