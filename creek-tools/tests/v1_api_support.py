"""Shared scaffolding for the Adepthood ``/v1`` HTTP API suite (#1074).

Nine ``tests/test_v1_api_*.py`` modules drive the same adapter, and every one
of them needs the same four things: a seeded vault, a bearer token that clears
:data:`creek_mcp.token_policy.MIN_TOKEN_LEN`, a verifier over two consumers,
and a :class:`~starlette.testclient.TestClient` over
:func:`creek_mcp.httpapi.app.create_app`. Restating those in eight places is
how two of them would eventually disagree about what "a valid request" is —
and a security suite whose modules disagree about the happy path is a suite
whose refusal tests are measuring different things.

So the scaffolding lives here once, and the *invariants* live in the test
modules. Nothing in this file asserts anything; it only builds requests.

**Every token below is a low-entropy test literal, not a real credential.**
They are spelled as concatenations, matching ``tests/test_mcp_remote.py``'s
``_STRONG_TOKEN``, so a secret scanner reads them as constructed strings.

This module is deliberately *not* named ``test_*``: pytest's ``python_files``
glob is ``test_*.py``, so it is imported, never collected.
"""

from __future__ import annotations

import asyncio
import base64
import re
import threading
import time
from typing import TYPE_CHECKING, Any, Final

from mcp.server.auth.provider import AccessToken
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from creek.classify.llm.orchestrator import LLMClassificationResult
from creek.models import (
    Confidence,
    Frequency,
    Mode,
    Phase,
    VoiceClassification,
    VoiceRegister,
)
from creek_mcp import policy
from creek_mcp.api.models import CONTRACT_MINOR, Capability
from creek_mcp.httpapi.app import create_app
from creek_mcp.httpapi.middleware import ceiling as ceiling_middleware
from creek_mcp.index_warmer import WARMER_THREAD_NAME
from creek_mcp.remote_auth import REMOTE_SCOPE, ConsumerTokenVerifier

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    import httpx
    import pytest

    from creek.models import Fragment
    from creek_mcp.httpapi.job_runtime import JobRuntime

# --------------------------------------------------------------------------- #
# Wire vocabulary the ADR publishes as literals
# --------------------------------------------------------------------------- #

CONTRACT_VERSION_HEADER: Final[str] = "X-Creek-Contract-Version"
"""Header carrying the client's ``major.minor``. Spelled out, not imported.

A header name is part of the published contract, so a test that read it back
out of the implementation could not notice a rename.
"""

CEILING_HEADER: Final[str] = "X-Creek-Tier-Ceiling"
"""Header carrying the caller's declared tier ceiling."""

WWW_AUTHENTICATE: Final[str] = 'Bearer realm="creek"'
"""The exact challenge a ``401`` carries. Names no vault and no path."""

ANONYMOUS_CONSUMER: Final[str] = "-"
"""How an unauthenticated request's consumer is rendered in the access log.

A non-identifying placeholder: the request had no credential, so there is no
identity to record, and inventing one (``"unknown"``, the peer address, the
supplied-but-rejected token) would put caller-derived material in the log.
"""

HEALTH_BODY: Final[dict[str, str]] = {"status": "ok"}
"""The whole of ``GET /v1/health``'s body: one constant, derived from nothing.

Liveness must not be a side channel. Anything the vault, the config or the
clock could vary would make a probe endpoint into a disclosure endpoint.
"""

# --------------------------------------------------------------------------- #
# Consumers and their tokens
# --------------------------------------------------------------------------- #

CONSUMER: Final[str] = "adepthood"
"""The primary test consumer."""

OTHER_CONSUMER: Final[str] = "crawdad"
"""A second configured consumer, so identity can be told apart from presence."""

# 43 chars — clears the 32-char minimum (#838). Low-entropy test literal,
# not a real credential.
STRONG_TOKEN: Final[str] = "unit-test-strong-token-" + "a" * 20

# 42 chars. test literal, not a real credential.
OTHER_TOKEN: Final[str] = "unit-test-other-token-" + "b" * 20

# 44 chars, configured for nobody. test literal, not a real credential.
UNKNOWN_TOKEN: Final[str] = "unit-test-unknown-token-" + "c" * 20

# --------------------------------------------------------------------------- #
# Credential lifetime (#1267)
# --------------------------------------------------------------------------- #

LONG_PAST: Final[int] = 1_000_000
"""An epoch second in January 1970 — unambiguously past, and it cannot flake.

Deliberately **not** derived from ``creek_mcp.remote_auth._now``. That alias is
the same clock ``verify_token`` mints with, so back-dating it would move the
mint and the check together and leave the credential live — a reproduction that
goes green while proving nothing about expiry.
"""

FAR_FUTURE: Final[int] = 4_000_000_000
"""An epoch second in 2096, so a live credential cannot age into a failure."""

EPOCH_ZERO: Final[int] = 0
"""A falsy stamped instant. ``/v1`` refuses it; the SDK's truthiness guard serves it."""


class StampedAccessVerifier(ConsumerTokenVerifier):
    """Authenticates any bearer, then stamps a caller-chosen identity and expiry.

    Both network gates take an **injected** verifier — ``create_app`` on the
    ``/v1`` side, ``build_server`` on the MCP side — which is the public seam
    #1100 was filed on, and the only way a credential with a real
    ``client_id`` and a dead ``expires_at`` can reach either of them. The
    production verifier cannot produce one:
    :meth:`~creek_mcp.remote_auth.ConsumerTokenVerifier.verify_token` stamps
    ``expires_at`` at ``now + TTL`` inside the very call the gate then checks,
    so it is fresh by construction.

    It lives here rather than in a test module because two copies of it — one
    per surface — is exactly the divergence ``tests/test_admission_parity.py``
    exists to rule out. Its whole premise is that both columns are handed *the
    same* credential.

    It accepts **any** token on purpose. A refusal measured against it
    therefore cannot be attributed to an unknown or malformed credential,
    which is what makes an expiry assertion an assertion about expiry.
    """

    def __init__(
        self,
        tokens: Mapping[str, Sequence[str]],
        *,
        client_id: str = CONSUMER,
        expires_at: int | None,
    ) -> None:
        """Store the identity and expiry every issued token will carry.

        Args:
            tokens: The configured consumers and their token sets.
            client_id: The consumer name to stamp.
            expires_at: The instant to stamp, or ``None`` for no expiry.
        """
        super().__init__(tokens)
        self._client_id = client_id
        self._expires_at = expires_at

    async def verify_token(self, token: str) -> AccessToken | None:
        """Return an access token carrying the stamped identity and expiry.

        Args:
            token: The presented bearer.

        Returns:
            The stamped :class:`AccessToken`.
        """
        return AccessToken(
            token=token,
            client_id=self._client_id,
            scopes=[REMOTE_SCOPE],
            expires_at=self._expires_at,
        )


def stamped(
    expires_at: int | None, *, client_id: str = CONSUMER
) -> StampedAccessVerifier:
    """Return a :class:`StampedAccessVerifier` over the suite's one consumer.

    Args:
        expires_at: The instant to stamp, or ``None`` for no expiry.
        client_id: The consumer name to stamp.

    Returns:
        The configured verifier.
    """
    return StampedAccessVerifier(
        {CONSUMER: (STRONG_TOKEN,)}, client_id=client_id, expires_at=expires_at
    )


# --------------------------------------------------------------------------- #
# The six published routes
# --------------------------------------------------------------------------- #

CAPABILITIES_PATH: Final[str] = "/v1/capabilities"
"""The negotiation endpoint; exempt from the contract-version gate."""

JOURNAL_TEMPLATE: Final[str] = "/v1/journal-entries/{external_id}"
"""The journal route *template* — what a log line may name."""

JOURNAL_PATH: Final[str] = "/v1/journal-entries/abc"
"""A concrete journal path — what a log line may never name."""

VOICE_DRAFT_TEMPLATE: Final[str] = "/v1/voice-drafts/{external_id}"
"""The Voice Draft resource template; no caller-owned id appears here."""

LETTERS_TEMPLATE: Final[str] = "/v1/letters/{external_id}"
"""The letter-writing template (#1862); no caller-owned id appears here."""

REFLECTIONS_PATH: Final[str] = "/v1/reflections"
"""The reflection endpoint."""

WHEEL_PATH: Final[str] = "/v1/wheel"
"""The wheel endpoint."""

UPLOAD_PATH: Final[str] = "/v1/uploads"
"""The document-upload endpoint (contract 0.8, #1524)."""

DRIVE_CONNECTOR_PATH: Final[str] = "/v1/connectors/drive"
"""The Drive connector resource: ``GET`` reads its state, ``DELETE`` clears it.

The first published template serving two methods (contract 0.9, #1527), which
is why :data:`MOUNTED` below carries it twice.
"""

DRIVE_SYNC_PATH: Final[str] = "/v1/connectors/drive/syncs"
"""The Drive incremental-sync endpoint (contract 0.9, #1527)."""

DRIVE_AUTHORIZATION_PATH: Final[str] = "/v1/connectors/drive/authorizations"
"""Where a Drive authorization is begun (contract 0.11, #1568).

``POST`` here mints one; ``POST`` to ``{this}/{state}`` completes it. Both are
ordinary authenticated routes: ADR-0012 keeps the OAuth redirect at the caller
precisely so no anonymous callback has to be mounted on this server.
"""

DRIVE_AUTHORIZATION_TEMPLATE: Final[str] = "/v1/connectors/drive/authorizations/{state}"
"""The complete-authorization route *template* — what a log line may name."""

CLASSIFICATIONS_PATH: Final[str] = "/v1/classifications"
"""The whole-vault classification endpoint (contract 0.10, #1570)."""

LINKS_PATH: Final[str] = "/v1/links"
"""The whole-vault linking endpoint (contract 0.10, #1570)."""

PIPELINE_STATUS_PATH: Final[str] = "/v1/pipeline/status"
"""Per-folder counts and per-document stage trails (contract 0.34, #2124)."""

JOB_TEMPLATE: Final[str] = "/v1/jobs/{job_id}"
"""The durable pipeline-job status route template (contract 0.14, #1605)."""

JOB_PATH: Final[str] = "/v1/jobs/00000000-0000-4000-8000-000000000000"
"""One syntactically valid concrete job path for route-wide assertions."""

AGENT_ACTIVITY_PATH: Final[str] = "/v1/agent-activity"
"""The owner's content-free activity projection (#1968)."""

EXPORT_PATH: Final[str] = "/v1/export"
"""``GET /v1/export``: the owner-only paged export (#2033)."""

HEALTH_PATH: Final[str] = "/v1/health"
"""The liveness probe."""

OP_CAPABILITIES: Final[str] = "getCapabilities"
"""``operation_id`` of ``GET /v1/capabilities``."""

OP_JOURNAL_UPSERT: Final[str] = "upsertJournalEntry"
"""``operation_id`` of ``PUT /v1/journal-entries/{external_id}``."""

OP_REFLECTIONS: Final[str] = "createReflection"
"""``operation_id`` of ``POST /v1/reflections``."""

OP_WHEEL: Final[str] = "getWheel"
"""``operation_id`` of ``GET /v1/wheel``."""

OP_UPLOAD: Final[str] = "uploadDocument"
"""``operation_id`` of ``POST /v1/uploads``."""

OP_DRIVE_STATUS: Final[str] = "getDriveConnector"
"""``operation_id`` of ``GET /v1/connectors/drive``."""

OP_DRIVE_SYNC: Final[str] = "syncDriveConnector"
"""``operation_id`` of ``POST /v1/connectors/drive/syncs``."""

OP_DRIVE_DISCONNECT: Final[str] = "disconnectDriveConnector"
"""``operation_id`` of ``DELETE /v1/connectors/drive``."""

OP_DRIVE_AUTHORIZE: Final[str] = "createDriveAuthorization"
"""``operation_id`` of ``POST /v1/connectors/drive/authorizations``."""

OP_DRIVE_AUTHORIZE_COMPLETE: Final[str] = "completeDriveAuthorization"
"""``operation_id`` of ``POST /v1/connectors/drive/authorizations/{state}``."""

OP_CLASSIFY: Final[str] = "createClassification"
"""``operation_id`` of ``POST /v1/classifications``."""

OP_LINK: Final[str] = "createLink"
"""``operation_id`` of ``POST /v1/links``."""

OP_HEALTH: Final[str] = "getHealth"
"""``operation_id`` of ``GET /v1/health``."""

MOUNTED: Final[tuple[tuple[str, str], ...]] = (
    ("GET", CAPABILITIES_PATH),
    ("PUT", JOURNAL_PATH),
    ("DELETE", JOURNAL_PATH),
    ("POST", REFLECTIONS_PATH),
    ("GET", WHEEL_PATH),
    ("POST", UPLOAD_PATH),
    ("GET", DRIVE_CONNECTOR_PATH),
    ("POST", DRIVE_SYNC_PATH),
    ("POST", DRIVE_AUTHORIZATION_PATH),
    ("POST", f"{DRIVE_AUTHORIZATION_PATH}/abc"),
    ("DELETE", DRIVE_CONNECTOR_PATH),
    ("POST", CLASSIFICATIONS_PATH),
    ("POST", LINKS_PATH),
    ("GET", JOB_PATH),
    ("GET", AGENT_ACTIVITY_PATH),
    ("GET", EXPORT_PATH),
    ("GET", HEALTH_PATH),
)
"""Every ``(method, concrete path)`` pair a client can actually reach."""

MOUNTED_IDS: Final[tuple[str, ...]] = (
    "capabilities",
    "journal-upsert",
    "journal-withdraw",
    "reflections",
    "wheel",
    "upload",
    "drive-status",
    "drive-sync",
    "drive-authorize",
    "drive-authorize-complete",
    "drive-disconnect",
    "classifications",
    "links",
    "job-status",
    "agent-activity",
    "export",
    "health",
)
"""Stable parametrize ids for :data:`MOUNTED`, in the same order."""

VERSIONED: Final[tuple[tuple[str, str], ...]] = (
    ("PUT", JOURNAL_PATH),
    ("DELETE", JOURNAL_PATH),
    ("POST", REFLECTIONS_PATH),
    ("GET", WHEEL_PATH),
    ("POST", UPLOAD_PATH),
    ("GET", DRIVE_CONNECTOR_PATH),
    ("POST", DRIVE_SYNC_PATH),
    ("POST", DRIVE_AUTHORIZATION_PATH),
    ("POST", f"{DRIVE_AUTHORIZATION_PATH}/abc"),
    ("DELETE", DRIVE_CONNECTOR_PATH),
    ("POST", CLASSIFICATIONS_PATH),
    ("POST", LINKS_PATH),
    ("GET", JOB_PATH),
    ("GET", AGENT_ACTIVITY_PATH),
    ("GET", EXPORT_PATH),
)
"""The concrete-path routes the contract-version gate applies to."""

VERSIONED_IDS: Final[tuple[str, ...]] = (
    "journal-upsert",
    "journal-withdraw",
    "reflections",
    "wheel",
    "upload",
    "drive-status",
    "drive-sync",
    "drive-authorize",
    "drive-authorize-complete",
    "drive-disconnect",
    "classifications",
    "links",
    "job-status",
    "agent-activity",
    "export",
)
"""Stable parametrize ids for :data:`VERSIONED`."""

STUB_METHOD: Final[str] = "POST"
"""The verb of the route the honesty-stub tests mount a synthetic stub on."""

STUB_PATH: Final[str] = REFLECTIONS_PATH
"""The path of that route.

#1077 built the last capability, so *no* entry in the real route table reaches
:class:`~creek_mcp.httpapi.handlers.UnimplementedHandler` any more. The stub is
still the machinery that keeps the *next* capability honest, and an unexercised
guard rots, so the tests that used to sweep the genuinely-unbuilt routes now
substitute one handler and drive the same path. ``reflections`` is chosen
because it was the last route to be built, so the substitution reproduces the
exact state the suite was asserting the day before.
"""

STUB_CAPABILITY: Final[Capability] = Capability.REFLECTIONS
"""The capability :data:`STUB_PATH` serves, for the stamp assertion."""


def stubbed_client(vault_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Return a client over an app whose :data:`STUB_PATH` is the honest ``501``.

    Args:
        vault_path: The vault the app is built over.
        monkeypatch: The active monkeypatch fixture; the substitution is undone
            with the test, so no other module sees a stubbed route table.

    Returns:
        A test client over the substituted application.
    """
    from creek_mcp.httpapi import handlers as handlers_module

    stub = handlers_module.unimplemented(STUB_CAPABILITY)
    monkeypatch.setattr(
        handlers_module,
        "HANDLERS",
        {**handlers_module.HANDLERS, OP_REFLECTIONS: stub},
    )
    return TestClient(build_app(vault_path=vault_path))


VALID_JOURNAL_BODY: Final[dict[str, Any]] = {
    "content": "a sentence the server must never echo",
    "tier": "open",
}
"""A body that validates against ``JournalUpsertRequest``."""

VALID_REFLECTION_BODY: Final[dict[str, Any]] = {
    "content": "a sentence the server must never echo",
    "max_notes": 2,
}
"""A body that validates against ``ReflectionRequest``."""

VALID_UPLOAD_BODY: Final[dict[str, Any]] = {
    "filename": "note.md",
    # base64 of b"a sentence the server must never echo\n", derived at import
    # rather than pasted, so the fixture cannot drift from the plaintext the
    # leak sweeps look for.
    "content_base64": base64.b64encode(
        b"a sentence the server must never echo\n"
    ).decode("ascii"),
    "external_id": "adepthood:doc:support",
    "tier": "open",
}
"""A body that validates against ``UploadRequest``."""

VALID_CLASSIFICATION_BODY: Final[dict[str, Any]] = {"method": "llm"}
"""A body that validates against ``ClassificationRequest``: ``llm`` is the only
method since contract 0.42 (#2156)."""

VALID_LINK_BODY: Final[dict[str, Any]] = {"method": "eddies"}
"""A body that validates against ``LinkRequest``."""


# --------------------------------------------------------------------------- #
# Vault + filesystem
# --------------------------------------------------------------------------- #


def seed_vault(root: Path) -> Path:
    """Materialise the minimal Creek vault scaffold under *root*.

    Copied from ``tests/test_mcp_remote.py``'s ``vault`` fixture so the two
    suites agree on what "a present vault" means; ``00-Creek-Meta`` is the
    marker :func:`creek_mcp.tools.handshake.vault_available` probes for.

    Args:
        root: A ``tmp_path`` to scaffold in place.

    Returns:
        *root*, for use as the vault path.
    """
    for sub in (
        "00-Creek-Meta/State",
        "00-Creek-Meta/audit",
        "01-Fragments/Notes",
        "02-Threads/Active",
        "03-Eddies",
        "creek-skills",
    ):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def snapshot(root: Path) -> list[str]:
    """Return every path under *root*, vault-relative and sorted.

    The comparison unit for "this request touched nothing": a refusal that
    creates ``00-Creek-Meta/audit/mcp.jsonl`` has read the vault, whatever its
    status line says.

    Args:
        root: The vault root.

    Returns:
        Sorted POSIX-style relative paths of every entry beneath *root*.
    """
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))


# --------------------------------------------------------------------------- #
# App + client construction
# --------------------------------------------------------------------------- #


def verifier(
    tokens: Mapping[str, Sequence[str]] | None = None,
) -> ConsumerTokenVerifier:
    """Return a verifier over the suite's two consumers, or over *tokens*.

    Args:
        tokens: An explicit ``{consumer: (token, ...)}`` map, or ``None`` for
            the two-consumer default. The value is a **sequence** of tokens and
            never a bare ``str``: since #895 a consumer may hold an ordered set
            of currently-valid tokens so a rotation needs no cutover, and
            :class:`~creek_mcp.remote_auth.ConsumerTokenVerifier` refuses a bare
            string at runtime as well as in its signature — ``str`` is itself a
            ``Sequence[str]``, so one would otherwise be read as one
            single-character token per letter, each of which
            ``hmac.compare_digest`` accepts.

    Returns:
        A :class:`creek_mcp.remote_auth.ConsumerTokenVerifier` — the *same*
        registry the MCP surface uses, never a second one.
    """
    if tokens is None:
        tokens = {CONSUMER: (STRONG_TOKEN,), OTHER_CONSUMER: (OTHER_TOKEN,)}
    return ConsumerTokenVerifier(tokens)


def build_app(**kwargs: Any) -> Starlette:
    """Build the ``/v1`` app, defaulting the verifier to the suite's.

    Every test supplies its credentials explicitly rather than letting the
    factory read the environment, so no test can pass because the operator
    happens to have ``CREEK_MCP_CONSUMER_TOKENS`` exported.

    Args:
        **kwargs: Passed through to
            :func:`creek_mcp.httpapi.app.create_app`.

    Returns:
        The configured Starlette application.
    """
    kwargs.setdefault("verifier", verifier())
    return create_app(**kwargs)


def client(**kwargs: Any) -> TestClient:
    """Return a ``TestClient`` over :func:`build_app`.

    Args:
        **kwargs: Passed through to :func:`build_app`.

    Returns:
        A test client that never opens a socket.
    """
    return TestClient(build_app(**kwargs))


def runtime_of(api: TestClient) -> JobRuntime:
    """Return the job runtime of the app *api* serves.

    Args:
        api: A client over :func:`build_app`.

    Returns:
        The app's :class:`~creek_mcp.httpapi.job_runtime.JobRuntime`.
    """
    app = api.app
    assert isinstance(app, Starlette)
    runtime: JobRuntime = app.state.pipeline_jobs
    return runtime


async def _settled(runtime: JobRuntime) -> None:
    """Wait for the start-up job resume, then for every job task running."""
    if runtime.resume_task is not None:
        await runtime.resume_task
    while runtime.tasks:
        await asyncio.wait(set(runtime.tasks))


def settle_jobs(api: TestClient) -> None:
    """Block until a started client's app has resumed and finished every job (#2203).

    Synchronises on the app's own tasks through the client's portal, so no
    caller sleeps or polls to let a job finish.

    Args:
        api: A client inside its ``with`` block, so its lifespan has run.
    """
    assert api.portal is not None
    api.portal.call(_settled, runtime_of(api))


_WARMER_JOIN_SECONDS: Final[float] = 30.0
"""Far longer than indexing a test vault takes; reaching it is a failure."""


def settle_index_warmers() -> None:
    """Block until every background index refresh in this process has finished.

    A served reflection leaves an
    :class:`~creek_mcp.index_warmer.IndexWarmer` thread writing the vault's
    index after its answer, and closing the client does not stop it. Call this
    before reading a vault's files: SQLite's side files come and go under a
    live refresh, and what it writes late would otherwise go unread.
    """
    for thread in threading.enumerate():
        if thread.name == WARMER_THREAD_NAME:
            thread.join(timeout=_WARMER_JOIN_SECONDS)
            assert not thread.is_alive(), "a background index refresh never finished"


def headers(
    *,
    token: str | None = STRONG_TOKEN,
    minor: str | None = CONTRACT_MINOR,
    ceiling: str | None = None,
) -> dict[str, str]:
    """Build the request headers for a ``/v1`` call.

    Args:
        token: Bearer token, or ``None`` to send no ``Authorization`` header.
        minor: Contract minor, or ``None`` to send no version header.
        ceiling: Declared tier ceiling, or ``None`` to send none (which the
            adapter must read as ``open`` — fail closed).

    Returns:
        The header mapping.
    """
    built: dict[str, str] = {}
    if token is not None:
        built["Authorization"] = f"Bearer {token}"
    if minor is not None:
        built[CONTRACT_VERSION_HEADER] = minor
    if ceiling is not None:
        built[CEILING_HEADER] = ceiling
    return built


# --------------------------------------------------------------------------- #
# Response inspection
# --------------------------------------------------------------------------- #


def envelope(response: httpx.Response) -> dict[str, Any]:
    """Return *response*'s JSON body as a dict.

    Args:
        response: The response under test.

    Returns:
        The decoded body.
    """
    body: dict[str, Any] = response.json()
    return body


def blank_request_id(body: dict[str, Any]) -> dict[str, Any]:
    """Return *body* with its ``request_id`` replaced by a fixed placeholder.

    ``request_id`` is the one field an error envelope is *allowed* to vary, so
    blanking it is what makes "every refusal is byte-identical" a checkable
    claim rather than a slogan.

    Args:
        body: A decoded error envelope.

    Returns:
        A copy carrying a constant ``request_id``.
    """
    return {**body, "request_id": "<blanked>"}


def header_items(response: httpx.Response) -> frozenset[tuple[str, str]]:
    """Return *response*'s headers as lowercased-name/verbatim-value pairs.

    Names *and* values, deliberately. An earlier version of this helper
    returned names alone, which made "every refusal is identical" a claim
    about the shape of the header block rather than about its contents — and
    a ``WWW-Authenticate`` that named the vault, or a ``Content-Length`` that
    varied with which route was probed, would have passed it. Values are
    compared byte-for-byte with no normalisation, because a difference this
    helper smoothed over is a difference a caller could still measure.

    Args:
        response: The response under test.

    Returns:
        The set of ``(name, value)`` pairs.
    """
    return frozenset((name.lower(), value) for name, value in response.headers.items())


_PATH_LIKE: Final[re.Pattern[str]] = re.compile(r"(?:/[A-Za-z0-9._~{}-]+){2,}")
"""Two or more slash-delimited segments: a filesystem or URL path."""


def contains_a_path(text: str) -> bool:
    """Return whether *text* carries a multi-segment path.

    Catches both a vault path leaking out of a handler and a request path
    echoed back into a refusal body.

    Args:
        text: The raw response text.

    Returns:
        ``True`` when a path-shaped substring is present.
    """
    return _PATH_LIKE.search(text) is not None


# --------------------------------------------------------------------------- #
# Spies
# --------------------------------------------------------------------------- #


def spy_admitted_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[policy.CallerIdentity, object, object]]:
    """Record every :func:`creek_mcp.policy.admitted_ceiling` call, pass-through.

    The real function still decides — the spy only watches — so a test using it
    exercises the production admission path rather than a stub of it.

    Patched on the ceiling middleware's own module namespace, which pins that
    the middleware reaches the decision by importing the name from
    :mod:`creek_mcp.policy` rather than reimplementing it.

    Args:
        monkeypatch: The active monkeypatch fixture.

    Returns:
        A list that accumulates ``(identity, requested, verdict)`` per call.
    """
    calls: list[tuple[policy.CallerIdentity, object, object]] = []
    real = policy.admitted_ceiling

    def _spy(
        identity: policy.CallerIdentity, requested: object
    ) -> policy.Admission | policy.Refusal:
        verdict = real(identity, requested)
        calls.append((identity, requested, verdict))
        return verdict

    monkeypatch.setattr(ceiling_middleware, "admitted_ceiling", _spy)
    return calls


# --------------------------------------------------------------------------- #
# Route introspection
# --------------------------------------------------------------------------- #


def mounted_routes(app: Starlette) -> list[Route]:
    """Return every concrete :class:`starlette.routing.Route` on *app*.

    Args:
        app: The application under test.

    Returns:
        The mounted routes, in mount order.
    """
    return [route for route in app.routes if isinstance(route, Route)]


def mounted_method_paths(app: Starlette) -> set[tuple[str, str]]:
    """Return the ``(method, path template)`` pairs *app* actually serves.

    Unfiltered on purpose. This helper used to drop ``HEAD`` on the grounds
    that Starlette adds it implicitly alongside ``GET`` and it "is not a
    published operation" — but a verb the server answers *is* served whether or
    not anyone published it, and the filter is what let four undeclared ``HEAD``
    operations accumulate behind a green suite (#1143). What the helper reports
    is now the wire truth, and it is the route table's job to match it.

    Args:
        app: The application under test.

    Returns:
        The set of served ``(method, path)`` pairs.
    """
    return {
        (method, route.path)
        for route in mounted_routes(app)
        for method in (route.methods or set())
    }


def route_for(app: Starlette, path: str, method: str) -> Route:
    """Return the route *app* mounts at *path* for *method*.

    Args:
        app: The application under test.
        path: The route *template* (``/v1/journal-entries/{external_id}``).
        method: The HTTP method.

    Returns:
        The matching route.

    Raises:
        LookupError: When no such route is mounted — which is itself a
            failure worth surfacing loudly rather than as ``None``.
    """
    for route in mounted_routes(app):
        if route.path == path and method in (route.methods or set()):
            return route
    msg = f"no route mounted for {method} {path}"
    raise LookupError(msg)


# --------------------------------------------------------------------------- #
# A deterministic model, for the classification route (#2156)
# --------------------------------------------------------------------------- #

MODEL_FREQUENCY: Final[Frequency] = Frequency.F3
"""The primary frequency :class:`FakeModel` answers for every fragment."""

MODEL_PHASE: Final[Phase] = Phase.RISING
"""The wavelength phase :class:`FakeModel` answers for every fragment."""

MODEL_MODE: Final[Mode] = Mode.EXPRESS
"""The wavelength mode :class:`FakeModel` answers for every fragment."""

MODEL_VOICE: Final[VoiceClassification] = VoiceClassification(
    voice_register=VoiceRegister.ANALYTICAL, confidence=Confidence.SETTLED
)
"""The voice :class:`FakeModel` answers: deliberately not an INTIMATE signal."""

HTTP_ACCEPTED: Final[int] = 202
"""The status a classification request is answered with: a job handle."""

_JOB_DEADLINE_SECONDS: Final[float] = 10.0
"""How long :func:`classify_over_v1` waits for a job to finish."""


class FakeModel:
    """Stands in for :class:`~creek.classify.llm.orchestrator.LLMClassifier`.

    Since #2156 ``POST /v1/classifications`` is a model pass or nothing, so a
    test that needs the route to classify needs a model. This one is
    deterministic, reachable, and answers :data:`MODEL_FREQUENCY`,
    :data:`MODEL_PHASE`, :data:`MODEL_MODE` and :data:`MODEL_VOICE` for every
    fragment, whatever its body says. Install it with :func:`install_fake_model`.
    """

    def __init__(self, config: Any, **_kwargs: Any) -> None:
        """Keep the stage config the engine resolved, as the real class does.

        Args:
            config: The resolved :class:`~creek.config.LLMConfig`.
            **_kwargs: The engine's per-tier keywords, ignored.
        """
        self.config = config

    @property
    def available(self) -> bool:
        """Always reachable."""
        return True

    def classify_with_reasoning(
        self, fragment: Fragment, content: str = ""
    ) -> LLMClassificationResult:
        """Answer the fixed verdict.

        Args:
            fragment: The fragment as loaded.
            content: Its body, unread.

        Returns:
            *fragment* with the fixed verdict on every axis above.
        """
        del content
        answered = fragment.model_copy(
            update={
                "frequency": fragment.frequency.model_copy(
                    update={"primary": MODEL_FREQUENCY}
                ),
                "wavelength": fragment.wavelength.model_copy(
                    update={"phase": MODEL_PHASE, "mode": MODEL_MODE}
                ),
                "voice": MODEL_VOICE,
            }
        )
        return LLMClassificationResult(fragment=answered, reasoning="")


def install_fake_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every classification pass in this test use :class:`FakeModel`.

    Args:
        monkeypatch: Restores the real classifier at teardown.
    """
    monkeypatch.setattr("creek.classify.classify_engine.LLMClassifier", FakeModel)


def classify_over_v1(
    api: TestClient,
    body: Mapping[str, Any] | None = None,
    *,
    request_headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run one ``llm`` classification job over ``/v1`` and return its terminal body.

    Args:
        api: The client.
        body: Extra request fields beside ``method``, or ``None``.
        request_headers: Headers for both calls, or :func:`headers`'s default.

    Returns:
        The terminal ``GET /v1/jobs/{job_id}`` body.

    Raises:
        AssertionError: When the request is not accepted or the job does not
            finish within :data:`_JOB_DEADLINE_SECONDS`.
    """
    sent = dict(request_headers) if request_headers is not None else headers()
    accepted = api.post(
        CLASSIFICATIONS_PATH, json={"method": "llm", **(body or {})}, headers=sent
    )
    assert accepted.status_code == HTTP_ACCEPTED, accepted.text
    return await_job(api, accepted.json()["job_id"], sent)


def await_job(
    api: TestClient, job_id: str, request_headers: Mapping[str, str]
) -> dict[str, Any]:
    """Read ``GET /v1/jobs/{job_id}`` until the job is terminal; return that body.

    Args:
        api: The client.
        job_id: The accepted job's handle.
        request_headers: Headers for the reads.

    Returns:
        The terminal job body (``succeeded`` or ``failed``).

    Raises:
        AssertionError: When the job does not finish within
            :data:`_JOB_DEADLINE_SECONDS`.
    """
    deadline = time.monotonic() + _JOB_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        polled: dict[str, Any] = api.get(
            f"/v1/jobs/{job_id}", headers=dict(request_headers)
        ).json()
        if polled["state"] in {"succeeded", "failed"}:
            return polled
        time.sleep(0.01)
    msg = f"job {job_id} did not finish"
    raise AssertionError(msg)
