"""creek-tools MCP server bootstrap (FEAT-010/011).

Stdio transport per the FEAT-010 pre-decided choice. Five read tools
landed in FEAT-010; FEAT-011 adds seven write tools — ``creek.save``,
``creek.ingest``, ``creek.classify``, ``creek.link``, ``creek.report``,
``creek.skills.refresh``, and ``creek.compile``. All share the same
audit-log + tier-ceiling substrate. ``creek.upload`` (#1023) is the
Adepthood byte-staging surface: it takes one document's base64 bytes and
ingests them through the same ledger-backed pipeline ``creek.journal``
uses for text.

The bootstrap is a single function so it can be exercised by unit
tests (``build_server``) and serve as the ``creek-tools-mcp`` entry
point (``main``).
"""

from __future__ import annotations

import argparse
import os
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import Context, FastMCP

from creek.care.guardrail import acute_distress_guard
from creek.classify.llm.pool_boundary import declared_pool_request
from creek.classify.llm.request_key import InvalidRequestKeyError
from creek.classify.structured import complete_prompt
from creek.config import CONFIG_PATH_ENV_VAR, load_config, load_vault_config
from creek.models import VoiceRegister
from creek_mcp.access_log import OperatorGrant, bound_operator_grant
from creek_mcp.agent_tokens import JwtAgentTokenVerifier, mcp_token_verifier
from creek_mcp.audit import AUDIT_OUTCOME_REFUSED, MCPAuditLog
from creek_mcp.auth import ELEVATED_TOKEN_ENV
from creek_mcp.composition_jobs import (
    CompositionJobs,
    author_call,
    draft_call,
    revoice_call,
    sync_deadline_seconds,
)
from creek_mcp.httpapi import mcp_request_key
from creek_mcp.httpapi.job_runtime import JobRuntime
from creek_mcp.httpapi.mcp_request_key import (
    INVALID_REQUEST_KEY_REASON,
    REQUEST_KEY_TOOLS,
    bound_for_call,
    bound_request_key,
)
from creek_mcp.httpapi.vault import request_key_providers
from creek_mcp.index_warmer import IndexWarmer
from creek_mcp.model_pin import (
    build_request_scoped_provider,
    pin_refuses_stage,
    provider_may_serve,
    request_key_admitted,
)
from creek_mcp.oauth_resource import (
    ProtectedResourceMetadataMiddleware,
    ResourceChallengeMiddleware,
    load_resource_server_config,
)
from creek_mcp.off_loop import off_loop_tool, run_off_loop
from creek_mcp.operator_grants import OPERATOR_REASON_CLAIM, claims_operator_grant
from creek_mcp.policy import (
    VAULT_PASS_RUNNING_REASON,
    WHOLE_VAULT_PASS_TOOLS,
    Admission,
    CallerIdentity,
    Transport,
    admitted_ceiling,
    admitted_tool,
    effective_consumer,
    granted_by_scopes,
    served_remotely,
)
from creek_mcp.provenance import (
    InferenceProvenance,
    request_key_inference_source,
    stage_inference_source,
)
from creek_mcp.remote_auth import (
    CONSUMER_TOKENS_ENV,
    ConsumerTokenVerifier,
    NamedConsumerVerifier,
    announce_rotation_window,
    announce_ungated_consumers,
    load_consumer_grants,
    load_consumer_tokens,
    remote_auth_settings,
)
from creek_mcp.tier_ceiling import TierCeiling, refusal_response
from creek_mcp.token_policy import require_min_length
from creek_mcp.tool_errors import call_content_free
from creek_mcp.tools import (
    author_tool,
    classify_tool,
    compile_tool,
    entry_classification_tool,
    handshake_tool,
    ingest_tool,
    journal_ingest_tool,
    link_tool,
    lint_tool,
    mine_tool,
    purge_classifications_tool,
    purge_daterange_tool,
    purge_fragment_tool,
    purge_source_tool,
    purge_vault_tool,
    redact_scan_tool,
    reflect_tool,
    report_tool,
    save_tool,
    skills_refresh_tool,
    state_read_tool,
    state_render_tool,
    upload_tool,
    wheel_tool,
)
from creek_mcp.tools.draft import draft_tool
from creek_mcp.tools.drafts_read import drafts_read_tool
from creek_mcp.tools.handshake import AuthMode, vault_available
from creek_mcp.tools.mission import DEFAULT_MISSION_LIMIT, mission_tool
from creek_mcp.tools.praxis_read import praxis_read_tool
from creek_mcp.tools.reflect import build_reflect_factory
from creek_mcp.tools.revoice import revoice_tool
from creek_mcp.transport_posture import is_loopback, require_transport_confidentiality

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from typing import TypeAlias, TypeVar

    import uvicorn
    from mcp.server.auth.provider import AccessToken, TokenVerifier
    from mcp.server.auth.settings import AuthSettings
    from mcp.types import AnyFunction, ContentBlock
    from mcp.types import Tool as MCPTool
    from starlette.applications import Starlette
    from starlette.types import ASGIApp

    from creek.author.client import AuthorLLMClient
    from creek.classify.llm.base import LLMProvider
    from creek.classify.llm.request_key import RequestKey
    from creek.classify.llm.router import ModelRouter
    from creek.compile.engine import CompileLLM
    from creek.config import LLMConfig
    from creek.generate.drafts import DraftLLMResponse
    from creek.models import PrivacyTier
    from creek_mcp.oauth_resource import ResourceServerConfig
    from creek_mcp.tools.author import AuthorLLMFactory
    from creek_mcp.tools.compile import CompileLLMFactory
    from creek_mcp.tools.draft import DraftLLMFactory
    from creek_mcp.tools.mission import MissionLLMFactory
    from creek_mcp.tools.reflect import _LLM, GroundingRoute, _LLMFactory
    from creek_mcp.tools.revoice import RevoiceLLMFactory

    _FactoryT = TypeVar("_FactoryT")

    _ScopedFactory: TypeAlias = Callable[
        [RequestKey | None, InferenceProvenance], _FactoryT
    ]
    """Builds one call's LLM factory from its request key and route recorder."""

SERVER_NAME = "creek-tools-mcp"

DEFAULT_MCP_NETWORK_PORT: Final[int] = 8000
"""Default ``--port`` for the MCP network transport.

Named rather than left as a bare literal so the ``/v1`` HTTP adapter can assert
it picked a *different* one (#1074). The two adapters are meant to run side by
side on one host, so a shared default would make the second one to start fail
with ``address already in use`` — a collision that is trivial to prevent and
annoying to diagnose. The value itself is unchanged.
"""

UNREGISTERED_TOOL_AUDIT_NAME: Final[str] = "<unregistered>"
"""The ``tool`` an out-of-profile refusal is audited under for an unknown name.

A remote caller can ask for any name at all. Writing that name verbatim into
the hash-chained audit log would let it put arbitrary text of arbitrary length
there, so a name that is not a registered tool is recorded as this constant
instead (#1964). A registered tool's name is a fixed server-side string and is
recorded as itself.
"""


def _current_access_token() -> AccessToken | None:
    """Return the current request's authenticated token, or ``None`` for stdio.

    A thin, monkeypatchable wrapper over the SDK's request-scoped
    ``get_access_token`` — non-``None`` exactly when the call arrived over the
    authenticated network transport. This is the single SDK seam on the
    identity path: everything below reaches the request context through here
    and nowhere else, which is what lets the tests drive both sides of the
    boundary without standing up a transport.
    """
    return get_access_token()


def _operator_grant_in_flight() -> OperatorGrant | None:
    """Return the operator grant the call in flight arrived under, if any.

    Only :class:`~creek_mcp.agent_tokens.JwtAgentTokenVerifier` puts a reason
    on an access token, and only after verifying a complete grant; a static
    consumer cannot carry the reserved prefix at all (#2213).

    Returns:
        The grant's client id and reason, or ``None``.
    """
    token = _current_access_token()
    if token is None or not claims_operator_grant(token.client_id):
        return None
    reason = (token.claims or {}).get(OPERATOR_REASON_CLAIM)
    if not isinstance(reason, str):
        return None
    return OperatorGrant(consumer=token.client_id, reason=reason)


def _caller_identity(*, allow_intimate: bool = False) -> CallerIdentity:
    """Answer :mod:`creek_mcp.policy`'s two questions with MCP's facts.

    The MCP half of the #1073 split: policy decides, this states which side of
    the network the call arrived from and whose credential it carried. An
    authenticated network request has an access token whose ``client_id`` is
    the consumer and whose ``scopes`` carry its grants (#1964) — a static
    token's from :class:`~creek_mcp.remote_auth.ConsumerTokenVerifier`, an
    OAuth token's from its ``scope`` claim — read through
    :func:`creek_mcp.policy.granted_by_scopes`, the one identity -> grants
    seam. A local stdio call has none of these.

    **Call this per call. Never hoist it.** ``get_access_token()`` is
    request-scoped, while the ``consumer`` that :func:`build_server` resolves
    from the environment is bound once at build time. Building the identity
    beside it would pin every later call to whichever caller happened to be in
    flight first — forging audit attribution, and, from a stdio-built identity,
    uncapping every remote call thereafter. That is the highest-consequence
    failure mode of this arrangement, and ``tests/test_mcp_remote.py`` pins it
    by driving two bearers through one built server.

    Args:
        allow_intimate: Whether the owner started this server with
            ``--allow-intimate``. A fact about the server rather than the
            request, and stated on a local identity only, so it can never
            travel with a bearer.

    Returns:
        The identity of the call in flight.
    """
    token = _current_access_token()
    if token is None:
        return CallerIdentity(
            consumer=None, is_remote=False, allows_intimate=allow_intimate
        )
    return CallerIdentity(
        consumer=token.client_id,
        is_remote=True,
        grants=granted_by_scopes(token.scopes),
    )


def _effective_consumer(default: str) -> str:
    """Return the per-call consumer: the authed remote ``client_id``, else *default*.

    So a network call is audited under the consumer its bearer token identifies,
    while a local stdio call keeps the process-global ``CREEK_MCP_CONSUMER``.
    The rule itself is :func:`creek_mcp.policy.effective_consumer`; all this
    adds is MCP's answer to "who is calling", rebuilt for the request in flight.
    Kept module-level under this exact name because the 24 tool closures below
    call it on every request.
    """
    return effective_consumer(_caller_identity(), default)


class _BoundedFastMCP(FastMCP):
    """The MCP adapter for :mod:`creek_mcp.policy`'s admission rules.

    Every tool call flows through :meth:`call_tool`, the one MCP-side chokepoint
    at which the tool name and the requested ceiling are still raw arguments.
    Neither rule is decided here: since #1073 the tier cap is adapter-independent
    policy in :func:`creek_mcp.policy.admitted_ceiling`, and since #1964 so is
    the per-agent tool profile, in :func:`creek_mcp.policy.admitted_tool`, so
    the ``/v1`` HTTP surface can reach the same verdicts without an MCP request
    context to key off. What this class owns is the things only MCP can answer —
    *who is the caller*, *is this remote* and *what does its credential grant*,
    via :func:`_caller_identity` — plus what a refusal looks like on this
    transport: the :func:`creek_mcp.tier_ceiling.refusal_response` payload,
    where ``/v1`` deliberately answers ``422 invalid_request`` instead.

    :meth:`list_tools` applies the same tool verdict, so a caller is shown
    exactly the tools it may call — including through ``creek.handshake``,
    whose capability list is read from it.

    A refused call is refused **before dispatch**, so intimate content is never
    even read for it, and an out-of-profile tool never runs at all. A local
    stdio call holds no grants and is offered every tool, but it is held to the
    same tier cap as a remote one unless the owner started the server with
    ``--allow-intimate``: the caller is usually an AI assistant that sends what
    it reads to its own provider.

    It is also where a writer's request-scoped key is **extracted** (#1967,
    ADR-0015): for the three
    :data:`~creek_mcp.httpapi.mcp_request_key.REQUEST_KEY_TOOLS` on a network
    server, the two headers are parsed off the HTTP request in
    flight and bound for that one dispatch, or a malformed pair is refused
    before dispatch with ``/v1``'s fixed ``invalid_request`` message. Whether
    the key is *used* is decided in :mod:`creek_mcp.model_pin`, never here.

    On a network server it also runs one whole-vault pass at a time (#1606):
    see :meth:`_dispatch_admitted`.
    """

    def __init__(
        self,
        name: str,
        *,
        vault: Path,
        consumer: str,
        token_verifier: TokenVerifier | None = None,
        auth: AuthSettings | None = None,
        resource_server: ResourceServerConfig | None = None,
        reads_request_keys: bool = False,
        vault_passes: JobRuntime | None = None,
        allow_intimate: bool = False,
    ) -> None:
        """Build the adapter over *vault*, auditing refusals there.

        Args:
            name: The MCP server name.
            vault: The served vault, whose audit log records a refused
                out-of-profile call (#1964).
            consumer: The process-default audit identity — what a refusal is
                audited under for a local caller, via
                :func:`creek_mcp.policy.effective_consumer`.
            token_verifier: The bearer verifier for the network transport, or
                ``None`` for stdio.
            auth: The SDK auth settings that accompany *token_verifier*.
            resource_server: This vault's OAuth resource-server configuration
                (#1963), or ``None`` on a bearer-only or local server.
            reads_request_keys: Whether calls may carry a writer's
                request-scoped key in their HTTP headers (#1967) — ``True``
                only on the network transport. On stdio the headers are never
                consulted, because there are none to consult.
            vault_passes: The job runtime whose one slot a ``creek.classify``
                or ``creek.link`` call must hold (#1606), or ``None`` on stdio,
                where the owner's own calls are not limited.
            allow_intimate: Whether a local caller may ask for a ceiling above
                ``personal``. Never lifts the cap on a remote caller.
        """
        super().__init__(name, token_verifier=token_verifier, auth=auth)
        self._audit_vault = vault
        self._audit_consumer = consumer
        self._resource_server = resource_server
        self._reads_request_keys = reads_request_keys
        self._vault_passes = vault_passes
        self._allow_intimate = allow_intimate

    def streamable_http_app(self) -> Starlette:
        """Return the SDK's streamable-HTTP app, publishing this resource (#1963).

        With a resource server configured, two layers go on the outside of the
        SDK's app.
        :class:`~creek_mcp.oauth_resource.ProtectedResourceMetadataMiddleware`
        answers the RFC 9728 paths with this vault's document — shadowing the
        SDK's own, which would advertise ``creek:remote`` as the only scope and
        re-spell the issuer with a trailing slash — and
        :class:`~creek_mcp.oauth_resource.ResourceChallengeMiddleware` replaces
        the SDK's ``401``/``403`` challenge with one that also names the scope
        to request. Both the standalone network server and the ``/mcp`` mount
        build their app here, so both get the same answers.

        Returns:
            The app.
        """
        app = super().streamable_http_app()
        if self._resource_server is not None:
            app.add_middleware(
                ResourceChallengeMiddleware, config=self._resource_server
            )
            app.add_middleware(
                ProtectedResourceMetadataMiddleware, config=self._resource_server
            )
        return app

    async def list_tools(self) -> list[MCPTool]:
        """List only the tools the caller in flight is admitted to (#1964).

        The identity is rebuilt **per call, never hoisted** — the same rule as
        :func:`_caller_identity` — so two consumers listing through one built
        server each see their own profile. A local caller and an ungated
        static consumer see every registered tool, exactly as before.

        Returns:
            The registered tools :func:`creek_mcp.policy.admitted_tool`
            admits for this caller, in registration order.
        """
        identity = _caller_identity()
        tools = await super().list_tools()
        return [
            tool
            for tool in tools
            if isinstance(admitted_tool(identity, tool.name), Admission)
        ]

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        """Run :meth:`_admit_and_dispatch` attributed to an operator grant, if any.

        A call arriving under an operator grant (#2213) has every access-log
        row it writes — admitted or refused — stamped with the grant's reason,
        so the owner sees it as operator access and never as an agent's.

        Args:
            name: The tool the caller asked for.
            arguments: Its arguments.

        Returns:
            Whatever :meth:`_admit_and_dispatch` answers.
        """
        with bound_operator_grant(_operator_grant_in_flight()):
            return await self._admit_and_dispatch(name, arguments)

    def add_tool(self, fn: AnyFunction, *args: Any, **kwargs: Any) -> None:
        """Register *fn* with its blocking body moved off the event loop (#2194).

        Every registration goes through here, ``@server.tool`` included, so no
        tool body can run inline on the loop that also serves ``/v1``; see
        :func:`creek_mcp.off_loop.off_loop_tool`. The tool's name and schemas
        are derived from *fn* exactly as before.

        Args:
            fn: The tool function.
            *args: FastMCP's positional registration options.
            **kwargs: FastMCP's keyword registration options.
        """
        super().add_tool(off_loop_tool(fn), *args, **kwargs)

    async def _admit_and_dispatch(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        """Refuse out-of-profile and over-ceiling calls, else dispatch.

        The tool verdict is asked first: a tool the caller was not granted is
        refused whatever ceiling it named, and audited as refused under the
        tool name only (:meth:`_refuse_audited`). Then whether a granted tool
        is served to this caller at all (#2006,
        :func:`creek_mcp.policy.served_remotely`): ``creek.ingest`` stays in
        ``vault:pipeline`` but is never served to a gated remote agent, and is
        refused, audited the same way, before it reads any path. Then the
        ceiling verdict,
        whose refusal is audited the same way (#1968): the owner's activity
        card (``GET /v1/agent-activity``) shows an agent reaching above
        ``personal`` as a refused call. The entry is content-free by
        construction — the refusal depends on nothing but the caller's own
        argument, never on a fragment's tier — and it records the
        transport-default ``OPEN`` rather than the ceiling that was asked for.

        The missing-key default is *adapter* vocabulary rather than policy's: a
        tool that declares no ``privacy_tier_ceiling`` is read here as having
        asked for ``OPEN``, exactly as ``/v1`` reads an absent
        ``X-Creek-Tier-Ceiling`` header. Handing the absent key to policy as
        ``None`` would also be safe — it fails closed — but it would refuse the
        purge tools below rather than admitting them.

        Note: the ceiling gate is a **no-op for the ``creek.purge.*`` tools** —
        they declare no ``privacy_tier_ceiling`` parameter, so ``arguments.get``
        below always falls back to ``OPEN`` (admitted) for them. That is
        intentional: purge is not tier-scoped and is instead gated, fail-closed,
        by ``CREEK_MCP_ELEVATED_TOKEN`` (see ``creek_mcp.auth.is_elevated`` and the
        purge tools), which a per-consumer bearer alone does not satisfy. Purge
        is in no grant profile either, so a *gated* remote identity is refused
        it by the tool verdict; for a local caller or an ungated static
        consumer the elevated token remains its only gate. Do not rely on the
        ceiling gate — or on :mod:`creek_mcp.policy` — for purge protection.
        """
        identity = _caller_identity(allow_intimate=self._allow_intimate)
        granted = admitted_tool(identity, name)
        # Dispatch on the POSITIVE verdict, never on "not a refusal". If policy
        # ever grows a third verdict, this falls to the refusal branch instead
        # of silently uncapping the call — and because the branch below then
        # narrows to a type that has no ``reason``, mypy fails the build rather
        # than leaving the regression to be noticed at runtime.
        if not isinstance(granted, Admission):
            return await self._refuse_audited(name, identity, granted.reason)
        served = served_remotely(identity, name)
        if not isinstance(served, Admission):
            return await self._refuse_audited(name, identity, served.reason)
        raw = arguments.get("privacy_tier_ceiling", TierCeiling.OPEN.value)
        verdict = admitted_ceiling(identity, raw)
        if isinstance(verdict, Admission):
            return await self._dispatch_admitted(name, arguments, identity)
        # ``ceiling=OPEN`` rather than the requested one: the refusal echoes
        # the transport's own default, never the value that was refused.
        return await self._refuse_audited(name, identity, verdict.reason)

    async def _dispatch_admitted(
        self, name: str, arguments: dict[str, Any], identity: CallerIdentity
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        """Dispatch an admitted call, one whole-vault pass at a time (#1606).

        On a network server, a :data:`~creek_mcp.policy.WHOLE_VAULT_PASS_TOOLS`
        call takes the runtime's one slot or is refused at once, audited like
        every other pre-dispatch refusal. The slot is held until the tool's
        body ends, because a cancelled call waits for its body
        (:mod:`creek_mcp.off_loop`), and it is freed when the body fails.

        Args:
            name: The admitted tool's name.
            arguments: Its arguments.
            identity: The caller, for a refusal's audit attribution.

        Returns:
            The tool's answer, or the refusal.
        """
        if self._vault_passes is None or name not in WHOLE_VAULT_PASS_TOOLS:
            return await self._dispatch(name, arguments, identity)
        with self._vault_passes.only_vault_pass() as admitted:
            if admitted:
                return await self._dispatch(name, arguments, identity)
        return await self._refuse_audited(name, identity, VAULT_PASS_RUNNING_REASON)

    async def _dispatch(
        self, name: str, arguments: dict[str, Any], identity: CallerIdentity
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        """Dispatch an admitted call, binding its request-scoped key (#1967).

        Only a :data:`~creek_mcp.httpapi.mcp_request_key.REQUEST_KEY_TOOLS` call on a
        network server reads the headers, mirroring ``/v1``, whose routes that
        call no model never parse them. A malformed pair is refused before
        dispatch and audited as refused under the tool name with no argument
        summary, through the same :meth:`_refuse_audited` as the two policy
        verdicts, so neither header value reaches the audit chain or the
        answer. A well-formed key — or none — is bound for this one dispatch
        and unbound when it returns.

        Every dispatch runs under :func:`creek_mcp.tool_errors.call_content_free`
        (#2255), so an exception inside a tool reaches the client as its tool
        and type name only, never as the SDK's ``Error executing tool`` text
        quoting the exception's message.

        Args:
            name: The admitted tool's name.
            arguments: Its arguments.
            identity: The caller, for a refusal's audit attribution.

        Returns:
            The tool's answer, or the ``invalid_request`` refusal.
        """
        dispatch = partial(super().call_tool, name, arguments)
        if not self._reads_request_keys or name not in REQUEST_KEY_TOOLS:
            return await call_content_free(name, dispatch)
        try:
            request_key = mcp_request_key.request_key_in_flight()
        except InvalidRequestKeyError:
            return await self._refuse_audited(
                name, identity, INVALID_REQUEST_KEY_REASON
            )
        with bound_for_call(request_key):
            return await call_content_free(name, dispatch)

    async def _refuse_audited(
        self, name: str, identity: CallerIdentity, reason: str
    ) -> dict[str, Any]:
        """Audit a pre-dispatch refusal as refused, then answer the refusal.

        Shared by every pre-dispatch refusal — an out-of-profile tool (#1964),
        an over-ceiling call (#1968) and a malformed request-scoped key
        (#1967) — so they cannot drift into different shapes of refused entry.

        The audit entry carries the tool name and
        :data:`~creek_mcp.audit.AUDIT_OUTCOME_REFUSED` only — no argument
        summary, because no tool ran to say which arguments were safe to
        summarise — and the transport-default ``OPEN`` ceiling, never the one
        requested. A name that is not a registered tool is recorded as
        :data:`UNREGISTERED_TOOL_AUDIT_NAME`, so a caller cannot write
        arbitrary text into the log by asking for it.

        Args:
            name: The tool the caller asked for, as it spelled it.
            identity: The caller, as :func:`_caller_identity` built it for
                this call.
            reason: The refusal's reason, from policy.

        Returns:
            The :func:`creek_mcp.tier_ceiling.refusal_response` payload, which
            echoes *name* back to the caller who supplied it.
        """
        registered = {tool.name for tool in await super().list_tools()}
        MCPAuditLog(self._audit_vault).append(
            tool=name if name in registered else UNREGISTERED_TOOL_AUDIT_NAME,
            args={},
            tier_ceiling=TierCeiling.OPEN,
            consumer=effective_consumer(identity, self._audit_consumer),
            outcome=AUDIT_OUTCOME_REFUSED,
        )
        return refusal_response(tool=name, ceiling=TierCeiling.OPEN, reason=reason)


def _resolve_vault(vault_path: Path | None) -> Path:
    """Return the supplied path or fall back to ``load_config().vault_path``.

    The bare :func:`~creek.config.load_config` here is deliberate and is one of
    the two sites #1409 left alone. This function is the bootstrap that
    *answers* "which vault?"; it runs before any vault is known, so resolving
    it through :func:`~creek.config.load_vault_config` would be circular. Every
    consumer downstream of it has a vault and must use the shared resolver
    instead — ``tests/test_vault_config_resolver.py`` enforces exactly that
    split, and lists this function by name as an allowed exception.
    """
    if vault_path is not None:
        return vault_path
    return load_config().vault_path


def _consumer_from_env() -> str:
    """Return the consumer identifier from ``CREEK_MCP_CONSUMER`` or unknown."""
    return os.environ.get("CREEK_MCP_CONSUMER", "unknown")


def _build_draft_llm(
    vault: Path,
    tier: PrivacyTier,
    *,
    request_key: RequestKey | None = None,
    provenance: InferenceProvenance | None = None,
) -> Callable[[str], DraftLLMResponse]:
    """Return the draft-side LLM callable, routed for *tier* (#958).

    Mirrors :func:`_build_compile_llm`: the ``generation`` stage is resolved
    through the config's :class:`~creek.classify.llm.router.ModelRouter`, so
    an INTIMATE draft is forced onto the local ``default`` model — or the
    router raises ``IntimateRoutingError`` rather than egressing the source
    ids and titles the draft prompt carries. Nothing here re-checks the tier
    or picks a provider: ``draft_tool`` derives the routing tier from the
    seed's source fragments and this hands it to the one chokepoint that owns
    the decision.

    Lazy imports keep the server bootable with no provider configured — only
    a ``creek.draft`` call then fails, and it fails as a structured refusal.
    ``state``/``lint``/``mine`` stay callable on hosts with neither an
    Anthropic key nor a running Ollama.

    With a model package configured, or in container mode, the provider must
    also be the pinned local model (#1849): see :func:`_generation_provider`.

    Args:
        vault: The served vault, whose own ``creek_config.yaml`` owns the
            routing. Bound by ``build_server`` at construction time (#1409):
            reading it from the process cwd instead let the operator's
            per-vault routing — including which provider a stage egresses to —
            be decided by wherever the server happened to be started.
        tier: The routing tier ``draft_tool`` computed from the caller's
            ceiling and the seed's source fragments' own classifications.
        request_key: The writer's request-scoped key from the MCP request
            (ADR-0015, #1967), or ``None``. Held by the returned closure for
            as long as the draft runs — through a detached composition's
            worker thread included — and never written anywhere.
        provenance: The call's route recorder, or ``None``.

    Returns:
        A prompt → :class:`~creek.generate.drafts.DraftLLMResponse` callable
        bound to the resolved provider, capped at the vault's
        ``draft.max_tokens`` (or the shared default) and carrying the stop
        reason so a cut-off draft is flagged ``truncated``.

    Raises:
        RuntimeError: When the resolved provider is unavailable or is not the
            pinned model, or — as
            :class:`~creek.classify.llm.router.IntimateRoutingError`, a
            subclass — when intimate content has no local backend to fall
            back to. ``draft_tool`` turns either into a refusal.
    """
    from creek.generate.drafts import DEFAULT_DRAFT_MAX_TOKENS
    from creek.generate.drafts import DraftLLMResponse as _Response

    config = load_vault_config(vault)
    provider = _generation_provider(
        config.model_router, tier, "draft", request_key, provenance
    )
    # The CLI's ceiling, not the provider's 1024-token default: without it every
    # MCP draft stopped at ~750 words. The stop reason is carried through so the
    # generator flags a cut-off draft ``truncated`` instead of reporting it whole.
    max_tokens = config.draft.max_tokens or DEFAULT_DRAFT_MAX_TOKENS

    def _draft(prompt: str) -> DraftLLMResponse:
        with declared_pool_request(tier):
            completion = provider.complete(prompt, max_tokens=max_tokens)
        return _Response(text=completion.text, stop_reason=completion.stop_reason)

    return _draft


def _build_compile_llm(vault: Path, tier: PrivacyTier) -> CompileLLM:
    """Return the compile-side LLM callable, routed for *tier* (#928/#929).

    Mirrors :func:`_build_reflect_llm_factory`'s inner factory: the
    ``generation`` stage is resolved through the config's
    :class:`~creek.classify.llm.router.ModelRouter`, so an INTIMATE compile is
    forced onto the local ``default`` model — or the router raises
    ``IntimateRoutingError`` rather than egressing the source titles the
    compile prompt carries. Nothing here re-checks the tier or picks a
    provider: the tier arrives already reconciled and this hands it to the one
    chokepoint that owns the decision.

    Lazy imports keep the server bootable with no provider configured — only a
    ``creek.compile`` call then fails, and it fails as a structured refusal.

    With a model package configured, or in container mode, the provider must
    also be the pinned local model (#1849): see :func:`_generation_provider`.

    Args:
        vault: The served vault, whose own ``creek_config.yaml`` owns the
            routing. Bound by ``build_server`` at construction time (#1409):
            reading it from the process cwd instead let the operator's
            per-vault routing — including which provider a stage egresses to —
            be decided by wherever the server happened to be started.
        tier: The routing tier, reconciled from two signals: since #962
            ``creek.compile.engine`` derives the source fragments' own
            classification (it is the layer that loaded them) and
            ``compile_tool`` folds in the caller's declared ceiling on the way
            through. This function sees only the result.

    Returns:
        A prompt → completion-text callable bound to the resolved provider.

    Raises:
        RuntimeError: When the resolved provider is unavailable or is not the
            pinned model, or — as
            :class:`~creek.classify.llm.router.IntimateRoutingError`, a
            subclass — when intimate content has no local backend to fall
            back to. ``compile_tool`` turns either into a refusal.
    """
    from creek.compile.engine import ask_for_claims, reader_for

    router = load_vault_config(vault).model_router
    provider = _generation_provider(router, tier, "compile")

    def _compile(prompt: str) -> str:
        with declared_pool_request(tier):
            return ask_for_claims(provider, prompt)

    return reader_for(_compile, router.resolve("generation", tier))


def _build_reflect_llm_factory(
    vault: Path,
    request_key: RequestKey | None = None,
    provenance: InferenceProvenance | None = None,
) -> _LLMFactory:
    """Return a tier-keyed LLM factory for ``creek.reflect``.

    The returned ``factory(tier)`` resolves the ``generation`` stage through the
    config's :class:`~creek.classify.llm.router.ModelRouter` for *tier*, so an
    INTIMATE reflection is forced onto the local ``default`` model (or the router
    raises ``IntimateRoutingError`` rather than egressing). Lazy imports keep the
    server bootable without a provider — only a ``creek.reflect`` call then fails,
    surfacing as a structured refusal.

    Args:
        vault: The served vault, whose own config owns the routing (#1409).
            Bound once here; the tier arrives per call.
        request_key: The writer's request-scoped key (ADR-0015), or ``None``.
            See :func:`_generation_provider` for when it is used.
        provenance: The request's :class:`~creek_mcp.provenance.InferenceProvenance`
            recorder, or ``None`` outside a ``/v1`` request. The route reads it
            back to publish ``inference_source`` (ADR-0016 D1.11).

    Returns:
        A tier → LLM-callable factory bound to *vault*'s router.
    """
    return _bounded_generation_factory(vault, "reflection", request_key, provenance)


def _build_reflect_grounding_route(
    vault: Path, request_key: RequestKey | None = None
) -> GroundingRoute:
    """Return the per-tier embedding-route decision for one reflection (#1904).

    Bound to *vault*'s own router and to the request's key, so the decision
    agrees with :func:`_generation_provider` about whether this request is
    answered by the pool: pool embeddings are spent only on a request the
    pool also answers (see :mod:`creek_mcp.grounding_route`).

    Args:
        vault: The served vault, whose config owns the routing.
        request_key: The writer's request-scoped key, or ``None``.

    Returns:
        ``route(tier) -> embedder | None`` for
        :func:`~creek_mcp.tools.reflect.reflect_tool`'s ``grounding_route``.
    """
    from creek_mcp.grounding_route import grounding_embedder

    router = load_vault_config(vault).model_router
    return partial(grounding_embedder, router, request_key=request_key)


def _build_letter_llm_factory(
    vault: Path,
    request_key: RequestKey | None = None,
    provenance: InferenceProvenance | None = None,
) -> _LLMFactory:
    """Return the tier-keyed LLM factory ``POST /v1/letters`` dials (#1862).

    The same ``generation`` chokepoint reflection uses — router, model pin and
    the cloud-consent check inside every cloud provider — so a letter is
    exactly as local as a reflection on the same vault: an INTIMATE tier is
    forced onto the local ``default`` model or refused, and a managed vault
    whose consent is latched off never builds a cloud provider at all.

    Args:
        vault: The served vault, whose own config owns the routing.
        request_key: The writer's request-scoped key (ADR-0015), or ``None``.
        provenance: The request's provenance recorder, or ``None``.

    Returns:
        A tier → LLM-callable factory bound to *vault*'s router.
    """
    return _bounded_generation_factory(vault, "letter", request_key, provenance)


def _bounded_generation_factory(
    vault: Path,
    verb: str,
    request_key: RequestKey | None = None,
    provenance: InferenceProvenance | None = None,
) -> _LLMFactory:
    """Return a tier-keyed, output-bounded ``generation`` factory for *verb*.

    Args:
        vault: The served vault, whose config is read once here.
        verb: The operation named in an unavailable-provider refusal.
        request_key: The writer's request-scoped key, or ``None``. Held only by
            this closure, which lives for the one request that built it.
        provenance: The request's provenance recorder, or ``None``.

    Returns:
        ``factory(tier, *, max_tokens)``, resolving the provider per call
        through :func:`_generation_provider`.
    """
    router = load_vault_config(vault).model_router

    def _factory(tier: PrivacyTier, *, max_tokens: int) -> _LLM:
        provider = _generation_provider(router, tier, verb, request_key, provenance)
        return partial(
            _complete_generation,
            provider,
            tier,
            max_tokens=max_tokens,
        )

    return _factory


def _generation_provider(
    router: ModelRouter,
    tier: PrivacyTier,
    verb: str,
    request_key: RequestKey | None = None,
    provenance: InferenceProvenance | None = None,
) -> LLMProvider:
    """Return the ``generation`` provider for *tier*, or refuse (#1849).

    The one chokepoint compile, draft and reflection share. The router owns
    the tier decision (an INTIMATE request is forced onto the local
    ``default`` model, or ``IntimateRoutingError`` is raised), and
    :func:`~creek_mcp.model_pin.provider_may_serve` owns the model pin: with a
    model package configured, or in container mode, only the pinned local
    model at its pinned digest over loopback may serve, and a cloud stage is
    refused from its config before it is even built, so a keyless cloud
    stage gets this refusal rather than its SDK's error. Outside both modes
    this is ``provider.available``, as before.

    The check runs per request, because the vault config it reads is
    writable after boot.

    **A writer's request key (ADR-0015).** On a managed vault, a request that
    carries the writer's own key is answered by that vendor for OPEN and
    PERSONAL. The key's stage is resolved through the *same* router chokepoint
    — the vault's routing with ``generation`` set to the key's provider — so
    INTIMATE is redirected to the local ``default`` (then pinned like any other
    local stage) or refused with ``IntimateRoutingError``; there is no second
    tier gate. Without a key, or on a self-connected vault, nothing here
    changes.

    Args:
        router: The served vault's model router.
        tier: The request's routing tier.
        verb: The operation named in the refusal (``draft``, ``compile`` or
            ``reflection``). The refusal text is otherwise fixed and never
            carries the configured URL.
        request_key: The writer's request-scoped key, or ``None``.
        provenance: The request's provenance recorder, or ``None``. It is
            written **here**, at the one point where the destination is
            decided, which is what makes ``inference_source`` a statement
            about the route rather than a guess made later by a renderer that
            cannot see it (ADR-0016 Decision 1 item 11).

    Returns:
        A provider that may serve this request.

    Raises:
        RuntimeError: When the provider is unavailable or not the pinned
            model. Each tool turns this into its existing refusal.
    """
    from creek.classify.llm.providers import build_provider

    msg = (
        f"LLM provider unavailable for {verb}. "
        "Check Ollama or ANTHROPIC_API_KEY configuration."
    )
    cfg = _resolve_generation_stage(router, tier, request_key)
    if request_key is not None and request_key_admitted(cfg, request_key):
        _record_source(provenance, request_key_inference_source(request_key))
        return build_request_scoped_provider(request_key)
    if pin_refuses_stage(cfg):
        raise RuntimeError(msg)
    provider = build_provider(cfg)
    if not provider_may_serve(provider):
        raise RuntimeError(msg)
    _record_source(provenance, stage_inference_source(cfg))
    return provider


def _record_source(provenance: InferenceProvenance | None, source: str | None) -> None:
    """Record *source* on *provenance*, when this request has a recorder.

    Args:
        provenance: The request's recorder, or ``None`` when nobody will
            publish the route — a CLI pass, or a factory a caller injected.
            Since #1967 the MCP transport mints one per model-calling tool
            call, as ``/v1`` does per request.
        source: The published provenance value, or ``None`` for a route this
            contract does not label.
    """
    if provenance is not None:
        provenance.record(source)


def _resolve_generation_stage(
    router: ModelRouter, tier: PrivacyTier | None, request_key: RequestKey | None
) -> LLMConfig:
    """Return the ``generation`` stage for *tier*, with a request key considered.

    Without a request key, or on a vault that does not admit one, this is
    ``router.resolve("generation", tier)`` exactly. With an admitted key the
    stage is resolved through a router whose ``generation`` is the key's
    provider and whose ``default`` is the vault's own, so the
    :meth:`~creek.classify.llm.router.ModelRouter.resolve` INTIMATE rule —
    the one tier gate — decides whether the key's cloud stage stands.

    Args:
        router: The served vault's model router.
        tier: The request's routing tier, or ``None`` for a Writing Desk run
            whose evidence carries no classification — which the router gates
            as ``Intimate`` (#1948), so it is never admitted for a key.
        request_key: The writer's request-scoped key, or ``None``.

    Returns:
        The key's stage for OPEN/PERSONAL; otherwise a local or operator stage
        that the model pin then judges as before.

    Raises:
        IntimateRoutingError: For INTIMATE with a key when the vault's
            ``default`` is itself cloud, so no local stage exists.
    """
    from creek.classify.llm.router import ModelRouter
    from creek.config import LLMRoutingConfig

    if request_key is None or not request_key_admitted(
        request_key.stage_config(), request_key
    ):
        return router.resolve("generation", tier)
    return ModelRouter(
        LLMRoutingConfig(
            default=router.routing.for_stage("default"),
            generation=request_key.stage_config(),
        )
    ).resolve("generation", tier)


def _complete_generation(
    provider: LLMProvider,
    tier: PrivacyTier,
    prompt: str,
    *,
    max_tokens: int,
) -> str:
    """Declare this request's tier to the pool contract, then complete the turn.

    The declaration happens here because this is the one frame that knows both
    the routing tier and that a model call is about to happen. The shared
    inference pool's closed request shape carries the declared tier (ADR-0016
    Decision 1 item 4), and only a tier the pool admits — ``open`` or
    ``personal`` — can be spelled: an INTIMATE turn leaves the scope
    undeclared, so a pool dial would refuse rather than carry content the
    :class:`~creek.classify.llm.router.ModelRouter` chokepoint has already
    ruled out. Declaring costs a local provider nothing but a context
    variable.

    Args:
        provider: The tier-routed provider selected for this request.
        tier: The routing tier the stage was resolved for.
        prompt: The fully formatted reflection or letter prompt.
        max_tokens: Trusted output ceiling derived by the calling tool.

    Returns:
        The complete generated turn.
    """
    with declared_pool_request(tier):
        return _complete_reflection(provider, prompt, max_tokens=max_tokens)


def _complete_reflection(
    provider: LLMProvider,
    prompt: str,
    *,
    max_tokens: int,
) -> str:
    """Return one complete bounded turn, refusing truncated model output.

    Shared by reflection and the vault-written letter (#1862): both are one
    output-bounded ``generation`` turn whose truncation must never be stored or
    parsed as if it were whole.

    Args:
        provider: The tier-routed provider selected for this request.
        prompt: The fully formatted reflection or letter prompt.
        max_tokens: Trusted output ceiling derived by the calling tool.

    Returns:
        The provider's complete response text.

    Raises:
        RuntimeError: When the provider reports that the output ceiling cut the
            response off. The reflection boundary turns this into its existing
            structured unavailable response; it never parses partial JSON or
            retries the same bounded call.
    """
    completion = complete_prompt(provider, prompt, max_tokens=max_tokens)
    if completion.stop_reason == "max_tokens":
        msg = "generation output reached its token ceiling"
        raise RuntimeError(msg)
    return completion.text


def _build_author_llm(
    vault: Path,
    tier: PrivacyTier | None,
    *,
    request_key: RequestKey | None = None,
    provenance: InferenceProvenance | None = None,
) -> AuthorLLMClient | None:
    """Return the Writing Desk's voice client, routed for *tier* (#658/#661).

    The author-side sibling of :func:`_build_draft_llm`, extracted from
    ``author_tool`` by #1254 so ``build_server`` can be handed a different one.
    Same chokepoint, same laziness: the router resolves the voice role for the
    run's content tier, so Intimate content is redirected to a local provider
    rather than egressing, and the config is read inside the call so a server
    with no provider configured still boots and still serves every other verb.

    Unlike its draft/compile siblings it does not raise on an unavailable
    provider: ``for_voice_or_none`` answers ``None``, which the desk reads as
    "render deterministically". That fallback is exactly what #460/#649/#658
    made unobservable — the honest reading is that it is a *degradation*, not a
    failure, and the caller is told so in prose rather than by an exception.

    The voice client sees the run's evidence, so it carries the same model pin
    as its siblings (#1849): with a model package configured, or in container
    mode, only the pinned local model may voice, and anything else — a cloud
    stage included — degrades to deterministic rendering.

    Args:
        vault: The served vault. The one builder reading *two* config sections
            — ``model_router`` and ``author`` — so resolving it from the
            process cwd took both the routing and the desk's persona from
            whichever vault the server's directory happened to name (#1409).
        tier: The run's content tier, or ``None`` when the evidence carries no
            classification to route on — gated as ``Intimate`` by the router
            (#1948): redirected to the local ``default`` or refused.
        request_key: The writer's request-scoped key (ADR-0015, #1967), or
            ``None``. Tried first, through :func:`_request_keyed_voice`; when
            it is not admitted for this tier the voice role resolves exactly
            as before.
        provenance: The call's route recorder, or ``None``.

    Returns:
        The resolved :class:`~creek.author.client.AuthorLLMClient`, or ``None``
        when no provider may serve.

    Raises:
        IntimateRoutingError: When Intimate content has no local backend to
            fall back to. ``author_tool`` turns it into a structured error.
    """
    from creek.author.client import VOICE_DRAFTER_ROLE, AuthorLLMClient

    config = load_vault_config(vault)
    keyed = _request_keyed_voice(config.model_router, tier, request_key, provenance)
    if keyed is not None:
        return keyed
    voice = config.model_router.resolve_role(VOICE_DRAFTER_ROLE, tier)
    if pin_refuses_stage(voice):
        return None
    client = AuthorLLMClient.for_voice_or_none(
        config.model_router,
        author=config.author,
        tier=tier,
        may_serve=provider_may_serve,
    )
    if client is not None:
        _record_source(provenance, stage_inference_source(voice))
    return client


def _request_keyed_voice(
    router: ModelRouter,
    tier: PrivacyTier | None,
    request_key: RequestKey | None,
    provenance: InferenceProvenance | None,
) -> AuthorLLMClient | None:
    """Return the desk's voice client bought with the writer's key, or ``None``.

    The same decision :func:`_generation_provider` makes for draft and
    reflection: the key's stage is resolved through
    :func:`_resolve_generation_stage` — the vault's routing with
    ``generation`` set to the key's provider — so an INTIMATE run is
    redirected to the local ``default`` (and then not admitted) or refused
    with ``IntimateRoutingError``, and
    :func:`~creek_mcp.model_pin.request_key_admitted` alone says whether the
    key may build the provider. A vault's ``writing_desk`` voice entry cannot
    redirect a writer's key to another model, exactly as ADR-0015 fixes the
    key to its vendor's default.

    Args:
        router: The served vault's model router.
        tier: The run's content tier, or ``None`` (gated as ``Intimate``).
        request_key: The writer's request-scoped key, or ``None``.
        provenance: The call's route recorder, or ``None``.

    Returns:
        A client over the writer's provider, or ``None`` when there is no key
        or it is not admitted for this run.

    Raises:
        IntimateRoutingError: For INTIMATE with a key when the vault's
            ``default`` is itself cloud. ``author_tool`` reports it.
    """
    from creek.author.client import AuthorLLMClient

    if request_key is None:
        return None
    cfg = _resolve_generation_stage(router, tier, request_key)
    if not request_key_admitted(cfg, request_key):
        return None
    _record_source(provenance, request_key_inference_source(request_key))
    return AuthorLLMClient(build_request_scoped_provider(request_key))


def build_server(
    *,
    transport: Transport,
    vault_path: Path | None = None,
    author_llm_factory: AuthorLLMFactory | None = None,
    revoice_llm_factory: RevoiceLLMFactory | None = None,
    draft_llm_factory: DraftLLMFactory | None = None,
    compile_llm_factory: CompileLLMFactory | None = None,
    reflect_llm_factory: Callable[[], _LLMFactory] | None = None,
    mission_llm_factory: MissionLLMFactory | None = None,
    token_verifier: TokenVerifier | None = None,
    resource_server: ResourceServerConfig | None = None,
    job_runtime: JobRuntime | None = None,
    allow_intimate: bool = False,
) -> FastMCP:
    """Construct a :class:`FastMCP` instance with all FEAT-010/011 tools.

    Args:
        transport: The channel this server will be served on, from the
            operator's ``--transport``. No default, on purpose: it reaches
            ``creek.handshake``, which used to answer the question from a
            module-level ``"stdio"`` literal and so told every streamable-HTTP
            consumer it was talking over stdio (#1583). A default would let the
            next adapter reintroduce that by omission — the same fail-closed
            reasoning as :attr:`creek_mcp.policy.CallerIdentity.is_remote`.
        vault_path: Override vault root. Defaults to
            ``load_config().vault_path`` so the MCP surface honours the
            same configuration as the CLI.
        author_llm_factory: Optional tier-keyed factory for the Writing Desk's
            voice client — ``factory(tier)``. Passed straight to
            ``creek.author``, which invokes it lazily inside the run (and not
            at all on the ``dry_run`` path), so only ``creek.author`` needs an
            LLM provider. Added by #1254: without it the verb's stubbed and
            live bodies were indistinguishable from outside.
        revoice_llm_factory: Optional tier-keyed voice client builder for revoice.
            The default shares the author voice routing path without its
            deterministic fallback.
        draft_llm_factory: Optional tier-keyed factory for the draft LLM —
            ``factory(tier)``. Passed straight to ``creek.draft``, which
            invokes it lazily (and only once it knows which seed it is
            drafting), so only ``creek.draft`` needs an LLM provider.
        compile_llm_factory: Optional tier-keyed factory for the compile
            LLM — ``factory(tier)``. Passed straight to ``creek.compile``,
            which invokes it lazily (and only after its source-tier gate),
            so only ``creek.compile`` needs an LLM provider.
        reflect_llm_factory: Optional thunk returning the tier-keyed LLM
            factory for ``creek.reflect``. Invoked lazily per call so only
            ``creek.reflect`` needs an LLM provider.
        mission_llm_factory: Optional tier-keyed factory for
            ``creek.mission`` — ``factory(tier, *, max_tokens)``. Invoked once
            per call, and only when the vault holds sources to draw on, so
            only ``creek.mission`` needs an LLM provider.
        token_verifier: When set, the server serves the network transport
            authenticated — every request must present a bearer token the
            verifier accepts (no anonymous access), and remote calls are
            capped below INTIMATE. ``None`` (the default) is the local stdio
            server, unauthenticated as before.
        resource_server: This vault's OAuth resource-server configuration
            (#1963): the SDK is given its real issuer and resource URLs, the
            served app publishes its RFC 9728 metadata and challenge, and the
            handshake reports ``oauth``. *token_verifier* is then expected to
            accept the issuer's JWTs —
            :func:`creek_mcp.agent_tokens.mcp_token_verifier` builds it.
        job_runtime: The process's job runtime (#1966) — the worker id and the
            one-active-job-per-consumer admission state ``creek.draft`` and
            ``creek.author`` run under, and on the network transport the one
            slot ``creek.classify`` and ``creek.link`` share (#1606).
            ``None`` builds a fresh one; a server
            mounted beside the ``/v1`` app passes that app's
            ``state.pipeline_jobs`` so one consumer holds one slot across both
            surfaces. The synchronous deadline is read from
            ``CREEK_MCP_SYNC_DEADLINE_SECONDS`` here, at build time.
        allow_intimate: Whether a local caller may ask for ``intimate`` or
            ``all``, from the owner's ``--allow-intimate``. Off by default: a
            stdio caller is usually an AI assistant that sends what it reads to
            its own provider. Refused on the network transport, where no
            setting lifts the cap.

    Raises:
        ValueError: When a ``token_verifier`` is supplied for a non-network
            *transport*. The two are asserted separately, so they can disagree;
            a server that authenticates remote consumers while telling them it
            is on stdio is precisely the defect #1583 fixed, and it is refused
            here rather than served. Also when a *resource_server* is supplied
            without a *token_verifier*: metadata inviting clients to sign in to
            a server that authenticates nobody is the same kind of
            misdescription. Also when *allow_intimate* is set for the network
            transport, which would promise the owner something no remote caller
            is given.
    """
    if allow_intimate and transport.is_remote:
        msg = (
            f"allow_intimate is only served on {Transport.STDIO.value!r}; "
            "intimate content is never reachable over the network"
        )
        raise ValueError(msg)
    if token_verifier is not None and not transport.is_remote:
        # A verifier is only ever wired up for the authenticated network
        # transport, so this combination means the caller stated one thing and
        # served another — and the handshake would then publish the local
        # answer to a remote consumer, which is #1583 all over again. Refuse at
        # build time rather than serve a server that misdescribes itself.
        msg = (
            f"token_verifier is only served on {Transport.NETWORK.value!r}; "
            f"refusing to build a {transport.value!r} server that would tell "
            "an authenticated consumer it is local"
        )
        raise ValueError(msg)
    if resource_server is not None and token_verifier is None:
        msg = (
            "resource_server is only served behind a token_verifier; refusing "
            "to publish OAuth metadata for a server that authenticates nobody"
        )
        raise ValueError(msg)
    # Wrapped, never used bare (#1100). ``token_verifier`` is an arbitrary
    # ``TokenVerifier`` — nothing here can vouch for what its ``client_id``
    # says — and an ``AccessToken`` naming nobody would be stamped on every
    # audit line the call wrote. ``NamedConsumerVerifier`` maps that onto the
    # unauthenticated answer, so the refusal lands before dispatch.
    named = None if token_verifier is None else NamedConsumerVerifier(token_verifier)
    # Resolved before the server is built: the adapter audits the refusals it
    # makes itself (#1964), so it needs the vault and the default identity.
    vault = _resolve_vault(vault_path)
    consumer = _consumer_from_env()
    runtime = job_runtime or JobRuntime()
    vault_passes = _remote_vault_passes(transport, runtime)
    server: FastMCP = (
        _BoundedFastMCP(
            SERVER_NAME,
            vault=vault,
            consumer=consumer,
            token_verifier=named,
            auth=remote_auth_settings(resource_server),
            resource_server=resource_server,
            reads_request_keys=transport.is_remote,
            vault_passes=vault_passes,
        )
        if named is not None
        else _BoundedFastMCP(
            SERVER_NAME,
            vault=vault,
            consumer=consumer,
            reads_request_keys=transport.is_remote,
            vault_passes=vault_passes,
            allow_intimate=allow_intimate,
        )
    )
    # Each default builder is bound to the vault this server serves (#1409).
    # They used to resolve their config from the process cwd, which silently
    # routed one vault's text with another vault's model routing. The three
    # model-calling tools get theirs per call (#1967), so each call's
    # request-scoped key and route recorder reach the factory it builds.
    draft_factory = partial(_draft_factory_for, vault, draft_llm_factory)
    author_factory = partial(_author_factory_for, vault, author_llm_factory)
    revoice_factory = partial(_author_factory_for, vault, revoice_llm_factory)
    compile_factory = compile_llm_factory or partial(_build_compile_llm, vault)
    reflect_factory = partial(_reflect_factory_for, vault, reflect_llm_factory)
    mission_factory = partial(_mission_factory_for, vault, mission_llm_factory)

    # One index warmer per server, so ``creek.reflect`` never waits for the
    # fragment index and never starts a second rebuild beside a running one.
    _register_conversation_tools(
        server,
        vault=vault,
        consumer=consumer,
        transport=transport,
        auth=_auth_mode(named, resource_server),
        reflect_factory=reflect_factory,
        index_warmer=IndexWarmer(),
        allow_intimate=allow_intimate,
    )
    _register_authoring_tools(
        server,
        vault=vault,
        consumer=consumer,
        draft_factory=draft_factory,
        author_factory=author_factory,
        revoice_factory=revoice_factory,
        mission_factory=mission_factory,
        jobs=CompositionJobs(
            vault=vault,
            runtime=runtime,
            deadline_seconds=sync_deadline_seconds(),
        ),
    )
    _register_pipeline_tools(
        server,
        vault=vault,
        consumer=consumer,
        compile_factory=compile_factory,
    )
    _register_purge_tools(server, vault=vault, consumer=consumer)

    return server


def _remote_vault_passes(
    transport: Transport, runtime: JobRuntime
) -> JobRuntime | None:
    """Return the runtime that limits whole-vault passes, or ``None`` on stdio.

    Args:
        transport: The channel the server is served on.
        runtime: The process's job runtime.

    Returns:
        *runtime* on the network transport (#1606), else ``None``.
    """
    return runtime if transport.is_remote else None


def _draft_factory_for(
    vault: Path,
    injected: DraftLLMFactory | None,
    request_key: RequestKey | None,
    provenance: InferenceProvenance,
) -> DraftLLMFactory:
    """Return one ``creek.draft`` call's tier-keyed factory (#1967).

    Args:
        vault: The served vault, bound by ``build_server`` (#1409).
        injected: A factory the caller handed ``build_server``, which wins and
            sees neither the key nor the recorder.
        request_key: The call's bound request-scoped key, or ``None``.
        provenance: The call's route recorder.

    Returns:
        *injected*, or :func:`_build_draft_llm` bound to this call.
    """
    if injected is not None:
        return injected
    return partial(
        _build_draft_llm, vault, request_key=request_key, provenance=provenance
    )


def _mission_factory_for(
    vault: Path,
    injected: MissionLLMFactory | None,
    request_key: RequestKey | None,
    provenance: InferenceProvenance,
) -> MissionLLMFactory:
    """Return one ``creek.mission`` call's tier-keyed factory.

    The default is the same output-bounded ``generation`` chokepoint the
    reflection and the letter use (:func:`_bounded_generation_factory`), so a
    mission is exactly as local as a reflection on the same vault. It is built
    on the factory's first call rather than here: a call that answers ``empty``
    should build nothing it does not need, and a config that cannot load must
    surface inside the tool's refusal rather than as FastMCP error text naming
    its path.

    Args:
        vault: The served vault, bound by ``build_server`` (#1409).
        injected: A factory the caller handed ``build_server``, which wins and
            sees neither the key nor the recorder.
        request_key: The call's bound request-scoped key, or ``None``.
        provenance: The call's route recorder.

    Returns:
        *injected*, or a lazily built generation factory bound to this call.
    """
    if injected is not None:
        return injected

    def _factory(tier: PrivacyTier, *, max_tokens: int) -> _LLM:
        built = _bounded_generation_factory(vault, "mission", request_key, provenance)
        return built(tier, max_tokens=max_tokens)

    return _factory


def _author_factory_for(
    vault: Path,
    injected: AuthorLLMFactory | None,
    request_key: RequestKey | None,
    provenance: InferenceProvenance,
) -> AuthorLLMFactory:
    """Return one ``creek.author`` call's tier-keyed voice factory (#1967).

    Args:
        vault: The served vault.
        injected: A factory the caller handed ``build_server``, which wins.
        request_key: The call's bound request-scoped key, or ``None``.
        provenance: The call's route recorder.

    Returns:
        *injected*, or :func:`_build_author_llm` bound to this call.
    """
    if injected is not None:
        return injected
    return partial(
        _build_author_llm, vault, request_key=request_key, provenance=provenance
    )


def _reflect_factory_for(
    vault: Path,
    injected: Callable[[], _LLMFactory] | None,
    request_key: RequestKey | None,
    provenance: InferenceProvenance,
) -> _LLMFactory:
    """Return one ``creek.reflect`` call's tier-keyed factory (#1967).

    The same builder ``POST /v1/reflections`` calls with its request's key and
    recorder, so the two surfaces resolve a reflection's provider one way.

    Args:
        vault: The served vault.
        injected: A thunk the caller handed ``build_server``, which wins.
        request_key: The call's bound request-scoped key, or ``None``.
        provenance: The call's route recorder.

    Returns:
        The injected thunk's factory, or
        :func:`_build_reflect_llm_factory` bound to this call.
    """
    if injected is not None:
        return injected()
    return _build_reflect_llm_factory(vault, request_key, provenance)


def _labelled(
    response: dict[str, Any], provenance: InferenceProvenance
) -> dict[str, Any]:
    """Add the recorded route to a successful *response*, as ``/v1`` does (#1967).

    A refusal carries no route, and an answer whose route was not recorded —
    an injected factory, or a route the vocabulary does not label — carries
    none either: absent rather than guessed (ADR-0016 D1.11).

    Args:
        response: A tool's answer.
        provenance: The call's route recorder.

    Returns:
        *response*, with ``inference_source`` when it is ``ok`` and labelled.
    """
    if response.get("status") == "ok" and provenance.source is not None:
        return response | {"inference_source": provenance.source}
    return response


def _advertised_request_key_providers(transport: Transport) -> list[str]:
    """Return the request-key providers ``creek.handshake`` reports (#1967).

    The answer ``GET /v1/capabilities`` gives — both vendors on a managed
    vault, none on a self-connected one — on the network transport, the only
    one whose calls carry headers. Over stdio a key cannot arrive, so none.

    Args:
        transport: The channel this server is served on.

    Returns:
        The providers, in their published order.
    """
    return request_key_providers() if transport.is_remote else []


def _auth_mode(
    verifier: TokenVerifier | None, resource_server: ResourceServerConfig | None
) -> AuthMode:
    """Return how this server's callers authenticate, for the handshake (#1963).

    Args:
        verifier: The wired verifier, or ``None`` for stdio.
        resource_server: The OAuth configuration, or ``None``.

    Returns:
        ``oauth`` with an issuer configured, ``bearer`` with static tokens
        only, ``none`` for the unauthenticated local server.
    """
    if resource_server is not None:
        return AuthMode.OAUTH
    return AuthMode.NONE if verifier is None else AuthMode.BEARER


def _register_conversation_tools(
    server: FastMCP,
    *,
    vault: Path,
    consumer: str,
    transport: Transport,
    auth: AuthMode,
    reflect_factory: _ScopedFactory[_LLMFactory],
    index_warmer: IndexWarmer,
    allow_intimate: bool,
) -> None:
    """Register the five conversational tools on *server*.

    ``creek.handshake``, ``creek.reflect``, ``creek.wheel``,
    ``creek.journal`` and ``creek.upload`` -- the surface a consumer meets
    first and the one it writes short-form entries through. Registration
    order is preserved exactly: ``FastMCP.list_tools()`` yields insertion
    order, and this group is published first.

    Args:
        server: The :class:`FastMCP` instance to register on. Positional
            because it is the object being mutated, not configuration.
        vault: The resolved vault root this server serves. Already resolved
            by ``build_server`` (#1409) so every tool and every default LLM
            builder agree on one vault.
        consumer: The audit identity recorded for calls arriving without an
            authenticated caller.
        transport: The channel the server is served on. Closed over by
            ``creek.handshake`` alone, which publishes it -- the value the
            handshake used to answer from a module-level ``"stdio"``
            literal (#1583). It is threaded explicitly rather than
            re-derived so it cannot be dropped silently.
        auth: How this server's callers authenticate, which
            ``creek.handshake`` publishes (#1963).
        reflect_factory: Builds the tier-keyed LLM factory for one
            ``creek.reflect`` call from its request-scoped key and route
            recorder (#1967). Invoked lazily per call, inside
            :func:`~creek_mcp.tools.reflect.build_reflect_factory`'s catch, so a
            vault config that cannot load is a type-name refusal rather than
            FastMCP ``isError`` text naming its path (#2091).
        index_warmer: The server-scoped :class:`IndexWarmer` every
            ``creek.reflect`` call hands slow index work to. Constructed by
            ``build_server`` and threaded in rather than built here, so one
            server has exactly one, and a test can observe or replace it.
        allow_intimate: Whether this server admits a local caller above
            ``personal``. ``creek.handshake`` publishes the ceilings it leaves.
    """

    @server.tool(name="creek.handshake")
    async def _handshake(
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Negotiate vault presence, versions, tier model, and capabilities."""
        tools = await server.list_tools()
        # The vault probe reads disk: off the loop, like every tool body.
        return await run_off_loop(
            handshake_tool,
            vault_path=vault,
            capabilities=sorted(tool.name for tool in tools),
            server_name=SERVER_NAME,
            transport=transport,
            auth=auth,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
            request_key_providers=_advertised_request_key_providers(transport),
            allow_intimate=allow_intimate,
        )

    @server.tool(name="creek.reflect")
    def _reflect(
        content: str | None = None,
        entry_ref: str | None = None,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Return anchored Higher-Self margin notes on a single journal entry."""
        provenance = InferenceProvenance()
        request_key = bound_request_key()
        llm_factory = build_reflect_factory(
            partial(reflect_factory, request_key, provenance),
            ceiling=privacy_tier_ceiling,
        )
        if isinstance(llm_factory, dict):
            return _labelled(llm_factory, provenance)
        with index_warmer.answering():
            response = reflect_tool(
                vault_path=vault,
                llm_factory=llm_factory,
                content=content,
                entry_ref=entry_ref,
                care_guard=acute_distress_guard,
                warmer=index_warmer,
                privacy_tier_ceiling=privacy_tier_ceiling,
                consumer=_effective_consumer(consumer),
            )
        return _labelled(response, provenance)

    @server.tool(name="creek.wheel")
    def _wheel(
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Return a per-frequency balance read of the corpus for the Map."""
        return wheel_tool(
            vault_path=vault,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.journal")
    def _journal(
        content: str,
        external_id: str,
        timestamp: str | None = None,
        tier: str | None = None,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Ingest one journal entry as a fragment, idempotently; ``tier`` required."""
        return journal_ingest_tool(
            vault_path=vault,
            content=content,
            external_id=external_id,
            timestamp=timestamp,
            tier=tier,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.upload")
    def _upload(
        filename: str,
        content_base64: str,
        external_id: str,
        timestamp: str | None = None,
        tier: str | None = None,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Stage one uploaded document and ingest it; ``tier`` required.

        A busy vault is waited for up to 10 seconds, then refused with nothing
        written; send the call again.
        """
        return upload_tool(
            vault_path=vault,
            filename=filename,
            content_base64=content_base64,
            external_id=external_id,
            timestamp=timestamp,
            tier=tier,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )


def _register_authoring_tools(
    server: FastMCP,
    *,
    vault: Path,
    consumer: str,
    draft_factory: _ScopedFactory[DraftLLMFactory],
    author_factory: _ScopedFactory[AuthorLLMFactory],
    revoice_factory: _ScopedFactory[RevoiceLLMFactory],
    mission_factory: _ScopedFactory[MissionLLMFactory],
    jobs: CompositionJobs,
) -> None:
    """Register state/authoring tools, delegating model compositions separately.

    ``creek.state.read``, ``creek.state.render``, ``creek.lint``,
    ``creek.mine``, ``creek.draft``, ``creek.author``, ``creek.revoice``,
    ``creek.mission``, ``creek.save``, ``creek.jobs.read``,
    ``creek.drafts.read`` and ``creek.praxis.read`` -- state operations, four
    model-backed compositions, the job-handle reader for the three that run as
    jobs, the reader that hands their saved drafts and mission notes back, and
    the reader of the vault's ``04-Praxis`` pages.

    The four model-backed composition closures live in a separate registrar
    so each registrar stays below the nested-definition ceiling.

    Args:
        server: The :class:`FastMCP` instance to register on.
        vault: The resolved vault root this server serves.
        consumer: The audit identity recorded for calls arriving without an
            authenticated caller.
        draft_factory: Builds one ``creek.draft`` call's tier-keyed factory
            from its request-scoped key and route recorder (#1967); the
            factory is invoked lazily, once the seed is known.
        revoice_factory: Builds one request-scoped revoice voice factory.
        author_factory: Builds one ``creek.author`` call's tier-keyed voice
            factory the same way; invoked lazily inside the run and not at
            all on the ``dry_run`` path.
        mission_factory: Builds one ``creek.mission`` call's tier-keyed
            factory the same way; invoked only when there are sources.
        jobs: The server's :class:`~creek_mcp.composition_jobs.CompositionJobs`:
            ``creek.draft``, ``creek.revoice`` and a non-dry-run ``creek.author``
            run through it for admission, progress and the deadline, and
            ``creek.jobs.read`` resolves the handles it hands out.
    """

    @server.tool(name="creek.state.read")
    def _state_read(
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Return the latest 00-Creek-Meta/State/latest.md content."""
        return state_read_tool(
            vault_path=vault,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.state.render")
    def _state_render(
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Re-render the audit report (the expensive path)."""
        return state_render_tool(
            vault_path=vault,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.lint")
    def _lint(
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
        checks: list[str] | None = None,
        since: str | None = None,
    ) -> dict[str, Any]:
        """Run the unified hygiene lint pass."""
        return lint_tool(
            vault_path=vault,
            privacy_tier_ceiling=privacy_tier_ceiling,
            checks=checks,
            since=since,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.mine")
    def _mine(
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
        phase: str = "unclassified",
        limit: int = 10,
    ) -> dict[str, Any]:
        """Mine essay seeds from the vault."""
        return mine_tool(
            vault_path=vault,
            privacy_tier_ceiling=privacy_tier_ceiling,
            phase=phase,
            limit=limit,
            consumer=_effective_consumer(consumer),
        )

    _register_composition_tools(
        server,
        vault=vault,
        consumer=consumer,
        draft_factory=draft_factory,
        author_factory=author_factory,
        revoice_factory=revoice_factory,
        mission_factory=mission_factory,
        jobs=jobs,
    )

    @server.tool(name="creek.save")
    def _save(
        target: str,
        body: str,
        title: str | None = None,
        tier: str | None = None,
        provenance: list[str] | None = None,
        source_kind: str = "mcp",
        source_id: str | None = None,
        saved_by: str = "mcp",
        full_body: bool = False,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Save a Discord/Claude answer back into the vault; ``tier`` required."""
        return save_tool(
            vault_path=vault,
            target=target,
            body=body,
            title=title,
            tier=tier,
            provenance=provenance,
            source_kind=source_kind,
            source_id=source_id,
            saved_by=saved_by,
            full_body=full_body,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.drafts.read")
    def _drafts_read(
        path: str | None = None,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """List saved drafts and mission notes, or return one by its path."""
        return drafts_read_tool(
            vault_path=vault,
            path=path,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.praxis.read")
    def _praxis_read(
        path: str | None = None,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """List the vault's praxis pages, or return one by its path."""
        return praxis_read_tool(
            vault_path=vault,
            path=path,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.jobs.read")
    async def _jobs_read(
        job_id: str,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Resolve a creek.draft / creek.author job handle to its state."""
        return await jobs.read(
            job_id=job_id,
            ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )


def _register_composition_tools(
    server: FastMCP,
    *,
    vault: Path,
    consumer: str,
    draft_factory: _ScopedFactory[DraftLLMFactory],
    author_factory: _ScopedFactory[AuthorLLMFactory],
    revoice_factory: _ScopedFactory[RevoiceLLMFactory],
    mission_factory: _ScopedFactory[MissionLLMFactory],
    jobs: CompositionJobs,
) -> None:
    """Register the four model-backed desk compositions in their existing order.

    ``creek.draft``, ``creek.author`` and ``creek.revoice`` run through *jobs*.
    ``creek.mission`` answers synchronously, as ``creek.reflect`` does: it is
    one model turn with a bounded output, so it has no progress to report and
    no handle worth minting.

    Args:
        server: The server being assembled.
        vault: The served vault.
        consumer: Fallback audit identity for stdio.
        draft_factory: Request-scoped drafting factory builder.
        author_factory: Request-scoped authoring voice factory builder.
        revoice_factory: Request-scoped revoice factory builder.
        mission_factory: Request-scoped mission factory builder.
        jobs: Shared composition admission, progress and deadline wrapper.
    """
    factory = draft_factory

    @server.tool(name="creek.draft")
    async def _draft(
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
        phase: str = "unclassified",
        index: int = 0,
        *,
        ctx: Context,
    ) -> dict[str, Any]:
        """Generate an essay draft from a mined idea."""
        caller = _effective_consumer(consumer)
        provenance = InferenceProvenance()
        work = partial(
            draft_tool,
            vault_path=vault,
            llm_factory=factory(bound_request_key(), provenance),
            privacy_tier_ceiling=privacy_tier_ceiling,
            phase=phase,
            index=index,
            consumer=caller,
            provenance=provenance,
        )
        return await jobs.run(
            draft_call(work, consumer=caller, ceiling=privacy_tier_ceiling), ctx
        )

    @server.tool(name="creek.author")
    async def _author(
        query: str,
        medium: str = "research",
        max_rounds: int | None = None,
        dry_run: bool = False,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
        *,
        ctx: Context,
    ) -> dict[str, Any]:
        """Author a draft for a query via the Writing Desk.

        ``max_rounds`` defaults to the vault's ``author.max_author_rounds`` (3).
        """
        caller = _effective_consumer(consumer)
        provenance = InferenceProvenance()
        request_key = bound_request_key()
        work = partial(
            author_tool,
            vault_path=vault,
            query=query,
            llm_factory=author_factory(request_key, provenance),
            provenance=provenance,
            request_key=request_key,
            medium=medium,
            max_rounds=max_rounds,
            dry_run=dry_run,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=caller,
        )
        if dry_run:
            # The plan composes nothing, so it neither reports progress nor
            # takes a job slot; it answers synchronously, as it always has,
            # but off the loop (#2194).
            return await run_off_loop(work)
        call = author_call(
            work, vault=vault, consumer=caller, ceiling=privacy_tier_ceiling
        )
        return await jobs.run(call, ctx)

    @server.tool(name="creek.revoice")
    async def _revoice(
        text: str,
        register: VoiceRegister | None = None,
        phase: str | None = None,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
        *,
        ctx: Context,
    ) -> dict[str, Any]:
        """Rewrite supplied text in the owner's voice without saving.

        ``status: "ok"`` carries the rewrite, in voice or not:
        ``voice_check.voice_applied`` is its end-state rating against the
        vault's voice fingerprint, and ``voice_check.voice_rating`` the
        numbers behind it. ``status: "refused"`` with ``reason``
        ``no_owner_voice`` or ``fidelity_violation`` returns no text. Inputs
        over 16,000 characters must be split at headings, and each part is
        rated on its own.

        ``no_owner_voice`` means the vault holds too few saved samples of the
        owner's writing: it takes three, with 150 words between them. The owner
        saves them by running ``creek report --type voice`` in a terminal, once
        their notes are classified; the ``voice`` report here doesn't.
        """
        caller = _effective_consumer(consumer)
        provenance = InferenceProvenance()
        work = partial(
            revoice_tool,
            vault_path=vault,
            text=text,
            register=VoiceRegister(register).value if register is not None else None,
            phase=phase,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=caller,
            llm_factory=revoice_factory(bound_request_key(), provenance),
            provenance=provenance,
        )
        return await jobs.run(
            revoice_call(work, consumer=caller, ceiling=privacy_tier_ceiling), ctx
        )

    @server.tool(name="creek.mission")
    def _mission(
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
        limit: int = DEFAULT_MISSION_LIMIT,
    ) -> dict[str, Any]:
        """Draft the owner's mission and values as a Reconcile personal document."""
        provenance = InferenceProvenance()
        request_key = bound_request_key()
        return mission_tool(
            vault_path=vault,
            llm_factory=mission_factory(request_key, provenance),
            privacy_tier_ceiling=privacy_tier_ceiling,
            limit=limit,
            consumer=_effective_consumer(consumer),
            provenance=provenance,
            request_key=request_key,
        )


def _register_pipeline_tools(
    server: FastMCP,
    *,
    vault: Path,
    consumer: str,
    compile_factory: CompileLLMFactory,
) -> None:
    """Register the eight corpus-pipeline tools on *server*.

    ``creek.ingest``, ``creek.redact.scan``, ``creek.classify``,
    ``creek.classify.entry``, ``creek.link``, ``creek.report``,
    ``creek.skills.refresh`` and ``creek.compile`` -- the verbs that move
    content through the ontology rather than converse about it.
    ``creek.classify.entry`` is the one read among them: it reports what one
    named fragment already carries and writes nothing, which is why it sits
    beside the corpus pass rather than inside it.

    **This registrar is now at the nested-def ceiling.** Eight closures is
    exactly ``_MAX_NESTED_DEFS`` in
    ``tests/test_mcp_tool_registration_surface.py``, whose predicate is
    ``count > 8``, so there is zero headroom left. The next pipeline tool
    splits this function -- it does not raise the ceiling.

    Args:
        server: The :class:`FastMCP` instance to register on.
        vault: The resolved vault root this server serves.
        consumer: The audit identity recorded for calls arriving without an
            authenticated caller.
        compile_factory: Tier-keyed factory for the compile LLM, invoked
            lazily by ``creek.compile`` and only after its source-tier gate.
    """

    @server.tool(name="creek.ingest")
    def _ingest(
        source_type: str,
        input_path: str,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Ingest a single source into the vault."""
        return ingest_tool(
            vault_path=vault,
            source_type=source_type,
            input_path=input_path,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.redact.scan")
    def _redact_scan(
        input_path: str,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Read-only PII / secret scan of the FEAT-027 staging subtree.

        Scoped to ``00-Creek-Meta/Inbound/``, which every ceiling admits. The
        scan reads no per-file privacy tier, so any other vault path is ranked
        as intimate content and needs privacy_tier_ceiling=intimate or all.
        """
        return redact_scan_tool(
            vault_path=vault,
            input_path=input_path,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.classify")
    def _classify(
        method: str = "llm",
        force: bool = False,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Re-classify existing fragments with the model; ``llm`` is the only method."""
        return classify_tool(
            vault_path=vault,
            method=method,
            force=force,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.classify.entry")
    def _classify_entry(
        entry_ref: str,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Report one fragment's persisted classification; computes nothing."""
        return entry_classification_tool(
            vault_path=vault,
            entry_ref=entry_ref,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.link")
    def _link(
        method: str = "embeddings",
        rebuild: bool = False,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Run a single linker stage."""
        return link_tool(
            vault_path=vault,
            method=method,
            rebuild=rebuild,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.report")
    def _report(
        report_type: str = "tags",
        period: str | None = None,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Generate a vault-state report; `period` is for `wavelength` only."""
        return report_tool(
            vault_path=vault,
            report_type=report_type,
            period=period,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
            request_key=bound_request_key(),
        )

    @server.tool(name="creek.skills.refresh")
    def _skills_refresh(
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Regenerate the voice-skill tree."""
        return skills_refresh_tool(
            vault_path=vault,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.compile")
    def _compile(
        fragment_ids: list[str],
        target_kind: str,
        target_id: str,
        target_title: str,
        privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    ) -> dict[str, Any]:
        """Roll fragments up into a compiled-layer page (FEAT-003)."""
        return compile_tool(
            vault_path=vault,
            fragment_ids=fragment_ids,
            target_kind=target_kind,
            target_id=target_id,
            target_title=target_title,
            llm_factory=compile_factory,
            privacy_tier_ceiling=privacy_tier_ceiling,
            consumer=_effective_consumer(consumer),
        )


def _register_purge_tools(
    server: FastMCP,
    *,
    vault: Path,
    consumer: str,
) -> None:
    """Register the five destructive purge tools on *server*.

    ``creek.purge.fragment``, ``creek.purge.source``,
    ``creek.purge.classifications``, ``creek.purge.daterange`` and
    ``creek.purge.vault``. These take no ``privacy_tier_ceiling`` on
    purpose -- they are gated by an elevated auth token instead, an
    asymmetry pinned in both directions by ``tests/test_mcp_read_gate.py``
    and documented in ``docs/mcp.md``. The group therefore closes over no
    LLM factory at all.

    Args:
        server: The :class:`FastMCP` instance to register on.
        vault: The resolved vault root this server serves.
        consumer: The audit identity recorded for calls arriving without an
            authenticated caller.
    """

    @server.tool(name="creek.purge.fragment")
    def _purge_fragment(
        fragment_id: str,
        auth_token: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete one fragment by ID (elevated authorization required)."""
        return purge_fragment_tool(
            vault_path=vault,
            fragment_id=fragment_id,
            auth_token=auth_token,
            dry_run=dry_run,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.purge.source")
    def _purge_source(
        source_type: str,
        auth_token: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete every fragment from *source_type* (elevated auth required)."""
        return purge_source_tool(
            vault_path=vault,
            source_type=source_type,
            auth_token=auth_token,
            dry_run=dry_run,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.purge.classifications")
    def _purge_classifications(
        auth_token: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Reset classification metadata vault-wide (elevated auth required)."""
        return purge_classifications_tool(
            vault_path=vault,
            auth_token=auth_token,
            dry_run=dry_run,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.purge.daterange")
    def _purge_daterange(
        start: str,
        end: str,
        auth_token: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete fragments created in ``[start, end]`` (elevated auth required)."""
        return purge_daterange_tool(
            vault_path=vault,
            start=start,
            end=end,
            auth_token=auth_token,
            dry_run=dry_run,
            consumer=_effective_consumer(consumer),
        )

    @server.tool(name="creek.purge.vault")
    def _purge_vault(
        confirm_vault_path: str | None = None,
        auth_token: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Destroy all vault content (elevated auth + path confirmation)."""
        return purge_vault_tool(
            vault_path=vault,
            confirm_vault_path=confirm_vault_path,
            auth_token=auth_token,
            dry_run=dry_run,
            consumer=_effective_consumer(consumer),
        )


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the ``creek-tools-mcp`` entry point.

    Exposed as a helper so tests can drive parsing without invoking the
    stdio loop.

    Returns:
        A configured :class:`argparse.ArgumentParser` accepting an
        optional ``--config <path>`` flag.
    """
    parser = argparse.ArgumentParser(
        prog="creek-tools-mcp",
        description=(
            "Creek MCP server (stdio transport). Pass --config to "
            "pin a config file regardless of the working directory "
            "the server is launched from."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=(
            "Path to creek_config.yaml. When supplied, sets "
            f"{CONFIG_PATH_ENV_VAR} in the process environment so every "
            "tool handler picks it up regardless of cwd."
        ),
    )
    parser.add_argument(
        "--vault",
        type=Path,
        default=None,
        help=(
            "The vault to serve. Name it whenever another program starts this "
            "server: without it the vault is the config's vault_path, which "
            "creek init writes as the directory the server is started from."
        ),
    )
    parser.add_argument(
        "--transport",
        type=Transport,
        choices=tuple(Transport),
        default=Transport.STDIO,
        help=(
            "stdio (default) for local consumers, or network (authenticated "
            "streamable-http) for a remote consumer. Network mode requires "
            f"{CONSUMER_TOKENS_ENV} (no anonymous access) and caps remote "
            "consumers below INTIMATE."
        ),
    )
    parser.add_argument(
        "--allow-intimate",
        action="store_true",
        help=(
            "Let the program that starts this local server ask for intimate "
            "content. Off by default, because an AI assistant sends what it "
            "reads to its own provider. Not available with --transport network."
        ),
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help=(
            "Network transport bind host. A non-loopback host requires "
            "--tls-cert/--tls-key so bearer tokens never transit in cleartext."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_MCP_NETWORK_PORT,
        help="Network transport bind port.",
    )
    parser.add_argument(
        "--tls-cert",
        type=Path,
        default=None,
        help=(
            "Path to the TLS certificate (PEM). Required together with "
            "--tls-key when binding a non-loopback host."
        ),
    )
    parser.add_argument(
        "--tls-key",
        type=Path,
        default=None,
        help=(
            "Path to the TLS private key (PEM). Required together with "
            "--tls-cert when binding a non-loopback host."
        ),
    )
    return parser


# Back-compat aliases for the posture gate that moved to
# ``creek_mcp.transport_posture`` in #1074, so ``/v1`` and MCP share one
# implementation instead of two that can drift. Kept under the original private
# names because they are reached by name from ``main`` and from
# ``tests/test_mcp_remote.py``; the move is behaviour-preserving, and the proof
# is that not one of those tests needed editing. Retiring the aliases once
# nothing imports them is tracked as a follow-up.
_is_loopback = is_loopback
_require_transport_confidentiality = require_transport_confidentiality


def build_network_uvicorn_config(
    app: ASGIApp, args: argparse.Namespace, *, log_level: str
) -> uvicorn.Config:
    """Build the uvicorn configuration the MCP network transport serves under.

    Extracted from :func:`_serve_network` for the same reason
    :func:`creek_mcp.httpapi.cli.build_uvicorn_config` was extracted from its
    own serve seam: the one decision in it that is a security promise —
    ``access_log=False`` — is then reachable by a test without binding a socket.

    **Why uvicorn's own access log is switched off here too (#1125).** uvicorn
    ships an access logger that is on by default and writes one line per
    request in the form ``client_addr - "METHOD /concrete/path?query
    HTTP/1.1" status``. ``/v1`` has suppressed it since #1117; this call site
    built its own :class:`uvicorn.Config` and kept the default, so one server
    logged the **client address** of every request on one adapter and not on
    the other. The MCP surface publishes no identifier-bearing path parameters,
    so the exposure is narrower than the ``external_id`` republication that
    motivated #1117 — but the two adapters are one process with one operator,
    and a logging posture that differs between them is one nobody can reason
    about. Suppression rather than filtering, again: a
    :class:`logging.Filter` would be a second redaction rule free to drift from
    the first.

    Args:
        app: The ASGI application to serve — the SDK's
            ``streamable_http_app()``.
        args: The parsed arguments, carrying host, port and TLS material. TLS
            is required here: this factory is reached only from the branch that
            has both a certificate and a key.
        log_level: uvicorn's own log level, taken from the built server's
            settings so the two do not drift.

    Returns:
        The configuration, carrying the bind address, the TLS material, and no
        access log of uvicorn's own.
    """
    # Lazy import, matching FastMCP's own transport bootstrap pattern.
    import uvicorn

    return uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        log_level=log_level,
        ssl_certfile=str(args.tls_cert),
        ssl_keyfile=str(args.tls_key),
        access_log=False,
    )


def _serve_network(server: FastMCP, args: argparse.Namespace) -> None:
    """Serve the streamable-http transport, with TLS when cert + key are given.

    With ``--tls-cert``/``--tls-key`` configured, runs the server's Starlette
    app under uvicorn with ``ssl_certfile``/``ssl_keyfile`` (mirroring the
    SDK's own ``run_streamable_http_async`` bootstrap, plus TLS). Without
    TLS — a loopback bind, per :func:`_require_transport_confidentiality` —
    falls back to the SDK's plain ``run("streamable-http")``.

    Args:
        server: The built (authenticated) :class:`FastMCP` server.
        args: Parsed arguments carrying ``host``, ``port``, ``tls_cert``,
            ``tls_key``.
    """
    if args.tls_cert is not None and args.tls_key is not None:
        # Lazy import, matching FastMCP's own transport bootstrap pattern.
        import uvicorn

        config = build_network_uvicorn_config(
            server.streamable_http_app(),
            args,
            log_level=server.settings.log_level.lower(),
        )
        uvicorn.Server(config).run()
    else:
        server.run(transport="streamable-http")


def _require_strong_elevated_token(parser: argparse.ArgumentParser) -> None:
    """Refuse to start when the elevated token is configured but too weak (#907).

    ``CREEK_MCP_ELEVATED_TOKEN`` gates irreversible ``creek.purge.*``
    calls, so a guessable value is a startup failure rather than a quietly
    weak gate. An *absent or empty* value is not an error: that is the
    supported "purge disabled" posture, under which
    :func:`creek_mcp.auth.is_elevated` already denies every call.

    Applies to both transports — the token is read from the environment
    at call time, not from the wire — so it is checked before the
    transport branch and before any server is built.

    Args:
        parser: The CLI parser, used to report errors in argparse style
            (usage on stderr, exit code 2).
    """
    configured = os.environ.get(ELEVATED_TOKEN_ENV, "")
    if not configured:
        return
    try:
        require_min_length(ELEVATED_TOKEN_ENV, configured)
    except ValueError as exc:
        # Mirrors the #838 consumer-token treatment: exit with the rotation
        # recipe (never the token value) rather than serve a weak gate.
        parser.error(str(exc))


def _served_vault(
    parser: argparse.ArgumentParser, requested: Path | None
) -> Path | None:
    """Return the ``--vault`` to serve, or exit when it is not a Creek vault.

    A wrong folder is refused at start-up rather than served: the first tool
    call that writes would otherwise create a Creek tree inside it.

    Args:
        parser: The CLI parser, used to report errors in argparse style.
        requested: The operator's ``--vault``, or ``None``.

    Returns:
        The absolute vault root, or ``None`` to keep the config's.
    """
    if requested is None:
        return None
    vault = requested.expanduser().resolve()
    if not vault_available(vault):
        parser.error(
            f'--vault: no Creek vault at {vault}; run creek init --vault "{vault}"'
        )
    return vault


def _network_credentials(
    parser: argparse.ArgumentParser,
) -> tuple[ConsumerTokenVerifier, ResourceServerConfig | None]:
    """Read the network transport's credentials, or exit naming what to fix.

    Args:
        parser: The CLI parser, used to report errors in argparse style.

    Returns:
        The static registry's verifier and, when ``CREEK_MCP_RESOURCE_URL``
        and ``CREEK_MCP_AUTHORIZATION_SERVER`` are set, the resource-server
        configuration (#1963).
    """
    try:
        tokens = load_consumer_tokens()
        grants = load_consumer_grants()
        resource_server = load_resource_server_config()
    except ValueError as exc:
        # An unreadable consumer-token configuration: a token below the
        # minimum-strength floor (#838), a consumer named twice, one token
        # value configured for two consumers (#895), or an unreadable grant
        # suffix (#1964) — or a half-configured or unsafe resource server
        # (#1963). Exit naming the setting to fix rather than serve a weak or
        # ambiguous registry; no such message ever carries a token value.
        parser.error(str(exc))
    if not tokens and resource_server is None:
        # No anonymous access: refuse to expose the vault without per-consumer
        # tokens or an issuer, rather than serving unauthenticated. An OAuth
        # vault needs no static consumer: an agent's JWT is the credential.
        parser.error(
            f"network transport requires {CONSUMER_TOKENS_ENV} "
            "(consumer=token pairs); refusing to serve without authentication"
        )
    return ConsumerTokenVerifier(tokens, grants=grants), resource_server


def main(argv: list[str] | None = None) -> None:
    """Run the MCP server over stdio (local) or the authenticated network transport.

    Startup is fail-closed four times over. On *every* transport it refuses
    an elevated token below the minimum-strength floor (#907). The network
    branch additionally refuses to start without per-consumer tokens or a
    configured issuer (no anonymous access), refuses a half-configured OAuth
    resource server (#1963), refuses a consumer-token configuration the parser
    cannot read unambiguously — a token below the same floor (#838), a
    consumer named twice, a token value shared by two consumers (#895) — and
    refuses a non-loopback bind unless TLS is configured (no cleartext bearer
    tokens, #837).

    Having started, the network branch *announces* on stderr any consumer
    holding more than one currently-valid token, so an open rotation window
    is visible rather than permanent (#895), and any consumer configured with
    no grant suffix, which is ungated (#1964).

    Args:
        argv: Optional list of command-line arguments. When ``None``
            (the default for the production entry point), the parser
            reads :data:`sys.argv`. Tests supply an explicit list to
            avoid mutating the process state.
    """
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    if args.config is not None:
        if not args.config.exists():
            parser.error(f"--config: file not found: {args.config}")
        os.environ[CONFIG_PATH_ENV_VAR] = str(args.config.resolve())

    _require_strong_elevated_token(parser)
    vault = _served_vault(parser, args.vault)

    if args.transport is Transport.NETWORK:
        if args.allow_intimate:
            parser.error(
                "--allow-intimate is not available with --transport network: "
                "intimate content is never reachable over the network"
            )
        verifier, resource_server = _network_credentials(parser)
        _require_transport_confidentiality(parser, args)
        # A rotation window has to be closed again, and an operator who cannot
        # see one is open will not close it (#895). On stderr: stdout on this
        # entry point belongs to the stdio transport's JSON-RPC framing. An
        # ungated consumer is announced for the same reason (#1964).
        announce_rotation_window(verifier)
        announce_ungated_consumers(verifier)
        agent = (
            None if resource_server is None else JwtAgentTokenVerifier(resource_server)
        )
        server = build_server(
            transport=args.transport,
            vault_path=vault,
            token_verifier=mcp_token_verifier(verifier, agent),
            resource_server=resource_server,
        )
        server.settings.host = args.host
        server.settings.port = args.port
        _serve_network(server, args)
    else:
        build_server(
            transport=args.transport,
            vault_path=vault,
            allow_intimate=args.allow_intimate,
        ).run(transport="stdio")


if __name__ == "__main__":  # pragma: no cover - exercised via the entry point
    main()
