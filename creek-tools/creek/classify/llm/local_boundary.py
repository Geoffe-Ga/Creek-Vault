"""Loopback boundary for the local Ollama runtime (#1849).

:class:`~creek.classify.llm.providers.OllamaProvider` reports ``is_cloud =
False`` unconditionally, and the router's intimate-forces-local rule trusts
that label. ``LLMConfig.ollama_url`` is free-form, though, so without a check
the provider labelled *local* could dial any host on the network.

Every Ollama request goes through :func:`ollama_get` / :func:`ollama_post`,
which own both halves of the dial:

- **The URL.** :func:`ollama_endpoint` builds it and, when the container
  runtime sets :data:`LOOPBACK_ONLY_ENV`, refuses any endpoint that is not a
  literal loopback address. The refusal is a :class:`httpx.TransportError`, so
  every caller that already degrades on an unreachable daemon degrades the same
  way here instead of crashing. Without the flag a self-hosted LAN Ollama keeps
  working.
- **The transport.** It always ignores the proxy environment, so a loopback
  URL cannot be carried to an ``HTTP_PROXY`` or ``ALL_PROXY`` host. It still
  honours ``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` for TLS trust, and never reads
  ``.netrc``.

``tests/test_ollama_endpoint_invariant.py`` keeps this module the only place
an ``ollama_url`` is turned into a request URL, and every client it builds
proxy-free.
"""

from __future__ import annotations

import os
import re
import ssl
from functools import lru_cache
from ipaddress import ip_address
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

import httpx

if TYPE_CHECKING:
    from collections.abc import Mapping
    from urllib.parse import SplitResult

    from creek.config import LLMConfig

LOOPBACK_ONLY_ENV: Final[str] = "CREEK_OLLAMA_LOOPBACK_ONLY"
"""Process flag that confines every Ollama dial to a loopback endpoint."""

_TRUST_CACHE_SIZE: Final[int] = 8
"""Distinct CA mappings kept: one per environment a process has seen."""

_DISABLED_VALUES: Final[frozenset[str]] = frozenset({"", "0"})
_LOOPBACK_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})
_LOOPBACK_NAME: Final[str] = "localhost"
_REFUSAL: Final[str] = (
    "Ollama endpoint is not a loopback address; "
    "refusing to dial it in loopback-only mode"
)


OLLAMA_CLOUD: Final[str] = "ollama-cloud"
"""The provider's name for a model that Ollama runs on its own servers."""

CLOUD_TAG: Final[re.Pattern[str]] = re.compile(r"[:-]cloud\s*$", re.IGNORECASE)
"""The end of an Ollama model's name when Ollama runs it on its own servers.

The daemon on this computer takes the call and forwards the text.
"""


class NonLoopbackOllamaError(httpx.TransportError):
    """A refused dial to a non-loopback Ollama endpoint.

    The message is a fixed string: it never carries the configured URL, so a
    log line or a structured refusal cannot reveal where the config pointed.
    """

    def __init__(self) -> None:
        """Build the fixed, URL-free refusal."""
        super().__init__(_REFUSAL)


def is_loopback_url(url: str) -> bool:
    """Return whether *url* names a literal loopback HTTP(S) endpoint.

    Only ``localhost`` or an IP literal in the loopback range qualifies. No
    DNS lookup is made, so a name that merely *resolves* to loopback is
    refused, as are userinfo-bearing URLs (``http://127.0.0.1@host``), the
    unspecified address ``0.0.0.0`` and every private-network address.

    Args:
        url: The configured Ollama base URL.

    Returns:
        ``True`` only for a well-formed loopback HTTP(S) URL.
    """
    parts = _split(url)
    if parts is None or parts.scheme not in _LOOPBACK_SCHEMES:
        return False
    if parts.hostname is None or "@" in parts.netloc:
        return False
    return _is_loopback_host(parts.hostname)


def _split(url: str) -> SplitResult | None:
    """Return *url*'s parts, or ``None`` when its host or port is malformed."""
    try:
        parts = urlsplit(url)
        _ = (parts.hostname, parts.port)
    except ValueError:
        return None
    return parts


def runs_on_this_computer(config: LLMConfig) -> bool:
    """Return whether the model that *config* names runs on this computer.

    The owner lets such a model read their personal notes in full (#2550), so
    this asks for more than "not a cloud provider". An Ollama on another
    computer isn't this one, and a model tagged ``cloud`` isn't here at all.

    Args:
        config: The stage's LLM configuration.

    Returns:
        ``True`` only for an Ollama model served from a loopback address.
    """
    return (
        config.provider == "ollama"
        and is_loopback_url(config.ollama_url)
        and CLOUD_TAG.search(config.model or "") is None
    )


def _is_loopback_host(hostname: str) -> bool:
    """Return whether *hostname* is ``localhost`` or a loopback IP literal."""
    if hostname == _LOOPBACK_NAME:
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


def loopback_only_enforced(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether this process confines Ollama to loopback.

    Args:
        environ: Environment to read; ``os.environ`` when omitted.

    Returns:
        ``True`` when :data:`LOOPBACK_ONLY_ENV` is set to anything other than
        an empty string or ``0``.
    """
    source = os.environ if environ is None else environ
    return source.get(LOOPBACK_ONLY_ENV, "").strip() not in _DISABLED_VALUES


def ollama_endpoint(config: LLMConfig, path: str) -> str:
    """Return the request URL for *path* on the configured Ollama runtime.

    Args:
        config: The stage's LLM configuration carrying ``ollama_url``.
        path: The API path, starting with ``/``.

    Returns:
        ``ollama_url`` joined with *path*.

    Raises:
        NonLoopbackOllamaError: In loopback-only mode, when ``ollama_url`` is
            not a loopback endpoint.
    """
    if loopback_only_enforced() and not is_loopback_url(config.ollama_url):
        raise NonLoopbackOllamaError
    return f"{config.ollama_url}{path}"


def ollama_client(
    timeout: float,
    *,
    base_url: str = "",
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """Return a client that never routes through an environment proxy.

    Every Ollama dial — the provider, the readiness probe and the capacity
    bench — uses this client, so the proxy and TLS-trust rules live once.

    httpx's default ``trust_env=True`` sends even a loopback URL through
    ``HTTP_PROXY`` / ``ALL_PROXY`` unless ``NO_PROXY`` exempts it, which would
    carry a prompt to the proxy host while the provider stays labelled local.
    Ollama is local by contract, so this holds whether or not loopback-only
    mode is on.

    Args:
        timeout: HTTP timeout in seconds.
        base_url: Optional base URL for relative request paths.
        transport: Optional injected transport (tests use
            ``httpx.MockTransport``).

    Returns:
        A proxy-free client verifying TLS per :func:`environment_ca_trust`.
    """
    return httpx.Client(
        base_url=base_url,
        timeout=timeout,
        transport=transport,
        trust_env=False,
        verify=environment_ca_trust(),
    )


@lru_cache(maxsize=_TRUST_CACHE_SIZE)
def _trust_context(cafile: str, capath: str, *, httpx_default: bool) -> ssl.SSLContext:
    """Build one verifying client context for a CA mapping, at most once.

    Building a context parses a whole CA bundle. On the managed-vault image
    (OpenSSL 3.0) that measured ~70 ms of CPU per build, and every model
    dial used to pay it — on a 6.25%-baseline shared core, more than a
    second of wall time per fragment (incident 2026-11-29, R3). A client
    context is safe to share across threads and connections, so one is built
    per distinct mapping and reused. The cache is keyed by the environment's
    *values*, so changing ``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` takes effect on
    the next dial; editing a bundle's bytes in place needs a restart.

    Args:
        cafile: ``SSL_CERT_FILE``, or ``""``.
        capath: ``SSL_CERT_DIR``, or ``""``.
        httpx_default: With neither set, ``True`` uses httpx's own default
            (its certifi bundle), ``False`` the interpreter's default roots.

    Returns:
        A context with ``CERT_REQUIRED`` and hostname checking.
    """
    if cafile:
        return ssl.create_default_context(cafile=cafile)
    if capath:
        return ssl.create_default_context(capath=capath)
    if httpx_default:
        return httpx.create_ssl_context(trust_env=False)
    return ssl.create_default_context()


def environment_trust_context(*, httpx_default: bool) -> ssl.SSLContext:
    """Return the shared context for this environment's CA mapping.

    ``SSL_CERT_FILE`` wins over ``SSL_CERT_DIR``, as httpx maps them under
    ``trust_env=True``; with neither set, *httpx_default* picks the roots.

    Args:
        httpx_default: ``True`` for httpx's certifi default, ``False`` for
            the interpreter's default roots.

    Returns:
        The cached context (see :func:`_trust_context`).
    """
    return _trust_context(
        os.environ.get("SSL_CERT_FILE", ""),
        os.environ.get("SSL_CERT_DIR", ""),
        httpx_default=httpx_default,
    )


def environment_ca_trust() -> ssl.SSLContext:
    """Return the CA trust a proxy-free client verifies TLS against.

    Shared by every client that sets ``trust_env=False``: the Ollama boundary
    here, and the attested enclave's two dials (#1933).

    ``trust_env=False`` keeps proxies out, but it also stops httpx reading
    ``SSL_CERT_FILE`` / ``SSL_CERT_DIR``, which would silently break an HTTPS
    Ollama whose private CA is trusted that way. So that trust is rebuilt
    here, mapped exactly as httpx does under ``trust_env=True``: the file wins
    over the directory, and with neither set httpx's own certifi default
    applies. ``.netrc`` credentials are deliberately not read.

    The context is built once and shared (:func:`_trust_context`). Returning
    ``True`` for the certifi default, as this once did, made httpx build a
    fresh context inside every per-call ``httpx.Client`` — the same bundle
    parse, once per fragment.
    """
    return environment_trust_context(httpx_default=True)


def ollama_get(config: LLMConfig, path: str, *, timeout: float) -> httpx.Response:
    """``GET`` *path* on the configured Ollama runtime, bypassing env proxies.

    Args:
        config: The stage's LLM configuration carrying ``ollama_url``.
        path: The API path, starting with ``/``.
        timeout: HTTP timeout in seconds.

    Returns:
        The fully read response.

    Raises:
        NonLoopbackOllamaError: As :func:`ollama_endpoint`, before any dial.
        httpx.HTTPError: On a transport failure.
    """
    url = ollama_endpoint(config, path)
    with ollama_client(timeout) as client:
        return client.get(url)


def ollama_post(
    config: LLMConfig,
    path: str,
    *,
    payload: dict[str, object],
    timeout: float,
) -> httpx.Response:
    """``POST`` JSON *payload* to *path* on the Ollama runtime, bypassing proxies.

    Args:
        config: The stage's LLM configuration carrying ``ollama_url``.
        path: The API path, starting with ``/``.
        payload: The JSON request body.
        timeout: HTTP timeout in seconds.

    Returns:
        The fully read response.

    Raises:
        NonLoopbackOllamaError: As :func:`ollama_endpoint`, before any dial.
        httpx.HTTPError: On a transport failure.
    """
    url = ollama_endpoint(config, path)
    with ollama_client(timeout) as client:
        return client.post(url, json=payload)
