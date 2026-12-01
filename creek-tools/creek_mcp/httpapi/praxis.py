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

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

import frontmatter

from creek.vault.reader import FRONTMATTER_LOAD_ERRORS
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
from creek_mcp.httpapi.vault import configured_vault
from creek_mcp.tools.handshake import vault_available
from creek_mcp.tools.journal import journal_staged_path

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.requests import Request
    from starlette.responses import Response

    from creek_mcp.httpapi.context import RequestContext
    from creek_mcp.praxis_pages import AdmittedPraxis, PraxisSource

_PROBE_ID: Final[str] = "probe"
"""Any addressable id: only the inbox folder of its staged path is used."""

AUDIT_TOOL: Final[str] = "creek.praxis.read"
"""The audit name, shared with the MCP tool: one reader, two surfaces."""


@dataclass(frozen=True)
class _Scope:
    """Where this caller's own journal entries are staged.

    Attributes:
        vault: The vault root.
        consumer: The authenticated consumer.
        allow_legacy: Whether the unscoped pre-0.16 inbox is also this
            caller's: true only with one configured consumer, the
            ``journal_fragment_ids`` rule (#2182).
    """

    vault: Path
    consumer: str
    allow_legacy: bool

    def external_id(self, origin_key: str | None) -> str | None:
        """Return the caller's ``external_id`` for a source's origin, or ``None``.

        Args:
            origin_key: The source fragment's recorded ``source.origin_key``.

        Returns:
            The staged entry's ``source_id`` when the origin is a journal entry
            in this caller's namespace and that id re-derives the exact path.
        """
        if not origin_key:
            return None
        staged = self._contained(origin_key)
        if staged is None:
            return None
        candidate = _staged_source_id(staged)
        if candidate is None:
            return None
        for scope in self._scopes():
            if (
                journal_staged_path(self.vault, candidate, consumer_scope=scope)
                == staged
            ):
                return candidate
        return None

    def _scopes(self) -> tuple[str | None, ...]:
        """The inbox scopes that are this caller's: its own, and the legacy one."""
        return (self.consumer, None) if self.allow_legacy else (self.consumer,)

    def _contained(self, origin_key: str) -> Path | None:
        """Return the staged file ``origin_key`` names, only if it is safe to read.

        ``source.origin_key`` is vault content that anyone who can write a note
        controls, so it is untrusted path input (as in the purge engine's
        ``_resolve_pointer_in_vault``). It is followed only when, as text, it
        names a plain file directly inside one of this caller's own inbox
        folders, and when that file still resolves inside the vault, so a
        symlinked inbox cannot lead out of it. Anything else -- an absolute
        path, a ``..`` segment, any other vault note -- is refused before the
        filesystem is touched.
        """
        relative = PurePosixPath(origin_key)
        if relative.is_absolute() or ".." in relative.parts:
            return None
        staged = self.vault / relative
        inboxes = {
            journal_staged_path(self.vault, _PROBE_ID, consumer_scope=scope).parent
            for scope in self._scopes()
        }
        if staged.parent not in inboxes:
            return None
        try:
            resolved = staged.resolve()
            root = self.vault.resolve()
        except (OSError, ValueError):
            return None
        return staged if resolved.is_relative_to(root) else None


def _staged_source_id(staged: Path) -> str | None:
    """Return a staged journal entry's ``source_id``, or ``None``."""
    if staged.is_symlink() or not staged.is_file():
        return None
    try:
        text = staged.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        value = frontmatter.loads(text).get("source_id")
    except FRONTMATTER_LOAD_ERRORS:
        return None
    return value if isinstance(value, str) and addressable_journal_id(value) else None


def _summary(page: AdmittedPraxis, scope: _Scope) -> PraxisSummary:
    """Project one admitted page onto the wire."""
    return PraxisSummary(
        praxis_id=page.praxis_id,
        cadence=PraxisCadence(page.cadence),
        praxis_type=PraxisKind(page.praxis_type),
        status=PraxisLifecycle(page.status),
        title=page.title,
        excerpt=page.excerpt,
        sources=[_source(source, scope) for source in page.sources],
        derivation=PraxisWireDerivation(
            potential=PraxisDerivationSource(page.derivation.potential),
            cadence=PraxisDerivationSource(page.derivation.cadence),
        ),
    )


def _source(source: PraxisSource, scope: _Scope) -> PraxisSourceRef:
    """Project one admitted source, with the caller's own entry id when it is one."""
    return PraxisSourceRef(
        fragment_id=source.id,
        title=source.title,
        external_id=scope.external_id(source.origin_key),
    )


def _scope(request: Request, vault: Path, context: RequestContext) -> _Scope:
    """Return the caller's journal namespace on *vault*."""
    return _Scope(
        vault=vault,
        consumer=context.consumer,
        allow_legacy=len(request.app.state.consumer_ids) == 1,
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
    scope = _scope(request, vault, context)
    return PraxisListResponse(
        status=OK_STATUS,
        tier_ceiling=WireTierCeiling(context.ceiling.value),
        pages=[_summary(page, scope) for page in pages],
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
        page=_summary(page, _scope(request, vault, context)),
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
