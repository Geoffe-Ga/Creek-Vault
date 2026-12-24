"""``GET /v1/praxis`` and ``GET /v1/praxis/{praxis_id}`` (#2184).

The practices the owner's writing has surfaced in ``04-Praxis``, for
adepthood's Corpus page and Journal panel. This module adapts
:mod:`creek_mcp.praxis_pages`, the one admission ``creek.praxis.read`` (#2183)
also uses: it validates the path segment, resolves the vault off the event
loop, audits, and projects. It admits nothing itself.

**No id is an existence oracle.** A ``praxis_id`` naming no page, two pages,
an opaque page or one above the caller's ceiling gets the same
``privacy_refused`` envelope (the ``/v1/voice-drafts`` rule). The listing
omits what the ceiling does not admit.

**``external_id`` links a source back to the caller's own entry.** It is set
only when the source fragment's recorded ``source.origin_key`` names a journal
entry staged in this caller's own namespace (or, with one configured consumer,
the unscoped pre-0.16 inbox) and that staged entry's own ``source_id``
re-derives exactly that path. Anything else is ``null``. Only the admitted
sources are looked up, one small staged file each; nothing is walked.

**Audit.** One entry per request, ``has_id`` only, written before the lookup.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from creek_mcp import praxis_pages
from creek_mcp.api.models import (
    OK_STATUS,
    ErrorCode,
    PraxisCadence,
    PraxisDerivationSource,
    PraxisKind,
    PraxisLifecycle,
    PraxisListResponse,
    PraxisPageResponse,
    PraxisSourceRef,
    PraxisSummary,
    PraxisWireDerivation,
    WireTierCeiling,
    addressable_journal_id,
)
from creek_mcp.audit import MCPAuditLog
from creek_mcp.httpapi.context import context_of
from creek_mcp.httpapi.deadline import read_off_loop
from creek_mcp.httpapi.errors import HTTP_OK, error_response, json_response
from creek_mcp.httpapi.own_journal import own_journal
from creek_mcp.httpapi.vault import configured_vault
from creek_mcp.tools.handshake import vault_available

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.requests import Request
    from starlette.responses import Response

    from creek_mcp.httpapi.context import RequestContext
    from creek_mcp.httpapi.own_journal import OwnJournal
    from creek_mcp.praxis_pages import AdmittedPraxis, PraxisSource

AUDIT_TOOL: Final[str] = "creek.praxis.read"
"""The audit name, shared with the MCP tool: one reader, two surfaces."""


def _summary(page: AdmittedPraxis, own: OwnJournal) -> PraxisSummary:
    """Project one admitted page onto the wire."""
    return PraxisSummary(
        praxis_id=page.praxis_id,
        cadence=PraxisCadence(page.cadence),
        praxis_type=PraxisKind(page.praxis_type),
        status=PraxisLifecycle(page.status),
        title=page.title,
        excerpt=page.excerpt,
        sources=[_source(source, own) for source in page.sources],
        derivation=PraxisWireDerivation(
            potential=PraxisDerivationSource(page.derivation.potential),
            cadence=PraxisDerivationSource(page.derivation.cadence),
        ),
    )


def _source(source: PraxisSource, own: OwnJournal) -> PraxisSourceRef:
    """Project one admitted source, with the caller's own entry id when it is one."""
    return PraxisSourceRef(
        fragment_id=source.id,
        title=source.title,
        external_id=own.external_id(source.origin_key),
    )


def _list(request: Request, context: RequestContext) -> PraxisListResponse | None:
    """Resolve, audit and list the admitted pages, off the event loop."""
    vault = configured_vault(request)
    if vault is None or not vault_available(vault):
        return None
    _audit(vault, context, has_id=False)
    try:
        pages = praxis_pages.list_admitted(vault, context.ceiling)
    except OSError:
        return None
    own = own_journal(request, vault, context)
    return PraxisListResponse(
        status=OK_STATUS,
        tier_ceiling=WireTierCeiling(context.ceiling.value),
        pages=[_summary(page, own) for page in pages],
        keyword_derived=sum(page.derivation.keyword for page in pages),
    )


def _read(
    request: Request, praxis_id: str, context: RequestContext
) -> PraxisPageResponse | ErrorCode | None:
    """Resolve, audit and read one admitted page, off the event loop."""
    vault = configured_vault(request)
    if vault is None or not vault_available(vault):
        return None
    _audit(vault, context, has_id=True)
    try:
        page = praxis_pages.read_admitted_id(vault, praxis_id, context.ceiling)
    except OSError:
        return None
    if page is None:
        return ErrorCode.PRIVACY_REFUSED
    return PraxisPageResponse(
        status=OK_STATUS,
        tier_ceiling=WireTierCeiling(context.ceiling.value),
        page=_summary(page, own_journal(request, vault, context)),
        markdown=page.body,
    )


def _audit(vault: Path, context: RequestContext, *, has_id: bool) -> None:
    """Record one body-free attempt before anything is resolved."""
    MCPAuditLog(vault).append(
        tool=AUDIT_TOOL,
        args={"has_id": has_id},
        tier_ceiling=context.ceiling,
        consumer=context.consumer,
    )


async def handle_praxis_list(request: Request) -> Response:
    """List the praxis pages the caller's ceiling admits."""
    context = context_of(request.scope)
    body = await read_off_loop(_list, request, context)
    if body is None:
        return error_response(ErrorCode.UNAVAILABLE, context)
    return json_response(body.model_dump(mode="json"), HTTP_OK)


async def handle_praxis_read(request: Request) -> Response:
    """Return one admitted praxis page by its frontmatter id."""
    context = context_of(request.scope)
    praxis_id = str(request.path_params["praxis_id"])
    if not addressable_journal_id(praxis_id):
        return error_response(ErrorCode.INVALID_REQUEST, context)
    result = await read_off_loop(_read, request, praxis_id, context)
    if result is None:
        return error_response(ErrorCode.UNAVAILABLE, context)
    if isinstance(result, ErrorCode):
        return error_response(result, context)
    return json_response(result.model_dump(mode="json"), HTTP_OK)
