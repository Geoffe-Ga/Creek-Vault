"""The published ``/v1`` route table, declared as data (#1074).

This module is the single declaration of what ``/v1`` exposes. Three consumers
read it — the OpenAPI generator (:mod:`creek_mcp.api.openapi`), the Starlette
adapter (:mod:`creek_mcp.httpapi.app`) and the capability handshake
(:mod:`creek_mcp.httpapi.capabilities`) — so none of them can advertise an
endpoint another does not serve.

**Why data rather than decorators.** A ``@app.route``-defined table can only be
discovered by importing the framework, and a document generated from a
framework's introspection is a function of that framework's version rather than
of our own models (ADR, "HTTP framework", reason 2). Keeping the table here, in
the framework-free half of the surface beside :mod:`creek_mcp.api.models`, is
what lets the published OpenAPI document outlive whatever serves it.

**Exposed versus implemented.** :data:`ROUTES` says which endpoints exist;
:data:`IMPLEMENTED_CAPABILITIES` says which of them actually answer. #1075—#1077
moved the last three capabilities from the first set into the second, and #1524
(``upload``), #1527 (``drive-connector``) and #1570 (``pipeline``) all arrived
already built, so the two still coincide. The distinction is
not obsolete: while a capability was unbuilt it was wired to an honest ``501``
rather than to a fabricated ``200``, because a stub that looks like success is
one a consumer integrates against and only discovers in production. An eighth
capability published before its handler exists gets exactly that treatment,
from the same constant, with no code change.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from creek_mcp.api.completion_checks import (
    CompletionCheckRequest,
    CompletionCheckResponse,
)
from creek_mcp.api.models import (
    MAX_BUNDLE_MEMBERS,
    MAX_BUNDLE_PATH_CHARS,
    MAX_EXTERNAL_ID_CHARS,
    PIPELINE_STATUS_SINCE_MINOR,
    AccessLogQuery,
    AccessLogResponse,
    AgentActivityQuery,
    AgentActivityResponse,
    CapabilitiesResponse,
    Capability,
    ClassificationRequest,
    DriveAuthorizationExchangeRequest,
    DriveAuthorizationRequest,
    DriveAuthorizationResponse,
    DriveConnectorStatusResponse,
    DriveDisconnectResponse,
    DriveSyncResponse,
    ExportQuery,
    ExportResponse,
    JobAcceptedResponse,
    JobStatusResponse,
    JournalUpsertRequest,
    JournalUpsertResponse,
    JournalWithdrawQuery,
    JournalWithdrawResponse,
    LetterRequest,
    LetterResponse,
    LinkRequest,
    LinkResponse,
    PipelineStatusQuery,
    PipelineStatusResponse,
    PraxisListResponse,
    PraxisPageResponse,
    ReflectionRequest,
    ReflectionResponse,
    StandInResetRequest,
    StandInResetResponse,
    UploadAcceptedResponse,
    UploadBundleRequest,
    UploadBundleResponse,
    UploadRequest,
    UploadResponse,
    VoiceDraftDeleteResponse,
    VoiceDraftReadResponse,
    VoiceDraftUpsertRequest,
    VoiceDraftUpsertResponse,
    WheelResponse,
)
from creek_mcp.api.reading_recommendations import (
    ReadingRecommendationRequest,
    ReadingRecommendationResponse,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pydantic import BaseModel

CONTRACT_VERSION_HEADER: Final[str] = "X-Creek-Contract-Version"
"""Header carrying the client's ``major.minor`` contract version.

Declared here rather than in the adapter because it is published contract: the
OpenAPI generator documents it as a required parameter and the adapter refuses
without it, and those two must name the same header.
"""

CEILING_HEADER: Final[str] = "X-Creek-Tier-Ceiling"
"""Header carrying the caller's declared tier ceiling.

Also one of the two standing ``Vary`` tokens, so an intermediary cache can never
serve one caller's ceiling-filtered response to another. The other is
:data:`AUTHORIZATION_HEADER`.
"""

AUTHORIZATION_HEADER: Final[str] = "Authorization"
"""The header a consumer presents its bearer token in.

Declared in this framework-free module, rather than beside the middleware that
reads it, because two modules now have to agree on the string and one of them
cannot import the other. :mod:`creek_mcp.httpapi.auth` *reads* this header to
authenticate; :mod:`creek_mcp.httpapi.errors` *names* it in every response's
``Vary`` so a cache keys on the credential (#1129). Those two must be the same
header or the ``Vary`` declares a dependency on something no request carries —
and ``auth`` already imports ``errors``, so the constant cannot live there
without a cycle.

Unlike its two neighbours it is **not** published in the OpenAPI document: that
document declares no ``securitySchemes`` and no bearer requirement at all,
despite every route sitting behind the gate. That gap is tracked separately; it
is a reason this constant will gain a third reader, not a reason to file it
somewhere else.
"""

PROVIDER_HEADER: Final[str] = "X-Creek-Provider"
"""Header naming the vendor of a writer's request-scoped key (ADR-0015, #1873).

``anthropic`` or ``openai``. Sent only together with
:data:`PROVIDER_KEY_HEADER`; either one alone is ``invalid_request``.
"""

PROVIDER_KEY_HEADER: Final[str] = "X-Creek-Provider-Key"
"""Header carrying a writer's own provider key, for one request (ADR-0015).

A header and never a body field, so the key cannot appear in body logging, in
a request-model validation error, or in anything derived from the parsed body.
It is honoured only on a managed vault and only by the routes that declare
:attr:`RouteSpec.accepts_request_key`; the vault uses it for that request's
OPEN and PERSONAL model calls and keeps it nowhere.
"""

ON_BEHALF_OF_HEADER: Final[str] = "X-Creek-On-Behalf-Of"
"""Header carrying the opaque session id a ``/v1`` caller acts for (#2210).

Optional, from contract 0.53, on every route that declares a minor. Validated
against :data:`~creek_mcp.api.models.ON_BEHALF_OF_PATTERN` before dispatch and
recorded verbatim on the request's access-log rows; the vault never interprets
it, so it authorises nothing and names nobody the vault can resolve.
"""

OP_CAPABILITIES: Final[str] = "getCapabilities"
"""``operation_id`` of ``GET /v1/capabilities``."""

OP_JOURNAL_UPSERT: Final[str] = "upsertJournalEntry"
"""``operation_id`` of ``PUT /v1/journal-entries/{external_id}``."""

OP_JOURNAL_WITHDRAW: Final[str] = "withdrawJournalEntry"
"""``operation_id`` of ``DELETE /v1/journal-entries/{external_id}``."""

OP_REFLECTIONS: Final[str] = "createReflection"
"""``operation_id`` of ``POST /v1/reflections``."""

OP_WHEEL: Final[str] = "getWheel"
"""``operation_id`` of ``GET /v1/wheel``."""

OP_UPLOAD: Final[str] = "uploadDocument"
"""``operation_id`` of ``POST /v1/uploads``."""

OP_VOICE_DRAFT_UPSERT: Final[str] = "upsertVoiceDraft"
"""``operation_id`` of ``PUT /v1/voice-drafts/{external_id}``."""

OP_VOICE_DRAFT_READ: Final[str] = "getVoiceDraft"
"""``operation_id`` of ``GET /v1/voice-drafts/{external_id}``."""

OP_VOICE_DRAFT_DELETE: Final[str] = "deleteVoiceDraft"
"""``operation_id`` of ``DELETE /v1/voice-drafts/{external_id}``."""

OP_LETTERS: Final[str] = "writeLetter"
"""``operation_id`` of ``POST /v1/letters/{external_id}``."""

OP_COMPLETION_CHECKS: Final[str] = "checkCompletions"
"""``operation_id`` of ``POST /v1/completion-checks``."""

OP_READING_RECOMMENDATIONS: Final[str] = "recommendReading"
"""``operation_id`` of ``POST /v1/reading-recommendations``."""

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

OP_JOB_STATUS: Final[str] = "getPipelineJob"
"""``operation_id`` of ``GET /v1/jobs/{job_id}``."""

OP_PIPELINE_STATUS: Final[str] = "getPipelineStatus"
"""``operation_id`` of ``GET /v1/pipeline/status``."""

OP_AGENT_ACTIVITY: Final[str] = "getAgentActivity"
"""``operation_id`` of ``GET /v1/agent-activity``."""

OP_EXPORT: Final[str] = "exportVault"
"""``operation_id`` of ``GET /v1/export``."""

OP_VOICE_PROFILES: Final[str] = "createVoiceProfiles"
"""``operation_id`` of ``POST /v1/voice-profiles``."""

OP_PRAXIS_LIST: Final[str] = "listPraxis"
"""``operation_id`` of ``GET /v1/praxis``."""

OP_PRAXIS_READ: Final[str] = "getPraxis"
"""``operation_id`` of ``GET /v1/praxis/{praxis_id}``."""

OP_STAND_IN_RESET: Final[str] = "resetStandIns"
"""``operation_id`` of ``POST /v1/stand-ins/reset``."""

OP_ACCESS_LOG: Final[str] = "getAccessLog"
"""``operation_id`` of ``GET /v1/access-log``."""

OP_UPLOAD_BUNDLE: Final[str] = "uploadBundle"
"""``operation_id`` of ``POST /v1/upload-bundles``."""

OP_HEALTH: Final[str] = "getHealth"
"""``operation_id`` of ``GET /v1/health``.

The operation ids are named constants rather than bare literals in the table below
because the adapter's handler map is keyed on them: a client generator's method
name and a server's dispatch key have to be the same string, and two spellings
of it are one rename away from a route mounted to nothing.
"""

_UPLOAD_DECODED_CAP_BYTES: Final[int] = 10 * 1024 * 1024
"""The decoded-document cap this route is sized to carry: 10 MiB.

Equal to :data:`creek_mcp.tools.upload.MAX_UPLOAD_BYTES`, which is the limit
that actually enforces it, and restated here rather than imported: this module
is the framework-free half of the published surface and importing the tool
would drag the whole ingest stack — ``creek.ingest``, the ledger, the
ingestor registry — into the import graph of the OpenAPI generator. The two are
pinned equal by a test, which is the cheaper end of that trade.
"""

_BASE64_NUMERATOR: Final[int] = 4
"""Base64 emits four characters per three input bytes."""

_BASE64_DENOMINATOR: Final[int] = 3
"""…and three input bytes are what those four characters encode."""

_UPLOAD_ENVELOPE_SLACK_BYTES: Final[int] = 64 * 1024
"""Headroom for the JSON around the payload: keys, quoting, id, tier, filename.

64 KiB is far more than the other four fields can occupy — ``external_id`` and
``filename`` are bounded at 512 and 255 characters — and the surplus is
deliberate: a cap that is *tight* against the encoding turns a legal 10 MiB
document into a ``422`` for reasons the caller cannot see, which is a worse
failure than a slightly generous buffer ceiling.
"""

UPLOAD_MAX_BODY_BYTES: Final[int] = (
    _BASE64_NUMERATOR
    * ((_UPLOAD_DECODED_CAP_BYTES + _BASE64_DENOMINATOR - 1) // _BASE64_DENOMINATOR)
    + _UPLOAD_ENVELOPE_SLACK_BYTES
)
"""The request-body cap ``POST /v1/uploads`` is served under.

**Why this route has its own cap at all.** The process-wide default is
:data:`creek_mcp.httpapi.middleware.limits.DEFAULT_MAX_BODY_BYTES` — one
mebibyte, which is comfortable for a journal entry and would silently cap
uploads at roughly 750 KiB of document, refusing an ordinary PDF as a malformed
request. Raising the *global* cap instead would have been the smaller diff and
the worse change: every route would then be allowed to make the server buffer
thirteen megabytes, and with
:data:`~creek_mcp.httpapi.middleware.limits.DEFAULT_MAX_CONCURRENCY` in flight
that is a memory commitment nothing on the reflection or journal path has any
use for.

Derived, never typed as a number: base64 of *N* bytes is exactly
``4 * ceil(N / 3)`` characters, so this is the encoding of the tool's own
decoded cap plus envelope slack. A literal here would drift the day either the
document cap or the encoding assumption moved.
"""


_BUNDLE_MEMBER_JSON_SLACK_BYTES: Final[int] = 128
"""Keys, quotes, braces and the comma around one declared member's two strings."""

_BUNDLE_MEMBER_ENVELOPE_BYTES: Final[int] = (
    MAX_BUNDLE_PATH_CHARS + MAX_EXTERNAL_ID_CHARS + _BUNDLE_MEMBER_JSON_SLACK_BYTES
)
"""The most one declared bundle member can add to the body.

Its longest ``path`` and ``external_id`` plus the keys, quotes, braces and
comma around them, with room to spare; JSON escaping can only lengthen the two
strings by what the per-member slack covers for ordinary names.
"""

UPLOAD_BUNDLE_MAX_BODY_BYTES: Final[int] = (
    UPLOAD_MAX_BODY_BYTES + MAX_BUNDLE_MEMBERS * _BUNDLE_MEMBER_ENVELOPE_BYTES
)
"""The request-body cap ``POST /v1/upload-bundles`` is served under (#2309).

One upload's cap — the base64 of the 10 MiB decoded payload plus its envelope
— and room for :data:`~creek_mcp.api.models.MAX_BUNDLE_MEMBERS` declared
members. Derived, never typed, for the reason :data:`UPLOAD_MAX_BODY_BYTES` is.
"""


_PATH_TEMPLATE_MARKER: Final[str] = "{"
"""What makes a path a template rather than a literal one caller can be matched on."""


_DEFAULT_SUCCESS_STATUS: Final[int] = 200
"""What a route documents as its success when it declares nothing else.

Every route on the table takes this today. It lives here rather than in the
OpenAPI generator (where it was ``_SUCCESS_STATUS`` until #1605) because
"which statuses does this endpoint answer on success" is a property of the
endpoint, in the same table the document, the handler map and the handshake are
all read from — the reason ``max_body_bytes`` is declared here too.
"""


PUBLISHABLE_SUCCESS_STATUSES: Final[frozenset[int]] = frozenset({200, 202})
"""The only statuses a route may declare as a *success*.

Deliberately not "anything that is not an error". The set is closed for two
reasons, and the second is the load-bearing one:

* The contract publishes a closed status set, and a client maps anything
  outside it to "unreachable". A ``201`` or a ``204`` invented on one route
  would be a status no consumer has handling for.
* A success status is *exempt* from the one-error-shape rule
  (``test_every_non_success_response_is_the_error_envelope``). Were a refusal
  status declarable as a success, a route could publish a bespoke body on a
  ``404`` — and a second error shape is where a field echoing request or vault
  material eventually appears.

``202`` is admitted ahead of its first user (#1605's job surface) so that the
guard, the generator and every derivation of the published set land and are
verified in one reviewable change, while the generated document is provably
unmoved.
"""


@dataclass(frozen=True, slots=True)
class RouteSpec:
    """One published endpoint, in the vocabulary every consumer of the table needs.

    Frozen and slotted on purpose. Frozen, so no import-time side effect
    anywhere in the process can rewrite the route table after the OpenAPI
    document and the handshake have been generated from it. Slotted, so a typo'd
    attribute (``requires_contract_versio``) cannot be attached while the gate
    goes on reading the real field as unchanged.

    Attributes:
        path: The route *template*, with ``{...}`` placeholders. This — never a
            concrete path — is what may reach an access log.
        method: The single HTTP method this spec serves.
        operation_id: The stable name client generators key their method names
            on. Unique across the table.
        capability: The :class:`~creek_mcp.api.models.Capability` this route
            serves, or ``None`` for infrastructure endpoints that are not a
            published capability at all.
        request_model: The wire model governing the request body, or ``None``
            when the route takes no body.
        response_model: The wire model governing the ``200`` body, or ``None``
            when the route's success shape is not part of the published
            contract.
        requires_contract_version: Whether the route refuses a request that
            does not declare a served contract minor.
        summary: One line of prose for the published document. Never empty — a
            blank summary publishes a blank cell.
        returns_content: Whether an admitted answer may carry the owner's
            writing or prose derived from it (#2210). Required, with no
            default, so a route cannot be added without saying: it is what
            each row of the access log reports for a ``/v1`` request.
        max_body_bytes: A request-body cap for this route alone, or ``None`` to
            be governed by the process-wide default. Declared on the route
            rather than passed to the middleware so that "how big may this
            endpoint's body be" is a published property of the endpoint, in the
            same table the OpenAPI document and the handler map are read from.
        success_responses: The success statuses this route documents, each
            paired with the wire model governing that status' body (``None``
            for a body outside the published contract), or ``None`` to document
            the single default of :data:`_DEFAULT_SUCCESS_STATUS` carrying
            :attr:`response_model`. Read through
            :attr:`published_success_responses`, never directly. A *mapping*
            rather than a tuple of statuses because the generator derives each
            response's schema from a model: a route answering two success
            statuses answers with two different bodies, and a bare tuple of
            ints would carry the statuses without them.
        accepts_request_key: Whether the route honours a writer's
            request-scoped provider key (:data:`PROVIDER_HEADER` and
            :data:`PROVIDER_KEY_HEADER`, ADR-0015). Only the routes that call a
            model do; a route that makes no model call has nothing to spend a
            key on and does not publish the headers.
        query_model: The wire model governing the query string, or ``None``
            when the route takes no query parameters (#1968). One model
            rather than a list of parameters so the bounds the published
            document states and the bounds the handler validates are one
            declaration; the OpenAPI generator publishes one ``in: query``
            parameter per field.
        since_minor: The first contract minor that serves this route, or
            ``None`` when it is served from its capability's own minor
            (#2124). Set when a route joins a capability published earlier:
            the capability gate alone would serve it to a caller whose
            vendored contract never documented it.
    """

    path: str
    method: str
    operation_id: str
    capability: Capability | None
    request_model: type[BaseModel] | None
    response_model: type[BaseModel] | None
    requires_contract_version: bool
    summary: str
    returns_content: bool
    max_body_bytes: int | None = None
    success_responses: tuple[tuple[int, type[BaseModel] | None], ...] | None = None
    accepts_request_key: bool = False
    query_model: type[BaseModel] | None = None
    since_minor: str | None = None

    @property
    def published_success_responses(
        self,
    ) -> tuple[tuple[int, type[BaseModel] | None], ...]:
        """Return the success statuses and bodies this route publishes.

        Resolves the ``None`` default rather than making every consumer of the
        table repeat the same two-line fallback — which is how three consumers
        end up disagreeing about what a route with no declaration means.

        Returns:
            One ``(status, model)`` pair per documented success, in the order
            the document publishes them.
        """
        if self.success_responses is None:
            return ((_DEFAULT_SUCCESS_STATUS, self.response_model),)
        return self.success_responses

    def __post_init__(self) -> None:
        """Refuse a per-route body cap on a templated path.

        The body-size middleware runs *above* the router — it has to, or an
        unauthenticated caller could make the server buffer a large body before
        anything decided whether the path even exists — so it can only match a
        route by its literal ``scope["path"]``. A cap declared on
        ``/v1/things/{id}`` would therefore never be found and the route would
        quietly run under the global default, which is the failure mode where a
        limit *looks* configured and is not. Raised at import so it is a build
        failure rather than a surprise in production.

        Raises:
            ValueError: When a templated path declares its own cap.
        """
        if self.max_body_bytes is not None and _PATH_TEMPLATE_MARKER in self.path:
            msg = (
                f"{self.operation_id}: a per-route body cap cannot be matched on "
                f"a templated path ({self.path})"
            )
            raise ValueError(msg)
        self._refuse_an_unpublishable_success_declaration()

    def _refuse_an_unpublishable_success_declaration(self) -> None:
        """Refuse a ``success_responses`` the document could not honestly carry.

        Raised at import for the reason the body-cap guard above is: a route
        table is read once, at start-up, by three consumers, so a declaration
        none of them could honour must be a build failure rather than a
        document that quietly disagrees with the table it came from.

        Raises:
            ValueError: When the declaration is empty, repeats a status, or
                names a status outside :data:`PUBLISHABLE_SUCCESS_STATUSES`.
        """
        if self.success_responses is None:
            return
        if not self.success_responses:
            msg = (
                f"{self.operation_id}: a route must document at least one "
                f"success response"
            )
            raise ValueError(msg)
        seen: set[int] = set()
        for status, _model in self.success_responses:
            if status not in PUBLISHABLE_SUCCESS_STATUSES:
                msg = (
                    f"{self.operation_id}: {status} is not a publishable success "
                    f"status ({sorted(PUBLISHABLE_SUCCESS_STATUSES)})"
                )
                raise ValueError(msg)
            if status in seen:
                msg = f"{self.operation_id}: declares status {status} twice"
                raise ValueError(msg)
            seen.add(status)


def published_success_statuses(routes: Iterable[RouteSpec]) -> frozenset[int]:
    """Return every success status *routes* documents.

    Args:
        routes: The route table to read. Taken as an argument rather than
            closing over :data:`ROUTES` so a test can prove the derivation is
            a derivation — a function that only ever sees the live table is
            indistinguishable from one returning a hardcoded set.

    Returns:
        The union of every route's declared success statuses.
    """
    return frozenset(
        status for spec in routes for status, _model in spec.published_success_responses
    )


ROUTES: Final[tuple[RouteSpec, ...]] = (
    RouteSpec(
        path="/v1/capabilities",
        method="GET",
        operation_id=OP_CAPABILITIES,
        capability=Capability.CAPABILITIES,
        request_model=None,
        response_model=CapabilitiesResponse,
        requires_contract_version=False,
        summary="Negotiate versions, vault readiness and the capability list.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/journal-entries/{external_id}",
        method="PUT",
        operation_id=OP_JOURNAL_UPSERT,
        capability=Capability.JOURNAL_UPSERT,
        request_model=JournalUpsertRequest,
        response_model=JournalUpsertResponse,
        requires_contract_version=True,
        summary="Create or update one journal entry, idempotently.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/journal-entries/{external_id}",
        method="DELETE",
        operation_id=OP_JOURNAL_WITHDRAW,
        capability=Capability.JOURNAL_WITHDRAW,
        request_model=None,
        response_model=JournalWithdrawResponse,
        requires_contract_version=True,
        summary="Withdraw one consumer-owned journal entry, idempotently.",
        returns_content=False,
        # From 0.52 an optional per-entry revision records a tombstone (#2233).
        query_model=JournalWithdrawQuery,
    ),
    RouteSpec(
        path="/v1/reflections",
        method="POST",
        operation_id=OP_REFLECTIONS,
        capability=Capability.REFLECTIONS,
        request_model=ReflectionRequest,
        response_model=ReflectionResponse,
        requires_contract_version=True,
        summary="Return anchored margin notes for one entry.",
        returns_content=True,
        accepts_request_key=True,
    ),
    RouteSpec(
        path="/v1/wheel",
        method="GET",
        operation_id=OP_WHEEL,
        capability=Capability.WHEEL,
        request_model=None,
        response_model=WheelResponse,
        requires_contract_version=True,
        summary="Return the aggregate APTITUDE frequency distribution.",
        returns_content=True,
    ),
    RouteSpec(
        path="/v1/uploads",
        method="POST",
        operation_id=OP_UPLOAD,
        capability=Capability.UPLOAD,
        request_model=UploadRequest,
        response_model=UploadResponse,
        success_responses=(
            (200, UploadResponse),
            (202, UploadAcceptedResponse),
        ),
        requires_contract_version=True,
        summary="Ingest one uploaded document as a fragment, idempotently.",
        returns_content=False,
        max_body_bytes=UPLOAD_MAX_BODY_BYTES,
    ),
    RouteSpec(
        path="/v1/upload-bundles",
        method="POST",
        operation_id=OP_UPLOAD_BUNDLE,
        capability=Capability.UPLOAD_BUNDLE,
        request_model=UploadBundleRequest,
        response_model=UploadBundleResponse,
        requires_contract_version=True,
        summary="Ingest a ZIP of loose documents, each as one upload would be.",
        returns_content=False,
        max_body_bytes=UPLOAD_BUNDLE_MAX_BODY_BYTES,
    ),
    RouteSpec(
        path="/v1/voice-drafts/{external_id}",
        method="PUT",
        operation_id=OP_VOICE_DRAFT_UPSERT,
        capability=Capability.VOICE_DRAFTS,
        request_model=VoiceDraftUpsertRequest,
        response_model=VoiceDraftUpsertResponse,
        requires_contract_version=True,
        summary="Create or update one AI-attributed Voice Draft idempotently.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/voice-drafts/{external_id}",
        method="GET",
        operation_id=OP_VOICE_DRAFT_READ,
        capability=Capability.VOICE_DRAFTS,
        request_model=None,
        response_model=VoiceDraftReadResponse,
        requires_contract_version=True,
        summary="Recall one admitted Voice Draft by external id.",
        returns_content=True,
    ),
    RouteSpec(
        path="/v1/voice-drafts/{external_id}",
        method="DELETE",
        operation_id=OP_VOICE_DRAFT_DELETE,
        capability=Capability.VOICE_DRAFTS,
        request_model=None,
        response_model=VoiceDraftDeleteResponse,
        requires_contract_version=True,
        summary="Retract one admitted Voice Draft by external id.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/letters/{external_id}",
        method="POST",
        operation_id=OP_LETTERS,
        capability=Capability.LETTERS,
        request_model=LetterRequest,
        response_model=LetterResponse,
        requires_contract_version=True,
        summary="Write one margin note's letter and store it as a Voice Draft.",
        returns_content=True,
        accepts_request_key=True,
    ),
    RouteSpec(
        path="/v1/connectors/drive",
        method="GET",
        operation_id=OP_DRIVE_STATUS,
        capability=Capability.DRIVE_CONNECTOR,
        request_model=None,
        response_model=DriveConnectorStatusResponse,
        requires_contract_version=True,
        summary="Report the read-only Google Drive connector's state.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/connectors/drive/syncs",
        method="POST",
        operation_id=OP_DRIVE_SYNC,
        capability=Capability.DRIVE_CONNECTOR,
        request_model=None,
        response_model=DriveSyncResponse,
        requires_contract_version=True,
        summary="Run one incremental Google Drive sync and ingest what it fetched.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/connectors/drive/authorizations",
        method="POST",
        operation_id=OP_DRIVE_AUTHORIZE,
        capability=Capability.DRIVE_CONNECTOR,
        request_model=DriveAuthorizationRequest,
        response_model=DriveAuthorizationResponse,
        requires_contract_version=True,
        summary="Begin a Google Drive authorization for a caller-owned redirect.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/connectors/drive/authorizations/{state}",
        method="POST",
        operation_id=OP_DRIVE_AUTHORIZE_COMPLETE,
        capability=Capability.DRIVE_CONNECTOR,
        request_model=DriveAuthorizationExchangeRequest,
        response_model=DriveConnectorStatusResponse,
        requires_contract_version=True,
        summary="Complete a Google Drive authorization with the relayed code.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/connectors/drive",
        method="DELETE",
        operation_id=OP_DRIVE_DISCONNECT,
        capability=Capability.DRIVE_CONNECTOR,
        request_model=None,
        response_model=DriveDisconnectResponse,
        requires_contract_version=True,
        summary="Revoke the cached Drive credential and erase it from disk.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/classifications",
        method="POST",
        operation_id=OP_CLASSIFY,
        capability=Capability.PIPELINE,
        request_model=ClassificationRequest,
        # Every accepted pass is an ``llm`` job since 0.42 (#2156); its
        # ClassificationResponse arrives inside ``GET /v1/jobs/{job_id}``.
        response_model=JobAcceptedResponse,
        success_responses=((202, JobAcceptedResponse),),
        requires_contract_version=True,
        summary="Queue a model classification of the vault, idempotently.",
        returns_content=False,
        accepts_request_key=True,
    ),
    RouteSpec(
        path="/v1/links",
        method="POST",
        operation_id=OP_LINK,
        capability=Capability.PIPELINE,
        request_model=LinkRequest,
        response_model=LinkResponse,
        success_responses=((200, LinkResponse), (202, JobAcceptedResponse)),
        requires_contract_version=True,
        summary="Run one linker stage over the whole vault.",
        returns_content=False,
        # From 0.46 the embedding stages embed on the writer's key when no
        # pool answers (#2154); a caller below it has the headers ignored.
        accepts_request_key=True,
    ),
    RouteSpec(
        path="/v1/jobs/{job_id}",
        method="GET",
        operation_id=OP_JOB_STATUS,
        capability=Capability.PIPELINE,
        request_model=None,
        response_model=JobStatusResponse,
        requires_contract_version=True,
        summary="Report one durable pipeline job's counts-only state.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/pipeline/status",
        method="GET",
        operation_id=OP_PIPELINE_STATUS,
        capability=Capability.PIPELINE,
        request_model=None,
        response_model=PipelineStatusResponse,
        requires_contract_version=True,
        summary="Report per-folder counts and each recent upload's pipeline stages.",
        returns_content=False,
        query_model=PipelineStatusQuery,
        since_minor=PIPELINE_STATUS_SINCE_MINOR,
    ),
    RouteSpec(
        path="/v1/agent-activity",
        method="GET",
        operation_id=OP_AGENT_ACTIVITY,
        capability=Capability.AGENT_ACTIVITY,
        request_model=None,
        response_model=AgentActivityResponse,
        requires_contract_version=True,
        summary="Return the most recent MCP calls: who, which tool, when, outcome.",
        returns_content=False,
        query_model=AgentActivityQuery,
    ),
    RouteSpec(
        path="/v1/reading-recommendations",
        method="POST",
        operation_id=OP_READING_RECOMMENDATIONS,
        capability=Capability.READING_RECOMMENDATIONS,
        request_model=ReadingRecommendationRequest,
        response_model=ReadingRecommendationResponse,
        requires_contract_version=True,
        summary="Suggest a reading with a verified journal quotation and benefit.",
        returns_content=True,
        max_body_bytes=64 * 1024,
    ),
    RouteSpec(
        path="/v1/completion-checks",
        method="POST",
        operation_id=OP_COMPLETION_CHECKS,
        capability=Capability.COMPLETION_CHECKS,
        request_model=CompletionCheckRequest,
        response_model=CompletionCheckResponse,
        requires_contract_version=True,
        summary="Say which of the caller's habits an entry says were done.",
        returns_content=True,
        accepts_request_key=True,
    ),
    RouteSpec(
        path="/v1/export",
        method="GET",
        operation_id=OP_EXPORT,
        capability=Capability.EXPORT,
        request_model=None,
        response_model=ExportResponse,
        requires_contract_version=True,
        summary="Page through the owner's own documents and fragments, every tier.",
        returns_content=True,
        query_model=ExportQuery,
    ),
    RouteSpec(
        path="/v1/voice-profiles",
        method="POST",
        operation_id=OP_VOICE_PROFILES,
        capability=Capability.VOICE_PROFILES,
        request_model=None,
        # The VoiceProfilesResponse arrives inside ``GET /v1/jobs/{job_id}``.
        response_model=JobAcceptedResponse,
        success_responses=((202, JobAcceptedResponse),),
        requires_contract_version=True,
        summary="Queue a rebuild of the owner's voice profiles and register samples.",
        returns_content=False,
        # From 0.50 a model judges the pass, on the writer's key first
        # (#2161); a caller below it has the headers ignored.
        accepts_request_key=True,
    ),
    RouteSpec(
        path="/v1/praxis",
        method="GET",
        operation_id=OP_PRAXIS_LIST,
        capability=Capability.PRAXIS,
        request_model=None,
        response_model=PraxisListResponse,
        requires_contract_version=True,
        summary="List the admitted 04-Praxis pages, with sources and derivation.",
        returns_content=True,
    ),
    RouteSpec(
        path="/v1/praxis/{praxis_id}",
        method="GET",
        operation_id=OP_PRAXIS_READ,
        capability=Capability.PRAXIS,
        request_model=None,
        response_model=PraxisPageResponse,
        requires_contract_version=True,
        summary="Read one admitted 04-Praxis page by its id.",
        returns_content=True,
    ),
    RouteSpec(
        path="/v1/stand-ins/reset",
        method="POST",
        operation_id=OP_STAND_IN_RESET,
        capability=Capability.STAND_IN_RESET,
        request_model=StandInResetRequest,
        response_model=StandInResetResponse,
        requires_contract_version=True,
        summary="Preview or apply the owner's reset of keyword stand-in output.",
        returns_content=False,
    ),
    RouteSpec(
        path="/v1/access-log",
        method="GET",
        operation_id=OP_ACCESS_LOG,
        capability=Capability.ACCESS_LOG,
        request_model=None,
        response_model=AccessLogResponse,
        requires_contract_version=True,
        summary="Page through the content-free, hash-chained access log by seq.",
        returns_content=False,
        query_model=AccessLogQuery,
    ),
    RouteSpec(
        path="/v1/health",
        method="GET",
        operation_id=OP_HEALTH,
        capability=None,
        request_model=None,
        response_model=None,
        requires_contract_version=False,
        summary="Liveness probe; answers one constant derived from nothing.",
        returns_content=False,
    ),
)
"""Every endpoint ``/v1`` publishes, in document order.

A tuple rather than a list so the table is immutable at the container level as
well as per entry: a list would let any import-time hook append a route after
the document and the handshake had already been read off it.

**Several entries may share one capability.** ``drive-connector`` is one
feature over five verbs, and ``pipeline`` is one feature over two write verbs
plus its job-status read. Splitting either would let a server advertise half a
workflow. Nothing downstream assumes the mapping is injective:
:data:`~creek_mcp.httpapi.handlers.HANDLERS` is keyed on ``operation_id``, the
OpenAPI ``paths`` mapping is built with ``setdefault`` per path, and the
handshake advertises a *set*.

``/v1/health`` is the one entry with no capability. Liveness is infrastructure,
not something a client negotiates, and it is exempt from the contract-version
gate for the same reason — an operator debugging a version mismatch must not
also lose their monitoring probe.
"""

PUBLISHED_SUCCESS_STATUSES: Final[frozenset[int]] = published_success_statuses(ROUTES)
"""Every success status ``/v1`` documents, read off the table.

Half of the contract's closed status set; the error table
(:data:`~creek_mcp.api.models.ERROR_STATUS`) is the other half. Derived rather
than listed so that the day a route documents a second success, every consumer
of the closed set grows with it — before #1605 the success half was the literal
``200``, restated in five test modules and one generator constant, so widening
it meant remembering six places.
"""


ROUTE_BODY_CAPS: Final[dict[str, int]] = {
    spec.path: spec.max_body_bytes for spec in ROUTES if spec.max_body_bytes is not None
}
"""Per-path request-body caps, for the one middleware that has to apply them.

Derived from :data:`ROUTES` rather than written out beside the middleware, so a
route that declares a cap cannot be mounted without it — and so the OpenAPI
document, the handler map and the body limit are all read off one table.

Keyed by the literal path because the middleware sits above the router and has
only ``scope["path"]`` to match on; :meth:`RouteSpec.__post_init__` refuses a
cap on a templated path for exactly that reason, which is what makes this
comprehension total rather than lossy.
"""

IMPLEMENTED_CAPABILITIES: Final[frozenset[Capability]] = frozenset(Capability)
"""The capabilities this server actually answers for, as opposed to publishes.

Equal to ``set(Capability)`` since #1077 — spelled ``frozenset(Capability)``
rather than as four names, so a capability added to the enum is advertised only
once a handler exists for it: :func:`creek_mcp.httpapi.handlers._handler_for`
raises at import if it does not, which is the failure mode worth having.

It was a *strict* subset for the whole of #1074—#1076, and the machinery that
made that safe is unchanged. One constant drives both the advertised list in ``GET
/v1/capabilities`` and which routes get the stub, so the two cannot disagree —
adding a capability here without wiring a handler, or wiring a handler without
adding it here, turns ``tests/test_v1_api_capabilities.py`` red.

A ``frozenset`` so no importer can widen the server's own claim about itself.
"""
