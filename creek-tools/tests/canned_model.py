"""A fake LLM provider at the narrowest seam: canned verdict YAML (#2158).

:class:`~tests.v1_api_support.FakeModel` replaces the whole
:class:`~creek.classify.llm.orchestrator.LLMClassifier`, so the prompt, the
response parser and every merge rule in :mod:`creek.classify.llm.parsing` are
skipped. Praxis and audience are model-only since #2158, and those merges are
exactly the code a test of them must run. This provider stands in for the
network call only: the real classifier builds the real prompt, and the real
parser reads the answer.

The answer is keyed by the fragment title the prompt carries, so a test names
the verdict each fragment gets and the body's wording cannot influence it.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from creek.classify.llm.completion import Completion
from tests.generate.voice_model import (
    FakeVoiceModel,
    is_coincidence,
    is_contradiction,
    is_decision,
    is_extraction,
    is_preservation,
    is_ranking,
    metaphor_from_first_sentence,
)

_JUDGMENT_PROMPTS = (
    is_ranking,
    is_extraction,
    is_decision,
    is_contradiction,
    is_coincidence,
    is_preservation,
)
"""The voice (#2161), decisions/paradox (#2160), synchronicity (#2238) and
paradox-preservation (#2250) prompts the fake answers."""

if TYPE_CHECKING:
    from collections.abc import Mapping

    import pytest

BASE_VERDICT_YAML: Final[str] = (
    "frequency:\n"
    "  primary: F3\n"
    "  secondary: []\n"
    "wavelength:\n"
    "  phase: rising\n"
    "  mode: express\n"
    "  orientation: do\n"
    "  dosage: medicine\n"
    "  color: red\n"
    "  descriptor: Power-With\n"
    "confidence_scores:\n"
    "  mode: 0.9\n"
    "  orientation: 0.9\n"
    "  dosage: 0.9\n"
)
"""The axes every canned answer carries, whatever the fragment."""

_TITLE_RE: Final[re.Pattern[str]] = re.compile(r"^Fragment title: (.*)$", re.MULTILINE)
"""The prompt line naming the fragment's title (see ``CLASSIFICATION_PROMPT``)."""


class CannedProvider:
    """Answers each classification prompt with fixed YAML for its title.

    Attributes:
        available: Always reachable.
        prompts: Every prompt this provider was sent, in order.
    """

    available: bool = True

    def __init__(
        self,
        sections_by_title: Mapping[str, str] | None = None,
        *,
        default_section: str = "",
        base: str = BASE_VERDICT_YAML,
    ) -> None:
        """Keep the per-title YAML sections.

        Args:
            sections_by_title: Extra top-level YAML sections (``praxis:``,
                ``voice:``) appended to :data:`BASE_VERDICT_YAML` for the
                fragment of that title.
            default_section: What a title not named gets appended instead;
                nothing by default.
            base: The axes every answer starts with, in place of
                :data:`BASE_VERDICT_YAML`.
        """
        self._sections = dict(sections_by_title or {})
        self._default = default_section
        self._base = base
        self.prompts: list[str] = []

    def complete(self, prompt: str, **_kwargs: object) -> Completion:
        """Return the canned answer for the prompt's fragment.

        Args:
            prompt: The real classification prompt.
            **_kwargs: Provider options, unread.

        Returns:
            A fenced YAML block, as a model following the prompt answers.
        """
        self.prompts.append(prompt)
        match = _TITLE_RE.search(prompt)
        title = match.group(1).strip() if match else ""
        extra = self._sections.get(title, self._default)
        return Completion(text=f"```yaml\n{self._base}{extra}```\n")


def install_canned_provider(
    monkeypatch: pytest.MonkeyPatch, provider: CannedProvider
) -> CannedProvider:
    """Make every classifier built in this test talk to *provider*.

    Args:
        monkeypatch: Restores the real provider factory at teardown.
        provider: The canned provider.

    Returns:
        *provider*, so a test can read :attr:`CannedProvider.prompts`.
    """
    monkeypatch.setattr(
        "creek.classify.llm.orchestrator.build_provider", lambda _cfg: provider
    )
    return provider


CANNED_CLUSTER_NAME: Final[str] = "Canned Cluster"
"""What :func:`install_canned_namer`'s model names every eddy and thread."""


class CannedNamer:
    """Answers every cluster-naming prompt with one fixed name (#2159).

    The vault's configured routes also judge the voice reports since #2161 and
    the decisions and paradox reports since #2160, so those prompts are
    answered by a :class:`~tests.generate.voice_model.FakeVoiceModel` instead
    (which keeps candidate order, names one ``canned`` metaphor family per
    batch and keeps its defaults for decisions and contradictions), and are
    not recorded among the naming prompts.

    Attributes:
        available: Always reachable.
        model: A fixed model name.
        prompts: Every naming prompt this provider was sent, in order.
        voice: The fake answering the voice judgment's prompts.
    """

    available: bool = True
    model: str = "canned-namer"
    is_cloud: bool = False

    def __init__(self, name: str = CANNED_CLUSTER_NAME) -> None:
        """Keep the name to answer with.

        Args:
            name: The answer to every prompt.
        """
        self._name = name
        self.prompts: list[str] = []
        self.voice = FakeVoiceModel(
            extract=metaphor_from_first_sentence("canned", "canned image")
        )

    def complete(self, prompt: str, **_kwargs: object) -> Completion:
        """Record *prompt* and answer the fixed name, or hand a voice prompt on.

        Args:
            prompt: The real naming prompt.
            **_kwargs: Provider options, unread.

        Returns:
            The name, as a model following the prompt answers.
        """
        if any(is_voice(prompt) for is_voice in _JUDGMENT_PROMPTS):
            return self.voice.complete(prompt)
        self.prompts.append(prompt)
        return Completion(text=self._name)


def install_canned_namer(
    monkeypatch: pytest.MonkeyPatch, namer: CannedNamer | None = None
) -> CannedNamer:
    """Make every configured cluster-naming route talk to *namer*.

    Replaces the conftest's "no ambient naming model": each route the vault's
    config resolves is built as *namer*, under that config's own provider
    name, so the privacy gate still decides which members it is shown.

    Args:
        monkeypatch: Restores the route builder at teardown.
        namer: The canned namer; a fresh one by default.

    Returns:
        The namer, so a test can read :attr:`CannedNamer.prompts`.
    """
    from creek.link import cluster_names

    canned = namer or CannedNamer()
    monkeypatch.setattr(
        cluster_names,
        "_configured_route",
        lambda cfg, _admit: cluster_names.NamingRoute(
            provider=canned, provider_name=cfg.provider
        ),
    )
    return canned
