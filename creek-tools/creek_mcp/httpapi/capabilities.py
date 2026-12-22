"""``GET /v1/capabilities`` — the one endpoint that must never lie (#1074).

It is the endpoint a client calls *first*, before it knows whether anything else
will work, so readiness lives in the body's ``status`` and never in the status
line. Three of the ADR's four states are HTTP ``200``; the fourth is "no body at
all", which a client must map to its own distinct *unreachable* state. A ``503``
here would collapse "your vault has not been scaffolded" into "the server is
down" — precisely the collapse epic #1071 exists to stop.

**It never fails on a broken configuration.** A missing, unparseable or invalid
``creek_config.yaml`` degrades to ``200 uninitialized``, because the handshake
is the endpoint an operator uses to *find out* the vault is broken; answering
``500`` would send them to look at the wrong thing. The catch is narrow —
:class:`OSError`, :class:`ValueError` (which
:class:`pydantic.ValidationError` subclasses) and the YAML parse error — rather
than a bare ``except Exception`` that would also swallow a bug in this module.

**It probes rather than calling the tool against an absent vault.** Readiness is
decided by :func:`creek_mcp.tools.handshake.vault_available`, which has no side
effect, and the tool is entered only once a vault genuinely exists. That began
as a workaround: the tool's audit append reached ``mkdir(parents=True,
exist_ok=True)``, so entering it against a directory with no ``00-Creek-Meta``
*created* ``00-Creek-Meta/audit/``, and the next call found the marker and
reported ``available: true`` for a vault nobody ever initialised. #1108 fixed
that at the source — the tool now records an absent-vault call to the process
log rather than to a log it would have to scaffold a vault to write. The probe
stays as the cheaper path and as defence in depth for a contract state that must
survive polling, but it is no longer the only thing standing between this
endpoint and a lie.

**Advertised equals implemented, intersected with what the caller negotiated.**
The ``capabilities`` list is :data:`creek_mcp.api.routes.IMPLEMENTED_CAPABILITIES`,
not ``set(Capability)`` — advertising an endpoint that answers ``501`` is a lie
a client cannot detect until it has already written the integration — and since
contract 0.8 it is filtered again by
:data:`creek_mcp.api.models.CAPABILITY_SINCE_MINOR`, so a client pinned to an
older minor is not offered a capability its own vendored contract has no
vocabulary for (#1524). The second filter has a matching enforcement in
:func:`creek_mcp.httpapi.app._predates_the_capability`: what is withheld here
is refused there, off the same table, so this endpoint's answer stays the truth
about what that caller can actually reach.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from creek.classify.llm.consent import is_managed_vault
from creek.classify.llm.pool_boundary import pool_url_configured
from creek.classify.llm.router import NON_INTIMATE_ROUTE
from creek.config import load_vault_config
from creek_mcp.api.models import (
    AGENT_MCP_SINCE_MINOR,
    CAPABILITY_SINCE_MINOR,
    CONTRACT_MINOR,
    JOURNAL_REVISION_SINCE_MINOR,
    KEYLESS_INFERENCE_SINCE_MINOR,
    LINK_REQUEST_KEY_SINCE_MINOR,
    PROVENANCE_SINCE_MINOR,
    REQUEST_KEYS_SINCE_MINOR,
    SUPPORTED_CONTRACT_MINORS,
    AgentMcpDiscovery,
    CapabilitiesResponse,
    CapabilitiesStatus,
    Capability,
    RequestKeyProvider,
    TierModel,
    VaultState,
    WireTierCeiling,
    minor_at_least,
)
from creek_mcp.api.routes import (
    CONTRACT_VERSION_HEADER,
    IMPLEMENTED_CAPABILITIES,
)
from creek_mcp.contract import CONTRACT_VERSION, ONTOLOGY_VERSION
from creek_mcp.httpapi import SERVER_NAME
from creek_mcp.httpapi.context import context_of
from creek_mcp.httpapi.deadline import read_off_loop
from creek_mcp.httpapi.errors import HTTP_OK, json_response
from creek_mcp.httpapi.vault import (
    UNREADABLE_CONFIG,
    configured_vault,
    embedding_request_key_providers,
    request_key_providers,
)
from creek_mcp.policy import Transport
from creek_mcp.provenance import POOL_PROVIDER
from creek_mcp.tools.handshake import AuthMode, handshake_tool, vault_available

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from starlette.requests import Request
    from starlette.responses import Response

    from creek_mcp.httpapi.context import RequestContext


def advertised_capabilities(declared_minor: str | None) -> list[Capability]:
    """Return what a caller at *declared_minor* is told this server can do.

    Two filters, and they answer different questions.
    :data:`~creek_mcp.api.routes.IMPLEMENTED_CAPABILITIES` answers "does a
    handler exist" — advertising an endpoint that answers ``501`` is a lie a
    client cannot detect until it has written the integration.
    :data:`~creek_mcp.api.models.CAPABILITY_SINCE_MINOR` answers "does this
    caller's contract describe it" — advertising a capability to a client
    pinned below the minor that published it offers a route whose response
    model and error codes are simply absent from the document that client
    vendored (#1524).

    In :class:`~creek_mcp.api.models.Capability` declaration order rather than
    set order, so the wire is deterministic and two servers at the same commit
    emit the same bytes.

    Args:
        declared_minor: The caller's ``X-Creek-Contract-Version``, or ``None``
            when it sent none. Silence is answered with the server's own full
            list: a client that has pinned nothing has vendored nothing that
            the newest capability could contradict, and it is exactly the
            client — a first-time integrator, an operator with ``curl`` —
            that most needs to see what is here. It is also not a way in: the
            content routes refuse a request that declares no minor, so nothing
            is *reachable* on the strength of having been listed here.

    Returns:
        The capabilities to advertise, in declaration order.
    """
    return [
        capability
        for capability in Capability
        if capability in IMPLEMENTED_CAPABILITIES
        and (
            declared_minor is None
            or minor_at_least(declared_minor, CAPABILITY_SINCE_MINOR[capability])
        )
    ]


def advertised_request_key_providers(
    declared_minor: str | None,
) -> list[RequestKeyProvider] | None:
    """Return the request-key providers to tell this caller about, or ``None``.

    The field-level twin of :func:`advertised_capabilities`: a caller that
    declared no minor is told everything, and one below
    :data:`~creek_mcp.api.models.REQUEST_KEYS_SINCE_MINOR` is told nothing, so
    the key is omitted from a handshake its vendored, closed schema predates.

    Args:
        declared_minor: The caller's ``X-Creek-Contract-Version``, or ``None``.

    Returns:
        ``None`` to omit the field; otherwise the providers this vault will
        spend a writer's key on, which is empty on a self-connected vault.
    """
    if declared_minor is not None and not minor_at_least(
        declared_minor, REQUEST_KEYS_SINCE_MINOR
    ):
        return None
    return [RequestKeyProvider(name) for name in request_key_providers()]


def advertised_embedding_request_key_providers(
    declared_minor: str | None,
) -> list[RequestKeyProvider] | None:
    """Return the link-embedding key vendors to tell this caller, or ``None``.

    The twin of :func:`advertised_request_key_providers`, gated on
    :data:`~creek_mcp.api.models.LINK_REQUEST_KEY_SINCE_MINOR` (#2154).

    Args:
        declared_minor: The caller's ``X-Creek-Contract-Version``, or ``None``.

    Returns:
        ``None`` to omit the field; otherwise the vendors ``POST /v1/links``
        will embed with on a writer's key, empty on a self-connected vault.
    """
    if declared_minor is not None and not minor_at_least(
        declared_minor, LINK_REQUEST_KEY_SINCE_MINOR
    ):
        return None
    return [RequestKeyProvider(name) for name in embedding_request_key_providers()]


def _generation_on_pool(vault: Path | None) -> bool:
    """Return whether *vault*'s next keyless model answer comes from the pool.

    Two conditions, and the cheap one first: a pool destination is pinned in
    the Machine environment, **and** the vault's own ``generation`` stage
    resolves to it. The first alone is a platform fact, and a vault with the
    pool pinned but its generation routed to a local model used to advertise
    the pool and then answer ``inference_source: "local"`` (#1923). Resolving a
    stage builds no provider and dials nothing.

    **Blocking**: reads and parses the vault's config. Called from the
    handshake's worker, never on the event loop.

    Args:
        vault: The vault behind this request, or ``None`` when there is none.

    Returns:
        ``True`` only when both hold. A vault whose config cannot be read has
        no route to resolve and answers nothing, so it reports no pool.
    """
    if vault is None or not pool_url_configured():
        return False
    try:
        router = load_vault_config(vault).model_router
    except UNREADABLE_CONFIG:
        return False
    # Every ceiling ``/v1`` admits takes the one route the non-intimate tiers
    # share, so the answer does not depend on the ceiling this caller declared.
    return router.resolve("generation", NON_INTIMATE_ROUTE).provider == POOL_PROVIDER


def advertised_inference_pool(
    declared_minor: str | None, vault: Path | None
) -> bool | None:
    """Return whether to tell this caller the pool answers here, or ``None``.

    The field-level twin of :func:`advertised_request_key_providers`, gated on
    :data:`~creek_mcp.api.models.PROVENANCE_SINCE_MINOR`.

    **What it reports, exactly.** Whether this vault's own routing sends a
    model call to the shared pool (:func:`_generation_on_pool`), so it agrees
    with the ``inference_source`` the next keyless answer carries. It is the
    *pre-flight* signal ADR-0016 Decision 1 item 11 asks for, so a consumer can
    detect the route before dialling. A request that carries the writer's own
    key is answered by that vendor and says so on the answer.

    Args:
        declared_minor: The caller's ``X-Creek-Contract-Version``, or ``None``.
        vault: The vault behind this request, or ``None`` when there is none.

    Returns:
        ``None`` to omit the field; otherwise whether this vault's model calls
        go to the shared pool.
    """
    if declared_minor is not None and not minor_at_least(
        declared_minor, PROVENANCE_SINCE_MINOR
    ):
        return None
    return _generation_on_pool(vault)


def keyless_inference_available(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether a model call carrying no writer key may be attempted here.

    ``False`` only where the refusal is certain before any dial: a managed
    vault ships no inference runtime and refuses its operator's cloud key, so
    without a shared pool pinned in the Machine environment there is nothing a
    keyless call could reach. Everywhere else the vault's own routing decides
    per request, exactly as before, so ``True`` promises an attempt and not
    an answer. It reads the platform environment only, never the vault config,
    so it costs nothing on the loop.

    Args:
        environ: Environment to read; ``os.environ`` when omitted.

    Returns:
        ``False`` for a managed vault with no pool; ``True`` otherwise.
    """
    return not is_managed_vault(environ) or pool_url_configured(environ)


def advertised_keyless_inference(declared_minor: str | None) -> bool | None:
    """Return whether to tell this caller a keyless call may run, or ``None``.

    The field-level twin of :func:`advertised_inference_pool`, gated on
    :data:`~creek_mcp.api.models.KEYLESS_INFERENCE_SINCE_MINOR`.

    Args:
        declared_minor: The caller's ``X-Creek-Contract-Version``, or ``None``.

    Returns:
        ``None`` to omit the field; otherwise
        :func:`keyless_inference_available`.
    """
    if declared_minor is not None and not minor_at_least(
        declared_minor, KEYLESS_INFERENCE_SINCE_MINOR
    ):
        return None
    return keyless_inference_available()


def advertised_journal_revisions(declared_minor: str | None) -> bool | None:
    """Return the ``journal_revisions`` flag for this caller, or ``None``.

    Gated on :data:`~creek_mcp.api.models.JOURNAL_REVISION_SINCE_MINOR`
    (#2233). Always ``True`` when served: every journal route of this build
    honours a revision.

    Args:
        declared_minor: The caller's ``X-Creek-Contract-Version``, or ``None``.

    Returns:
        ``None`` to omit the field; otherwise ``True``.
    """
    if declared_minor is not None and not minor_at_least(
        declared_minor, JOURNAL_REVISION_SINCE_MINOR
    ):
        return None
    return True


def _negotiate(vault: Path, context: RequestContext, advertised: list[str]) -> bool:
    """Enter the handshake tool for a vault already known to exist.

    Reached only after :func:`~creek_mcp.tools.handshake.vault_available` has
    said yes. Since #1108 the tool is safe to enter against an absent vault on
    its own, so this ordering is no longer load-bearing for correctness; it is
    kept because there is nothing to negotiate about a vault that is not there.

    This is the *audited* half of the readiness probe, and since #1148 that is
    all it is. It used to end ``return bool(negotiated["available"])``, which
    could only ever be ``True``: the caller had already established the marker
    directory exists, and the tool derives its own ``available`` from that same
    :func:`~creek_mcp.tools.handshake.vault_available` predicate. Returning the
    tool's echo of the caller's own precondition made the audit append look
    like part of the verdict, which is why it could not be skipped for a caller
    the server cannot speak to. The ``UNREADABLE_CONFIG`` catch is *not* part
    of that tautology and stays: a vault whose config cannot be parsed is a
    genuine ``uninitialized``, discovered here and nowhere earlier.

    Args:
        vault: The vault root, already probed.
        context: The request's context, supplying the audited consumer and the
            ceiling the caller was admitted at.
        advertised: The capability names this caller is being told about,
            already filtered. The handshake the audit trail records is
            therefore the handshake the caller actually received, rather than
            the server's private maximum.

    Returns:
        ``True``, or ``False`` when the vault turns out to be unreadable after
        all — which is a legitimate ``uninitialized``, not a server fault.
    """
    try:
        handshake_tool(
            vault_path=vault,
            capabilities=advertised,
            server_name=SERVER_NAME,
            # ``/v1`` is HTTP and nothing else: every caller that reaches this
            # module crossed a network, so the transport is a property of the
            # adapter rather than a runtime choice (#1583).
            transport=Transport.NETWORK,
            # ``/v1`` authenticates the configured static consumers only; an
            # agent's OAuth token is an ``/mcp`` credential (#1963).
            auth=AuthMode.BEARER,
            privacy_tier_ceiling=context.ceiling,
            consumer=context.consumer,
        )
    except UNREADABLE_CONFIG:
        return False
    return True


def _vault_is_usable(
    request: Request,
    context: RequestContext,
    advertised: list[str],
    *,
    audited: bool,
) -> bool:
    """Return whether a scaffolded, readable vault stands behind this server.

    Synchronous on purpose, and *the* sync seam of this module: every blocking
    syscall the handshake makes is reachable from here and nowhere else, so
    :func:`handle_capabilities` can hoist the lot off the event loop with a
    single :func:`~creek_mcp.httpapi.deadline.read_off_loop` call. The three
    seams underneath are all filesystem I/O —
    :func:`~creek_mcp.httpapi.vault.configured_vault` reads
    and parses ``creek_config.yaml``, ``vault_available`` stats the marker, and
    :func:`_negotiate` reaches :meth:`creek_mcp.audit.MCPAuditLog.append`,
    which takes a thread lock and an ``fcntl`` exclusive lock across a full
    re-read, a write and an ``fsync``. Hoisting a narrower seam would leave
    some of those on the loop for no benefit and buy an extra context switch
    for the privilege.

    *audited* splits the probe rather than replacing it, and the distinction is
    the whole of #1148's fix. The cheap two seams answer the question; the
    third only records it. A caller declaring a contract minor this server does
    not serve gets ``status: incompatible`` and an empty capability list — but
    ``vault.available`` is still on the wire for it, so the question must still
    be answered or a stale client is told its vault is down when the only thing
    wrong is its version. What that caller does *not* get is a record in the
    vault's data-access log, because it accessed no data.

    Args:
        request: The request in flight.
        context: The request's context.
        advertised: The capability names this caller is being told about.
        audited: Whether to enter the handshake tool and append to the vault's
            audit log. Keyword-only: at the one call site the flag is the
            subject of the decision, and a bare positional ``False`` there
            would read as data rather than as policy.

    Returns:
        ``True`` only when the marker directory exists — and, when *audited*,
        when the handshake tool confirms the config is readable too.
    """
    vault = configured_vault(request)
    if vault is None or not vault_available(vault):
        return False
    if not audited:
        return True
    return _negotiate(vault, context, advertised)


def _probe(
    request: Request,
    context: RequestContext,
    advertised: list[str],
    *,
    audited: bool,
) -> tuple[bool, bool | None]:
    """Answer both questions this handshake asks of the vault's files.

    One function so one worker dispatch covers both: the readiness probe, and
    the generation route behind ``inference_pool``, which reads the vault's
    config too.

    Args:
        request: The request in flight.
        context: The request's context.
        advertised: The capability names this caller is being told about.
        audited: Whether to record the handshake; see :func:`_vault_is_usable`.

    Returns:
        Whether a usable vault stands behind this server, and the
        ``inference_pool`` value for this caller (``None`` to omit it).
    """
    available = _vault_is_usable(request, context, advertised, audited=audited)
    pool = advertised_inference_pool(
        request.headers.get(CONTRACT_VERSION_HEADER), configured_vault(request)
    )
    return available, pool


def _minor_is_negotiable(request: Request) -> bool:
    """Return whether this caller and this server can speak the same contract.

    Deliberately *not* the same rule as
    :func:`creek_mcp.httpapi.app._speaks_a_served_minor`, which gates the three
    content routes: there, silence is refused, because a client that declares
    no version will misparse whatever it is handed. Here silence is accepted,
    because the negotiation endpoint must never itself be able to fail to
    negotiate — a client pinned to a stale minor has to be able to read the
    server's real version off *some* endpoint, or "upgrade required" collapses
    into "vault unavailable".

    Args:
        request: The request in flight.

    Returns:
        ``True`` when no minor was declared, or the declared one is served.
    """
    declared = request.headers.get(CONTRACT_VERSION_HEADER)
    return declared is None or declared in SUPPORTED_CONTRACT_MINORS


def _status_for(*, available: bool, negotiable: bool) -> CapabilitiesStatus:
    """Return the readiness this response reports.

    Takes *negotiable* rather than re-deriving it from the request: since #1148
    the same predicate also decides whether the audited half of the readiness
    probe runs at all, and a rule that decides two things has to be evaluated
    once. Two calls to :func:`_minor_is_negotiable` could disagree only if the
    headers mutated mid-request, which is not a failure worth being able to
    have.

    Args:
        available: Whether a usable vault stands behind this server.
        negotiable: Whether this caller declared a minor the server serves.

    Returns:
        ``incompatible`` when the caller speaks a minor this server does not,
        else ``ok`` or ``uninitialized`` by vault readiness.
    """
    if not negotiable:
        return CapabilitiesStatus.INCOMPATIBLE
    return CapabilitiesStatus.OK if available else CapabilitiesStatus.UNINITIALIZED


def _tier_model() -> TierModel:
    """Return the standing tier promise this server advertises.

    Returns:
        The two ceilings ``/v1`` admits, the ``open`` default that makes an
        omitted header fail closed, and the promise that intimate content never
        egresses — which is not a flag but a ``Literal[True]``, so the schema
        admits no other value.
    """
    return TierModel(
        ceilings=list(WireTierCeiling),
        default=WireTierCeiling.OPEN,
        intimate_never_egresses=True,
    )


def _render(
    status: CapabilitiesStatus,
    advertised: list[Capability],
    *,
    available: bool,
    request_keys: list[RequestKeyProvider] | None = None,
    embedding_keys: list[RequestKeyProvider] | None = None,
    inference_pool: bool | None = None,
    keyless_inference: bool | None = None,
    agent_mcp: AgentMcpDiscovery | None = None,
    agent_mcp_supported: bool = False,
    journal_revisions: bool | None = None,
) -> Response:
    """Return the handshake body for *status*.

    Both version strings are present whatever the status, so a client can
    always renegotiate against a server whose vault does not exist yet —
    otherwise version negotiation would need a vault to negotiate about.

    Args:
        status: The readiness being reported.
        advertised: The capabilities this caller is entitled to be told about.
        available: Whether a usable vault stands behind this server.
        request_keys: The request-key providers to report, or ``None`` to omit
            the field for a caller whose minor predates it.
        embedding_keys: The link-embedding key vendors to report, or ``None``
            to omit the field for a caller whose minor predates it.
        inference_pool: Whether the shared pool answers here, or ``None`` to
            omit the field for a caller whose minor predates it.
        keyless_inference: Whether a keyless model call may run here, or
            ``None`` to omit the field for a caller whose minor predates it.
        agent_mcp: This allocation's actual public OAuth MCP connection, or
            ``None`` when it is unavailable.
        agent_mcp_supported: Whether the caller's minor includes this field.
        journal_revisions: The revision flag, or ``None`` to omit the field
            for a caller whose minor predates it.

    Returns:
        A ``200`` carrying the published response model and nothing else.
    """
    body = CapabilitiesResponse(
        status=status,
        contract_version=CONTRACT_VERSION,
        contract_minor=CONTRACT_MINOR,
        supported_contract_minors=list(SUPPORTED_CONTRACT_MINORS),
        ontology_version=ONTOLOGY_VERSION,
        vault=VaultState(available=available),
        tier_model=_tier_model(),
        capabilities=(advertised if status is CapabilitiesStatus.OK else []),
        request_key_providers=request_keys,
        embedding_request_key_providers=embedding_keys,
        inference_pool=inference_pool,
        keyless_inference=keyless_inference,
        agent_mcp=agent_mcp,
        journal_revisions=journal_revisions,
    ).model_dump(mode="json")
    if request_keys is None:
        body.pop("request_key_providers")
    if embedding_keys is None:
        body.pop("embedding_request_key_providers")
    if inference_pool is None:
        body.pop("inference_pool")
    if keyless_inference is None:
        body.pop("keyless_inference")
    if not agent_mcp_supported:
        body.pop("agent_mcp")
    if journal_revisions is None:
        body.pop("journal_revisions")
    return json_response(body, HTTP_OK)


async def handle_capabilities(request: Request) -> Response:
    """Answer the version, readiness and capability handshake.

    Always ``200`` when the server is reachable, the caller is authenticated,
    **and the request is well formed**. No condition of the *server* can move it
    off ``200``: an absent vault, an unreadable config and a contract minor this
    server cannot speak are all reported in the body's ``status``, never in the
    status line, because a client that cannot read a version off a server has no
    way to learn what is wrong with it.

    That promise is about the server's state, not about accepting a malformed
    request. This function is mounted behind
    :class:`~creek_mcp.httpapi.middleware.ceiling.CeilingAdmissionMiddleware`
    like every other route, so a caller declaring an inadmissible
    ``X-Creek-Tier-Ceiling`` gets ``422 invalid_request`` and never reaches here.
    That is deliberate — the ceiling gate has no per-route exemption, and the
    ADR records why — and it does not defeat negotiation: omitting the header
    always works and fails closed to ``open``, so the caller is one step from a
    ``200``, and ``invalid_request`` is a distinct code it can tell apart from
    every server-side state.

    **A caller the server cannot speak to does not get audited (#1148).** The
    contract-minor check is a dict lookup on a header; the readiness probe is
    filesystem I/O ending in an ``fsync`` under two locks. Deciding the cheap
    one first lets the expensive *record* be skipped for a caller that is being
    handed ``capabilities: []`` and reads nothing — otherwise any authenticated
    consumer could drive one locked, fsync'd append per request, unboundedly,
    by polling the endpoint every client calls first with a version header this
    server cannot speak.

    What is skipped is the audit half only, never the answer. ``vault.available``
    is rendered at every status, so the cheap seams still run and a stale client
    is still told the truth about its vault; skipping the probe outright would
    report ``available: false`` against a perfectly healthy vault and turn "you
    are on an old contract" into "your vault is down". The cost is stated where
    it lands: a poll at an unserved minor no longer appears in the vault's
    data-access log. It accessed no data, and
    :class:`~creek_mcp.httpapi.middleware.access_log.AccessLogMiddleware` still
    records the call itself.

    **The readiness probe runs in a worker thread.** :func:`_probe` is
    entirely blocking filesystem I/O — config read and YAML parse, a stat, and
    an audit append that holds a thread lock and an ``fcntl`` exclusive lock
    across an ``fsync``. Called inline it would stop the event loop, so one
    consumer's slow audit log would stall every other connection this process is
    serving, on the endpoint every client calls *first*. Exception behaviour is
    unchanged: the ``UNREADABLE_CONFIG`` catches sit inside that function and
    anything they do not catch propagates back out through the ``await``.

    It is also what lets
    :class:`~creek_mcp.httpapi.middleware.limits.RequestTimeoutMiddleware` fire
    at all: ``fail_after`` is a cancel scope evaluated *on the loop*, so with the
    loop blocked the deadline could never be reached, let alone enforced. Be
    clear about what that buys and what it does not — anyio cannot cancel a
    worker thread, so on timeout the request is abandoned while the append runs
    to completion in the background. That is strictly better than a deadline
    that cannot fire, not a cancellation.

    :func:`~creek_mcp.httpapi.deadline.read_off_loop` rather than
    ``run_in_threadpool``, and the difference is the whole of #1109. Starlette's
    helper takes anyio's ``abandon_on_cancel=False`` default, which *defers*
    cancellation until the worker returns — so the paragraph above was false as
    written: the request was not abandoned, the caller was made to wait the full
    duration and handed the real answer. The handshake reads no vault state it
    could tear, so it takes the abandonable dispatch and the deadline becomes
    what this docstring always claimed it was.

    Args:
        request: The request in flight.

    Returns:
        The handshake response.
    """
    context = context_of(request.scope)
    declared = request.headers.get(CONTRACT_VERSION_HEADER)
    advertised = advertised_capabilities(declared)
    negotiable = _minor_is_negotiable(request)
    available, inference_pool = await read_off_loop(
        partial(
            _probe,
            request,
            context,
            [capability.value for capability in advertised],
            audited=negotiable,
        )
    )
    return _render(
        _status_for(available=available, negotiable=negotiable),
        advertised,
        available=available,
        request_keys=advertised_request_key_providers(declared),
        embedding_keys=advertised_embedding_request_key_providers(declared),
        inference_pool=inference_pool,
        keyless_inference=advertised_keyless_inference(declared),
        agent_mcp=(
            getattr(request.app.state, "agent_mcp", None)
            if available and negotiable
            else None
        ),
        agent_mcp_supported=(
            declared is None or minor_at_least(declared, AGENT_MCP_SINCE_MINOR)
        ),
        journal_revisions=advertised_journal_revisions(declared),
    )
