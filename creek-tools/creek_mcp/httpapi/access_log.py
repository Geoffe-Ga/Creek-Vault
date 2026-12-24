"""``GET /v1/access-log``: the content-free access record, by cursor (#2210).

Serves :mod:`creek_mcp.access_log` to the vault's owner so Adepthood can copy
it off the vault and the owner's device can check that history it has already
seen has not changed.

* **Owner only.** The rows name every consumer that reached the vault, so the
  route answers only the vault's sole configured consumer — the ``/v1/export``
  rule — and anyone else gets ``privacy_refused`` before the vault is read.
  ``/v1`` takes no agent token, so no agent can reach it.
* **Content-free by construction.** Each row is *built* from the eight
  published field names and validated against the closed
  :class:`~creek_mcp.api.models.AccessLogRow`; a field this module does not
  name cannot cross however the line on disk is shaped, and a line that does
  not validate is not served. A reader re-checking the chain then sees the
  break, which is the point.
* **Byte-faithful.** A row is served with exactly the keys its line holds —
  ``operator_reason`` only on a row written under an operator grant (#2213) —
  so re-serialising it canonically reproduces the hashed line.
* **Read, never written.** The route appends nothing, so polling it cannot
  grow the log it reads. A reader that keeps up costs only the rows it has not
  seen; a first copy, or a broken chain, costs one pass. Off the event loop.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from creek_mcp.access_log import ACCESS_ROW_FIELDS, OPERATOR_REASON_FIELD, read_rows
from creek_mcp.api.models import (
    ACCESS_LOG_MAX_LIMIT,
    OK_STATUS,
    AccessLogHead,
    AccessLogQuery,
    AccessLogResponse,
    AccessLogRow,
    ErrorCode,
)
from creek_mcp.httpapi.context import context_of
from creek_mcp.httpapi.deadline import read_off_loop
from creek_mcp.httpapi.errors import HTTP_OK, error_response, json_response
from creek_mcp.httpapi.vault import configured_vault
from creek_mcp.tools.handshake import vault_available

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response


def _parsed_query(request: Request) -> AccessLogQuery | None:
    """Return the validated query, or ``None`` for a repeated or bad parameter.

    Args:
        request: The request in flight.

    Returns:
        The query, or ``None``.
    """
    items = request.query_params.multi_items()
    names = [name for name, _value in items]
    if len(names) != len(set(names)):
        return None
    try:
        return AccessLogQuery.model_validate(dict(items))
    except ValidationError:
        return None


def _projected(row: dict[str, Any]) -> AccessLogRow | None:
    """Return *row* rebuilt from the published fields, or ``None``.

    Args:
        row: One decoded line of the log.

    Returns:
        The validated row, or ``None`` when it is not of the published shape.
    """
    named = {name: row.get(name) for name in ACCESS_ROW_FIELDS}
    if OPERATOR_REASON_FIELD in row:
        named[OPERATOR_REASON_FIELD] = row[OPERATOR_REASON_FIELD]
    try:
        return AccessLogRow.model_validate(named)
    except ValidationError:
        return None


def _page(request: Request, query: AccessLogQuery) -> AccessLogResponse | None:
    """Resolve the vault and read one page, off the event loop.

    Args:
        request: The request in flight, which names the vault.
        query: The validated query.

    Returns:
        The page, or ``None`` when there is no readable vault or log.
    """
    vault = configured_vault(request)
    if vault is None or not vault_available(vault):
        return None
    page = read_rows(
        vault, after=query.after, limit=min(query.limit, ACCESS_LOG_MAX_LIMIT)
    )
    if page is None:
        return None
    rows = [row for row in map(_projected, page.rows) if row is not None]
    return AccessLogResponse(
        status=OK_STATUS,
        rows=rows,
        head=AccessLogHead(seq=page.head.seq, hash=page.head.hash),
    )


async def handle_access_log(request: Request) -> Response:
    """Return one page of the access log and the chain head, to the owner.

    Args:
        request: The request in flight.

    Returns:
        The page; ``invalid_request`` for an inadmissible query;
        ``privacy_refused`` for anyone but the sole configured consumer;
        ``unavailable`` when there is no readable vault or log.
    """
    context = context_of(request.scope)
    query = _parsed_query(request)
    if query is None:
        return error_response(ErrorCode.INVALID_REQUEST, context)
    configured: frozenset[str] = request.app.state.consumer_ids
    if configured != frozenset({context.consumer}):
        return error_response(ErrorCode.PRIVACY_REFUSED, context)
    payload = await read_off_loop(_page, request, query)
    if payload is None:
        return error_response(ErrorCode.UNAVAILABLE, context)
    # exclude_unset: a row carries operator_reason only when the stored line
    # does, so every served row re-hashes to exactly the line on disk (#2213).
    return json_response(payload.model_dump(mode="json", exclude_unset=True), HTTP_OK)
