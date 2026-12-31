"""LLM client adapters for the Creek classification pipeline.

Wraps the two supported provider backends:

- :class:`AnthropicProvider` — the official Anthropic SDK, opt-in via
  ``ANTHROPIC_API_KEY`` and an explicit ``CREEK_ANTHROPIC_CONSENT``
  acknowledgement that fragment content is leaving the device.
- :func:`call_ollama` / :func:`check_ollama_available` — the local
  HTTP API exposed by Ollama, used as the default.

Both providers raise plain :class:`RuntimeError` on failure so the
orchestrator's retry loop can react without provider-specific
exception handling.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from typing import TYPE_CHECKING, Final, TypeVar

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from creek.classify.llm.completion import AnthropicCompletion, Completion
from creek.classify.llm.consent import (
    cloud_warning,
    consent_error_message,
    has_cloud_consent,
    require_cloud_consent,
)
from creek.classify.llm.local_boundary import (
    OLLAMA_CLOUD,
    NonLoopbackOllamaError,
    environment_ca_trust,
    is_loopback_url,
    loopback_only_enforced,
    ollama_get,
    ollama_post,
)
from creek.classify.llm.pool_admission import PoolAdmissionRefusedError
from creek.classify.llm.pool_attestation import attested_report
from creek.classify.llm.pool_attested import (
    PoolVendorRateLimitedError,
    call_attested_pool,
)
from creek.classify.llm.pool_boundary import (
    POOL_REQUEST_ID_HEADER,
    POOL_REQUEST_TIMEOUT,
    PoolBoundaryError,
    PoolPromptTooLongError,
    admit_pool_url,
    attesting_sidecar_mode,
    pool_generate,
    pool_list_models,
    pool_prompt_within_cap,
    pool_response_ok,
    require_pool_request,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    import anthropic
    import openai
    from google import genai

    from creek.classify.llm.base import LLMProvider
    from creek.classify.llm.request_key import RequestKey
    from creek.classify.structured import JSONSchema
    from creek.config import LLMConfig

logger = logging.getLogger(__name__)

# ``AnthropicCompletion`` is the deprecated alias for :class:`Completion`,
# imported here so the historical path
# ``from creek.classify.llm.providers import AnthropicCompletion`` keeps
# resolving after the type moved to :mod:`creek.classify.llm.completion` (#604).
__all__ = [
    "ANTHROPIC_CLOUD_WARNING",
    "DEFAULT_MODELS",
    "POOL_IDENTITY_SCHEME",
    "PROVIDER_CALL_FAILURES",
    "AnthropicCompletion",
    "AnthropicProvider",
    "Completion",
    "EnclaveAttestationError",
    "EnclaveProvider",
    "GeminiProvider",
    "OllamaProvider",
    "OpenAIProvider",
    "PoolIdentityError",
    "PoolProvider",
    "ProviderRateLimitError",
    "RequestKeyRejectedError",
    "build_provider",
    "call_enclave",
    "call_pool",
    "check_pool_available",
    "cloud_warning",
    "known_providers",
    "pool_identity_digest",
    "pool_identity_matches",
    "provider_display_name",
    "provider_egresses",
    "provider_intimate_eligible",
    "provider_is_cloud",
    "reported_pool_identity",
    "stage_egresses",
    "verify_enclave_attestation",
]


ANTHROPIC_CLOUD_WARNING: str = cloud_warning("Anthropic")
"""Deprecated: the cloud-egress warning bound to Anthropic.

Retained for back-compat; new code should call
:func:`creek.classify.llm.consent.cloud_warning` with the active provider name.
"""


def _resolve_configured_model(configured: str | None, default: str) -> str:
    """Resolve a provider's model id from the config value and its own default.

    "Unset" is explicit — ``None`` or blank — never a sentinel match against
    another module's default literal, so each provider's resolution cannot be
    broken by a change to ``LLMConfig``'s declared default and an explicit
    model id is always honored verbatim.

    Args:
        configured: The ``LLMConfig.model`` value (``None`` means unset).
        default: The calling provider's own default model id.

    Returns:
        *configured* stripped when it holds a non-blank value, else *default*.
    """
    model = (configured or "").strip()
    return model or default


def _effective_key_env(config: LLMConfig, default: str) -> str:
    """Return the env var name holding this stage's API key (BYOK-aware).

    The BYOK override (``config.api_key_env``) when set, else the provider's
    *default* env var. Returns a variable **name**, never a key value — the key
    itself always stays in the environment.

    Args:
        config: The stage's LLM configuration.
        default: The provider's default key env var (e.g. ``ANTHROPIC_API_KEY``).

    Returns:
        The environment-variable name to read the API key from.
    """
    return config.api_key_env or default


def _read_key_env(env_var: str) -> str:
    """Read an API key from *env_var*, raising ``RuntimeError`` if unset.

    Used at lazy client-build time so a var that was present at construction but
    cleared before first use fails with the module's normal ``RuntimeError``
    rather than a raw ``KeyError``. The key value is never logged.

    Args:
        env_var: The environment variable name holding the key.

    Returns:
        The API key value.

    Raises:
        RuntimeError: When *env_var* is unset or blank.
    """
    key = os.environ.get(env_var, "").strip()
    if not key:
        msg = f"{env_var} environment variable is not set"
        raise RuntimeError(msg)
    return key


_HTTP_TOO_MANY_REQUESTS: int = 429
"""The HTTP status code for a rate-limited request."""


class ProviderRateLimitError(RuntimeError):
    """A vendor rate-limit (429) response, with the server's backoff hint.

    Subclasses :class:`RuntimeError` so every existing retry/except path keeps
    catching it; the message stays redacted to the exception type name like
    any other provider error. The only extra information carried is the
    ``Retry-After`` value — never request state or response bodies — so the
    retry loop can honor the server's backoff instead of retrying blind.

    Attributes:
        retry_after: Seconds the server asked clients to wait before retrying,
            or ``None`` when the response carried no usable hint.
    """

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        """Store the redacted message and the optional backoff hint.

        Args:
            message: The redacted, provider-prefixed error message.
            retry_after: Seconds from the response's ``Retry-After`` header,
                or ``None`` when absent.
        """
        super().__init__(message)
        self.retry_after = retry_after


class RequestKeyRejectedError(RuntimeError):
    """The vendor refused a writer's request-scoped key (``401``/``403``, #1877).

    A revoked or mistyped key fails every call it makes the same way, so
    retrying it only multiplies vendor calls: the classification retry loop
    treats this as fatal for the whole run rather than one fragment's bad luck.
    Raised only for a call that carried a request key (ADR-0015); the
    operator's own key keeps the historical retried :class:`RuntimeError`.

    Subclasses :class:`RuntimeError` so every existing ``except RuntimeError``
    path still catches it. The message is the same status-only redaction
    :func:`_error_detail` gives any request-scoped failure, and the vendor
    error is never chained.
    """


REQUEST_KEY_REJECTED_REASON: Final[str] = (
    "the writer's request-scoped provider key was refused by its vendor"
)
"""Why a request-keyed pass stopped on :class:`RequestKeyRejectedError` (#1877).

Fixed text: never the key, the vendor's message or its status. ``creek.classify``
and ``creek.draft`` both answer it (#2073), and the ``/v1`` job worker matches
this exact string to publish ``failure_code: request_key_rejected``, so it is a
constant, not prose. It lives beside the exception rather than in either tool
module, so neither tool has to import the other (#1772).
"""

PROVIDER_CALL_FAILURES: Final[tuple[type[Exception], ...]] = (
    RuntimeError,
    httpx.HTTPError,
)
"""What a dialled provider raises when the call fails, for an ``except`` clause.

The cloud SDK adapters here raise ``RuntimeError`` (and its subclasses
:class:`ProviderRateLimitError`, :class:`RequestKeyRejectedError` and the
router's ``IntimateRoutingError``); :class:`OllamaProvider` lets ``httpx``
raise, and :class:`~creek.classify.llm.local_boundary.NonLoopbackOllamaError`
is an ``httpx.TransportError``. ``httpx.HTTPError`` is not a ``RuntimeError``,
so a surface that caught only the latter let an Ollama failure escape: FastMCP
served it, URL included, as ``isError`` text, and ``/v1`` answered ``500``
instead of its retryable ``503`` (#2073, #2083).

A surface that must catch provider failures catches this tuple, so the next
transport swap moves one line. It lives here rather than in a tool module so no
tool imports another (#1772). Order a narrower clause for a subclass that wants
its own answer (a cap, a refused key) *before* the one that catches this.
"""


def _retry_after_seconds(exc: object) -> float | None:
    """Extract a ``Retry-After`` hint (in seconds) from a vendor exception.

    Every supported SDK attaches the underlying ``httpx.Response`` to its
    rate-limit exception; the header is read defensively so a missing
    response, missing header, or HTTP-date form (which ``float`` rejects)
    degrades to ``None`` rather than raising.

    Args:
        exc: The vendor SDK exception.

    Returns:
        The non-negative seconds value, or ``None`` when unavailable.
    """
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        return None
    raw = headers.get("retry-after")
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None


_ERROR_DETAIL_MAX_CHARS: int = 500
"""Cap on the API error message surfaced in a wrapped ``RuntimeError``."""

_CLIENT_ERROR_MIN: int = 400
"""Inclusive lower bound of the HTTP client-error (4xx) range."""

_SERVER_ERROR_MIN: int = 500
"""Exclusive upper bound of the 4xx range / start of the 5xx server range."""


def _error_status(exc: Exception) -> int | None:
    """Return the integer HTTP status of a provider SDK error, if it exposes one.

    Reads ``status_code`` (Anthropic / OpenAI) then ``code`` (Gemini); anything
    non-integer (or absent) yields ``None`` so callers fail closed to the most
    redacted form.

    Args:
        exc: The vendor SDK exception.

    Returns:
        The HTTP status as an ``int``, or ``None`` when unavailable.
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "code", None)
    return status if isinstance(status, int) else None


def _error_detail(exc: Exception, *, request_scoped: bool = False) -> str:
    """Return a redaction-safe detail string for a provider SDK error.

    Two tiers, by HTTP status:

    - **4xx client errors** — the API's own ``message`` is surfaced (collapsed
      and length-capped) after the status. A 4xx message is an API-side
      description of what is wrong with the *request or account* — "credit
      balance too low", an invalid model id, a bad parameter — never the prompt
      or fragment content, and never the API key (which lives only in request
      headers). This is what turns an opaque ``BadRequestError`` into an
      actionable cause.
    - **5xx / unknown** — status only (or nothing). Server-error bodies are
      opaque and may carry unredacted internals, so they stay redacted.

    A request-scoped key (ADR-0015) gets the status only, at every tier: a
    vendor's 401 message can quote part of the key it rejected (OpenAI's
    ``Incorrect API key provided: sk-...``), and that key is the writer's, not
    the operator's, so no part of it may reach a log or an error body.

    Args:
        exc: The vendor SDK exception.
        request_scoped: Whether the failing call carried a request-scoped key.

    Returns:
        A suffix ready to append after the exception type name — one of
        ``" (HTTP <s>): <message>"``, ``" (HTTP <s>)"``, or ``""``.
    """
    status = _error_status(exc)
    if status is None:
        return ""
    if request_scoped or not _CLIENT_ERROR_MIN <= status < _SERVER_ERROR_MIN:
        return f" (HTTP {status})"
    message = getattr(exc, "message", None)
    if not isinstance(message, str) or not message.strip():
        return f" (HTTP {status})"
    collapsed = " ".join(message.split())
    if len(collapsed) > _ERROR_DETAIL_MAX_CHARS:
        collapsed = collapsed[:_ERROR_DETAIL_MAX_CHARS] + "…"
    return f" (HTTP {status}): {collapsed}"


def _chain_is_safe(exc: Exception) -> bool:
    """Whether the SDK error may remain as the wrapped ``RuntimeError.__cause__``.

    True only for 4xx client errors — the same tier whose ``message``
    :func:`_error_detail` already surfaces, so the chain exposes nothing the
    message does not. For 5xx / unknown errors the body is deliberately
    withheld, so the caller suppresses the chain (``raise … from None``) to keep
    that redaction airtight even if a future caller logs with
    ``logging.exception`` / ``exc_info=True`` (which would otherwise render
    ``__cause__``).

    Args:
        exc: The vendor SDK exception.

    Returns:
        ``True`` when *exc* carries a 4xx status, else ``False``.
    """
    status = _error_status(exc)
    return status is not None and _CLIENT_ERROR_MIN <= status < _SERVER_ERROR_MIN


def _safe_cause(exc: Exception, request_key: RequestKey | None) -> Exception | None:
    """Return the cause a wrapped provider error may keep, or ``None``.

    The 4xx chain :func:`_chain_is_safe` admits carries the vendor's message,
    which a request-scoped key's error must not (see :func:`_error_detail`), so
    a request-scoped call never keeps a cause.

    Args:
        exc: The vendor SDK exception.
        request_key: The request-scoped key the call carried, or ``None``.

    Returns:
        *exc* when the chain is safe to keep, else ``None``.
    """
    if request_key is not None or not _chain_is_safe(exc):
        return None
    return exc


_KEY_REJECTED_STATUSES: Final[frozenset[int]] = frozenset({401, 403})
"""Statuses with which a vendor refuses the credential itself."""


def _request_key_rejected(exc: Exception, request_key: RequestKey | None) -> bool:
    """Return whether *exc* is the vendor refusing a writer's request key.

    Args:
        exc: The vendor SDK exception.
        request_key: The request-scoped key the call carried, or ``None``.

    Returns:
        ``True`` only for a ``401``/``403`` on a request-scoped call.
    """
    return request_key is not None and _error_status(exc) in _KEY_REJECTED_STATUSES


def _wrapped_vendor_error(
    exc: Exception,
    vendor: str,
    *,
    rate_limited: bool,
    request_key: RequestKey | None,
) -> tuple[Exception, Exception | None]:
    """Build the error a failed vendor call is re-raised as, and its cause.

    The caller must raise the result *after* its ``except`` block: raised
    inside it, Python attaches the vendor error as ``__context__`` whatever the
    ``from`` clause says, and that error's request headers carry the key.

    Args:
        exc: The vendor SDK exception.
        vendor: Display name of the vendor (e.g. ``"OpenAI"``).
        rate_limited: Whether *exc* is the vendor's rate-limit error.
        request_key: The request-scoped key the call carried, or ``None``.

    Returns:
        The wrapped error and the cause it may keep (``None`` to suppress it).
    """
    name = type(exc).__name__
    if rate_limited:
        msg = f"{vendor} API call rate-limited: {name}"
        return ProviderRateLimitError(msg, retry_after=_retry_after_seconds(exc)), None
    detail = _error_detail(exc, request_scoped=request_key is not None)
    msg = f"{vendor} API call failed: {name}{detail}"
    if _request_key_rejected(exc, request_key):
        return RequestKeyRejectedError(msg), None
    return RuntimeError(msg), _safe_cause(exc, request_key)


def _request_key_prerequisite(
    request_key: RequestKey, provider_name: str
) -> str | None:
    """Return why a request-scoped key cannot serve this provider, or ``None``.

    A request key is its own consent: the writer sent their own key for this
    one request, so the operator's consent variables and the managed-vault
    latch (#1864), which govern the *operator's* key, are not consulted. That
    is the whole exception ADR-0015 makes, and it is narrow by construction —
    only :func:`creek_mcp.model_pin.build_request_scoped_provider` passes a
    key, and only on a managed vault. The environment is never read, so an
    operator key can never stand in for a writer's.

    Args:
        request_key: The writer's key.
        provider_name: This provider's display name.

    Returns:
        ``None`` when the key is non-empty; otherwise a fixed message that
        names the provider and never the key.
    """
    if request_key.reveal():
        return None
    return f"a request-scoped {provider_name} key is empty"


ANTHROPIC_DEFAULT_BASE_URL: Final[str] = "https://api.anthropic.com"
"""Anthropic's own API host; the only destination a writer's key is sent to."""

OPENAI_DEFAULT_BASE_URL: Final[str] = "https://api.openai.com/v1"
"""OpenAI's own API root; the only destination a writer's key is sent to."""

_ANTHROPIC_AUTH_HEADER: Final[str] = "X-Api-Key"
_OPENAI_AUTH_HEADER: Final[str] = "Authorization"
_ANTHROPIC_CUSTOM_HEADERS_ENV: Final[str] = "ANTHROPIC_CUSTOM_HEADERS"
_OPENAI_CUSTOM_HEADERS_ENV: Final[str] = "OPENAI_CUSTOM_HEADERS"
_OPENAI_ACCOUNT_HEADERS: Final[tuple[str, str]] = (
    "OpenAI-Organization",
    "OpenAI-Project",
)
"""Headers the OpenAI SDK fills from ``OPENAI_ORG_ID`` / ``OPENAI_PROJECT_ID``."""

_OmitT = TypeVar("_OmitT")


def _operator_header_names(env_var: str) -> tuple[str, ...]:
    """Return the header names a vendor SDK will read from *env_var*.

    Both SDKs parse ``<VENDOR>_CUSTOM_HEADERS`` the same way — one
    ``Name: value`` per line, split at the first colon, stripped — and merge the
    result into every request. Only the names are returned; no value is read.

    Args:
        env_var: ``ANTHROPIC_CUSTOM_HEADERS`` or ``OPENAI_CUSTOM_HEADERS``.

    Returns:
        The header names, in the order the variable lists them.
    """
    raw = os.environ.get(env_var)
    if raw is None:
        return ()
    return tuple(
        line.split(":", 1)[0].strip() for line in raw.split("\n") if ":" in line
    )


def _operator_header_overrides(
    env_var: str,
    *,
    auth_header: str,
    auth_value: str,
    omit: _OmitT,
    account_headers: tuple[str, ...] = (),
) -> tuple[dict[str, str], dict[str, _OmitT]]:
    """Return the overrides that keep the operator's headers off a writer's key.

    An operator's environment is the operator's, and a request key is the
    writer's (ADR-0015, #1877): nothing the SDK would add from the environment
    may ride along with it. Two maps, because the SDK offers two seams:

    - **restored**, for the client constructor: a custom header spelled
      exactly as the SDK's own auth header would replace the writer's
      credential, so it is set back to the writer's value there. The
      constructor is used because per-request options are logged at DEBUG by
      the Anthropic SDK, and the credential must never be one of them.
    - **removed**, for each request's ``extra_headers``: every other custom
      header and every *account_headers* entry, mapped to the SDK's ``omit``
      sentinel, which deletes it from the merged request headers.

    Args:
        env_var: The SDK's custom-headers environment variable.
        auth_header: The SDK's auth header name, exactly as it spells it.
        auth_value: That header's value for the writer's key.
        omit: The SDK's ``omit`` sentinel.
        account_headers: Further headers the SDK derives from the environment.

    Returns:
        ``(restored, removed)``.
    """
    names = _operator_header_names(env_var)
    restored = {name: auth_value for name in names if name == auth_header}
    removed = {name: omit for name in (*names, *account_headers) if name != auth_header}
    return restored, removed


# Per-provider default model IDs. This matrix is the ONLY place model literals
# live in the package — provider classes read their ``DEFAULT_MODEL`` from it
# and other modules read the resolved value, never a literal (enforced by
# ``tests/test_no_model_literals.py``). Mirrors CrawDad's ``config.py`` dicts
# so "introduce another model" is a one-place edit in both packages.
DEFAULT_MODELS: dict[str, str] = {
    "anthropic": "claude-sonnet-4-6",
    "enclave": "llama-3.3-70b",
    "gemini": "gemini-3.5-flash",
    "ollama": "mistral",
    OLLAMA_CLOUD: "gpt-oss:120b-cloud",
    "openai": "gpt-5.4",
    "pool": "gpt-oss-120b",
}


class AnthropicProvider:
    """Anthropic API provider for cloud-based fragment classification.

    Sends classification prompts to the Anthropic ``messages`` API using
    the official Python SDK.  The API key is read exclusively from the
    ``ANTHROPIC_API_KEY`` environment variable and is never stored in
    the configuration file, logs, or error messages.

    Attributes:
        config: The LLM configuration specifying model, batch size, etc.
    """

    is_cloud: bool = True
    """Anthropic sends fragment content off-device; gated by consent."""

    intimate_eligible: bool = False
    """A readable cloud vendor may never be shown INTIMATE content."""

    egresses: bool = True
    """The prompt is sent to Anthropic's API; it leaves the device."""

    PROVIDER_NAME: str = "Anthropic"
    """Display name woven into consent and cloud-egress messages."""

    DEFAULT_MODEL: str = DEFAULT_MODELS["anthropic"]
    """Default Anthropic model when the config does not override it."""

    API_KEY_ENV: str = "ANTHROPIC_API_KEY"
    """Environment variable name for the Anthropic API key."""

    CONSENT_ENV: str = "CREEK_ANTHROPIC_CONSENT"
    """Deprecated: the legacy consent variable, still honored as an alias.

    Retained so existing setups and tests that reference
    ``AnthropicProvider.CONSENT_ENV`` keep working; the consent check itself now
    lives in :mod:`creek.classify.llm.consent` and accepts ``CREEK_CLOUD_CONSENT``.
    """

    MAX_TOKENS: int = 1024
    """Maximum tokens requested from the Anthropic API per call."""

    def __init__(
        self, config: LLMConfig, *, request_key: RequestKey | None = None
    ) -> None:
        """Validate environment prerequisites and prepare the client.

        The SDK client itself is instantiated lazily on first use to
        avoid unnecessary network/imports during construction.

        Args:
            config: LLM provider configuration.
            request_key: A writer's request-scoped key (ADR-0015), or ``None``
                for the environment key. With one, the environment is never
                read for a key or for consent: see
                :func:`_request_key_prerequisite`.

        Raises:
            RuntimeError: If the API key or consent environment
                variables are not set.
        """
        self.config = config
        self._request_key = request_key
        unmet = self._missing_prerequisite()
        if unmet is not None:
            raise RuntimeError(unmet)
        self._client: anthropic.Anthropic | None = None
        self._scrubbed_headers: Mapping[str, str | anthropic.Omit] | None = None
        """Per-request header removals for a request-key client, else ``None``."""

    def _missing_prerequisite(self) -> str | None:
        """Return why the Anthropic prerequisites are unmet, or ``None``.

        The API key and the explicit cloud-egress consent are both read from
        the environment at call time, so the check reflects the *current* env
        rather than the env at construction. The key is read from the BYOK
        override env var (``config.api_key_env``) when set, else the default
        ``ANTHROPIC_API_KEY`` — either way from the environment only. The consent
        half delegates to the provider-neutral :mod:`creek.classify.llm.consent`
        gate (#606), which accepts ``CREEK_CLOUD_CONSENT`` or the legacy
        ``CREEK_ANTHROPIC_CONSENT``. :meth:`__init__` raises the returned message;
        :attr:`available` reports whether it is ``None``.

        Returns:
            A human-readable explanation when the key is missing or consent is
            not affirmative; ``None`` when both prerequisites are satisfied.
        """
        if self._request_key is not None:
            return _request_key_prerequisite(self._request_key, self.PROVIDER_NAME)
        key_env = _effective_key_env(self.config, self.API_KEY_ENV)
        if not os.environ.get(key_env, "").strip():
            return (
                f"{key_env} environment variable is not set; "
                "required for the Anthropic provider."
            )
        if not has_cloud_consent():
            return consent_error_message(self.PROVIDER_NAME)
        return None

    @property
    def available(self) -> bool:
        """Whether the Anthropic prerequisites (API key + consent) are met.

        Delegates to :meth:`_missing_prerequisite`, the same check
        :meth:`__init__` enforces, so the :class:`~creek.classify.llm.base.LLMProvider`
        protocol's ``available`` contract reflects the live environment.

        Returns:
            ``True`` when the API key is set and consent is affirmative.
        """
        return self._missing_prerequisite() is None

    @property
    def model(self) -> str:
        """The Anthropic model identifier to use for API calls.

        Falls back to :attr:`DEFAULT_MODEL` when ``config.model`` is unset
        (``None`` or blank); an explicit value is honored verbatim.

        Returns:
            The resolved model identifier.
        """
        return _resolve_configured_model(self.config.model, self.DEFAULT_MODEL)

    @property
    def client(self) -> anthropic.Anthropic:
        """The lazily-initialised Anthropic SDK client.

        With a BYOK override (``config.api_key_env``), the user's key is read
        from that env var and passed explicitly; otherwise the SDK reads
        ``ANTHROPIC_API_KEY`` itself (behaviour unchanged). The key is only ever
        held in memory by the SDK — never logged or persisted.

        Returns:
            An ``anthropic.Anthropic`` client instance.
        """
        if self._client is None:
            import anthropic

            if self._request_key is not None:
                self._client = self._request_key_client()
            elif self.config.api_key_env:
                self._client = anthropic.Anthropic(
                    api_key=_read_key_env(
                        _effective_key_env(self.config, self.API_KEY_ENV)
                    )
                )
            else:
                self._client = anthropic.Anthropic()
        return self._client

    def _request_key_client(self) -> anthropic.Anthropic:
        """Build the client for a writer's key, deaf to the operator's environment.

        The vendor's own base URL is passed explicitly, so
        ``ANTHROPIC_BASE_URL`` cannot send the writer's key to another host,
        and every ``ANTHROPIC_CUSTOM_HEADERS`` entry is removed from each
        request (see :func:`_operator_header_overrides`). The explicit
        ``api_key`` already stops the SDK reading ``ANTHROPIC_AUTH_TOKEN`` or a
        credentials profile.

        Returns:
            An ``anthropic.Anthropic`` client bound to the writer's key.
        """
        import anthropic

        if self._request_key is None:  # pragma: no cover  # no issue: invariant
            msg = "a request-key client needs a request key"
            raise RuntimeError(msg)
        key = self._request_key.reveal()
        restored, self._scrubbed_headers = _operator_header_overrides(
            _ANTHROPIC_CUSTOM_HEADERS_ENV,
            auth_header=_ANTHROPIC_AUTH_HEADER,
            auth_value=key,
            omit=anthropic.omit,
        )
        return anthropic.Anthropic(
            api_key=key,
            base_url=ANTHROPIC_DEFAULT_BASE_URL,
            default_headers=restored or None,
        )

    def call(self, prompt: str) -> str:
        """Send a classification prompt to the Anthropic API.

        Args:
            prompt: The fully-formatted classification prompt.

        Returns:
            The concatenated text content of the API response.

        Raises:
            RuntimeError: If the SDK raises any ``AnthropicError``; re-raised
                as ``RuntimeError`` with the exception type name and, for 4xx
                client errors, the API's own error message (see
                :func:`_error_detail`). 5xx / unknown bodies are withheld and
                their exception chain suppressed to avoid leaking request state.
        """
        return self.call_with_metadata(prompt).text

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        """Provider-neutral entry point: send *prompt*, return a ``Completion``.

        Satisfies the :class:`~creek.classify.llm.base.LLMProvider` protocol by
        delegating verbatim to :meth:`call_with_metadata`, the historical
        Anthropic-named method existing callers still use. No behaviour change;
        the two names are interchangeable while callers migrate (#604).

        Args:
            prompt: The dynamic, fully-formatted user prompt.
            max_tokens: Maximum tokens to request, or ``None`` for the
                historical :attr:`MAX_TOKENS` ceiling.
            system: Optional static system prefix to cache, or ``None``.

        Returns:
            The :class:`Completion` produced by :meth:`call_with_metadata`.

        Raises:
            RuntimeError: Propagated from :meth:`call_with_metadata` when the
                SDK raises; the original exception type name is preserved.
        """
        return self.call_with_metadata(prompt, max_tokens=max_tokens, system=system)

    def call_with_metadata(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> AnthropicCompletion:
        """Send a prompt and return its text, stop reason, and token usage.

        The draft pipeline needs the ``stop_reason`` so it can detect a
        ``max_tokens`` truncation; the classification path discards it by
        calling :meth:`call` instead.

        When *system* is supplied it is sent as a cached ``system`` content
        block (prompt caching, #474): the static prefix is billed once and
        re-read cheaply on subsequent calls while *prompt* stays the dynamic
        user content. When *system* is ``None`` the call is byte-for-byte the
        historical single-user-string shape, so every existing caller is
        unchanged.

        Args:
            prompt: The dynamic, fully-formatted user prompt.
            max_tokens: Maximum tokens to request. ``None`` (the default)
                keeps the historical :attr:`MAX_TOKENS` ceiling so the
                classification path is unchanged.
            system: Optional static system prefix to send as an ephemeral
                cached block. ``None`` (the default) preserves the legacy
                behaviour.

        Returns:
            An :class:`AnthropicCompletion` carrying the concatenated text, the
            response ``stop_reason`` (``"end_turn"`` when the SDK omits one),
            and the SDK's token :attr:`~AnthropicCompletion.usage` when present.

        Raises:
            RuntimeError: If the SDK raises any ``AnthropicError``; re-raised
                as ``RuntimeError`` with the exception type name and, for 4xx
                client errors, the API's own error message (see
                :func:`_error_detail`). 5xx / unknown bodies are withheld and
                their exception chain suppressed to avoid leaking request state.
        """
        import anthropic

        ceiling = self.MAX_TOKENS if max_tokens is None else max_tokens
        try:
            response = self._create_message(prompt, ceiling, system)
        except anthropic.AnthropicError as exc:
            failure, cause = _wrapped_vendor_error(
                exc,
                "Anthropic",
                rate_limited=isinstance(exc, anthropic.RateLimitError),
                request_key=self._request_key,
            )
        else:
            stop_reason = getattr(response, "stop_reason", None) or "end_turn"
            return AnthropicCompletion(
                text=_extract_anthropic_text(response),
                stop_reason=str(stop_reason),
                usage=_extract_anthropic_usage(response),
            )
        # Raised outside the ``except`` so the vendor error is not attached as
        # ``__context__``: its request headers carry the key (#1876).
        raise failure from cause

    def _create_message(
        self,
        prompt: str,
        ceiling: int,
        system: str | None,
    ) -> object:
        """Call ``messages.create``, adding a cached system block when given.

        The two branches keep the SDK call typed: when *system* is ``None`` the
        request is the historical single-user shape (no ``system`` argument);
        otherwise the static prefix is sent as a single ephemeral
        cache-controlled text block so it is billed once and re-read cheaply
        (#474). The desk only ever uses ephemeral caching, so the directive is
        a typed literal here rather than a caller-supplied dict.

        Args:
            prompt: The dynamic user prompt.
            ceiling: The resolved ``max_tokens`` value.
            system: Optional static system prefix to cache, or ``None``.

        Returns:
            The raw ``messages.create`` response object.
        """
        # Resolved first: building a request-key client sets the scrub.
        client = self.client
        if system is None:
            return client.messages.create(
                model=self.model,
                max_tokens=ceiling,
                messages=[{"role": "user", "content": prompt}],
                extra_headers=self._scrubbed_headers,
            )
        cache: anthropic.types.CacheControlEphemeralParam = {"type": "ephemeral"}
        return client.messages.create(
            model=self.model,
            max_tokens=ceiling,
            messages=[{"role": "user", "content": prompt}],
            system=[{"type": "text", "text": system, "cache_control": cache}],
            extra_headers=self._scrubbed_headers,
        )


def _extract_anthropic_text(response: object) -> str:
    """Concatenate the textual blocks from an Anthropic API response.

    Args:
        response: A ``messages.create`` response object.

    Returns:
        The joined ``text`` attributes of each content block.
    """
    content = getattr(response, "content", None) or []
    parts: list[str] = []
    for block in content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


#: SDK ``response.usage`` fields the author desk surfaces for cost tracking.
#: ``cache_*`` appear only when prompt caching is active; absent fields are
#: simply omitted rather than zero-filled.
_USAGE_FIELDS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def _extract_anthropic_usage(response: object) -> dict[str, int] | None:
    """Extract integer token-usage counts from an Anthropic response.

    Args:
        response: A ``messages.create`` response object.

    Returns:
        A plain dict of the present :data:`_USAGE_FIELDS`, or ``None`` when the
        SDK omitted usage entirely. Non-integer or missing fields are skipped
        so a partial usage object never raises.
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    counts: dict[str, int] = {}
    for field in _USAGE_FIELDS:
        value = getattr(usage, field, None)
        if isinstance(value, int):
            counts[field] = value
    return counts or None


_CONTEXT_STEPS: Final[tuple[int, ...]] = (8_192, 16_384, 32_768)
"""The sizes Creek asks for: Ollama reloads a model whenever the size changes."""

_BYTES_PER_TOKEN: Final[int] = 3
"""Fewer bytes than a token really spans, so an estimate errs towards room."""

_UNBOUNDED_ANSWER_TOKENS: Final[int] = 1_024
"""Room left for an answer the caller put no ceiling on."""


def _ollama_context(
    config: LLMConfig, prompt: str, max_tokens: int | None
) -> int | None:
    """Return the context size to ask Ollama for, or ``None`` to leave its own.

    Args:
        config: LLM configuration, whose ``context_tokens`` wins when set.
        prompt: The whole prompt.
        max_tokens: The answer's ceiling, when it has one.

    Returns:
        The smallest of :data:`_CONTEXT_STEPS` that holds the prompt and its
        answer, or the largest with a warning when none does. ``None`` in a
        managed vault, whose container is sized for the setting it was given.
    """
    if config.context_tokens is not None:
        return config.context_tokens
    if loopback_only_enforced():
        return None
    needed = len(prompt.encode()) // _BYTES_PER_TOKEN + (
        max_tokens or _UNBOUNDED_ANSWER_TOKENS
    )
    for size in _CONTEXT_STEPS:
        if needed <= size:
            return size
    logger.warning(
        "A prompt of about %d tokens is more than the %d Creek asks Ollama to "
        "read at once, so its beginning may be cut. Set llm.context_tokens to "
        "allow more.",
        needed,
        _CONTEXT_STEPS[-1],
    )
    return _CONTEXT_STEPS[-1]


def _ollama_model(config: LLMConfig) -> str:
    """Return the model to ask Ollama for, or the default of the route."""
    route = config.provider if config.provider == OLLAMA_CLOUD else "ollama"
    return _resolve_configured_model(config.model, DEFAULT_MODELS[route])


def call_ollama(
    config: LLMConfig,
    prompt: str,
    *,
    timeout: float,
    max_tokens: int | None = None,
    schema: JSONSchema | None = None,
) -> Completion:
    """Send a prompt to a local Ollama instance and return its completion.

    Args:
        config: LLM provider configuration carrying the Ollama URL and
            model name.
        prompt: The fully-formatted classification prompt.
        timeout: HTTP request timeout in seconds.
        max_tokens: Optional output-token ceiling, mapped to Ollama's
            ``options.num_predict``.
        schema: Optional JSON schema the answer is held to, sent as Ollama's
            ``format``.

    Returns:
        The normalized response text and stop reason.

    Raises:
        httpx.HTTPStatusError: On HTTP error responses.
        httpx.HTTPError: On connection or transport errors, including
            :class:`~creek.classify.llm.local_boundary.NonLoopbackOllamaError`
            when loopback-only mode refuses a remote ``ollama_url``.
    """
    payload: dict[str, object] = {
        "model": _ollama_model(config),
        "prompt": prompt,
        "stream": False,
    }
    if schema is not None:
        payload["format"] = schema
    options: dict[str, int] = {}
    if (context := _ollama_context(config, prompt, max_tokens)) is not None:
        options["num_ctx"] = context
    if max_tokens is not None:
        options["num_predict"] = max_tokens
        # A provider-neutral hard output budget cannot be honoured if a
        # reasoning model spends the entire allowance on a hidden chain of
        # thought. Ollama's bounded-call contract therefore disables thinking;
        # unbounded classification calls retain their historical model default.
        payload["think"] = False
    if options:
        payload["options"] = options
    response = ollama_post(config, "/api/generate", payload=payload, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    text = str(data.get("response", "")) if isinstance(data, dict) else ""
    done_reason = data.get("done_reason") if isinstance(data, dict) else None
    stop_reason = "max_tokens" if done_reason == "length" else "end_turn"
    return Completion(text=text, stop_reason=stop_reason)


_UNREADABLE_OLLAMA_INVENTORY = object()


def _read_ollama_inventory(response: httpx.Response) -> object:
    """Decode an Ollama inventory without letting malformed JSON escape."""
    try:
        return response.json()
    except (TypeError, ValueError):
        return _UNREADABLE_OLLAMA_INVENTORY


def check_ollama_available(
    config: LLMConfig,
    *,
    timeout: float,
    expected_digest: str | None = None,
) -> bool:
    """Check that Ollama can serve the configured model.

    Args:
        config: LLM provider configuration with the Ollama URL.
        timeout: HTTP request timeout in seconds.
        expected_digest: Optional pinned inventory digest (``sha256:`` prefix
            and case are ignored). When given, a row whose name matches but
            whose ``digest`` differs — or is absent — does not count, so a
            retagged or substituted blob is not mistaken for the pinned
            model. ``None`` keeps the historical name-only check.

    Returns:
        ``True`` when Ollama replies ``200`` and its model inventory contains
        the configured (or default) model, at *expected_digest* when one is
        pinned; ``False`` otherwise. Ollama treats an omitted tag as
        ``latest``, so those two spellings are equivalent.
    """
    model = _ollama_model(config)
    payload = _fetch_ollama_inventory(config, timeout=timeout)
    if payload is _UNREADABLE_OLLAMA_INVENTORY:
        return False
    served = ollama_model_digest(payload, model)
    if served is None:
        logger.warning(
            "Ollama is reachable at %s but configured model %r is not installed",
            config.ollama_url,
            model,
        )
        return False
    if expected_digest is not None and not ollama_digest_matches(
        served, expected_digest
    ):
        logger.warning(
            "Ollama lists configured model %r but not at its pinned digest",
            model,
        )
        return False
    return True


def _fetch_ollama_inventory(config: LLMConfig, *, timeout: float) -> object:
    """Return the decoded ``/api/tags`` payload, or the unreadable sentinel.

    Every failure — a refused non-loopback endpoint, a transport error, a
    non-200 reply or undecodable JSON — is logged and returned as
    :data:`_UNREADABLE_OLLAMA_INVENTORY`, so callers fail closed.
    """
    try:
        resp = ollama_get(config, "/api/tags", timeout=timeout)
    except NonLoopbackOllamaError:
        logger.warning(
            "Ollama URL is not a loopback address; "
            "refusing to dial it in loopback-only mode"
        )
        return _UNREADABLE_OLLAMA_INVENTORY
    except httpx.HTTPError:
        logger.warning("Ollama daemon is unreachable at %s", config.ollama_url)
        return _UNREADABLE_OLLAMA_INVENTORY

    if resp.status_code != 200:
        logger.warning(
            "Ollama daemon at %s returned HTTP %s for its model inventory",
            config.ollama_url,
            resp.status_code,
        )
        return _UNREADABLE_OLLAMA_INVENTORY
    payload = _read_ollama_inventory(resp)
    if payload is _UNREADABLE_OLLAMA_INVENTORY:
        logger.warning(
            "Ollama is reachable at %s but its model inventory is unreadable",
            config.ollama_url,
        )
    return payload


def _normalise_digest(value: object) -> str:
    """Return *value* as a bare lowercase hex digest, or ``""`` if absent."""
    if not isinstance(value, str):
        return ""
    return value.strip().lower().removeprefix("sha256:")


def ollama_digest_matches(served: str, expected: str) -> bool:
    """Return whether a served inventory digest equals the pinned one.

    Args:
        served: The digest :func:`ollama_model_digest` returned.
        expected: The pinned digest, with or without a ``sha256:`` prefix.

    Returns:
        ``True`` only when both are non-empty and equal after normalisation.
    """
    normalised = _normalise_digest(expected)
    return (
        bool(served)
        and bool(normalised)
        and hmac.compare_digest(_normalise_digest(served), normalised)
    )


def _accepted_model_names(requested: str) -> set[str]:
    """Return the inventory spellings that mean *requested*.

    An untagged generation request means the ``latest`` tag; explicit tags and
    digests must match verbatim.
    """
    accepted = {requested}
    tail = requested.rsplit("/", maxsplit=1)[-1]
    if ":" not in tail and "@" not in tail:
        accepted.add(f"{requested}:latest")
    return accepted


def ollama_model_digest(payload: object, requested: str) -> str | None:
    """Return the inventory digest Ollama lists for *requested*.

    Ollama's inventory has used both ``name`` and ``model`` for the canonical
    identifier, so either field is accepted. Malformed rows are ignored and a
    malformed envelope fails closed.

    Args:
        payload: The decoded ``/api/tags`` response.
        requested: The model identifier the caller will generate with.

    Returns:
        The matching row's digest, normalised to bare lowercase hex; ``""``
        when the row carries no digest; ``None`` when no row matches.
    """
    if not isinstance(payload, dict):
        return None
    models = payload.get("models")
    if not isinstance(models, list):
        return None
    accepted = _accepted_model_names(requested)
    for item in models:
        if not isinstance(item, dict):
            continue
        names = (item.get("name"), item.get("model"))
        if any(isinstance(name, str) and name in accepted for name in names):
            return _normalise_digest(item.get("digest"))
    return None


class OllamaProvider:
    """Local Ollama provider implementing the :class:`LLMProvider` protocol.

    Wraps the module-level :func:`call_ollama` / :func:`check_ollama_available`
    HTTP helpers so the factory returns one uniform provider type. Ollama runs
    on-device, so :attr:`is_cloud` is ``False`` and no consent is required;
    construction performs no I/O (the health check runs on first
    :attr:`available` access).

    Attributes:
        config: The LLM configuration carrying the Ollama URL and model name.
    """

    is_cloud: bool = False
    """Ollama runs locally; content never leaves the device."""

    intimate_eligible: bool = True
    """On-device inference: the one place INTIMATE content may be read."""

    egresses: bool = False
    """The backend *can* stay on the device; whether a stage does is its URL's fact.

    The one registered backend that may publish ``local`` provenance, and only
    for a loopback ``ollama_url``. A self-hosted operator can point that URL
    at a LAN host, which a class-level flag cannot see, so anything making a
    claim about where a prompt went asks :func:`stage_egresses` instead
    (#1934). A managed vault cannot reach that case: the container sets
    :data:`~creek.classify.llm.local_boundary.LOOPBACK_ONLY_ENV` and every
    non-loopback endpoint is refused before the dial.
    """

    PROVIDER_NAME: str = "Ollama"
    """Display name (local; never appears in a cloud-egress message)."""

    DEFAULT_MODEL: str = DEFAULT_MODELS["ollama"]
    """Default Ollama model when the config does not override it."""

    REQUEST_TIMEOUT: float = 30.0
    """HTTP request timeout for completion calls in a managed vault, in seconds."""

    OWN_COMPUTER_REQUEST_TIMEOUT: float = 600.0
    """The same, where Ollama runs on the owner's own computer (#2404).

    Measured on four cores with no GPU: ``mistral`` had not finished *reading*
    one classification prompt after 30 seconds. Nobody is waiting on a socket
    there, so the only cost of a long wait is the wait.
    """

    AVAILABILITY_TIMEOUT: float = 5.0
    """Timeout for the Ollama health check, in seconds."""

    def __init__(self, config: LLMConfig) -> None:
        """Store the configuration; performs no network I/O.

        Args:
            config: LLM provider configuration (Ollama URL + model name).
        """
        self.config = config

    @property
    def model(self) -> str:
        """The configured Ollama model identifier.

        Returns:
            ``config.model`` verbatim when set; :attr:`DEFAULT_MODEL` when
            unset (``None`` or blank).
        """
        return _resolve_configured_model(self.config.model, self.DEFAULT_MODEL)

    @property
    def request_timeout(self) -> float:
        """Seconds to wait for one answer.

        Returns:
            ``config.request_timeout_seconds`` when the owner set one. Without
            it, :attr:`REQUEST_TIMEOUT` in a managed vault, which confines
            Ollama to its own container, and
            :attr:`OWN_COMPUTER_REQUEST_TIMEOUT` anywhere else.
        """
        if self.config.request_timeout_seconds is not None:
            return self.config.request_timeout_seconds
        if loopback_only_enforced():
            return self.REQUEST_TIMEOUT
        return self.OWN_COMPUTER_REQUEST_TIMEOUT

    @property
    def available(self) -> bool:
        """Whether the local Ollama endpoint can serve this provider's model.

        Returns:
            ``True`` when ``/api/tags`` lists :attr:`model`.
        """
        return check_ollama_available(
            self.config,
            timeout=self.AVAILABILITY_TIMEOUT,
        )

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        """Send *prompt* to Ollama and return a normalized :class:`Completion`.

        Ollama's generate API exposes its output ceiling as
        ``options.num_predict``; this adapter maps the provider-neutral
        ``max_tokens`` value to that field, disables hidden reasoning for that
        bounded call, and normalizes a ``length`` finish to
        ``stop_reason="max_tokens"``. A static ``system`` prefix is prepended
        with two newlines so local author calls retain owner voice and care
        guidance without requiring provider-side caching. Token usage is absent.

        Args:
            prompt: The fully-formatted prompt.
            max_tokens: Optional output-token ceiling.
            system: Optional static prefix to prepend to the dynamic prompt.

        Returns:
            A :class:`Completion` wrapping the raw Ollama response text.

        Raises:
            httpx.HTTPStatusError: On HTTP error responses.
            httpx.ReadTimeout: When no answer came in time, naming the setting.
            httpx.HTTPError: On connection or transport errors.
        """
        if system:
            prompt = f"{system}\n\n{prompt}"
        return self._call(prompt, max_tokens=max_tokens)

    def complete_json(
        self, prompt: str, *, schema: JSONSchema, max_tokens: int | None = None
    ) -> Completion:
        """Send *prompt* and hold the model to *schema* while it answers (#2432).

        Args:
            prompt: The fully-formatted prompt.
            schema: The JSON schema of the answer.
            max_tokens: Optional output-token ceiling.

        Returns:
            A :class:`Completion` whose text is whole JSON in that shape,
            unless ``stop_reason`` is ``"max_tokens"``.

        Raises:
            httpx.HTTPStatusError: On HTTP error responses.
            httpx.ReadTimeout: When no answer came in time, naming the setting.
            httpx.HTTPError: On connection or transport errors.
        """
        return self._call(prompt, max_tokens=max_tokens, schema=schema)

    def _call(
        self,
        prompt: str,
        *,
        max_tokens: int | None,
        schema: JSONSchema | None = None,
    ) -> Completion:
        """Call Ollama, naming the setting to change when it gives no answer."""
        try:
            return call_ollama(
                self.config,
                prompt,
                timeout=self.request_timeout,
                max_tokens=max_tokens,
                schema=schema,
            )
        except httpx.TimeoutException as exc:
            message = (
                f"{self.model} gave no answer in {self.request_timeout:g} seconds. "
                "Raise llm.request_timeout_seconds in creek_config.yaml, or use a "
                "smaller model"
            )
            raise httpx.ReadTimeout(message) from exc


class OllamaCloudProvider(OllamaProvider):
    """A model that Ollama runs on its own servers (#2667).

    The Ollama on this computer takes the call and forwards the text, so the
    address says ``localhost`` while the words leave. Nobody has to pick this
    provider: :class:`~creek.config.LLMConfig` gives its name to ``ollama`` with
    a model called ``…-cloud`` or ``…:cloud``.
    """

    is_cloud: bool = True
    """The text goes to Ollama's servers; gated by consent."""

    intimate_eligible: bool = False
    """A readable cloud vendor may never be shown INTIMATE content."""

    egresses: bool = True
    """The daemon here sends the prompt on."""

    PROVIDER_NAME: str = "Ollama Cloud"
    """Display name woven into consent and cloud-egress messages."""

    DEFAULT_MODEL: str = DEFAULT_MODELS[OLLAMA_CLOUD]
    """Default model when the config does not override it."""

    def __init__(self, config: LLMConfig) -> None:
        """Store the configuration, once the owner agreed to send content away.

        Args:
            config: LLM provider configuration (Ollama URL + model name).

        Raises:
            RuntimeError: Without cloud consent. The key is Ollama's own, held
                by its daemon, so there is none to look for here.
        """
        require_cloud_consent(self.PROVIDER_NAME)
        super().__init__(config)

    @property
    def available(self) -> bool:
        """Whether consent still stands and the daemon lists the model."""
        return has_cloud_consent() and super().available

    def _call(
        self,
        prompt: str,
        *,
        max_tokens: int | None,
        schema: JSONSchema | None = None,
    ) -> Completion:
        """Call Ollama, if consent still stands at the moment of sending."""
        require_cloud_consent(self.PROVIDER_NAME)
        return super()._call(prompt, max_tokens=max_tokens, schema=schema)


#: Endpoint paths on the attested GPU-CC enclave (#760).
ENCLAVE_ATTESTATION_PATH: str = "/attestation"
ENCLAVE_GENERATE_PATH: str = "/generate"

#: Bytes of entropy in the per-call attestation nonce (anti-replay challenge).
_ENCLAVE_NONCE_BYTES: int = 32

# Fixed refusal messages, kept out of the ``raise`` sites so the exception carries
# a stable string and no long literal sits at the raise (tryceratops TRY003).
_ENCLAVE_NO_URL = "enclave provider requires enclave_url; refusing to send data"
_ENCLAVE_INSECURE = (
    "enclave_url must use https:// (attestation and prompts require TLS); "
    "refusing to send data"
)
_ENCLAVE_NO_POLICY = (
    "enclave provider requires enclave_expected_measurement (attestation policy); "
    "refusing to send data"
)
_ENCLAVE_NO_TRUST_ROOT = (
    "enclave provider requires enclave_attestation_pubkey (trust root); "
    "refusing to send data"
)
_ENCLAVE_UNVERIFIED = "enclave attestation could not be verified; refusing to send data"
_ENCLAVE_STALE = (
    "enclave attestation nonce mismatch (stale/replayed quote); refusing to send data"
)
_ENCLAVE_BAD_SIGNATURE = (
    "enclave attestation signature is not valid under the configured trust root; "
    "refusing to send data"
)
_ENCLAVE_MISMATCH = "enclave attestation measurement mismatch; refusing to send data"


class EnclaveAttestationError(RuntimeError):
    """Raised when the GPU-CC enclave cannot be attested — egress is refused.

    A subclass of :class:`RuntimeError` so the classifier's existing
    retry/degradation handling (which catches ``RuntimeError``) treats a failed
    attestation as provider-unavailable rather than crashing — but the fail is
    always *closed*: no prompt is ever sent when this is raised.
    """


def _attestation_signed_payload(measurement: str, nonce: str) -> bytes:
    """Return the exact bytes the enclave signs: measurement bound to the nonce.

    Domain-separated (newline between fields) so a measurement value can never be
    reinterpreted as part of the nonce or vice versa.
    """
    return f"creek-enclave-attestation\n{measurement}\n{nonce}".encode()


def _load_attestation_pubkey(pubkey_hex: str) -> Ed25519PublicKey:
    """Load the configured hex-encoded Ed25519 trust-root public key."""
    return Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex))


def _fetch_attestation_quote(
    url: str, nonce: str, *, timeout: float
) -> dict[str, object]:
    """Challenge the enclave with *nonce* and return its attestation quote.

    Args:
        url: The enclave base URL (already validated as ``https://``).
        nonce: The fresh anti-replay challenge sent to the enclave.
        timeout: HTTP timeout, in seconds.

    Returns:
        The parsed attestation quote (``measurement`` / ``nonce`` / ``signature``).

    Raises:
        EnclaveAttestationError: When the quote cannot be fetched or parsed.
    """
    try:
        # Proxy-free for the reason :func:`call_enclave` gives (#1933): the
        # quote must come from the host the prompt will be sent to.
        with httpx.Client(
            timeout=timeout, trust_env=False, verify=environment_ca_trust()
        ) as client:
            resp = client.get(
                f"{url}{ENCLAVE_ATTESTATION_PATH}", params={"nonce": nonce}
            )
            resp.raise_for_status()
            quote = resp.json()
    except httpx.HTTPError as exc:
        raise EnclaveAttestationError(_ENCLAVE_UNVERIFIED) from exc
    if not isinstance(quote, dict):
        raise EnclaveAttestationError(_ENCLAVE_UNVERIFIED)
    return quote


def _verify_attestation_quote(
    quote: dict[str, object],
    *,
    sent_nonce: str,
    expected_measurement: str,
    pubkey_hex: str,
) -> None:
    """Cryptographically verify a fetched attestation quote, or refuse.

    In order: the quote must echo the fresh nonce (freshness / anti-replay); its
    signature over ``measurement || nonce`` must validate under the configured
    trust-root key (authenticity / integrity — an impersonator without the
    private key cannot forge this); and the attested measurement must equal the
    configured expectation (the enclave is the expected image).

    Args:
        quote: The parsed attestation quote from the enclave.
        sent_nonce: The fresh nonce this client challenged the enclave with.
        expected_measurement: The configured measurement the enclave must present.
        pubkey_hex: The configured hex Ed25519 trust-root public key.

    Raises:
        EnclaveAttestationError: On a stale nonce, an invalid signature, or a
            measurement mismatch — egress is refused.
    """
    measurement = str(quote.get("measurement", ""))
    returned_nonce = str(quote.get("nonce", ""))
    signature_hex = str(quote.get("signature", ""))

    if not returned_nonce or not hmac.compare_digest(returned_nonce, sent_nonce):
        raise EnclaveAttestationError(_ENCLAVE_STALE)

    try:
        pubkey = _load_attestation_pubkey(pubkey_hex)
        pubkey.verify(
            bytes.fromhex(signature_hex),
            _attestation_signed_payload(measurement, returned_nonce),
        )
    except (InvalidSignature, ValueError) as exc:
        raise EnclaveAttestationError(_ENCLAVE_BAD_SIGNATURE) from exc

    if not measurement or not hmac.compare_digest(measurement, expected_measurement):
        raise EnclaveAttestationError(_ENCLAVE_MISMATCH)


def verify_enclave_attestation(config: LLMConfig, *, timeout: float) -> None:
    """Cryptographically verify the enclave's attestation *before* any egress.

    This is the "attest, then mount" gate that justifies classifying the enclave
    ``is_cloud=False``. It challenges the enclave with a fresh random nonce over
    an ``https://`` channel, fetches the signed attestation quote, and refuses —
    raising :class:`EnclaveAttestationError`, never returning — unless **all** of
    the following hold, so a failure can never fall back to plaintext egress:

    - ``enclave_url`` is configured and uses ``https://`` (TLS-protected);
    - an attestation policy (``enclave_expected_measurement``) and a trust root
      (``enclave_attestation_pubkey``) are configured;
    - the quote echoes the fresh nonce (freshness — an old quote cannot be
      replayed);
    - the quote's signature over ``measurement || nonce`` validates under the
      configured Ed25519 trust-root key (authenticity — an impersonator without
      the private key cannot forge it);
    - the attested measurement equals the configured expectation.

    The trust root is the operator-provisioned public key, not a full vendor
    certificate chain; see ADR-0006 for the trust model and its boundaries.

    Args:
        config: LLM configuration carrying the enclave URL, attestation policy,
            and trust-root public key.
        timeout: HTTP timeout for the attestation fetch, in seconds.

    Raises:
        EnclaveAttestationError: On any missing prerequisite, insecure transport,
            unreachable quote, stale nonce, bad signature, or measurement
            mismatch — egress is refused.
    """
    if not config.enclave_url:
        raise EnclaveAttestationError(_ENCLAVE_NO_URL)
    if not config.enclave_url.lower().startswith("https://"):
        raise EnclaveAttestationError(_ENCLAVE_INSECURE)
    if not config.enclave_expected_measurement:
        raise EnclaveAttestationError(_ENCLAVE_NO_POLICY)
    if not config.enclave_attestation_pubkey:
        raise EnclaveAttestationError(_ENCLAVE_NO_TRUST_ROOT)
    nonce = secrets.token_hex(_ENCLAVE_NONCE_BYTES)
    quote = _fetch_attestation_quote(config.enclave_url, nonce, timeout=timeout)
    _verify_attestation_quote(
        quote,
        sent_nonce=nonce,
        expected_measurement=config.enclave_expected_measurement,
        pubkey_hex=config.enclave_attestation_pubkey,
    )


def call_enclave(
    config: LLMConfig,
    prompt: str,
    *,
    timeout: float,
    max_tokens: int | None = None,
    system: str | None = None,
) -> str:
    """Send *prompt* to the attested enclave's generate endpoint and return text.

    The caller (:meth:`EnclaveProvider.complete`) MUST have verified attestation
    first; this helper performs no gating of its own.

    **The environment may not choose the destination (#1933).** The client is
    built with ``trust_env=False``, so ``HTTPS_PROXY`` / ``ALL_PROXY`` (either
    case) cannot redirect the dial. The prompt would stay TLS-protected through
    a proxy's ``CONNECT`` tunnel, but the security argument for this path is
    that the prompt reaches *the attested endpoint*, not merely an endpoint
    over TLS — and a vault whose environment can move the socket cannot say
    where the prompt went. CA trust from ``SSL_CERT_FILE`` / ``SSL_CERT_DIR``
    is kept (:func:`~creek.classify.llm.local_boundary.environment_ca_trust`),
    so an enclave behind a private CA still verifies.

    Args:
        config: LLM configuration carrying ``enclave_url`` and model name.
        prompt: The fully-formatted prompt.
        timeout: HTTP request timeout, in seconds.
        max_tokens: Optional output ceiling forwarded to the enclave.
        system: Optional system prompt forwarded to the enclave.

    Returns:
        The raw response text from the enclave.

    Raises:
        httpx.HTTPError: On connection, transport, or HTTP error responses.
    """
    payload: dict[str, object] = {
        "model": _resolve_configured_model(config.model, DEFAULT_MODELS["enclave"]),
        "prompt": prompt,
        "stream": False,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if system is not None:
        payload["system"] = system
    with httpx.Client(
        timeout=timeout, trust_env=False, verify=environment_ca_trust()
    ) as client:
        response = client.post(
            f"{config.enclave_url}{ENCLAVE_GENERATE_PATH}", json=payload
        )
        response.raise_for_status()
        data = response.json()
        return str(data.get("response", ""))


class EnclaveProvider:
    """Attested GPU-CC enclave provider — ``is_cloud=False`` via attest-then-mount.

    Sends prompts to a remote confidential-compute endpoint, yet is classified
    ``is_cloud=False`` because :func:`verify_enclave_attestation` runs before
    every :meth:`complete` call: it cryptographically verifies — over ``https``,
    against an operator-configured Ed25519 trust root, bound to a fresh nonce —
    that the enclave is the expected confidential-compute image before any prompt
    or key leaves the device. This is what lets INTIMATE-tier content get
    GPU-quality voice output without egressing to a readable cloud — the
    attestation gate, not a bare flag, is the security boundary (issue #760,
    decision #757/#755; trust model in ADR-0006).

    Attributes:
        config: The LLM configuration carrying the enclave URL, attestation
            policy, and model name.
    """

    is_cloud: bool = False
    """The enclave is operator-unreadable once attested; content stays private."""

    intimate_eligible: bool = True
    """Attest-then-mount makes the enclave unreadable, so INTIMATE may route here."""

    egresses: bool = True
    """The prompt is sent to a remote confidential-compute endpoint.

    Unreadable and on-device are different claims, and the enclave makes
    only the first. :attr:`is_cloud` is ``False`` above because no operator
    cloud key and no consent variable are involved; the socket still goes to
    the enclave operator's host over ``https``. That is why the published
    ``inference_source`` may not call an enclave answer ``local`` (#1894,
    ADR-0016 T15) — a socket spy would contradict it.
    """

    PROVIDER_NAME: str = "Enclave (GPU-CC)"
    """Display name for the confidential-compute endpoint."""

    DEFAULT_MODEL: str = DEFAULT_MODELS["enclave"]
    """Default model served by the enclave when the config does not override it."""

    REQUEST_TIMEOUT: float = 120.0
    """HTTP request timeout for completion calls, in seconds."""

    ATTESTATION_TIMEOUT: float = 10.0
    """Timeout for the attestation-quote fetch, in seconds."""

    def __init__(self, config: LLMConfig) -> None:
        """Store the configuration; performs no network I/O.

        Attestation runs at call time (in :meth:`complete`/:attr:`available`) so
        each egress is gated on a fresh quote — an enclave can be replaced
        between calls, so a single construction-time check would be stale.

        Args:
            config: LLM provider configuration (enclave URL + attestation policy).
        """
        self.config = config

    @property
    def model(self) -> str:
        """The configured enclave model identifier.

        Returns:
            ``config.model`` verbatim when set; :attr:`DEFAULT_MODEL` when unset.
        """
        return _resolve_configured_model(self.config.model, self.DEFAULT_MODEL)

    @property
    def available(self) -> bool:
        """Whether the enclave is configured and currently attests successfully.

        Returns:
            ``True`` when a fresh attestation verifies; ``False`` otherwise (the
            provider then reports unavailable rather than sending any data).
        """
        try:
            verify_enclave_attestation(self.config, timeout=self.ATTESTATION_TIMEOUT)
        except EnclaveAttestationError:
            return False
        return True

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        """Attest the enclave, then send *prompt* and return a :class:`Completion`.

        Attestation is verified **first**; on any attestation failure this raises
        :class:`EnclaveAttestationError` and no prompt is sent — there is no
        plaintext fallback. Only after attestation succeeds does the prompt leave
        the device.

        Args:
            prompt: The fully-formatted prompt.
            max_tokens: Optional output ceiling forwarded to the enclave.
            system: Optional system prompt forwarded to the enclave.

        Returns:
            A :class:`Completion` wrapping the enclave's response text.

        Raises:
            EnclaveAttestationError: When attestation fails — egress is refused.
            httpx.HTTPError: On a transport/HTTP error of the generate call.
        """
        verify_enclave_attestation(self.config, timeout=self.ATTESTATION_TIMEOUT)
        text = call_enclave(
            self.config,
            prompt,
            timeout=self.REQUEST_TIMEOUT,
            max_tokens=max_tokens,
            system=system,
        )
        return Completion(text=text)


#: OpenAI ``finish_reason`` → normalized :class:`Completion` stop reason.
_OPENAI_STOP_REASONS: dict[str, str] = {"stop": "end_turn", "length": "max_tokens"}


class OpenAIProvider:
    """OpenAI API provider for cloud-based fragment classification (#607).

    Sends prompts to the OpenAI ``chat.completions`` API via the official SDK.
    The API key is read exclusively from ``OPENAI_API_KEY`` by the SDK and is
    never stored in config, logs, or error messages; an optional
    OpenAI-compatible gateway base URL may be supplied via ``config.api_base``
    (or the SDK's own ``OPENAI_BASE_URL``). Structure mirrors
    :class:`AnthropicProvider` so the two stay legible.

    Attributes:
        config: The LLM configuration specifying model, batch size, etc.
    """

    is_cloud: bool = True
    """OpenAI sends fragment content off-device; gated by consent."""

    intimate_eligible: bool = False
    """A readable cloud vendor may never be shown INTIMATE content."""

    egresses: bool = True
    """The prompt is sent to the OpenAI API; it leaves the device."""

    PROVIDER_NAME: str = "OpenAI"
    """Display name woven into consent and cloud-egress messages."""

    DEFAULT_MODEL: str = DEFAULT_MODELS["openai"]
    """Default OpenAI model when the config does not override it."""

    API_KEY_ENV: str = "OPENAI_API_KEY"
    """Environment variable name for the OpenAI API key."""

    MAX_TOKENS: int = 1024
    """Maximum tokens requested from the OpenAI API per call."""

    def __init__(
        self, config: LLMConfig, *, request_key: RequestKey | None = None
    ) -> None:
        """Validate environment prerequisites and prepare the client.

        The SDK client is instantiated lazily on first use. The cloud-egress
        consent gate is shared with every cloud provider (#606).

        Args:
            config: LLM provider configuration.
            request_key: A writer's request-scoped key (ADR-0015), or ``None``
                for the environment key. With one, the environment is never
                read for a key or for consent: see
                :func:`_request_key_prerequisite`.

        Raises:
            RuntimeError: If the API key is unset or cloud consent is missing.
        """
        self.config = config
        self._request_key = request_key
        unmet = self._missing_prerequisite()
        if unmet is not None:
            raise RuntimeError(unmet)
        self._client: openai.OpenAI | None = None
        self._scrubbed_headers: Mapping[str, str | openai.Omit] | None = None
        """Per-request header removals for a request-key client, else ``None``."""

    def _missing_prerequisite(self) -> str | None:
        """Return why the OpenAI prerequisites are unmet, or ``None``.

        The key (from the BYOK override env var ``config.api_key_env`` when set,
        else the default ``OPENAI_API_KEY``) and the shared cloud-egress consent
        are read from the environment at call time; :meth:`__init__` raises the
        returned message and :attr:`available` reports whether it is ``None``.

        Returns:
            A human-readable explanation when the key is missing or consent is
            not affirmative; ``None`` when both prerequisites are satisfied.
        """
        if self._request_key is not None:
            return _request_key_prerequisite(self._request_key, self.PROVIDER_NAME)
        key_env = _effective_key_env(self.config, self.API_KEY_ENV)
        if not os.environ.get(key_env, "").strip():
            return (
                f"{key_env} environment variable is not set; "
                "required for the OpenAI provider."
            )
        if not has_cloud_consent():
            return consent_error_message(self.PROVIDER_NAME)
        return None

    @property
    def available(self) -> bool:
        """Whether the OpenAI prerequisites (API key + consent) are met.

        Returns:
            ``True`` when the API key is set and cloud consent is affirmative.
        """
        return self._missing_prerequisite() is None

    @property
    def model(self) -> str:
        """The OpenAI model identifier to use for API calls.

        Falls back to :attr:`DEFAULT_MODEL` when ``config.model`` is unset
        (``None`` or blank); an explicit value is honored verbatim.

        Returns:
            The resolved model identifier.
        """
        return _resolve_configured_model(self.config.model, self.DEFAULT_MODEL)

    @property
    def client(self) -> openai.OpenAI:
        """The lazily-initialised OpenAI SDK client.

        Without a BYOK override the SDK reads ``OPENAI_API_KEY`` itself; with one
        (``config.api_key_env``) the user's key is read from that env var and
        passed explicitly. ``config.api_base`` (when set) is forwarded as
        ``base_url`` for an OpenAI-compatible gateway. The key is only held in
        memory by the SDK — never logged or persisted.

        Returns:
            An ``openai.OpenAI`` client instance.
        """
        if self._client is None:
            import openai

            if self._request_key is not None:
                self._client = self._request_key_client()
                return self._client
            base_url = self.config.api_base
            byok_key = (
                _read_key_env(_effective_key_env(self.config, self.API_KEY_ENV))
                if self.config.api_key_env
                else None
            )
            if base_url is not None and byok_key is not None:
                self._client = openai.OpenAI(base_url=base_url, api_key=byok_key)
            elif base_url is not None:
                self._client = openai.OpenAI(base_url=base_url)
            elif byok_key is not None:
                self._client = openai.OpenAI(api_key=byok_key)
            else:
                self._client = openai.OpenAI()
        return self._client

    def _request_key_client(self) -> openai.OpenAI:
        """Build the client for a writer's key, deaf to the operator's environment.

        Never the config's ``api_base`` either: the vault config is writable and
        must not be able to redirect a writer's key elsewhere. OpenAI's own base
        URL is passed explicitly against ``OPENAI_BASE_URL``, and the
        ``OpenAI-Organization`` / ``OpenAI-Project`` headers the SDK fills from
        ``OPENAI_ORG_ID`` / ``OPENAI_PROJECT_ID`` are removed with every
        ``OPENAI_CUSTOM_HEADERS`` entry: an operator's org id on a writer's key
        is a vendor ``401`` (#1877).

        Returns:
            An ``openai.OpenAI`` client bound to the writer's key.
        """
        import openai

        if self._request_key is None:  # pragma: no cover  # no issue: invariant
            msg = "a request-key client needs a request key"
            raise RuntimeError(msg)
        key = self._request_key.reveal()
        restored, self._scrubbed_headers = _operator_header_overrides(
            _OPENAI_CUSTOM_HEADERS_ENV,
            auth_header=_OPENAI_AUTH_HEADER,
            auth_value=f"Bearer {key}",
            omit=openai.omit,
            account_headers=_OPENAI_ACCOUNT_HEADERS,
        )
        return openai.OpenAI(
            api_key=key,
            base_url=OPENAI_DEFAULT_BASE_URL,
            default_headers=restored or None,
        )

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        """Send *prompt* to OpenAI and return a normalized :class:`Completion`.

        Args:
            prompt: The dynamic, fully-formatted user prompt.
            max_tokens: Maximum tokens to request. ``None`` keeps the historical
                :attr:`MAX_TOKENS` ceiling.
            system: Optional static system prefix sent as a leading system
                message. ``None`` sends the user prompt alone.

        Returns:
            A :class:`Completion` carrying the response text, the mapped stop
            reason, and token usage when present.

        Raises:
            RuntimeError: If the SDK raises any ``OpenAIError``; re-raised with
                the exception type name and, for 4xx client errors, the API's
                own error message (see :func:`_error_detail`). 5xx / unknown
                bodies are withheld and their chain suppressed so no request
                state leaks.
        """
        import openai

        ceiling = self.MAX_TOKENS if max_tokens is None else max_tokens
        try:
            response = self._create_chat(prompt, ceiling, system)
        except openai.OpenAIError as exc:
            failure, cause = _wrapped_vendor_error(
                exc,
                "OpenAI",
                rate_limited=isinstance(exc, openai.RateLimitError),
                request_key=self._request_key,
            )
        else:
            return Completion(
                text=_extract_openai_text(response),
                stop_reason=_map_openai_stop_reason(response),
                usage=_extract_openai_usage(response),
            )
        # Raised outside the ``except``; see :meth:`AnthropicProvider.complete`.
        raise failure from cause

    def _create_chat(
        self,
        prompt: str,
        ceiling: int,
        system: str | None,
    ) -> object:
        """Call ``chat.completions.create``, adding a system message when given.

        Keeping the two message shapes as inline literals (rather than a built
        list) preserves the SDK's typed-param inference.

        Args:
            prompt: The dynamic user prompt.
            ceiling: The resolved ``max_tokens`` value.
            system: Optional static system prefix, or ``None``.

        Returns:
            The raw ``chat.completions.create`` response object.
        """
        from openai import omit

        # Resolved first: building a request-key client sets the scrub.
        client = self.client
        # ``omit`` leaves the field off the wire: a non-reasoning model rejects it.
        effort = self.config.reasoning_effort
        reasoning_effort = omit if effort is None else effort
        if system is None:
            return client.chat.completions.create(
                model=self.model,
                max_tokens=ceiling,
                messages=[{"role": "user", "content": prompt}],
                reasoning_effort=reasoning_effort,
                extra_headers=self._scrubbed_headers,
            )
        return client.chat.completions.create(
            model=self.model,
            max_tokens=ceiling,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            reasoning_effort=reasoning_effort,
            extra_headers=self._scrubbed_headers,
        )


def _extract_openai_text(response: object) -> str:
    """Concatenate the textual content of an OpenAI chat response.

    Args:
        response: A ``chat.completions.create`` response object.

    Returns:
        The first choice's message content, or ``""`` when absent/non-string.
    """
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""
    content = getattr(getattr(choices[0], "message", None), "content", None)
    return content if isinstance(content, str) else ""


def _map_openai_stop_reason(response: object) -> str:
    """Map an OpenAI ``finish_reason`` to a normalized stop reason.

    Args:
        response: A ``chat.completions.create`` response object.

    Returns:
        ``"end_turn"`` for ``"stop"`` (and unknown/absent reasons),
        ``"max_tokens"`` for ``"length"``.
    """
    choices = getattr(response, "choices", None) or []
    if not choices:
        return "end_turn"
    reason = getattr(choices[0], "finish_reason", None)
    if not isinstance(reason, str):
        return "end_turn"
    return _OPENAI_STOP_REASONS.get(reason, "end_turn")


def _extract_openai_usage(response: object) -> dict[str, int] | None:
    """Extract integer token-usage counts from an OpenAI chat response.

    Args:
        response: A ``chat.completions.create`` response object.

    Returns:
        A dict with ``input_tokens`` / ``output_tokens`` mirroring the
        Anthropic usage shape, or ``None`` when the SDK omitted usage.
        Non-integer or missing fields are skipped so a partial usage object
        never raises.
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    counts: dict[str, int] = {}
    prompt_tokens = getattr(usage, "prompt_tokens", None)
    completion_tokens = getattr(usage, "completion_tokens", None)
    if isinstance(prompt_tokens, int):
        counts["input_tokens"] = prompt_tokens
    if isinstance(completion_tokens, int):
        counts["output_tokens"] = completion_tokens
    return counts or None


#: Gemini ``finish_reason`` → normalized :class:`Completion` stop reason.
_GEMINI_STOP_REASONS: dict[str, str] = {"STOP": "end_turn", "MAX_TOKENS": "max_tokens"}


class GeminiProvider:
    """Google Gemini provider for cloud-based fragment classification (#608).

    Sends prompts to the Gemini ``generate_content`` API via the current
    ``google-genai`` SDK (``from google import genai``). The API key is read by
    the SDK from ``GOOGLE_API_KEY`` or ``GEMINI_API_KEY`` and is never stored in
    config, logs, or error messages. Structure mirrors :class:`OpenAIProvider`
    and :class:`AnthropicProvider` so the providers stay legible.

    Attributes:
        config: The LLM configuration specifying model, batch size, etc.
    """

    is_cloud: bool = True
    """Gemini sends fragment content off-device; gated by consent."""

    intimate_eligible: bool = False
    """A readable cloud vendor may never be shown INTIMATE content."""

    egresses: bool = True
    """The prompt is sent to the Gemini API; it leaves the device."""

    PROVIDER_NAME: str = "Gemini"
    """Display name woven into consent and cloud-egress messages."""

    DEFAULT_MODEL: str = DEFAULT_MODELS["gemini"]
    """Default Gemini model when the config does not override it."""

    API_KEY_ENVS: tuple[str, ...] = ("GOOGLE_API_KEY", "GEMINI_API_KEY")
    """Environment variables the SDK reads for the key; either suffices."""

    MAX_TOKENS: int = 1024
    """Maximum output tokens requested from the Gemini API per call."""

    def __init__(self, config: LLMConfig) -> None:
        """Validate environment prerequisites and prepare the client.

        The SDK client is instantiated lazily on first use. The cloud-egress
        consent gate is shared with every cloud provider (#606).

        Args:
            config: LLM provider configuration.

        Raises:
            RuntimeError: If no key variable is set or cloud consent is missing.
        """
        self.config = config
        unmet = self._missing_prerequisite()
        if unmet is not None:
            raise RuntimeError(unmet)
        self._client: genai.Client | None = None

    def _missing_prerequisite(self) -> str | None:
        """Return why the Gemini prerequisites are unmet, or ``None``.

        Requires a key plus the shared cloud consent, both read from the
        environment at call time so :attr:`available` reflects the live env. With
        a BYOK override (``config.api_key_env``) the key must be in that single
        var; otherwise one of :attr:`API_KEY_ENVS` must be set (behaviour
        unchanged).

        Returns:
            A human-readable explanation when no key is present or consent is
            not affirmative; ``None`` when both prerequisites are satisfied.
        """
        if self.config.api_key_env:
            if not os.environ.get(self.config.api_key_env, "").strip():
                return (
                    f"{self.config.api_key_env} environment variable is not set; "
                    "required for the Gemini provider."
                )
        elif not any(os.environ.get(var, "").strip() for var in self.API_KEY_ENVS):
            joined = " or ".join(self.API_KEY_ENVS)
            return f"Neither {joined} is set; one is required for the Gemini provider."
        if not has_cloud_consent():
            return consent_error_message(self.PROVIDER_NAME)
        return None

    @property
    def available(self) -> bool:
        """Whether the Gemini prerequisites (a key + consent) are met.

        Returns:
            ``True`` when a key variable is set and cloud consent is affirmative.
        """
        return self._missing_prerequisite() is None

    @property
    def model(self) -> str:
        """The Gemini model identifier to use for API calls.

        Falls back to :attr:`DEFAULT_MODEL` when ``config.model`` is unset
        (``None`` or blank); an explicit value is honored verbatim.

        Returns:
            The resolved model identifier.
        """
        return _resolve_configured_model(self.config.model, self.DEFAULT_MODEL)

    @property
    def client(self) -> genai.Client:
        """The lazily-initialised ``google-genai`` client.

        Without a BYOK override the SDK reads ``GOOGLE_API_KEY`` /
        ``GEMINI_API_KEY`` itself; with one (``config.api_key_env``) the user's
        key is read from that env var and passed explicitly. The key is only held
        in memory by the SDK — never logged or persisted.

        Returns:
            A ``google.genai.Client`` instance.
        """
        if self._client is None:
            from google import genai

            if self.config.api_key_env:
                self._client = genai.Client(
                    api_key=_read_key_env(self.config.api_key_env)
                )
            else:
                self._client = genai.Client()
        return self._client

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        """Send *prompt* to Gemini and return a normalized :class:`Completion`.

        Args:
            prompt: The dynamic, fully-formatted user prompt.
            max_tokens: Maximum output tokens. ``None`` keeps the historical
                :attr:`MAX_TOKENS` ceiling.
            system: Optional system instruction. ``None`` sends none.

        Returns:
            A :class:`Completion` carrying the response text, the mapped stop
            reason, and token usage when present.

        Raises:
            RuntimeError: If the SDK raises any ``APIError``; re-raised with
                the exception type name and, for 4xx client errors, the API's
                own error message (see :func:`_error_detail`). 5xx / unknown
                bodies are withheld and their chain suppressed so no request
                state leaks.
        """
        from google.genai import errors

        ceiling = self.MAX_TOKENS if max_tokens is None else max_tokens
        try:
            response = self._generate(prompt, ceiling, system)
        except errors.APIError as exc:
            if getattr(exc, "code", None) == _HTTP_TOO_MANY_REQUESTS:
                msg = f"Gemini API call rate-limited: {type(exc).__name__}"
                raise ProviderRateLimitError(
                    msg, retry_after=_retry_after_seconds(exc)
                ) from None
            msg = f"Gemini API call failed: {type(exc).__name__}{_error_detail(exc)}"
            raise RuntimeError(msg) from (exc if _chain_is_safe(exc) else None)
        return Completion(
            text=_extract_gemini_text(response),
            stop_reason=_map_gemini_stop_reason(response),
            usage=_extract_gemini_usage(response),
        )

    def _generate(self, prompt: str, ceiling: int, system: str | None) -> object:
        """Call ``models.generate_content`` with a configured generation request.

        Args:
            prompt: The dynamic user prompt sent as ``contents``.
            ceiling: The resolved ``max_output_tokens`` value.
            system: Optional system instruction, or ``None``.

        Returns:
            The raw ``generate_content`` response object.
        """
        from google.genai import types

        config = types.GenerateContentConfig(
            max_output_tokens=ceiling,
            system_instruction=system,
        )
        return self.client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=config,
        )


def _extract_gemini_text(response: object) -> str:
    """Concatenate the textual parts of a Gemini response's first candidate.

    Args:
        response: A ``generate_content`` response object.

    Returns:
        The joined ``text`` of each content part, or ``""`` when absent.
    """
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return ""
    content = getattr(candidates[0], "content", None)
    parts = getattr(content, "parts", None) or []
    out: list[str] = []
    for part in parts:
        text = getattr(part, "text", None)
        if isinstance(text, str):
            out.append(text)
    return "".join(out)


def _map_gemini_stop_reason(response: object) -> str:
    """Map a Gemini ``finish_reason`` to a normalized stop reason.

    Accepts both the SDK's ``FinishReason`` enum (via ``.name``) and a plain
    string.

    Args:
        response: A ``generate_content`` response object.

    Returns:
        ``"end_turn"`` for ``STOP`` (and unknown/absent reasons),
        ``"max_tokens"`` for ``MAX_TOKENS``.
    """
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return "end_turn"
    reason = getattr(candidates[0], "finish_reason", None)
    if reason is None:
        return "end_turn"
    name = getattr(reason, "name", None)
    key = name if isinstance(name, str) else str(reason)
    return _GEMINI_STOP_REASONS.get(key, "end_turn")


def _extract_gemini_usage(response: object) -> dict[str, int] | None:
    """Extract integer token-usage counts from a Gemini response.

    Args:
        response: A ``generate_content`` response object.

    Returns:
        A dict with ``input_tokens`` / ``output_tokens`` mirroring the other
        providers' usage shape, or ``None`` when the SDK omitted usage.
        Non-integer or missing fields are skipped so a partial usage object
        never raises.
    """
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return None
    counts: dict[str, int] = {}
    prompt_tokens = getattr(usage, "prompt_token_count", None)
    candidate_tokens = getattr(usage, "candidates_token_count", None)
    if isinstance(prompt_tokens, int):
        counts["input_tokens"] = prompt_tokens
    if isinstance(candidate_tokens, int):
        counts["output_tokens"] = candidate_tokens
    return counts or None


POOL_IDENTITY_SCHEME: Final[str] = "creek-pool-identity/1"
"""Version tag bound into every pool identity digest.

A pool runtime is not Ollama, so it has no ``/api/tags`` manifest digest to
report. The #1855 manifest schema is unchanged, so
``runtime_inventory_digest`` is instead **defined** for a pool runtime as the
SHA-256 of this tag joined with the runtime name, the runtime version and the
pinned model name, newline separated. That binds the model to the runtime image
serving it — which is what the field means for Ollama too — without adding a
field (ADR-0016 R8).
"""

_POOL_ECHO_MISMATCH: Final[str] = (
    "the shared inference pool answered for a different model; discarding it"
)
_POOL_MALFORMED: Final[str] = "the shared inference pool answered unusably"
_POOL_REFUSED: Final[str] = "the shared inference pool refused the request"
_POOL_RATE_LIMITED: Final[str] = "the shared inference pool is rate limiting"

_POOL_PROMPT_TOO_LONG: Final[str] = (
    "the prompt exceeds the shared inference pool's token cap"
)

_POOL_IDENTITY_TIMEOUT: Final[float] = 2.0
"""Seconds allowed for the identity listing; it precedes every prompt."""


class PoolIdentityError(RuntimeError):
    """The pool is not the pinned runtime and model — no data is sent.

    Raised before a prompt leaves the vault when the pool's identity listing
    disagrees with the operator's manifest, and after a generation when the
    answer names a different model. Either way nothing is substituted: the
    caller sees a refusal, never another model's prose.
    """


def pool_identity_digest(
    runtime_name: str, runtime_version: str, model_name: str
) -> str:
    """Return the canonical pool identity digest for one runtime and model.

    Args:
        runtime_name: The pool runtime's name, as the pool reports it.
        runtime_version: The pool runtime's exact version.
        model_name: The pinned model reference.

    Returns:
        The lowercase hex SHA-256 defined by :data:`POOL_IDENTITY_SCHEME`.
    """
    canonical = "\n".join(
        (POOL_IDENTITY_SCHEME, runtime_name, runtime_version, model_name)
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def reported_pool_identity(payload: object, model_name: str) -> str | None:
    """Return the identity digest a pool listing implies, or ``None``.

    Args:
        payload: The decoded body of the pool's identity listing.
        model_name: The pinned model the listing must offer.

    Returns:
        The digest recomputed from the reported runtime and *model_name*, or
        ``None`` when the listing is malformed or does not offer that model.
    """
    if not isinstance(payload, dict):
        return None
    runtime = payload.get("runtime")
    models = payload.get("models")
    if not isinstance(runtime, dict) or not isinstance(models, list):
        return None
    name = runtime.get("name")
    version = runtime.get("version")
    if not isinstance(name, str) or not isinstance(version, str):
        return None
    offered = any(
        isinstance(item, dict) and item.get("name") == model_name for item in models
    )
    return pool_identity_digest(name, version, model_name) if offered else None


def pool_identity_matches(
    payload: object, *, model_name: str, inventory_digest: str
) -> bool:
    """Return whether a pool listing reports exactly the pinned identity.

    Args:
        payload: The decoded identity listing.
        model_name: The manifest's pinned model reference.
        inventory_digest: The manifest's ``runtime_inventory_digest``.

    Returns:
        ``True`` only when the listing offers *model_name* and the digest it
        implies equals *inventory_digest*.
    """
    reported = reported_pool_identity(payload, model_name)
    expected = _normalise_digest(inventory_digest)
    return (
        reported is not None
        and bool(expected)
        and hmac.compare_digest(reported, expected)
    )


def check_pool_available(
    *,
    model_name: str,
    inventory_digest: str | None = None,
    budget: float | None = None,
) -> bool:
    """Return whether the pool offers *model_name*, at its pinned identity.

    Mirrors :func:`check_ollama_available`: the pinned digest is supplied by
    the caller that holds the manifest, so this module never reads it.

    Args:
        model_name: The model the pool must offer.
        inventory_digest: The manifest's pinned identity digest. When ``None``
            only the listing is checked, not the pin.
        budget: Seconds left in the vault request. ``None`` means the caller
            tracks no deadline and the listing's own ceiling applies; a budget
            already spent refuses rather than taking that ceiling.

    Returns:
        ``True`` when the pool answers and reports the expected identity;
        ``False`` on any refusal, transport failure or mismatch.
    """
    ceiling = _POOL_IDENTITY_TIMEOUT if budget is None else budget
    listing = _pool_identity_listing(ceiling)
    if listing is None:
        return False
    if inventory_digest is None:
        return reported_pool_identity(listing, model_name) is not None
    return pool_identity_matches(
        listing,
        model_name=model_name,
        inventory_digest=inventory_digest,
    )


def _pool_identity_listing(budget: float) -> object | None:
    """Return the pool's identity listing, or ``None`` when it is unusable.

    In sidecar mode the listing is the **verified attestation report** (#1896):
    its ``runtime`` and ``models`` are what the attested session reported, so
    the manifest comparison is made against attested facts rather than an
    unattested side channel, and a report that fails the pin yields nothing.

    Args:
        budget: Seconds allowed for the read.

    Returns:
        The decoded listing, or ``None`` on any refusal or non-200 answer.
    """
    if attesting_sidecar_mode():
        try:
            return attested_report(budget=budget)
        except PoolBoundaryError:
            return None
    try:
        response = pool_list_models(budget=budget)
    except PoolBoundaryError:
        return None
    return response.payload if pool_response_ok(response) else None


def _admit_configured_destination(config: LLMConfig) -> None:
    """Refuse a vault-config URL that tries to move the pool destination.

    ``LLMConfig`` carries no pool URL, but it does carry a cloud gateway base
    (``api_base``) and an enclave URL, either of which a writable-vault edit
    could set on a pool stage. Both are admitted through
    :func:`~creek.classify.llm.pool_boundary.admit_pool_url`, so anything but
    the Machine-pinned destination is refused before any dial (ADR-0016 T2).

    Args:
        config: The stage configuration the router resolved.

    Raises:
        PoolDestinationError: When a configured URL is not the pinned
            destination.
    """
    for offered in (config.api_base, config.enclave_url):
        if offered:
            admit_pool_url(offered)


def _pool_status_error(status: int) -> RuntimeError:
    """Return the refusal for a non-200 pool status; no body is read."""
    if status == _HTTP_TOO_MANY_REQUESTS:
        return ProviderRateLimitError(_POOL_RATE_LIMITED)
    return RuntimeError(f"{_POOL_REFUSED} (HTTP {status})")


def _pool_answer(payload: object) -> Mapping[str, object] | None:
    """Return a pool response body as a mapping, or ``None`` when unusable."""
    return payload if isinstance(payload, dict) else None


def _pool_text(answer: Mapping[str, object]) -> str | None:
    """Return the generated text, or ``None`` when the field is unusable."""
    text = answer.get("response")
    return text if isinstance(text, str) else None


def _pool_usage(answer: Mapping[str, object]) -> dict[str, int] | None:
    """Return the integer token counts the pool reported, or ``None``.

    Non-integer and missing fields are skipped, so a partial usage object
    never raises and never reaches a caller as a bogus count.
    """
    usage = answer.get("usage")
    if not isinstance(usage, dict):
        return None
    counts = {key: value for key, value in usage.items() if isinstance(value, int)}
    return counts or None


def _pool_completion(payload: object, model: str) -> Completion:
    """Return the :class:`Completion` a pool answer carries.

    Args:
        payload: The decoded generation response.
        model: The model the request asked for.

    Returns:
        The normalised completion.

    Raises:
        PoolIdentityError: When the answer names a different model — it is
            discarded rather than returned under the pinned model's name.
        RuntimeError: When the answer is not a usable shape, or carries no
            text. A ``RuntimeError`` and not a ``TypeError``: an unusable
            answer is the pool misbehaving, not the vault calling this wrong,
            and every call site already degrades on ``RuntimeError``.
    """
    answer = _pool_answer(payload)
    if answer is None:
        raise RuntimeError(_POOL_MALFORMED)
    if answer.get("model") != model:
        raise PoolIdentityError(_POOL_ECHO_MISMATCH)
    text = _pool_text(answer)
    if text is None:
        raise RuntimeError(_POOL_MALFORMED)
    return Completion(text=text, usage=_pool_usage(answer))


def call_pool(
    config: LLMConfig,
    prompt: str,
    *,
    timeout: float,
    max_tokens: int | None = None,
    system: str | None = None,
) -> Completion:
    """Send *prompt* to the pinned pool destination and return its answer.

    Exactly one dial, to one destination, with no retry and no fallback to
    another model or another host (ADR-0016 R9, Decision 1 item 10).

    **The request shape is closed** and is exactly Decision 1 item 4's: the
    pinned identity, the prompt, the **declared tier**, ``deadline_ms`` capped
    at :data:`~creek.classify.llm.pool_boundary.POOL_MAX_DEADLINE_MS`, and the
    optional ``max_tokens`` and ``system``. The random request id rides in
    :data:`~creek.classify.llm.pool_boundary.POOL_REQUEST_ID_HEADER`, a header
    and not a body field, because it is a correlation key rather than an
    inference argument. ``stream`` is **not** sent: this boundary reads one
    whole answer, and an unknown field against a closed shape is a refusal the
    vault would have earned for nothing.

    Transmitting the tier is what lets the pool refuse ``intimate`` at all. It
    is defence in depth and never the first line — the
    :class:`~creek.classify.llm.router.ModelRouter` chokepoint has already
    refused or redirected an INTIMATE request before any dial, because by the
    time a pool could refuse, the plaintext would have left the vault. A
    context that declared no admitted tier is refused here rather than dialled
    with the field guessed.

    Args:
        config: The stage's configuration, read only for the model name.
        prompt: The fully-formatted prompt.
        timeout: Seconds left for this call; caps the boundary's own ceiling.
        max_tokens: Optional output ceiling forwarded to the pool.
        system: Optional system prompt forwarded to the pool.

    Returns:
        The pool's :class:`Completion`.

    Raises:
        PoolIdentityError: When the answer names a different model.
        ProviderRateLimitError: On a 429 from the pool.
        RuntimeError: On any other refusal.
        PoolBoundaryError: On a transport failure, a cancelled dial, or a
            context that declared no admitted tier.
    """
    _admit_configured_destination(config)
    if not pool_prompt_within_cap(prompt):
        raise PoolPromptTooLongError(_POOL_PROMPT_TOO_LONG)
    scope = require_pool_request()
    model = _resolve_configured_model(config.model, DEFAULT_MODELS["pool"])
    payload: dict[str, object] = {
        "model": model,
        "prompt": prompt,
        "tier": scope.require_tier(),
        "deadline_ms": scope.deadline_ms(timeout),
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if system:
        payload["system"] = system
    response = pool_generate(
        payload,
        budget=timeout,
        headers={POOL_REQUEST_ID_HEADER: scope.request_id},
    )
    if not pool_response_ok(response):
        raise _pool_status_error(response.status)
    return _pool_completion(response.payload, model)


def _call_attested(
    config: LLMConfig,
    prompt: str,
    *,
    timeout: float,
    max_tokens: int | None,
    system: str | None,
) -> Completion:
    """Send *prompt* through the attesting loopback sidecar (#1896).

    The vault's own admission refusal and a vendor rate limit both surface as
    :class:`ProviderRateLimitError`, which every route already maps to
    ``rate_limited``; a spent monthly cap (``insufficient_quota``) does
    **not**, because waiting cannot clear it, so it stays a plain refusal and
    the route answers ``temporarily_unavailable``.

    Args:
        config: The stage configuration, read only for the model name.
        prompt: The fully formatted prompt.
        timeout: Seconds left for this call.
        max_tokens: Optional output ceiling.
        system: Optional system text.

    Returns:
        The completion.

    Raises:
        ProviderRateLimitError: On the vault's admission refusal or a vendor
            rate limit.
        PoolBoundaryError: On every other refusal.
    """
    _admit_configured_destination(config)
    try:
        return call_attested_pool(
            model=_resolve_configured_model(config.model, DEFAULT_MODELS["pool"]),
            prompt=prompt,
            timeout=timeout,
            max_tokens=max_tokens,
            system=system,
        )
    except (PoolAdmissionRefusedError, PoolVendorRateLimitedError) as exc:
        raise ProviderRateLimitError(_POOL_RATE_LIMITED) from exc


class PoolProvider:
    """The shared confidential warm-inference pool (ADR-0016, #1894).

    One destination beyond loopback, pinned in the Machine environment and
    owned by :mod:`creek.classify.llm.pool_boundary`. The pool holds the warm
    weights a 1 GB managed-vault Machine cannot, so a reflection never waits
    on a model load.

    :attr:`is_cloud` is ``False`` because no operator cloud key is involved
    and no consent variable is read: the pool is not a readable vendor API.
    :attr:`intimate_eligible` is ``False`` all the same, and that is the
    distinction this class exists to make. ADR-0016 Decision 5 keeps INTIMATE
    content inside the vault process under *either* implementation, so the
    :class:`~creek.classify.llm.router.ModelRouter` chokepoint refuses or
    redirects an INTIMATE fragment bound here before any dial. The pool's own
    tier refusal is defence in depth only — by the time the pool could refuse,
    the plaintext would already have left.

    Attributes:
        config: The LLM configuration, read only for the model name.
    """

    is_cloud: bool = False
    """No operator cloud key and no consent variable; not a readable vendor."""

    intimate_eligible: bool = False
    """INTIMATE never leaves the vault process, attested pool or not."""

    egresses: bool = True
    """One destination beyond loopback, pinned in the Machine environment.

    Not cloud and not on-device either. The pool's provenance is named by
    its own two values rather than by ``local``.
    """

    PROVIDER_NAME: str = "Shared Pool"
    """Display name for the shared confidential inference pool."""

    DEFAULT_MODEL: str = DEFAULT_MODELS["pool"]
    """Default model served by the pool when the config does not override it."""

    REQUEST_TIMEOUT: float = POOL_REQUEST_TIMEOUT
    """HTTP request timeout for completion calls, in seconds."""

    IDENTITY_TIMEOUT: float = _POOL_IDENTITY_TIMEOUT
    """Timeout for the identity listing that precedes every prompt."""

    def __init__(self, config: LLMConfig) -> None:
        """Store the configuration; performs no network I/O.

        Args:
            config: LLM provider configuration (model name only; the
                destination is a Machine-environment fact).
        """
        self.config = config

    @property
    def model(self) -> str:
        """The configured pool model identifier.

        Returns:
            ``config.model`` verbatim when set; :attr:`DEFAULT_MODEL` when
            unset (``None`` or blank).
        """
        return _resolve_configured_model(self.config.model, self.DEFAULT_MODEL)

    @property
    def available(self) -> bool:
        """Whether the pinned pool destination offers this provider's model.

        Returns:
            ``True`` when the pool's identity listing offers :attr:`model`.
            The manifest pin is checked by
            :func:`creek_mcp.model_pin.pinned_model_serves`, which holds it.
        """
        try:
            _admit_configured_destination(self.config)
        except PoolBoundaryError:
            return False
        return check_pool_available(model_name=self.model, budget=self.IDENTITY_TIMEOUT)

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        """Send *prompt* to the pool and return a normalized :class:`Completion`.

        Args:
            prompt: The fully-formatted prompt.
            max_tokens: Optional output-token ceiling.
            system: Optional system prompt forwarded to the pool.

        Returns:
            A :class:`Completion` wrapping the pool's response text.

        Raises:
            PoolIdentityError: When the answer names a different model.
            ProviderRateLimitError: On a 429 from the pool.
            RuntimeError: On any other refusal.
        """
        if attesting_sidecar_mode():
            return _call_attested(
                self.config,
                prompt,
                timeout=self.REQUEST_TIMEOUT,
                max_tokens=max_tokens,
                system=system,
            )
        return call_pool(
            self.config,
            prompt,
            timeout=self.REQUEST_TIMEOUT,
            max_tokens=max_tokens,
            system=system,
        )


#: Registry mapping the ``LLMConfig.provider`` string to its provider class.
#: The value is the concrete class (not the ``LLMProvider`` protocol) so it is
#: both constructible and exposes the class-level ``is_cloud``,
#: ``intimate_eligible`` and ``egresses`` flags; widen the union as new
#: providers land. mypy rejects a member that is missing any of the three, so
#: a new backend cannot be registered without answering all three questions.
_PROVIDER_REGISTRY: dict[
    str,
    type[
        AnthropicProvider
        | OllamaProvider
        | OllamaCloudProvider
        | OpenAIProvider
        | GeminiProvider
        | EnclaveProvider
        | PoolProvider
    ],
] = {
    "anthropic": AnthropicProvider,
    "ollama": OllamaProvider,
    OLLAMA_CLOUD: OllamaCloudProvider,
    "openai": OpenAIProvider,
    "gemini": GeminiProvider,
    "enclave": EnclaveProvider,
    "pool": PoolProvider,
}


def build_provider(config: LLMConfig) -> LLMProvider:
    """Construct the :class:`LLMProvider` selected by ``config.provider``.

    The single dispatch point replacing the scattered ``== "anthropic"``
    branching (#605). Cloud providers validate their environment in their
    constructor and may raise; callers that want graceful degradation should
    catch :class:`RuntimeError` (the classifier does, to report unavailability).

    Args:
        config: LLM provider configuration; ``config.provider`` selects the
            backend.

    Returns:
        A provider instance satisfying the :class:`LLMProvider` protocol.

    Raises:
        ValueError: If ``config.provider`` names no registered backend.
    """
    try:
        provider_cls = _PROVIDER_REGISTRY[config.provider]
    except KeyError:
        known = ", ".join(sorted(_PROVIDER_REGISTRY))
        msg = f"unknown LLM provider {config.provider!r}; expected one of: {known}"
        raise ValueError(msg) from None
    return provider_cls(config)


def provider_is_cloud(provider: str) -> bool:
    """Report whether *provider* is a cloud backend without instantiating it.

    Read from the class-level :attr:`LLMProvider.is_cloud` flag so the
    classifier can emit the cloud-egress warning at construction time, before
    any API key is guaranteed present (instantiating a cloud provider then
    would raise).

    Args:
        provider: The ``LLMConfig.provider`` string.

    Returns:
        ``True`` when the named provider is registered and cloud-backed;
        ``False`` for local or unknown providers.
    """
    provider_cls = _PROVIDER_REGISTRY.get(provider)
    return bool(provider_cls is not None and provider_cls.is_cloud)


def provider_egresses(provider: str) -> bool:
    """Report whether *provider*'s prompts leave the device by design (#1894).

    A fact about the backend, read before any configuration. A claim about
    where one stage's prompt went — above all a published ``local`` — must
    ask :func:`stage_egresses`, which also reads the configured URL (#1934).

    Deliberately **not** :func:`provider_is_cloud`. That flag means "an
    operator cloud key, behind the cloud-egress consent gate", which is a
    question about billing and consent; two registered backends answer
    ``False`` to it and still open a socket to a remote host — the attested
    enclave (unreadable, not local) and the shared pool (one pinned
    destination beyond loopback). ADR-0016 T15 requires the published
    ``inference_source`` to match a socket spy's observed destination on every
    route, and ``local`` about an enclave answer is the one value it could
    contradict.

    Read from the class-level ``egresses`` flag without instantiating, exactly
    as :func:`provider_is_cloud` reads ``is_cloud``. The provider registry's
    own type is what forces every registered backend to declare it, so a new
    backend cannot be added without answering the question.

    An unregistered provider is assumed to egress. This is the opposite
    default to :func:`provider_is_cloud`, which answers ``False`` for an
    unknown name so the classifier prints no spurious consent warning. Here
    the fail-closed direction is the other way: a name this process cannot
    resolve is no evidence that nothing left the device, and the cost of
    guessing wrong is a published ``local`` on an answer that egressed.

    Args:
        provider: The ``LLMConfig.provider`` string.

    Returns:
        ``True`` when the named provider sends content off-device, or when it
        names no registered backend at all.
    """
    provider_cls = _PROVIDER_REGISTRY.get(provider)
    return provider_cls is None or provider_cls.egresses


def stage_egresses(config: LLMConfig) -> bool:
    """Report whether a prompt sent to this resolved stage leaves the device.

    ``local`` is a claim about the resolved destination, not about the
    provider's name (#1934). :func:`provider_egresses` settles every backend
    whose design is to dial out; Ollama's design is to stay home, but its
    ``ollama_url`` is free-form, so its answer is the URL's: only a literal
    loopback endpoint
    (:func:`~creek.classify.llm.local_boundary.is_loopback_url`) stays on the
    device. A LAN host, a public host, a name that merely resolves to
    loopback and a malformed value all answer ``True``. No lookup is made and
    nothing is logged, so the address that decided the answer is not echoed.

    Args:
        config: The resolved stage's configuration.

    Returns:
        ``True`` unless the stage's destination is known to be this device.
    """
    if provider_egresses(config.provider):
        return True
    if _PROVIDER_REGISTRY[config.provider] is OllamaProvider:
        return not is_loopback_url(config.ollama_url)
    return False


def provider_intimate_eligible(provider: str) -> bool:
    """Report whether *provider* may ever be shown INTIMATE content (#1894).

    Read from the class-level ``intimate_eligible`` flag, without
    instantiating, exactly as :func:`provider_is_cloud` reads ``is_cloud``.
    This is a strictly narrower question than "is it cloud": the shared
    inference pool is not a readable cloud vendor, yet ADR-0016 Decision 5
    keeps INTIMATE content inside the vault process regardless, so ``pool``
    answers ``False`` here while answering ``False`` to
    :func:`provider_is_cloud` as well.

    An unregistered provider is **not** eligible. Config validation rejects
    unknown provider names at load, so this branch is a fail-closed backstop
    rather than a reachable configuration.

    Args:
        provider: The ``LLMConfig.provider`` string.

    Returns:
        ``True`` only for a registered provider that declares itself eligible.
    """
    provider_cls = _PROVIDER_REGISTRY.get(provider)
    return bool(provider_cls is not None and provider_cls.intimate_eligible)


def known_providers() -> tuple[str, ...]:
    """Return the registered provider names, sorted.

    The single source of truth for "which providers exist" — config validation
    reads this rather than re-listing the names, so the set can never drift from
    the :data:`_PROVIDER_REGISTRY` the factory dispatches on.

    Returns:
        The registered ``LLMConfig.provider`` strings, sorted.
    """
    return tuple(sorted(_PROVIDER_REGISTRY))


def provider_display_name(provider: str) -> str:
    """Return the human-readable display name for a provider string.

    Used to name the active provider in cloud-egress warnings and consent
    errors (e.g. ``"anthropic"`` → ``"Anthropic"``).

    Args:
        provider: The ``LLMConfig.provider`` string.

    Returns:
        The registered provider's ``PROVIDER_NAME``, or *provider* verbatim
        when it names no registered backend.
    """
    provider_cls = _PROVIDER_REGISTRY.get(provider)
    return provider_cls.PROVIDER_NAME if provider_cls is not None else provider
