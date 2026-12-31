"""Recursive / batch orchestration for LLM-based fragment classification.

Owns the :class:`LLMClassifier` that wires the prompt, provider,
parsing, and FEAT-017 confidence-bias submodules together. Handles the
retry loop, batch concurrency, and OPS-003 structured logging so the
collaborators can stay pure.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
import yaml

from creek.classify.llm.answer_schema import CLASSIFICATION_SCHEMA
from creek.classify.llm.batch import run_batch
from creek.classify.llm.calibration import _apply_wavelength
from creek.classify.llm.parsing import (
    _apply_audience,
    _apply_frequency,
    _apply_praxis,
    _apply_praxis_explanation,
    _apply_praxis_type,
    _apply_texture,
    _apply_voice,
    _split_reasoning_and_yaml,
    validate_response,
)
from creek.classify.llm.prompts import build_classification_prompt
from creek.classify.llm.providers import (
    Completion,
    ProviderRateLimitError,
    RequestKeyRejectedError,
    build_provider,
    cloud_warning,
    provider_display_name,
    provider_is_cloud,
)
from creek.classify.structured import complete_json, complete_prompt
from creek.models import PraxisPotential

if TYPE_CHECKING:
    from creek.classify.llm.base import LLMProvider
    from creek.classify.structured import JSONSchema
    from creek.config import LLMConfig
    from creek.models import Fragment

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMClassificationResult:
    """Outcome of a single FEAT-017 two-step classification call.

    Attributes:
        fragment: The fragment with updated classification fields.
            When the call short-circuits (provider unavailable, retries
            exhausted), this is the input fragment unchanged.
        reasoning: Reasoning preamble emitted by the model before the
            YAML payload. Empty when the model produced pure YAML (the
            pre-FEAT-017 response shape) or the call short-circuited.
            Truncation / tier-routing is the engine's responsibility,
            not this dataclass's — the raw trace lives here.
        succeeded: ``True`` when the LLM actually classified the
            fragment; ``False`` when the call short-circuited (provider
            unavailable or all retries exhausted) and ``fragment`` is the
            input returned unchanged. Lets the engine avoid stamping
            ``classification_method: llm`` on a failed call (#744).
        failure: Why the last attempt gave no verdict, redacted as the log
            record is; empty on success.
    """

    fragment: Fragment
    reasoning: str
    succeeded: bool = True
    failure: str = ""


class LLMClassifier:
    """LLM classifier for Creek fragments.

    Dispatches classification requests to either a local Ollama instance
    (default) or the Anthropic cloud API (``config.provider ==
    "anthropic"``).  Falls back gracefully when the configured provider
    is unreachable, returning fragments unchanged with a warning.

    Attributes:
        config: The LLM configuration specifying provider, model, etc.
        asked: Whether a prompt was handed to this classifier's provider,
            answered or not. Only ever set, never cleared, so concurrent
            workers may set it freely. A classify pass reads it to report
            whether it used a second route (#1921).
    """

    MAX_RETRIES: int = 3
    """Maximum retry attempts for failed LLM calls."""

    RETRY_DELAY: float = 1.0
    """Seconds to wait between retries."""

    RATE_LIMIT_DELAY: float = 0.1
    """Seconds between batch request submissions."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        provider: LLMProvider | None = None,
        available: bool | None = None,
    ) -> None:
        """Initialize the LLM classifier.

        The backend is selected by :func:`build_provider` and constructed
        lazily on first use, so a classifier can be built even when a cloud
        provider's credentials are absent (availability then reports
        ``False``). When a cloud provider is configured, the egress warning is
        logged immediately — driven off the provider registry's ``is_cloud``
        flag, never a string compare — so operators see it before the first
        call.

        Args:
            config: LLM provider configuration (provider, model, URL, etc.).
            provider: An already-built provider to use instead of building one
                from *config* — a writer's request-scoped provider (ADR-0015).
                ``None`` builds from *config*, as before.
            available: A caller's availability verdict, or ``None`` to probe.
                ``False`` marks the classifier unavailable without building or
                dialling anything, so every fragment routed to it is returned
                unchanged.
        """
        self.config = config
        self.asked = False
        self._available: bool | None = available
        self._provider_instance: LLMProvider | None = provider
        if provider_is_cloud(config.provider):
            logger.warning(cloud_warning(provider_display_name(config.provider)))

    def _provider(self) -> LLMProvider:
        """Lazily build and cache the configured provider.

        Thread-safety: this is an unlocked check-then-set on
        ``self._provider_instance`` (and ``.available`` memoises similarly), so a
        classifier **must be pre-warmed serially before any concurrent use** —
        call :attr:`available` (or ``_provider()``) once on the main thread
        first. The concurrent classify path (#764) relies on
        ``_assert_classifiers_available`` doing exactly that before spinning up
        worker threads; a future concurrent caller that skips that pre-warm would
        reintroduce a double-build data race here.

        Returns:
            The cached :class:`LLMProvider` instance.

        Raises:
            RuntimeError: If a cloud provider's prerequisites are unmet; the
                caller (:meth:`_check_availability`) catches this to degrade
                gracefully.
            ValueError: If ``config.provider`` names no registered backend.
        """
        if self._provider_instance is None:
            self._provider_instance = build_provider(self.config)
        return self._provider_instance

    @property
    def available(self) -> bool:
        """Whether the configured LLM provider is reachable.

        For Ollama, checks the HTTP health endpoint; for a cloud provider,
        validates that the required environment variables are present.

        Returns:
            ``True`` if the provider responded successfully.
        """
        if self._available is None:
            self._available = self._check_availability()
        return self._available

    def _check_availability(self) -> bool:
        """Check if the configured LLM provider is reachable.

        Building a cloud provider validates its environment and may raise;
        that is caught here and reported as unavailable rather than
        propagating, preserving the pipeline's graceful-degradation contract.

        Returns:
            ``True`` if the provider is ready to service requests.
        """
        try:
            provider = self._provider()
        except RuntimeError as exc:
            logger.warning("LLM provider not available: %s", type(exc).__name__)
            return False
        return provider.available

    def _invoke_llm(
        self,
        prompt: str,
        schema: JSONSchema | None = None,
        *,
        max_tokens: int | None = None,
    ) -> str:
        """Dispatch a prompt to the configured provider.

        Args:
            prompt: The fully-formatted prompt, which may carry its answer's
                shape (:class:`~creek.classify.structured.ShapedPrompt`).
            schema: The shape to hold the answer to, where the provider can.
            max_tokens: Room for the answer. ``None`` keeps the provider's own.

        Returns:
            Raw response text from the provider.
        """
        provider = self._provider()
        self.asked = True
        if schema is None:
            return complete_prompt(provider, prompt, max_tokens=max_tokens).text
        return complete_json(
            provider, prompt, schema=schema, max_tokens=max_tokens
        ).text

    def invoke_prompt(self, prompt: str, *, max_tokens: int | None = None) -> str:
        """Public dispatch helper for callers outside classification.

        Wraps :meth:`_invoke_llm` so consumers (e.g. the draft generator)
        can route prompts through the configured provider without
        depending on a private name.

        Args:
            prompt: The fully-formatted prompt.
            max_tokens: Room for the answer. ``None`` keeps the provider's own.

        Returns:
            Raw response text from the provider.
        """
        return self._invoke_llm(prompt, max_tokens=max_tokens)

    def invoke_prompt_with_metadata(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
    ) -> Completion:
        """Dispatch a prompt and return its text plus stop reason.

        The draft pipeline routes through this method so it can detect a
        ``max_tokens`` truncation and warn the operator instead of saving
        a silently cut-off essay. The classification path keeps calling
        :meth:`invoke_prompt`, which discards the stop reason.

        Ollama does not expose a stop reason, so its responses default to
        ``"end_turn"``; only a cloud provider can report ``"max_tokens"``.

        Args:
            prompt: The fully-formatted prompt.
            max_tokens: Maximum tokens to request from the provider.
                ``None`` keeps the provider's default ceiling. Ignored by
                the Ollama path.

        Returns:
            A :class:`Completion` with the response text and the stop reason.
        """
        return self._provider().complete(prompt, max_tokens=max_tokens)

    def _build_prompt(
        self,
        fragment: Fragment,
        content: str = "",
    ) -> str:
        """Build the FEAT-017 two-step classification prompt for a fragment.

        Thin wrapper around
        :func:`creek.classify.llm.prompts.build_classification_prompt`
        kept on the class so existing tests that call
        ``classifier._build_prompt(...)`` continue to work unchanged.

        Args:
            fragment: The fragment to classify.
            content: Optional content text for the fragment.

        Returns:
            The formatted prompt string.
        """
        return build_classification_prompt(self.config, fragment, content)

    def validate_response(self, response_text: str) -> dict[str, object]:
        """Parse and strictly validate a YAML response from the LLM.

        Thin wrapper around
        :func:`creek.classify.llm.parsing.validate_response` kept on the
        class so existing callers and tests can call
        ``classifier.validate_response(...)`` unchanged.

        Args:
            response_text: Raw YAML text from the LLM.

        Returns:
            Parsed dictionary with classification data.

        Raises:
            ValueError: If the text is not a single YAML dict, or
                contains undocumented top-level keys.
        """
        return validate_response(response_text)

    def _apply_classification(
        self,
        fragment: Fragment,
        data: dict[str, object],
        content: str = "",
    ) -> Fragment:
        """Apply parsed LLM classification data to a fragment.

        Args:
            fragment: The original fragment.
            data: Parsed classification dict from ``validate_response``.
            content: The text that was read.

        Returns:
            A new fragment with updated classification fields — or
            **the same object** when the response carried nothing that
            changed it, which callers read as "this run marked nothing".
        """
        updates: dict[str, object] = {}
        # Issue #1637: the frequency block needs the one the fragment already
        # carries — a response whose ``frequency:`` mapping names no ``primary``
        # (or names junk) must not replace a recorded one with the sentinel. It
        # is the last legacy writer on this path to stop rebuilding wholesale;
        # unlike its siblings it cannot route through
        # ``evidence.layer_determined_over``, because ``secondary`` is a list
        # whose empty default is a deliberate clear rather than a silence.
        _apply_frequency(data, updates, fragment.frequency)
        # Issue #1421: the wavelength block merges axis-by-axis for the same
        # reason the voice block does — a response naming only ``phase`` must
        # not blank a recorded ``descriptor``/``color``/``mode``, and the
        # FEAT-017 confidence downgrade must drop the model's noisy pick
        # rather than the evidence a previous run established.
        _apply_wavelength(
            data,
            updates,
            fragment.wavelength,
            unclassified_threshold=self.config.unclassified_threshold,
            content=content,
        )
        # Issue #1331: the voice block merges axis-by-axis, so it needs the
        # one the fragment already carries — a response that names only
        # ``voice_register`` must not null a persisted ``confidence``, which
        # is half the INTIMATE privacy trigger.
        _apply_voice(data, updates, fragment.voice)
        # Issue #2158: the audience axis rides in the ``voice`` section and has
        # no other producer; a silent or off-vocabulary answer writes nothing.
        _apply_audience(data, updates, str(fragment.source.platform))
        # Issue #877: ``praxis_potential`` is monotone, so the merge needs
        # the verdict the fragment already carries — a model answering
        # ``latent`` for an ``explicit`` fragment must lose. ``_apply_praxis``
        # routes that through ``praxis_pass.escalate``; since #2158 it is the
        # axis's only producer. The
        # ``PraxisPotential(...)`` coercion is required because
        # ``Fragment.model_config`` sets ``use_enum_values=True``, so the
        # attribute is a plain ``str`` at runtime.
        _apply_praxis(data, updates, PraxisPotential(fragment.praxis_potential))
        # Issue #2186: the page type (and so the 04-Praxis folder) is the
        # model's too; no keyword map reads it off the body.
        _apply_praxis_type(data, updates, fragment.praxis_type)
        _apply_praxis_explanation(data, updates)
        # Issue #878: ``emotional_texture`` merges as a union, so it needs the
        # list the fragment already carries — a model that saw only part of a
        # long fragment must not be able to delete a tag an earlier run (or the
        # operator) recorded. Copied into a fresh ``list`` so the merge can
        # never alias, and therefore never mutate, the input fragment's field.
        _apply_texture(data, updates, fragment.emotional_texture.copy())
        if not updates:
            return fragment
        return fragment.model_copy(update=updates)

    def classify(
        self,
        fragment: Fragment,
        content: str = "",
    ) -> Fragment:
        """Classify a fragment using the configured LLM provider.

        Back-compat wrapper around :meth:`classify_with_reasoning` that
        drops the reasoning trace. Existing callers that only need the
        Fragment continue to work unchanged. New callers (e.g. the
        classification engine in :mod:`creek.classify.classify_engine`)
        should call :meth:`classify_with_reasoning` so the reasoning
        can be persisted alongside the classification.

        Args:
            fragment: The fragment to classify.
            content: Optional content text for the fragment.

        Returns:
            The fragment with updated classification fields.
        """
        return self.classify_with_reasoning(fragment, content).fragment

    def classify_with_reasoning(
        self,
        fragment: Fragment,
        content: str = "",
    ) -> LLMClassificationResult:
        """Run the FEAT-017 two-step pipeline and return Fragment + reasoning.

        Builds the two-step prompt, dispatches it to the configured
        provider (Ollama or Anthropic), splits the response into a
        reasoning preamble and YAML payload, parses the YAML, and
        applies the classification. Retries on failure up to
        ``MAX_RETRIES`` times. Returns the fragment unchanged with an
        empty reasoning trace if the provider is unavailable or all
        retries are exhausted.

        A writer's request-scoped key refused by its vendor is a
        failure that is never retried (#1877): every further call would be
        refused the same way, so the attempt is logged once and the typed
        error propagates to end the run. A local model that ran out of time is
        not asked the same thing again either (#2404); the fragment is left as
        it was and the run goes on.

        Args:
            fragment: The fragment to classify.
            content: Optional content text for the fragment.

        Returns:
            :class:`LLMClassificationResult` carrying the updated
            fragment and the raw reasoning trace (empty when the call
            short-circuited or the model returned pure YAML).

        Raises:
            RequestKeyRejectedError: When the vendor refuses the writer's
                request-scoped key (``401``/``403``).
        """
        if not self.available:
            logger.warning(
                "LLM provider unavailable — returning fragment '%s' unchanged",
                fragment.title,
            )
            return LLMClassificationResult(
                fragment=fragment, reasoning="", succeeded=False
            )

        prompt = self._build_prompt(fragment, content)
        failure = ""

        for attempt in range(self.MAX_RETRIES):
            try:
                raw = self._invoke_llm(prompt, CLASSIFICATION_SCHEMA)
                reasoning, yaml_text = _split_reasoning_and_yaml(raw)
                data = self.validate_response(yaml_text)
            except RequestKeyRejectedError as exc:
                self._log_failed_attempt(fragment, attempt, exc)
                raise
            except (
                httpx.HTTPError,
                RuntimeError,
                ValueError,
                yaml.YAMLError,
            ) as exc:
                self._log_failed_attempt(fragment, attempt, exc)
                failure = str(exc)
                if self._would_time_out_again(exc):
                    break
                if attempt < self.MAX_RETRIES - 1:
                    time.sleep(self._retry_delay_for(exc))
            else:
                # _apply_classification is a pure transform (no network I/O)
                # and lives in the else block intentionally: a failure here
                # is a programmer error, not a transient LLM/network glitch,
                # so it should propagate instead of triggering a retry.
                return LLMClassificationResult(
                    fragment=self._apply_classification(fragment, data, content),
                    reasoning=reasoning,
                )

        logger.error(
            "[fragment=%s path=%s provider=%s] "
            "All retries exhausted after %d attempt(s) for '%s' — returning unchanged",
            fragment.id,
            fragment.source.original_file or "<inline>",
            self.config.provider,
            attempt + 1,
            fragment.title,
        )
        return LLMClassificationResult(
            fragment=fragment, reasoning="", succeeded=False, failure=failure
        )

    def _would_time_out_again(self, exc: Exception) -> bool:
        """Report whether *exc* is a local model that needs longer than it has.

        The same prompt on the same computer takes the same time, so asking
        again spends the whole wait again for nothing. A remote service may
        only have been busy, and is asked again.

        Args:
            exc: What the attempt raised.

        Returns:
            ``True`` for a timeout from the ``ollama`` provider.
        """
        return self.config.provider == "ollama" and isinstance(
            exc, httpx.TimeoutException
        )

    def _log_failed_attempt(
        self, fragment: Fragment, attempt: int, exc: Exception
    ) -> None:
        """Log one failed classify attempt (OPS-003).

        Includes the fragment ID and source path so the operator can find the
        failing fragment quickly when scanning logs; the prefix tag matches
        the OPS-003 convention. *exc* is rendered with ``%s``: provider errors
        reach here already redacted (``providers._error_detail``), which is
        what keeps a request-scoped key's vendor message out of this record.

        Args:
            fragment: The fragment whose classification failed.
            attempt: The zero-based attempt index.
            exc: The exception that failed the attempt.
        """
        logger.warning(
            "[fragment=%s path=%s provider=%s] "
            "Classify attempt %d/%d failed for '%s': %s",
            fragment.id,
            fragment.source.original_file or "<inline>",
            self.config.provider,
            attempt + 1,
            self.MAX_RETRIES,
            fragment.title,
            exc,
        )

    def _retry_delay_for(self, exc: Exception) -> float:
        """Resolve the backoff before the next retry attempt.

        Honors the server's ``Retry-After`` hint on a rate-limited call —
        retrying sooner than the server asked makes the rate-limiting worse —
        clamped to at least :attr:`RETRY_DELAY` so a tiny hint never speeds
        retries up beyond the fixed baseline. Every other failure keeps the
        historical fixed delay.

        Args:
            exc: The exception that failed the attempt.

        Returns:
            Seconds to sleep before the next attempt.
        """
        if isinstance(exc, ProviderRateLimitError) and exc.retry_after is not None:
            return max(exc.retry_after, self.RETRY_DELAY)
        return self.RETRY_DELAY

    def classify_batch(
        self,
        fragments: list[Fragment],
        *,
        progress: bool = True,
    ) -> list[Fragment]:
        """Classify a batch of fragments with concurrency and progress.

        Delegates the thread-pool driver to
        :func:`creek.classify.llm.batch.run_batch`; this method handles
        the empty-list and provider-unavailable short-circuits so the
        driver stays focused on the happy path.

        Args:
            fragments: Fragments to classify.
            progress: Whether to show a tqdm progress bar.

        Returns:
            List of classified fragments in the same order.
        """
        if not fragments:
            return []

        if not self.available:
            logger.warning(
                "LLM provider unavailable — returning %d fragments unchanged",
                len(fragments),
            )
            return fragments.copy()

        return run_batch(self, fragments, progress=progress)


__all__ = [
    "LLMClassificationResult",
    "LLMClassifier",
]
