"""Thin, mockable provider wrapper for the author desk (FEAT-041).

The Writing Desk's only seam onto the network goes through this wrapper, so
unit tests inject a mock provider and never make a live call. It is router-built
and wired into the live Conductor (#460/#658): the **voice** node calls it for
live LLM rendering when a provider is available (tier-routed by #661), falling
back to a deterministic rendering otherwise. The graph/retrieval/ontology
specialists and the reflection node are deterministic and do not use it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from creek.classify.llm.providers import Completion, build_provider
from creek.classify.llm.router import NON_INTIMATE_ROUTE, refuses_off_device
from creek.classify.structured import JSONProvider, complete_json

if TYPE_CHECKING:
    from collections.abc import Callable

    from creek.classify.llm.answer_schema import JSONSchema
    from creek.classify.llm.base import LLMProvider
    from creek.classify.llm.router import ModelRouter
    from creek.config import AuthorConfig, LLMConfig
    from creek.models import PrivacyTier

logger = logging.getLogger(__name__)

VOICE_DRAFTER_ROLE: Final[str] = "voice_drafter"
"""The Writing Desk role :meth:`AuthorLLMClient.for_voice_or_none` resolves."""

_VOICE_ROLES = frozenset({VOICE_DRAFTER_ROLE, "voice_line_editor"})
"""Writing Desk roles whose model the legacy ``AuthorConfig.voice_model``
field falls back to (#474) when the role has no ``writing_desk`` entry (#649)."""


def resolve_voice_model(author: AuthorConfig, llm: LLMConfig) -> str | None:
    """Resolve the model id for the voice call from config, never hard-coded.

    The desk's per-agent model tiers (#474) let an operator point the voice
    call at a different model than the rest of the pipeline. The voice tier
    falls back to the shared ``llm`` model when unset, so no model id is
    literal in :mod:`creek.author`.

    Args:
        author: The author-subsystem config carrying the per-agent overrides.
        llm: The shared LLM config supplying the fallback model id.

    Returns:
        :attr:`AuthorConfig.voice_model` when set, otherwise ``llm.model`` —
        which may itself be ``None``, meaning "use the provider's default";
        :meth:`AuthorLLMClient.from_config` passes ``None`` through untouched.
    """
    return author.voice_model or llm.model


class AuthorLLMClient:
    """A thin wrapper over an :class:`LLMProvider` for author-desk calls.

    Attributes:
        _provider: The underlying provider performing the completion call.
    """

    def __init__(self, provider: LLMProvider) -> None:
        """Store the provider this client delegates to.

        Args:
            provider: The provider performing the actual completion call.
        """
        self._provider = provider

    @classmethod
    def from_config(
        cls, config: LLMConfig, *, model: str | None = None
    ) -> AuthorLLMClient:
        """Build a client from *config*, sourcing the model id from config.

        The backend is selected by :func:`build_provider` so the desk honors
        the operator's ``provider`` choice instead of being hard-wired to
        Anthropic (#605).

        Args:
            config: The LLM configuration (provider + model id come from here,
                never hard-coded).
            model: Optional per-agent model override (e.g. the resolved voice
                tier). When supplied it replaces ``config.model`` so the desk
                can run a different model per agent without any literal id in
                :mod:`creek.author`. ``None`` keeps ``config.model`` unchanged.

        Returns:
            An :class:`AuthorLLMClient` wrapping a configured provider.
        """
        effective = config if model is None else config.with_model(model)
        return cls(build_provider(effective))

    @classmethod
    def for_role(
        cls,
        router: ModelRouter,
        role: str,
        *,
        author: AuthorConfig | None = None,
        tier: PrivacyTier | None,
    ) -> AuthorLLMClient:
        """Build a client for a Writing Desk *role* via the router (#649).

        Resolves the role's provider+model through
        :meth:`~creek.classify.llm.router.ModelRouter.resolve_role` — so the
        role inherits the per-stage routing **and** the ``Intimate``-never-cloud
        chokepoint. Precedence for the voice roles (decision #2): an explicit
        ``writing_desk`` entry wins; otherwise the legacy
        :attr:`AuthorConfig.voice_model` fills the model id; otherwise the
        generation/default model stands. Non-voice roles have no legacy field.

        Args:
            router: The run's :class:`ModelRouter`.
            role: The subagent role (e.g. ``outliner`` / ``voice_drafter``).
            author: Author-subsystem config carrying the legacy per-agent model
                overrides; ``None`` skips the legacy fallback.
            tier: The fragment's privacy tier (gated by the chokepoint) —
                required (#1948); ``None`` is gated as ``Intimate``.

        Returns:
            An :class:`AuthorLLMClient` wrapping the role's resolved provider.

        Raises:
            IntimateRoutingError: Propagated from ``resolve_role`` when an
                ``Intimate`` role is cloud with no local fallback.
        """
        cfg = router.resolve_role(role, tier)
        # If the Intimate gate redirected this role to a different (local)
        # provider, the legacy cloud ``voice_model`` id must NOT override the
        # local model — that would build an incoherent provider+model pair and
        # muddy the privacy redirect. Only apply voice_model when no redirect
        # happened (provider unchanged vs the ungated resolution).
        redirected = (
            cfg.provider != router.resolve_role(role, NON_INTIMATE_ROUTE).provider
        )
        if (
            not redirected
            and author is not None
            and role in _VOICE_ROLES
            and role not in router.routing.writing_desk
            and author.voice_model is not None
        ):
            voiced = cfg.with_model(author.voice_model)
            # A voice model can sit on Ollama's servers while the role's own model
            # is here (#2667), and the gate above only saw the role's.
            if refuses_off_device(tier, voiced.provider):
                logger.warning(
                    "Intimate content: the %s role keeps its own model, because "
                    "author.voice_model runs off this computer.",
                    role,
                )
            else:
                cfg = voiced
        return cls(build_provider(cfg))

    @classmethod
    def for_voice_or_none(
        cls,
        router: ModelRouter,
        *,
        author: AuthorConfig | None = None,
        tier: PrivacyTier | None,
        may_serve: Callable[[LLMProvider], bool] | None = None,
    ) -> AuthorLLMClient | None:
        """Build the voice-drafter client, or ``None`` when it is unusable.

        Resolves the ``voice_drafter`` role via :meth:`for_role` (so it inherits
        per-stage routing and the ``Intimate``-never-cloud gate), then returns it
        only when its provider is :attr:`available` (key + consent for a cloud
        provider, a reachable server with the configured model for Ollama).
        When unavailable it returns ``None`` so the desk falls back to
        deterministic rendering rather than erroring — enabling live voicing
        when a provider is configured while preserving the historical stub
        behaviour otherwise (#658).

        Args:
            router: The run's :class:`ModelRouter`.
            author: Author-subsystem config for the ``voice_model`` fallback.
            tier: The fragment's privacy tier (gated by the chokepoint) —
                required (#1948); ``None`` is gated as ``Intimate``.
            may_serve: Optional stricter readiness check that replaces
                :attr:`available`, such as the MCP server's pinned-model rule
                (#1849). ``None`` keeps :attr:`available`.

        Returns:
            A usable :class:`AuthorLLMClient`, or ``None``.

        Raises:
            IntimateRoutingError: Propagated from :meth:`for_role` when an
                ``Intimate`` role is cloud with no local fallback.
        """
        client = cls.for_role(router, VOICE_DRAFTER_ROLE, author=author, tier=tier)
        if may_serve is None:
            return client if client.available else None
        return client if may_serve(client._provider) else None

    @property
    def available(self) -> bool:
        """Whether the wrapped provider can serve a call right now.

        Delegates to the provider's own readiness check (API key + cloud
        consent, or a reachable local server with the configured model).
        """
        return self._provider.available

    @property
    def holds_a_shape(self) -> bool:
        """Whether the wrapped provider can be held to a JSON schema (#2487)."""
        return isinstance(self._provider, JSONProvider)

    def complete(self, prompt: str, *, max_tokens: int | None = None) -> str:
        """Return the completion text for *prompt*.

        Args:
            prompt: The prompt to send.
            max_tokens: Optional output-token ceiling.

        Returns:
            The provider's completion text.
        """
        return self._provider.complete(prompt, max_tokens=max_tokens).text

    def complete_with_usage(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        """Return the full completion (text + token usage) for *prompt*.

        Unlike :meth:`complete` (which yields only the text and is kept stable
        for existing callers), this exposes the SDK's token usage so the desk
        can surface a run's cost and cache-hit rate. A static *system* prefix is
        sent as an ephemeral cached block by a cloud provider that supports it
        (#474); Ollama prepends it to the dynamic prompt without caching.

        Args:
            prompt: The dynamic user prompt.
            system: Optional static system prefix to cache.
            max_tokens: Optional output-token ceiling.

        Returns:
            The provider's :class:`Completion`, carrying text and
            :attr:`~Completion.usage`.
        """
        return self._provider.complete(
            prompt,
            system=system,
            max_tokens=max_tokens,
        )

    def complete_shaped(
        self,
        prompt: str,
        *,
        system: str,
        schema: JSONSchema,
        max_tokens: int | None = None,
    ) -> Completion:
        """Return the completion for *prompt*, held to *schema* (#2487).

        Args:
            prompt: The dynamic user prompt, which describes the shape too.
            system: The static prefix, sent ahead of it.
            schema: What the answer must look like.
            max_tokens: Optional output-token ceiling.

        Returns:
            The provider's :class:`Completion`, whose text is JSON.
        """
        return complete_json(
            self._provider,
            f"{system}\n\n{prompt}",
            schema=schema,
            max_tokens=max_tokens,
        )
