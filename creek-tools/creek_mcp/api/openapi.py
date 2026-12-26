"""The ``/v1`` OpenAPI document, generated from our models (#1074).

The document is a function of :data:`creek_mcp.api.models.CONTRACT_MODELS` and
:data:`creek_mcp.api.routes.ROUTES` and of nothing else. That is the whole
point, and it is the ADR's second reason for declining FastAPI: a framework's
generated OpenAPI document is a function of the framework's own version, so a
routine dependency upgrade would silently rewrite a document a consumer has
pinned.

**Components are the models plus their hoisted definitions.** Each committed
schema in ``docs/contracts/adepthood-v1/schemas/`` carries the definitions it
references inline under its own ``$defs``, which is what makes each file
independently resolvable. An OpenAPI document has one shared
``components/schemas`` namespace instead, so those definitions are hoisted out
and become siblings. Hoisting is not optional: publishing only the
registered models while rewriting ``#/$defs/X`` to ``#/components/schemas/X``
would emit a document whose references point at names it never defines, which
every standard validator and code generator rejects.

**Why each component is generated per model.** ``model_json_schema()`` is called
once per registered model with :data:`COMPONENT_REF_TEMPLATE`, and the only
difference from the call that produced the committed bytes is that reference
template — a pure string substitution. So "the component equals the committed
schema, ref-rewritten" holds by construction rather than by coincidence, which
is what ``tests/test_v1_api_openapi.py`` reads back off disk to check.

Like the rest of :mod:`creek_mcp.api`, this module imports no web framework.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Final

from creek_mcp.api.models import (
    CONTRACT_MODELS,
    ERROR_MESSAGES,
    ERROR_STATUS,
    MAX_EXTERNAL_ID_CHARS,
    RETRY_AFTER_ON_TEMPORARILY_UNAVAILABLE_SINCE_MINOR,
    Capability,
    ErrorCode,
)
from creek_mcp.api.routes import (
    AUTHORIZATION_HEADER,
    CEILING_HEADER,
    CONTRACT_VERSION_HEADER,
    IMPLEMENTED_CAPABILITIES,
    ON_BEHALF_OF_HEADER,
    OP_LINK,
    PROVIDER_HEADER,
    PROVIDER_KEY_HEADER,
    ROUTES,
    RouteSpec,
)
from creek_mcp.contract import CONTRACT_VERSION
from creek_mcp.httpapi.errors import (
    RETRY_AFTER_HEADER,
    RETRY_AFTER_SECONDS,
    TRANSIENT_RETRY_AFTER_SECONDS,
)

if TYPE_CHECKING:
    from pydantic import BaseModel

OPENAPI_VERSION: Final[str] = "3.1.0"
"""The OpenAPI dialect the document declares.

3.1 rather than 3.0 because 3.1 *is* JSON Schema 2020-12 — the dialect Pydantic
emits — so the component bodies are carried across unchanged instead of being
down-converted, which is what makes them comparable to the committed bytes.
"""

COMPONENT_REF_TEMPLATE: Final[str] = "#/components/schemas/{model}"
"""Where a model reference points inside this document.

Handed straight to ``model_json_schema(ref_template=...)``, so the generator
never rewrites a reference by hand.
"""

DOCUMENT_TITLE: Final[str] = "Creek Adepthood /v1 application API"
"""``info.title``. Names the surface, never the deployment or the vault."""

DOCUMENT_DESCRIPTION: Final[str] = (
    "Authenticated HTTP/JSON access to Creek's Adepthood-facing capabilities. "
    f"Every response this application builds carries Vary: {CEILING_HEADER}, "
    f"{AUTHORIZATION_HEADER}, {CONTRACT_VERSION_HEADER} and "
    "Cache-Control: no-store — do not enable "
    "caching for /v1 on an intermediary. Every error is the ErrorEnvelope, and "
    "retryability is the static retry-policy.json table keyed on the error "
    "code alone."
)
"""``info.description``. Prose only; it states no fact about any vault.

Interpolated from the header constants rather than spelled out, so the sentence
a consumer reads and the header the server stamps cannot drift — the same
reason :func:`_parameters` publishes the parameter names from constants.

The caching half of it changed with #1129 and is a *description* change only:
no operation, parameter, schema or status moved, so the byte-pinned component
schemas under ``docs/contracts/adepthood-v1/schemas/`` are untouched and the
contract minor does not advance. It documents a response header, which OpenAPI
3.1 has no required place for on a document-wide basis, so prose is where it
goes until the per-response ``headers`` objects are worth generating.
"""

_DEFS_KEY: Final[str] = "$defs"
"""The key Pydantic hoists nested definitions under, and OpenAPI does not."""

_JSON_MEDIA_TYPE: Final[str] = "application/json"
"""The single media type ``/v1`` speaks, in both directions."""

_PATH_PARAMETER: Final[re.Pattern[str]] = re.compile(r"{(\w+)}")
"""Matches a ``{name}`` placeholder in a route template."""

_ERROR_ENVELOPE_NAME: Final[str] = "ErrorEnvelope"
"""The component every non-success response references.

"Non-success" rather than "non-``200``" since #1605: which statuses count as a
success is declared per route now, on
:attr:`~creek_mcp.api.routes.RouteSpec.success_responses`, so the rule is
"everything the route did not declare as a success" rather than "everything but
one literal".
"""

_UNIVERSAL_ERROR_CODES: Final[tuple[ErrorCode, ...]] = (
    ErrorCode.UNAUTHENTICATED,
    ErrorCode.NOT_FOUND,
    ErrorCode.INVALID_REQUEST,
    ErrorCode.INTERNAL_ERROR,
    ErrorCode.TEMPORARILY_UNAVAILABLE,
)
"""The refusals reachable on every route, whatever it does.

Authentication, the routing miss, the edge-level ceiling and body-size
refusals, the error boundary and the two shedding limits all sit *above* the
router, so each of these is reachable on every published path. ``404`` is on
the list for the same reason it renders for a method mismatch: routing answers
before any handler does.

:attr:`~creek_mcp.api.models.ErrorCode.UNAVAILABLE` is deliberately absent even
though it shares ``503`` with ``TEMPORARILY_UNAVAILABLE`` — one status may
carry one documented response, and the transient one is the one every route can
actually produce.
"""

_CAPABILITY_ERROR_CODES: Final[dict[Capability, tuple[ErrorCode, ...]]] = {
    Capability.UPLOAD: (ErrorCode.UNSUPPORTED_SOURCE,),
    Capability.REFLECTIONS: (ErrorCode.RATE_LIMITED, ErrorCode.REQUEST_KEY_REJECTED),
    Capability.LETTERS: (ErrorCode.RATE_LIMITED, ErrorCode.REQUEST_KEY_REJECTED),
    Capability.READING_RECOMMENDATIONS: (ErrorCode.RATE_LIMITED,),
    Capability.COMPLETION_CHECKS: (
        ErrorCode.RATE_LIMITED,
        ErrorCode.REQUEST_KEY_REJECTED,
    ),
}
"""Refusals only one capability can produce, keyed by that capability.

A table rather than an ``if spec.capability is Capability.UPLOAD`` in
:func:`_error_codes`, because the question "which refusals does this route
document" is data about the route, and the *next* capability-specific code
should be one line here rather than a second branch.

Two entries today, and the second one is the reason the table was worth
having. :attr:`~creek_mcp.api.models.ErrorCode.UNSUPPORTED_SOURCE` is emitted
by :func:`creek_mcp.httpapi.upload.upload_refusal_code` and nowhere else, so
documenting it on every route would advertise a ``415`` five endpoints cannot
return — and omitting it from the one that can leaves a generated client with
no branch for the refusal it will meet the first time somebody uploads a
``conversations.json``.
:attr:`~creek_mcp.api.models.ErrorCode.RATE_LIMITED` is the same shape at
contract 0.19 (#1894), and at 0.21 (#1903 step 6) it is the reason the table
earns its keep a second time: ``POST /v1/letters/{external_id}`` joins
``POST /v1/reflections`` in one line rather than a second branch. Both routes'
model calls are admitted against the **same** per-account cap — they resolve
the one ``generation`` stage through the same
``creek_mcp.server._bounded_generation_factory`` — so documenting it on one and
not the other published two different stories about one budget. It stays off
the remaining capabilities because they reach no model, and off
``POST /v1/classifications``, whose own model work is accepted as a ``202`` job
and so cannot refuse admission in the response that admits it.

:attr:`~creek_mcp.api.models.ErrorCode.REQUEST_KEY_REJECTED` (contract 0.28)
joins the same two rows, and ``completion-checks`` (0.66): the synchronous
routes that dial a vendor on the writer's request key. ``reading-recommendations``
never accepts a request key, and ``POST /v1/classifications`` reports a refused
key on its job (``failure_code``, 0.26) rather than in the ``202`` that
accepted it.
"""

_OPERATION_ERROR_CODES: Final[dict[str, tuple[ErrorCode, ...]]] = {
    OP_LINK: (ErrorCode.REQUEST_KEY_REJECTED,),
}
"""Refusals only one *operation* of a shared capability can produce.

``POST /v1/links`` joined the synchronous routes that dial a vendor on the
writer's key at contract 0.46 (#2154): its ``eddies`` and ``threads`` stages
answer ``424 request_key_rejected`` when the vendor refuses the key. The
``pipeline`` capability's other routes cannot — a classification reports a
refused key on its job — so the code is keyed on the operation, not the
capability.
"""

SECURITY_SCHEME_NAME: Final[str] = "bearerAuth"
"""The name the document gives the one credential ``/v1`` accepts (#1371).

A name rather than a literal at three call sites — the scheme itself, the
document-level requirement, and whatever eventually reads either back — because
a security requirement that names a scheme the components never define is
accepted by no validator and generated into by no client.
"""

BEARER_SCHEME_DESCRIPTION: Final[str] = (
    f"Consumer bearer token, presented as {AUTHORIZATION_HEADER}: Bearer <token>. "
    "Enforced above the router, so every published route refuses without it and "
    "there is no anonymous access to any of them."
)
"""What the scheme means to this server, in the consumer's vocabulary.

Interpolated from :data:`~creek_mcp.api.routes.AUTHORIZATION_HEADER` for the
same reason :data:`DOCUMENT_DESCRIPTION` interpolates the other two headers: the
sentence a consumer reads and the header the server authenticates on cannot be
allowed to drift. OpenAPI's ``type: http`` scheme has nowhere to *name* a
header — it means ``Authorization`` by RFC 7235 — so the prose is the only
place the two can be pinned together, and a test holds the pin.
"""

_SECURITY_SCHEMES: Final[dict[str, Any]] = {
    SECURITY_SCHEME_NAME: {
        "type": "http",
        "scheme": "bearer",
        "description": BEARER_SCHEME_DESCRIPTION,
    }
}
"""``components/securitySchemes``: the one way in.

Declared beside ``components/schemas`` and **not** inside it. The committed
schema files under ``docs/contracts/adepthood-v1/schemas/`` are byte-pinned by
``tests/test_v1_api_openapi.py`` and are what a consumer vendors; a security
scheme is a different namespace, so publishing one moves none of them and the
contract minor does not advance. It documents a requirement
:class:`~creek_mcp.httpapi.auth.BearerAuthMiddleware` has enforced since the
stack was built.
"""

_DOCUMENT_SECURITY: Final[list[dict[str, list[str]]]] = [{SECURITY_SCHEME_NAME: []}]
"""``security``: the requirement, declared once for the whole document.

Document-level rather than per-operation because it is true of every operation,
and five copies are five places for one to be dropped or to acquire an
``security: []`` opt-out. The empty scope list is what OpenAPI requires of an
``http`` scheme, which has no scopes.
"""

EXTERNAL_ID_PARAM: Final[str] = "external_id"
"""The journal route's path parameter.

Named so :data:`_PATH_PARAMETER_SCHEMAS` is keyed on a constant rather than on
a string that also appears in ``routes.py``'s path template.
"""

STATE_PARAM: Final[str] = "state"
"""The Drive-authorization path parameter (#1568).

The single-use value ``POST /v1/connectors/drive/authorizations`` issued. Named
here for the same reason :data:`EXTERNAL_ID_PARAM` is.
"""

JOB_ID_PARAM: Final[str] = "job_id"
"""The opaque UUID identifying one durable pipeline job (#1605)."""

PRAXIS_ID_PARAM: Final[str] = "praxis_id"
"""A ``04-Praxis`` page's frontmatter ``id`` (#2184).

Admitted by the same rule as ``{external_id}``
(:func:`creek_mcp.api.models.addressable_journal_id`), so it publishes the same
schema.
"""

EXTERNAL_ID_PATTERN: Final[str] = "^[^\u0000-\u001f\u007f/]+$"
"""What a published ``{external_id}`` may be made of (#1132).

Starlette's default path converter is ``[^/]+``, which admits a NUL byte, a
control character and an id of unbounded length straight through to the
handler. :func:`creek_mcp.httpapi.journal.admissible_external_id` already
refuses those, so an unconstrained declaration understates the contract — and a
consumer pins the schema bundle, so it pins the understatement.

Deliberately **looser** than the server rather than tighter. The server also
refuses a whitespace-only id, the replacement character, and every non-printable
character outside ASCII; none of those is expressible in an ECMA-262 pattern
without a lookahead or a Unicode-property escape that generators disagree
about. A published pattern that is tighter than the server is the worse error of
the two: it makes a generated client refuse, client-side, an id the vault
already holds, and the consumer's own sync silently stops addressing entries it
wrote. So this excludes exactly the two classes the issue named — the ASCII
control range including NUL, and ``DEL`` — plus ``/``, which the router's own
converter excludes and which therefore names no reachable path.

``..`` is admitted, because the server admits it:
:func:`creek_mcp.staged_names.safe_stem` digests the raw id rather than pathing
on it.
"""

_MIN_EXTERNAL_ID_CHARS: Final[int] = 1
"""An empty path segment does not match the route at all, let alone identify one."""

_STATE_PATTERN: Final[str] = "^[A-Za-z0-9_-]+$"
"""What a published ``{state}`` may be made of (#1568).

``secrets.token_urlsafe`` emits exactly the base64url alphabet, so this is the
server's own output shape rather than a guess at it. Published for the reason
:data:`EXTERNAL_ID_PATTERN` is: Starlette's default converter admits a NUL byte
and an unbounded length, and a consumer pins this bundle.
"""

_MIN_STATE_CHARS: Final[int] = 1
"""An empty path segment does not match the route at all."""

_MAX_STATE_CHARS: Final[int] = 128
"""Comfortably above what ``token_urlsafe(32)`` emits (43 characters).

A bound rather than the exact length, so raising
:data:`creek_mcp.tools.drive_grant.STATE_BYTES` does not silently publish a
pattern no state can match.
"""

_JOB_ID_PATTERN: Final[str] = (
    "^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
"""The canonical lowercase UUIDv4 shape emitted for every pipeline job."""

_PATH_PARAMETER_SCHEMAS: Final[dict[str, dict[str, Any]]] = {
    EXTERNAL_ID_PARAM: {
        "type": "string",
        "minLength": _MIN_EXTERNAL_ID_CHARS,
        "maxLength": MAX_EXTERNAL_ID_CHARS,
        "pattern": EXTERNAL_ID_PATTERN,
    },
    STATE_PARAM: {
        "type": "string",
        "minLength": _MIN_STATE_CHARS,
        "maxLength": _MAX_STATE_CHARS,
        "pattern": _STATE_PATTERN,
    },
    JOB_ID_PARAM: {
        "type": "string",
        "format": "uuid",
        "minLength": 36,
        "maxLength": 36,
        "pattern": _JOB_ID_PATTERN,
    },
    PRAXIS_ID_PARAM: {
        "type": "string",
        "minLength": _MIN_EXTERNAL_ID_CHARS,
        "maxLength": MAX_EXTERNAL_ID_CHARS,
        "pattern": EXTERNAL_ID_PATTERN,
    },
}
"""The published schema for each path parameter, keyed by parameter name.

A table rather than one shape applied to every ``{...}`` placeholder, for the
same reason :data:`_CAPABILITY_ERROR_CODES` is a table: the constraint is a fact
about *that* parameter, and silently reusing ``external_id``'s bound for the
next one would publish a lie about it. :func:`_path_parameter` indexes this
directly, so a parameter added to a route template without an entry here fails
the document build rather than being published unconstrained — the same
fail-loud posture :meth:`~creek_mcp.api.routes.RouteSpec.__post_init__` takes
for a body cap on a templated path.
"""

_PATH_PARAMETER_DESCRIPTIONS: Final[dict[str, str]] = {
    EXTERNAL_ID_PARAM: "Consumer-side identifier for this entry.",
    STATE_PARAM: "The single-use value the authorization was issued under.",
    JOB_ID_PARAM: "Opaque server-generated pipeline job identifier.",
    PRAXIS_ID_PARAM: "A praxis page's id, as GET /v1/praxis lists it.",
}
"""What each path parameter *means*, keyed by parameter name.

A table for the reason :data:`_PATH_PARAMETER_SCHEMAS` is one. Until #1568
there was one path parameter and the description was a literal in
:func:`_path_parameter`; a second parameter inheriting "consumer-side
identifier for this entry" would have published a plain untruth about a
server-minted nonce.
"""

_HEALTH_RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"status": {"const": "ok", "type": "string"}},
    "required": ["status"],
}
"""The liveness body, inline because it is not part of the published contract.

``GET /v1/health`` answers one constant object derived from nothing, so it has
no wire model and no fixture. Documenting it inline says exactly that, where a
registered model would imply a shape a consumer should code against.
"""


def _component_ref(model_name: str) -> dict[str, str]:
    """Return a ``$ref`` pointing at the named component.

    Args:
        model_name: The component's name.

    Returns:
        The one-key reference object.
    """
    return {"$ref": COMPONENT_REF_TEMPLATE.format(model=model_name)}


def _components() -> dict[str, Any]:
    """Return every ``components/schemas`` entry: the models plus their ``$defs``.

    Returns:
        Each registered model's schema with its own ``$defs`` stripped, plus
        every definition hoisted out of those ``$defs`` as a sibling. A name
        that appears in both is the same body either way, because both come
        from the same Pydantic model.
    """
    hoisted: dict[str, Any] = {}
    models: dict[str, Any] = {}
    for name, model in CONTRACT_MODELS.items():
        schema = model.model_json_schema(ref_template=COMPONENT_REF_TEMPLATE)
        hoisted.update(schema.get(_DEFS_KEY, {}))
        models[name] = {key: value for key, value in schema.items() if key != _DEFS_KEY}
    return hoisted | models


def _is_unbuilt(spec: RouteSpec) -> bool:
    """Return whether *spec* names a published-but-unimplemented capability.

    Args:
        spec: The route under consideration.

    Returns:
        ``True`` when the route answers ``501`` today.
    """
    if spec.capability is None:
        return False
    return spec.capability not in IMPLEMENTED_CAPABILITIES


def _error_codes(spec: RouteSpec) -> tuple[ErrorCode, ...]:
    """Return the error codes *spec* can produce, ordered by HTTP status.

    Args:
        spec: The route under consideration.

    Returns:
        The universal refusals, plus ``409``/``403`` for the routes that
        negotiate a contract minor and resolve vault objects, plus whatever
        :data:`_CAPABILITY_ERROR_CODES` reserves for this route's capability,
        plus ``501`` for the routes that are published but not yet built.
        Ordered by status so the document is byte-stable across runs.
    """
    codes = list(_UNIVERSAL_ERROR_CODES)
    if spec.requires_contract_version:
        codes += [ErrorCode.INCOMPATIBLE_VERSION, ErrorCode.PRIVACY_REFUSED]
    if spec.capability is not None:
        codes += _CAPABILITY_ERROR_CODES.get(spec.capability, ())
    codes += _OPERATION_ERROR_CODES.get(spec.operation_id, ())
    if _is_unbuilt(spec):
        codes.append(ErrorCode.UNSUPPORTED_CAPABILITY)
    return tuple(sorted(codes, key=lambda code: ERROR_STATUS[code]))


def _json_content(schema: dict[str, Any]) -> dict[str, Any]:
    """Wrap *schema* in the one media type ``/v1`` speaks.

    Args:
        schema: A schema object or reference.

    Returns:
        The ``content`` mapping for a request or response body.
    """
    return {_JSON_MEDIA_TYPE: {"schema": schema}}


def _success_response(spec: RouteSpec, model: type[BaseModel] | None) -> dict[str, Any]:
    """Return one success response object for *spec*.

    Args:
        spec: The route under consideration.
        model: The wire model governing this success status' body, or ``None``
            when the body is outside the published contract. Passed rather
            than read off ``spec.response_model`` because a route may document
            more than one success status, each with its own body — the reason
            :attr:`~creek_mcp.api.routes.RouteSpec.success_responses` is a
            status-to-model mapping rather than a tuple of statuses.

    Returns:
        A reference to the named response model, or the inline liveness shape
        for the one route that has none.
    """
    schema: dict[str, Any] = (
        _HEALTH_RESPONSE_SCHEMA if model is None else _component_ref(model.__name__)
    )
    return {"description": spec.summary, "content": _json_content(schema)}


_RESPONSE_HEADERS: Final[dict[ErrorCode, dict[str, Any]]] = {
    ErrorCode.RATE_LIMITED: {
        RETRY_AFTER_HEADER: {
            "description": (
                "Advisory wait before retrying, as integer delta-seconds "
                f"(RFC 9110 §10.2.3). Always the constant {RETRY_AFTER_SECONDS}: "
                "a value derived from this vault's own recent model calls would "
                "answer 'how much of your allowance is spent?' to anyone willing "
                "to probe. Deliberately outside retry-policy.json, which says "
                "whether to retry and is contract; this says when and is a hint."
            ),
            "schema": {"type": "integer", "format": "int32", "example": 60},
        }
    },
    ErrorCode.TEMPORARILY_UNAVAILABLE: {
        RETRY_AFTER_HEADER: {
            "description": (
                "Advisory wait before retrying, as integer delta-seconds "
                "(RFC 9110 §10.2.3). Sent to callers declaring contract "
                f"{RETRY_AFTER_ON_TEMPORARILY_UNAVAILABLE_SINCE_MINOR} or later, "
                f"and always the constant {TRANSIENT_RETRY_AFTER_SECONDS}: the "
                "commonest cause is the vault's content-mutation lock, held for "
                "the whole of a classify or link pass, and a wait derived from "
                "that pass's progress would tell a prober how much work the "
                "vault holds. Deliberately outside retry-policy.json, which "
                "says whether to retry and is contract; this says when and is "
                "a hint."
            ),
            "schema": {"type": "integer", "format": "int32", "example": 30},
        }
    },
}
"""Response headers a refusal carries, keyed by the code that carries them.

A table for the same reason :data:`_CAPABILITY_ERROR_CODES` is one: "which
headers does this refusal send" is data about the refusal. The table earns
itself — a consumer cannot write a backoff against a header the
document does not declare, and a cross-repo consumer is exactly who reads this
document instead of the source. The values are interpolated from
:data:`~creek_mcp.httpapi.errors.RETRY_AFTER_SECONDS` and
:data:`~creek_mcp.httpapi.errors.TRANSIENT_RETRY_AFTER_SECONDS` rather than
restated, so the published numbers cannot drift from the ones the server sends.
The second entry (#2121) lands on every route, because
``temporarily_unavailable`` is one of :data:`_UNIVERSAL_ERROR_CODES`: the
shedding and deadline layers sit above the router.

``401``'s ``WWW-Authenticate`` is deliberately absent: it is obligatory for that
status and carries no server-specific value a client reads.
"""


def _error_response(code: ErrorCode) -> dict[str, Any]:
    """Return the response object for one wire error code.

    Args:
        code: The error code being documented.

    Returns:
        The published constant message, a reference to the single error
        envelope, and any headers this refusal sends. Never an inline schema —
        a second error shape is where a field that echoes request or vault
        material eventually appears.
    """
    response: dict[str, Any] = {
        "description": ERROR_MESSAGES[code],
        "content": _json_content(_component_ref(_ERROR_ENVELOPE_NAME)),
    }
    headers = _RESPONSE_HEADERS.get(code)
    if headers is not None:
        response["headers"] = headers
    return response


def _responses(spec: RouteSpec) -> dict[str, Any]:
    """Return every documented response for *spec*, keyed by status string.

    Args:
        spec: The route under consideration.

    Returns:
        Every success the route declares, in declaration order, plus one entry
        per reachable refusal.
    """
    responses: dict[str, Any] = {
        str(status): _success_response(spec, model)
        for status, model in spec.published_success_responses
    }
    for code in _error_codes(spec):
        responses[str(ERROR_STATUS[code])] = _error_response(code)
    return responses


def _header_parameter(name: str, *, required: bool, description: str) -> dict[str, Any]:
    """Return one header parameter declaration.

    Args:
        name: The header name, exactly as it travels on the wire.
        required: Whether the route refuses a request that omits it.
        description: What the header means to this server.

    Returns:
        The OpenAPI parameter object.
    """
    return {
        "name": name,
        "in": "header",
        "required": required,
        "description": description,
        "schema": {"type": "string"},
    }


def _path_parameter(name: str) -> dict[str, Any]:
    """Return the declaration for one ``{name}`` path parameter.

    Args:
        name: The placeholder's name, as it appears in the route template.

    Returns:
        The OpenAPI parameter object, carrying the bound
        :data:`_PATH_PARAMETER_SCHEMAS` publishes for this parameter.

    Raises:
        KeyError: When the table has no entry for *name*. Deliberate: an
            unlisted parameter would otherwise be published as an unbounded
            string, which is the understatement #1132 was filed to end, and a
            build failure is the version of that a reviewer sees.
    """
    return {
        "name": name,
        "in": "path",
        "required": True,
        "description": _PATH_PARAMETER_DESCRIPTIONS[name],
        "schema": _PATH_PARAMETER_SCHEMAS[name],
    }


def _parameters(spec: RouteSpec) -> list[dict[str, Any]]:
    """Return every parameter *spec* declares.

    A required header that is not in the document is a ``409`` the consumer
    cannot see coming from the contract alone, so the version header is
    published exactly on the routes that refuse without it.

    Args:
        spec: The route under consideration.

    Returns:
        Path parameters first, then query parameters, then the ``/v1``
        headers (version and on-behalf-of where a minor is required, then the
        ceiling), then the two request-key headers on a route that accepts one.
    """
    parameters: list[dict[str, Any]] = [
        _path_parameter(name) for name in _PATH_PARAMETER.findall(spec.path)
    ]
    parameters.extend(_query_parameters(spec))
    if spec.requires_contract_version:
        parameters.extend(
            (
                _header_parameter(
                    CONTRACT_VERSION_HEADER,
                    required=True,
                    description="Contract major.minor; matched by strict membership.",
                ),
                _header_parameter(
                    ON_BEHALF_OF_HEADER,
                    required=False,
                    description=(
                        "Opaque session id the caller acts for, from 0.53; "
                        "^[A-Za-z0-9_-]{1,128}$, recorded on the access log, "
                        "never interpreted."
                    ),
                ),
            )
        )
    parameters.append(
        _header_parameter(
            CEILING_HEADER,
            required=False,
            description="Declared tier ceiling; absent reads as 'open'.",
        )
    )
    if spec.accepts_request_key:
        parameters.extend(_request_key_parameters())
    return parameters


_SCHEMA_ANNOTATION_KEYS: Final[frozenset[str]] = frozenset({"title", "description"})
"""Field-schema keys that belong on the parameter object, not in its schema."""

_NULL_SCHEMA: Final[dict[str, str]] = {"type": "null"}
"""The ``anyOf`` member Pydantic emits for an optional field's ``None``."""


def _query_parameter_schema(field_schema: dict[str, Any]) -> dict[str, Any]:
    """Return the published schema of one query parameter.

    A query parameter is either present with a value or absent, never
    ``null``, so the ``{"type": "null"}`` member Pydantic emits for an optional
    field is dropped along with its ``null`` default. The title and
    description move to the parameter object itself.

    Args:
        field_schema: One property of the query model's JSON Schema.

    Returns:
        The schema the parameter is published with.
    """
    schema = {
        key: value
        for key, value in field_schema.items()
        if key not in _SCHEMA_ANNOTATION_KEYS
        and not (key == "default" and value is None)
    }
    members = schema.pop("anyOf", None)
    if members is None:
        return schema
    (present,) = (member for member in members if member != _NULL_SCHEMA)
    return {**present, **schema}


def _query_parameters(spec: RouteSpec) -> list[dict[str, Any]]:
    """Return one ``in: query`` parameter per field of *spec*'s query model.

    Derived from the model the handler validates with, so the document cannot
    publish a bound the server does not enforce (#1968).

    Args:
        spec: The route under consideration.

    Returns:
        The query parameters, in field order; none for a route without a
        query model.
    """
    if spec.query_model is None:
        return []
    model_schema = spec.query_model.model_json_schema()
    required = set(model_schema.get("required", ()))
    return [
        {
            "name": name,
            "in": "query",
            "required": name in required,
            "description": field_schema["description"],
            "schema": _query_parameter_schema(field_schema),
        }
        for name, field_schema in model_schema["properties"].items()
    ]


def _request_key_parameters() -> list[dict[str, Any]]:
    """Return the two optional request-scoped key headers (ADR-0015).

    Returns:
        The provider and key header declarations, in that order.
    """
    return [
        _header_parameter(
            PROVIDER_HEADER,
            required=False,
            description=(
                "Vendor of a writer's own key: 'anthropic' or 'openai'. Sent "
                f"only with {PROVIDER_KEY_HEADER}."
            ),
        ),
        _header_parameter(
            PROVIDER_KEY_HEADER,
            required=False,
            description=(
                "A writer's own provider key, used on a managed vault for this "
                "request's open and personal model calls only. Never stored, "
                "logged or echoed; intimate content never reaches the vendor."
            ),
        ),
    ]


def _operation(spec: RouteSpec) -> dict[str, Any]:
    """Return the OpenAPI operation object for *spec*.

    Args:
        spec: The route under consideration.

    Returns:
        The operation, including its request body when the route takes one.
    """
    operation: dict[str, Any] = {
        "operationId": spec.operation_id,
        "summary": spec.summary,
        "parameters": _parameters(spec),
        "responses": _responses(spec),
    }
    if spec.request_model is not None:
        operation["requestBody"] = {
            "required": True,
            "content": _json_content(_component_ref(spec.request_model.__name__)),
        }
    return operation


def _paths() -> dict[str, Any]:
    """Return the document's ``paths`` mapping.

    Returns:
        One path item per route template, each carrying the operations
        :data:`~creek_mcp.api.routes.ROUTES` declares for it.
    """
    paths: dict[str, Any] = {}
    for spec in ROUTES:
        paths.setdefault(spec.path, {})[spec.method.lower()] = _operation(spec)
    return paths


def build_openapi() -> dict[str, Any]:
    """Return the whole ``/v1`` OpenAPI document.

    Generated on demand and never committed: its agreement with the published
    fixture bundle is pinned by tests that read the committed schemas off disk,
    rather than by a second stored artifact that could drift from the first.

    Returns:
        The document, whose ``info.version`` is the runtime
        :data:`creek_mcp.contract.CONTRACT_VERSION` rather than a restated
        literal, so it cannot mis-negotiate against the server that serves it.
    """
    return {
        "openapi": OPENAPI_VERSION,
        "info": {
            "title": DOCUMENT_TITLE,
            "version": CONTRACT_VERSION,
            "description": DOCUMENT_DESCRIPTION,
        },
        "security": _DOCUMENT_SECURITY,
        "paths": _paths(),
        "components": {
            "schemas": _components(),
            "securitySchemes": _SECURITY_SCHEMES,
        },
    }
