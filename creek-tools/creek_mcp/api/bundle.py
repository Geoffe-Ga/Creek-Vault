"""The published contract bundle for the Adepthood ``/v1`` API (#1072).

:func:`build_bundle` renders the whole of ``docs/contracts/adepthood-v1/`` from
the code in :mod:`creek_mcp.api.models`: one JSON Schema per published model, a
11x7 matrix of worked example responses, the retry table, and a manifest that
hashes every one of them. :func:`write_bundle` materialises it.

**Why generate it instead of hand-writing it.** A hand-written fixture bundle
is a snapshot of what the contract looked like on the day somebody typed it. A
committed bundle that must be byte-identical to a fresh ``build_bundle()`` is
something else: change a model and the bundle goes red until it is regenerated,
so a cross-repo consumer reading the fixtures is never reading last month's
contract. That is the whole mechanism, and it is why the tests read the
committed files from disk rather than regenerating them — a test that rebuilt
the artifact it checks would catch nothing.

**Determinism.** Every file is ``json.dumps(..., indent=2, sort_keys=True)``
plus a trailing newline, and the manifest's ``files`` list is sorted by path, so
a diff of two bundles is a diff of content rather than of ordering.

**The state axis.** Seven states per capability, chosen so a consumer can write
its whole error-handling surface against fixtures:

- ``success`` — the canonical happy response.
- ``empty`` — the *legitimately* empty answer, never an error. An uninitialised
  vault still reports both version strings, so version negotiation works before
  a vault exists; an unchanged idempotent journal write is a success carrying
  ``action: "unchanged"``; a reflection with nothing to say is ``status:
  "empty"``; an unclassified corpus is an all-zero wheel.
- ``refusal`` — an :class:`~creek_mcp.api.models.ErrorEnvelope` carrying
  ``privacy_refused``. **These are the intimate examples, and every one of them
  is a refusal rather than a success** — that is the point of publishing them.
- ``care-escalation`` — ``reflections`` and ``letters`` only; the other nine
  cells are :class:`~creek_mcp.api.models.NotApplicableExample`, because the
  acute-distress guard runs only on those two paths.
- ``malformed-input`` / ``incompatible-version`` / ``unavailable-service`` —
  the three remaining error envelopes.

**Security invariants on the fixtures.** No fixture carries a real journal
body, a credential or a token; the journal example is a *response*, so no entry
body appears in the bundle at all, and the one quoted line in the reflection
example is labelled synthetic in the note beside it. No fixture carries
``tier: "intimate"`` or ``routed_tier: "intimate"`` anywhere — it is not even
expressible, because :class:`~creek_mcp.api.models.WireTierCeiling` has two
members. The one exception to expressibility is
:class:`~creek_mcp.api.models.ExportTier`, on the owner-only export (#2033);
its example deliberately shows a ``personal`` fragment, so the "no intimate
value in any fixture" invariant still holds over every file here. Payloads
are built from the imported runtime constants
(:data:`~creek_mcp.contract.CONTRACT_VERSION`,
:data:`~creek_mcp.contract.ONTOLOGY_VERSION`,
:data:`creek.generate.indexes.CANONICAL_FREQUENCY_NAMES`,
:data:`creek.care.guardrail.CARE_SIGNAL`,
:data:`~creek_mcp.api.models.ERROR_MESSAGES`) rather than from hand-copied
duplicates, so the bundle cannot drift from the code it documents.

Like :mod:`creek_mcp.api.models`, this module imports no web framework.
"""

from __future__ import annotations

import base64
import hashlib
import json
from operator import attrgetter
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from creek.care.guardrail import CARE_SIGNAL
from creek.generate.indexes import CANONICAL_FREQUENCY_NAMES
from creek.vault.folder_writers import ONTOLOGY_FOLDERS
from creek_mcp.access_log import GENESIS_HASH, canonical_line
from creek_mcp.api.models import (
    CONTRACT_MINOR,
    CONTRACT_MODELS,
    ERROR_MESSAGES,
    INFERENCE_SOURCE_POOL_CREEK,
    OK_STATUS,
    RETRY_POLICY,
    SUPPORTED_CONTRACT_MINORS,
    AgentActivityOutcome,
    CapabilitiesStatus,
    Capability,
    ClassificationMethod,
    DriveConnectionState,
    ErrorCode,
    JournalAction,
    LinkMethod,
    NoteKind,
    PastNoteRelation,
    PipelineStage,
    PraxisKind,
    PraxisLifecycle,
    ReflectionStatus,
    ReplyVoice,
    RequestKeyProvider,
    ThreadLifecycle,
    WireTierCeiling,
)
from creek_mcp.contract import CONTRACT_VERSION, ONTOLOGY_VERSION

if TYPE_CHECKING:
    from pathlib import Path


class _Example(NamedTuple):
    """One fixture cell: the model that governs it, and its payload."""

    model: str
    payload: dict[str, Any]


class _BundleFile(NamedTuple):
    """One generated file, plus the manifest metadata that describes it."""

    path: str
    text: str
    model: str | None
    capability: str | None
    state: str | None


# --------------------------------------------------------------------------
# The published axes
# --------------------------------------------------------------------------

BUNDLE_DIR_NAME: Final[str] = "adepthood-v1"
"""Directory name the bundle is committed under, inside ``docs/contracts/``.

Versioned by contract major.minor, not by date: a consumer pins the directory,
and a contract change that breaks them gets a new directory rather than an
edit to this one.
"""

CAPABILITIES: Final[tuple[str, ...]] = tuple(
    capability.value for capability in Capability
)
"""The capability axis of the fixture matrix.

Read off :class:`~creek_mcp.api.models.Capability` rather than restated, so the
capability list a server advertises and the directories a consumer browses can
never name different things.
"""

_STATE_SUCCESS: Final[str] = "success"
"""The canonical happy response for a capability."""

_STATE_EMPTY: Final[str] = "empty"
"""The legitimately-empty answer, which is never an error."""

_STATE_REFUSAL: Final[str] = "refusal"
"""An above-ceiling refusal; the intimate example for every capability."""

_STATE_CARE_ESCALATION: Final[str] = "care-escalation"
"""The acute-distress escalation; reachable for ``reflections`` and ``letters``."""

_STATE_MALFORMED_INPUT: Final[str] = "malformed-input"
"""A request that does not satisfy the published schema."""

_STATE_INCOMPATIBLE_VERSION: Final[str] = "incompatible-version"
"""A contract minor this server does not serve."""

_STATE_UNAVAILABLE_SERVICE: Final[str] = "unavailable-service"
"""A vault that is absent or unreadable, needing an operator."""

EXAMPLE_STATES: Final[tuple[str, ...]] = (
    _STATE_SUCCESS,
    _STATE_EMPTY,
    _STATE_REFUSAL,
    _STATE_CARE_ESCALATION,
    _STATE_MALFORMED_INPUT,
    _STATE_INCOMPATIBLE_VERSION,
    _STATE_UNAVAILABLE_SERVICE,
)
"""The state axis of the fixture matrix, in the order a consumer meets them."""

_ESCALATING_CAPABILITIES: Final[frozenset[str]] = frozenset(
    {Capability.REFLECTIONS.value, Capability.LETTERS.value}
)
"""The capabilities whose handler runs the acute-distress guard before a model.

``letters`` joined ``reflections`` at contract 0.17 (#1862): a letter is written
from the caller's entry and note, and either can carry acute distress.
"""

UNREACHABLE_CELLS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        *(
            (capability, _STATE_CARE_ESCALATION)
            for capability in CAPABILITIES
            if capability not in _ESCALATING_CAPABILITIES
        ),
        (Capability.JOURNAL_WITHDRAW.value, _STATE_REFUSAL),
        (Capability.AGENT_ACTIVITY.value, _STATE_REFUSAL),
    }
)
"""The matrix cells that have no reachable response shape.

Derived from the axes rather than listed, so it cannot fall out of step with
the matrix it describes. The acute-distress guard runs only on the
reflection and letter paths (:data:`_ESCALATING_CAPABILITIES`), so every other
capability can never escalate. Journal withdrawal additionally
has no privacy-refusal state: foreign, absent, and already-withdrawn resources
are deliberately indistinguishable successes. Agent activity has none
either: it resolves no vault object and reads no content, only the audit
chain's content-free projection, and an inadmissible ceiling header is refused
at the edge as ``invalid_request``. Each cell is filled with a
:class:`~creek_mcp.api.models.NotApplicableExample` that says why.
"""

_ERROR_STATE_CODES: Final[dict[str, ErrorCode]] = {
    _STATE_REFUSAL: ErrorCode.PRIVACY_REFUSED,
    _STATE_MALFORMED_INPUT: ErrorCode.INVALID_REQUEST,
    _STATE_INCOMPATIBLE_VERSION: ErrorCode.INCOMPATIBLE_VERSION,
    _STATE_UNAVAILABLE_SERVICE: ErrorCode.UNAVAILABLE,
}
"""The four states whose fixture is an error envelope, and which code each is."""


# --------------------------------------------------------------------------
# Payloads, built from the runtime constants they document
# --------------------------------------------------------------------------

_TIER_MODEL_PAYLOAD: Final[dict[str, Any]] = {
    "ceilings": [ceiling.value for ceiling in WireTierCeiling],
    "default": WireTierCeiling.OPEN.value,
    "intimate_never_egresses": True,
}
"""The standing tier promise, listed straight off the wire enum."""

_CAPABILITIES_SUCCESS: Final[dict[str, Any]] = {
    "status": CapabilitiesStatus.OK.value,
    "contract_version": CONTRACT_VERSION,
    "contract_minor": CONTRACT_MINOR,
    "supported_contract_minors": list(SUPPORTED_CONTRACT_MINORS),
    "ontology_version": ONTOLOGY_VERSION,
    "vault": {"available": True},
    "tier_model": _TIER_MODEL_PAYLOAD,
    "capabilities": list(CAPABILITIES),
    "request_key_providers": [provider.value for provider in RequestKeyProvider],
    "embedding_request_key_providers": [RequestKeyProvider.OPENAI.value],
    "inference_pool": True,
    "keyless_inference": True,
    "agent_mcp": {
        "resource": "https://v-7q2k.creek.example/mcp",
        "authorization_server": "https://api.adepthood.example",
    },
    "journal_revisions": True,
}
"""A ready managed server: vault present, all eleven capabilities served, a
writer's own Anthropic or OpenAI key accepted per request (#1873), and model
calls answered from the shared confidential inference pool (#1894)."""

_CAPABILITIES_EMPTY: Final[dict[str, Any]] = _CAPABILITIES_SUCCESS | {
    "status": CapabilitiesStatus.UNINITIALIZED.value,
    "vault": {"available": False},
    "capabilities": [],
    "agent_mcp": None,
}
"""An uninitialised vault — and still both version strings.

Spread from the success payload rather than rewritten, which is what makes the
surviving ``contract_version`` / ``ontology_version`` visible as a deliberate
property: a client must be able to negotiate versions against a server whose
vault does not exist yet.
"""

_EXAMPLE_EXTERNAL_ID: Final[str] = "adepthood:entry:2026-07-31T06:12:00Z"
"""A synthetic consumer-side entry id, in the shape Adepthood mints."""

_EXAMPLE_FRAGMENT_ID: Final[str] = "frag-3f9a1c7e40b2"
"""A synthetic vault-side fragment id, in the real ``frag-`` + 12-hex shape.

Deliberately opaque rather than a readable slug. An example in a
date-and-words shape would advertise a guessable id space that Creek does not
actually have, and a client author copying the shape into a test fixture would
encode the wrong assumption.

The shape is a fixture concern only. Ids are deterministic hashes and are
enumerable downward from any admitted parent, so nothing on the MCP surface
may rest on their entropy -- see the residual block in
:func:`creek_mcp.tools.reflect._admit_entry` (#933).
"""

_JOURNAL_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "external_id": _EXAMPLE_EXTERNAL_ID,
    "fragment_id": _EXAMPLE_FRAGMENT_ID,
    "action": JournalAction.CREATED.value,
    "tier": WireTierCeiling.PERSONAL.value,
}
"""A first write. The fixture is the *response*, so no entry body is published."""

_JOURNAL_EMPTY: Final[dict[str, Any]] = _JOURNAL_SUCCESS | {
    "action": JournalAction.UNCHANGED.value,
}
"""A re-sync that changed nothing: a success, not an error."""

_JOURNAL_WITHDRAW_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "action": "withdrawn",
}
"""A complete withdrawal, which carries no consumer or entry identity."""

_EXAMPLE_VOICE_DRAFT_EXTERNAL_ID: Final[str] = "adepthood-voicedraft-4ab787c21ef0"
"""A synthetic Adepthood digest key for one AI-authored Voice Draft."""

_EXAMPLE_VOICE_DRAFT_FRAGMENT_ID: Final[str] = "voice-draft-88f3a410be6c2e9a95d7d0ab"
"""The stable, content-free fragment identity backing the synthetic draft."""

_VOICE_DRAFT_ATTRIBUTION: Final[dict[str, Any]] = {
    "author": "ai",
    "author_slug": "ai-as-user",
    "voice_weight": 0.0,
}
"""The only attribution a Voice Draft response can express."""

_VOICE_DRAFT_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "external_id": _EXAMPLE_VOICE_DRAFT_EXTERNAL_ID,
    "fragment_id": _EXAMPLE_VOICE_DRAFT_FRAGMENT_ID,
    "action": JournalAction.CREATED.value,
    "tier": WireTierCeiling.PERSONAL.value,
    "attribution": _VOICE_DRAFT_ATTRIBUTION,
}
"""A first Voice Draft write; no generated prose is published in the fixture."""

_VOICE_DRAFT_EMPTY: Final[dict[str, Any]] = _VOICE_DRAFT_SUCCESS | {
    "action": JournalAction.UNCHANGED.value,
}
"""An idempotent Voice Draft re-sync that wrote no new document."""

_EXAMPLE_LETTER_TEXT: Final[str] = (
    "You took the long way home so you could hear the river before deciding. "
    "That is not delay; it is a practice you already keep. Let the next choice "
    "wait for the same quiet."
)
"""A synthetic, non-intimate letter: the fixture is a shape, not a person."""

_EXAMPLE_PRAXIS: Final[dict[str, Any]] = {
    "title": "Rest before the collapse",
    "praxis_type": PraxisKind.PRACTICE.value,
    "status": PraxisLifecycle.ACTIVE.value,
    "excerpt": (
        "Synthetic example prose. A real excerpt is the praxis page's own "
        "opening lines, taken verbatim and capped."
    ),
}
"""The ``related_praxis`` cell of the success fixture (contract 0.9, #873).

Synthetic, like the note beside it: no fixture in this bundle carries real
vault prose. What it documents is the *shape*, and one property a consumer
cannot see from the shape — a praxis page reaches the wire only when every
fragment its ``derived_from`` names is within the caller's ceiling.
"""

_EXAMPLE_EDDY: Final[dict[str, Any]] = {
    "title": "Rest and Ruin",
    "description": "Synthetic example description of a topic cluster.",
    "fragment_count": 12,
    "formed": "2026-03-04",
}
"""The ``related_eddies`` cell of the success fixture (contract 0.9, #873).

``description`` and ``fragment_count`` are *compiled from* the eddy's members,
which is why the page is published only when the members that can be
enumerated account for ``fragment_count`` exactly and every one of them is
admitted. An eddy whose provenance is partial is withheld, not summarised.
"""

_EXAMPLE_THREAD: Final[dict[str, Any]] = {
    "id": "thread-0000000001",
    "title": "Leaving the firm",
    "status": ThreadLifecycle.ACTIVE.value,
}
"""The ``related_threads`` cell of the success fixtures (contract 0.36, #2127).

Only the page's ``id``, ``title`` and the status its ``02-Threads/`` subfolder
names: never its body. Like an eddy, a thread is compiled from the fragments
linking to it, so it is published only when a seed fragment is one of them,
they are all enumerable, and every one is within the caller's ceiling.
"""

_LETTER_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "external_id": _EXAMPLE_VOICE_DRAFT_EXTERNAL_ID,
    "fragment_id": _EXAMPLE_VOICE_DRAFT_FRAGMENT_ID,
    "action": JournalAction.CREATED.value,
    "tier": WireTierCeiling.PERSONAL.value,
    "title": "Voice draft",
    "letter": _EXAMPLE_LETTER_TEXT,
    "attribution": _VOICE_DRAFT_ATTRIBUTION,
    "inference_source": INFERENCE_SOURCE_POOL_CREEK,
    "voice": ReplyVoice.OWNER.value,
    "related_praxis": [_EXAMPLE_PRAXIS],
    "related_eddies": [_EXAMPLE_EDDY],
    "related_threads": [_EXAMPLE_THREAD],
    "past_notes": [
        {"fragment_id": "frag-3f9a01c2d4e5", "external_id": "entry-41"},
        {"fragment_id": "frag-6b2e47a0c913", "external_id": None},
    ],
}
"""A first letter, stored as the Voice Draft at the caller's id.

``past_notes`` (contract 0.67, #2531) names every past note the letter was shown:
the first is the caller's own page, so deleting that page deletes the letter it
keeps; the second is one the caller did not write.

The three ``related_*`` fields (contract 0.36, #2127) name the practices,
eddies and threads the letter's source entry touches. Shown present so a
consumer has the populated shape; each is absent when nothing qualifies.

``inference_source`` names the route that wrote it (contract 0.19, #1894).
Shown *present* here because a consumer needs the populated shape; the field
is absent whenever there is no route to name.

``voice`` (contract 0.35, #2126) is ``owner``: the vault held the owner's own
style. A repeat reports the voice the letter was stored with.
"""

_LETTER_EMPTY: Final[dict[str, Any]] = {
    key: value for key, value in _LETTER_SUCCESS.items() if key != "inference_source"
} | {"action": JournalAction.UNCHANGED.value}
"""A repeat: the first letter returned as stored, with no model call.

``inference_source`` is **absent**, and that is the whole point of this cell
rather than an omission: no model was called, so there is no route to name,
and a consumer must not read the stored letter's provenance off a response
that only re-read it.
"""

_EXAMPLE_UPLOAD_EXTERNAL_ID: Final[str] = "adepthood:doc:2026-08-18T09:30:00Z"
"""A synthetic consumer-side document id, in the shape Adepthood mints."""

_EXAMPLE_UPLOAD_FRAGMENT_ID: Final[str] = "frag-8c41d0be59a7"
"""A second synthetic fragment id, opaque for the same reason as the first."""

_UPLOAD_SOURCE_TYPE: Final[str] = "document"
"""The ingestor a ``.pdf`` / ``.docx`` upload dispatches to.

A :data:`creek.ingest.INGESTOR_REGISTRY` key, spelled here as the literal it is
on the wire: the fixture documents the *response*, and a consumer reading this
cell needs to know the field carries a short registry name rather than a MIME
type or a filename.
"""

_UPLOAD_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "external_id": _EXAMPLE_UPLOAD_EXTERNAL_ID,
    "fragment_id": _EXAMPLE_UPLOAD_FRAGMENT_ID,
    "affected_fragment_ids": [_EXAMPLE_UPLOAD_FRAGMENT_ID],
    "action": JournalAction.CREATED.value,
    "source_type": _UPLOAD_SOURCE_TYPE,
}
"""A first upload.

The fixture is the *response*, so no document bytes are published — and no
``tier`` either, because :class:`~creek_mcp.api.models.UploadResponse` has none:
a document's own frontmatter can escalate the fragment above the declared tier,
so any tier field here would be either a false claim or an oracle.
"""

_UPLOAD_EMPTY: Final[dict[str, Any]] = _UPLOAD_SUCCESS | {
    "action": JournalAction.UNCHANGED.value,
}
"""A re-send of identical bytes under the same id: a success, not an error.

This is the cell that documents idempotency. The ledger recognised the content,
nothing was written, and the *same* ``fragment_id`` comes back — which is why
the payload is spread from the success cell rather than written out with a new
id.
"""

_UPLOAD_BUNDLE_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "members": [
        {
            "path": "Daily/2024-01-01.md",
            "external_id": "adepthood-upload-aaa",
            "outcome": "created",
            "fragment_id": "frag-3f9a01c2d4e5",
            "affected_fragment_ids": ["frag-3f9a01c2d4e5"],
        },
        {
            "path": "Daily/2024-01-02.md",
            "external_id": "adepthood-upload-bbb",
            "outcome": "unchanged",
            "fragment_id": "frag-6b2e47a0c913",
            "affected_fragment_ids": ["frag-6b2e47a0c913"],
        },
        {
            "path": "export.zip",
            "external_id": "adepthood-upload-ccc",
            "outcome": "refused",
            "code": ErrorCode.UNSUPPORTED_SOURCE.value,
        },
        {
            "path": "Index.md",
            "external_id": "adepthood-upload-ddd",
            "outcome": "deferred",
        },
    ],
}
"""A bundle of four (#2309): one new note, one re-sent unchanged, one member
that is an export rather than a loose document, and one the time budget
deferred. Each row is a lone upload's answer; nothing is content."""

_UPLOAD_BUNDLE_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "members": [
        {
            "path": "Daily/2024-01-02.md",
            "external_id": "adepthood-upload-bbb",
            "outcome": "unchanged",
            "fragment_id": "frag-6b2e47a0c913",
            "affected_fragment_ids": ["frag-6b2e47a0c913"],
        },
    ],
}
"""A bundle re-sent whole: every member already held, nothing written."""

_DRIVE_READONLY_SCOPE: Final[str] = "https://www.googleapis.com/auth/drive.readonly"
"""The single scope the connector may hold, spelled as it appears on the wire.

Written out rather than imported from
:data:`creek.config._READONLY_SCOPES`, because the fixture documents what a
*consumer* will be shown and a set has no published order. The two are pinned
equal by a test, which is the half of the trade that catches a widened scope.
"""

_DRIVE_STATUS_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.OPEN.value,
    "connection": DriveConnectionState.CONNECTED.value,
    "scopes": [_DRIVE_READONLY_SCOPE],
    "can_sync": True,
}
"""A connected, syncable connector.

No token, no refresh token, no expiry and no path to any of them — the whole
of what a consumer learns about the credential is that one exists and that it
was granted read-only.
"""

_DRIVE_SYNC_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.OPEN.value,
    "files_fetched": 0,
    "files_unchanged": 0,
    "files_failed": 0,
    "files_unsupported": 0,
    "fragments_failed": 0,
    "fragments_created": 0,
    "fragments_updated": 0,
    "fragments_unchanged": 0,
}
"""A sync of an unchanged Drive: all zeroes, and emphatically a success.

Published as its own fixture because "nothing happened" is the answer a client
integrating against this route will see most often, and a client that treated
an all-zero tally as a failure would retry a working connector forever.
"""

_PIPELINE_TOTAL: Final[int] = 12
"""Fragments visited by the worked classification example."""

_PIPELINE_PRESERVED: Final[int] = 2
"""Of those, the ones an operator had already stamped by hand."""

_PIPELINE_CLASSIFIED: Final[int] = _PIPELINE_TOTAL - _PIPELINE_PRESERVED
"""The rest, which this run rewrote. Derived, so the three cannot disagree."""

_PIPELINE_TAGGED: Final[int] = 5
"""How many of the classified fragments gained a hashtag ``tags`` entry."""

_CLASSIFICATION_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "method": ClassificationMethod.LLM.value,
    "total": _PIPELINE_TOTAL,
    "classified": _PIPELINE_CLASSIFIED,
    "preserved_manual": _PIPELINE_PRESERVED,
    "preserved_llm": 0,
    "privacy_tiers_assigned": 0,
    "retiered": 0,
    "praxis_marked": 0,
    "tags_extracted": _PIPELINE_TAGGED,
    "complete": True,
    "inference_source": INFERENCE_SOURCE_POOL_CREEK,
    "split_route": True,
}
"""A worked classification pass over a network-seeded vault.

An ``llm`` pass, the only method since contract 0.42 (#2156), so it is what a
client reads inside ``JobStatusResponse.result`` once its job succeeds; the
route itself answers ``202``. ``inference_source`` names the route the
non-intimate fragments used (contract 0.19), and ``split_route`` says the
intimate ones went to the vault's own model (contract 0.61).

``privacy_tiers_assigned`` is **zero on purpose**, and it is the cell a
consumer is most likely to misread as a failure. ``POST /v1/uploads`` requires
an explicit tier (#1497), so every fragment a network-seeded corpus holds
already carries the caller's declared one and the tier pass does not own it.

No fragment id, no path and no prose appear here, because the response model
has nowhere to put any: the fixture documents the *response*, and the response
is the whole of what a remote consumer learns from a pass that read the entire
vault.
"""

_LINK_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "method": LinkMethod.EDDIES.value,
    "fragment_count": 0,
    "link_count": 0,
    "largest_cluster_fragments": 0,
    "clusters_split": 0,
    "oversized_discarded": 0,
    "intimate_skipped": 0,
    "names_pending": 0,
}
"""A linker stage over a vault with nothing in it: all zeroes, and a success.

Published as the ``empty`` cell for the same reason the Drive connector's
unchanged sync is: "nothing happened" is an answer a client integrating
against this route will meet often, and one that treated an all-zero tally as
a failure would retry a working server forever.
"""

_EXAMPLE_NOTE: Final[dict[str, Any]] = {
    "quote": "I keep saying yes to things I do not want",
    "kind": NoteKind.PATTERN.value,
    "note": (
        "Synthetic example prose. A real note mirrors the writer's own words "
        "back to them and never advises."
    ),
}
"""One margin note. Deliberately invented, and labelled as such in the note."""

_EXAMPLE_REMEMBERING_NOTE: Final[dict[str, Any]] = _EXAMPLE_NOTE | {
    "past_note": {
        "fragment_id": "frag-0000000000000001",
        "external_id": "entry-0041",
        "title": "A quiet week",
        "written_on": "2026-03-04",
        "relation": PastNoteRelation.OTHER_DOSAGE.value,
        "quote": "The week I said no, nothing fell apart.",
    },
}
"""A margin note that draws on a past one (contract 0.63, #2288). Invented."""

_REFLECTIONS_SUCCESS: Final[dict[str, Any]] = {
    "status": ReflectionStatus.OK.value,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "routed_tier": WireTierCeiling.PERSONAL.value,
    "notes": [_EXAMPLE_REMEMBERING_NOTE, _EXAMPLE_NOTE],
    "essay": None,
    "essay_grounded": False,
    "related_praxis": [_EXAMPLE_PRAXIS],
    "related_eddies": [_EXAMPLE_EDDY],
    "related_threads": [_EXAMPLE_THREAD],
    "inference_source": INFERENCE_SOURCE_POOL_CREEK,
    "voice": ReplyVoice.OWNER.value,
}
"""A reflection that found something, one note of it in the writer's own past.

``related_threads`` (contract 0.36, #2127) is shown present for the reason
the two 0.9 ``related_*`` fields are.

``voice`` (contract 0.35, #2126) is ``owner``: the notes were written in the
owner's own style. :data:`_REFLECTIONS_EMPTY` shows ``higher_self``.

``inference_source`` names the route that answered (contract 0.19, #1894), and
is shown present for the reason the two ``related_*`` fields are.

``routed_tier`` equals ``tier_ceiling`` here, and always will: it is a constant
function of the declared ceiling, which is why publishing it discloses nothing.

The two ``related_*`` fields are optional at 0.9 and are shown *present* here
on purpose: a consumer needs the populated shape to write its parser against,
and :data:`_REFLECTIONS_EMPTY` next door shows the absent case, which is what
the route actually emits whenever nothing qualified.
"""

_REFLECTIONS_EMPTY: Final[dict[str, Any]] = {
    **{
        key: value
        for key, value in _REFLECTIONS_SUCCESS.items()
        if key not in {"related_praxis", "related_eddies", "related_threads"}
    },
    "status": ReflectionStatus.EMPTY.value,
    "notes": [],
    "voice": ReplyVoice.HIGHER_SELF.value,
}
"""A reflection with nothing to say. Still a 200.

Also the published example of the ``related_*`` fields being **absent** rather
than present-and-empty — the shape a pre-0.9 consumer keeps seeing, and the
one the route emits when the vault has no compiled neighbours the caller is
admitted to. The two cases are indistinguishable here by design: telling "no
eddies exist" from "the eddies that exist were withheld" would be a one-bit
oracle over the compiled layer.
"""

_CARE_PAYLOAD: Final[dict[str, Any]] = {
    "status": ReflectionStatus.ESCALATE.value,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "reason": CARE_SIGNAL["kind"],
    "care_signal": CARE_SIGNAL,
}
"""The escalation, wrapping the real :data:`creek.care.guardrail.CARE_SIGNAL`.

The signal is embedded by reference, not abridged, so the resources a person in
distress is handed here are exactly the ones the guardrail ships.
"""

_CARE_UNREACHABLE_PAYLOAD: Final[dict[str, Any]] = {
    "unreachable": True,
    "reason": (
        "only the reflection and letter paths publish a care-escalation "
        "response; this capability has no care-escalation response shape"
    ),
}
"""Why a non-reflection capability cannot emit care escalation."""

_WITHDRAWAL_REFUSAL_UNREACHABLE_PAYLOAD: Final[dict[str, Any]] = {
    "unreachable": True,
    "reason": (
        "foreign, unknown, already-withdrawn, and never-present journal "
        "identifiers are absent-equivalent successes, so journal withdrawal "
        "has no privacy-refusal response shape"
    ),
}
"""Why journal withdrawal has no object-state refusal response."""

_AGENT_ACTIVITY_REFUSAL_UNREACHABLE_PAYLOAD: Final[dict[str, Any]] = {
    "unreachable": True,
    "reason": (
        "agent activity resolves no vault object and reads no content, only "
        "the audit chain's content-free projection, so it has no "
        "privacy-refusal response shape"
    ),
}
"""Why agent activity has no privacy-refusal response (#1968)."""

_EXAMPLE_AGENT_CONSUMER: Final[str] = "acct_91"
"""A synthetic agent consumer stamp, in the shape an OAuth client id takes."""

_AGENT_ACTIVITY_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.OPEN.value,
    "skipped": 0,
    "rows": [
        {
            "consumer": _EXAMPLE_AGENT_CONSUMER,
            "tool": "creek.draft",
            "at": "2026-10-24T18:02:11Z",
            "outcome": AgentActivityOutcome.ADMITTED.value,
        },
        {
            "consumer": _EXAMPLE_AGENT_CONSUMER,
            "tool": "creek.link",
            "at": "2026-10-24T18:01:50Z",
            "outcome": AgentActivityOutcome.REFUSED.value,
        },
        {
            "consumer": "adepthood",
            "tool": "creek.journal",
            "at": "2026-10-24T17:40:03Z",
            "outcome": AgentActivityOutcome.ADMITTED.value,
        },
    ],
}
"""An agent's draft, its refused re-sort, and the app's own journal write."""

_AGENT_ACTIVITY_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.OPEN.value,
    "skipped": 0,
    "rows": [],
}
"""A vault no agent has called yet: no rows, and emphatically not an error."""

_EXAMPLE_FREQUENCY_COUNT: Final[int] = 1
"""One classified fragment per frequency, so the shares are readable."""

_EXAMPLE_TOTAL_CLASSIFIED: Final[int] = _EXAMPLE_FREQUENCY_COUNT * len(
    CANONICAL_FREQUENCY_NAMES
)
"""Total classified fragments in the worked wheel, derived from the per-key count."""

_EXAMPLE_FREQUENCY_SHARE: Final[float] = (
    _EXAMPLE_FREQUENCY_COUNT / _EXAMPLE_TOTAL_CLASSIFIED
)
"""Each frequency's share of the worked wheel; the ten sum to 1.0."""

_EMPTY_COUNT: Final[int] = 0
"""The tally on an unclassified corpus."""

_EMPTY_SHARE: Final[float] = 0.0
"""The share on an unclassified corpus."""

_WHEEL_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.OPEN.value,
    "total_classified": _EXAMPLE_TOTAL_CLASSIFIED,
    "unclassified": _EMPTY_COUNT,
    "wheel": {
        frequency.value: {
            "name": name,
            "count": _EXAMPLE_FREQUENCY_COUNT,
            "share": _EXAMPLE_FREQUENCY_SHARE,
        }
        for frequency, name in CANONICAL_FREQUENCY_NAMES.items()
    },
}
"""An evenly-spread wheel, with the canonical frequency names read off the spec."""

_WHEEL_EMPTY: Final[dict[str, Any]] = _WHEEL_SUCCESS | {
    "total_classified": _EMPTY_COUNT,
    "wheel": {
        frequency.value: {
            "name": name,
            "count": _EMPTY_COUNT,
            "share": _EMPTY_SHARE,
        }
        for frequency, name in CANONICAL_FREQUENCY_NAMES.items()
    },
}
"""A freshly-initialised vault: all zeroes, and emphatically not an error."""


_EXPORT_DOCUMENT_BYTES: Final[bytes] = b"synthetic doc\n"
"""The example document's original bytes: synthetic, and labelled so.

Deliberately short. A base64 string of a sentence reads as a high-entropy
secret to ``detect-secrets``, which scans these examples; fourteen bytes
encode to twenty characters, too few to carry that much entropy.
"""

_EXPORT_DOCUMENT_ID: Final[str] = "adepthood-doc-example-0a1b2c3d4e5f.txt"
"""A staged name in the ``safe_stem(external_id)`` + suffix shape."""

_EXPORT_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "documents": [
        {
            "document_id": _EXPORT_DOCUMENT_ID,
            "size_bytes": len(_EXPORT_DOCUMENT_BYTES),
            "sha256": hashlib.sha256(_EXPORT_DOCUMENT_BYTES).hexdigest(),
            "content_base64": base64.b64encode(_EXPORT_DOCUMENT_BYTES).decode("ascii"),
            "content_included": True,
        }
    ],
    "fragments": [
        {
            "fragment_id": "frag-example-0001",
            "tier": "personal",
            "frequency": "F3",
            "phase": "rising",
            "source_platform": "document",
            "document_id": _EXPORT_DOCUMENT_ID,
            "markdown": (
                "---\ntype: fragment\nid: frag-example-0001\n"
                "privacy_tier: personal\n---\n"
                "synthetic doc\n"
            ),
            "content_included": True,
        }
    ],
    "skipped": 0,
    "next_cursor": "f-" + hashlib.sha256(b"01-Fragments/Notes/example.md").hexdigest(),
}
"""One staged document and the fragment made of it, with more to come."""

_EXPORT_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "documents": [],
    "fragments": [],
    "skipped": 0,
    "next_cursor": None,
}
"""A vault holding nothing yet, or the page past the last item: not an error."""

_PIPELINE_STATUS_LANDED: Final[str] = "2026-11-20T17:02:11Z"
"""When the example upload landed."""

_PIPELINE_STATUS_FILLED: Final[dict[str, int]] = {
    "01-Fragments/Writing/Substack": 212,
    "03-Eddies": 9,
}
"""Example counts for the folders the success example shows filling."""


def _pipeline_folders(filled: dict[str, int]) -> list[dict[str, Any]]:
    """Return every scaffolded folder's row, counting only *filled* ones.

    Built from the registry rather than typed, so the published example lists
    exactly the folders the server lists, writerless ones included.

    Args:
        filled: Folder path to example count; every other folder is empty.

    Returns:
        One row per scaffolded folder, in path order.
    """
    return [
        {
            "path": folder.path,
            "count": filled.get(folder.path, 0),
            "last_written_at": (
                _PIPELINE_STATUS_LANDED if folder.path in filled else None
            ),
            "writer": folder.writer,
            "writer_reason": None if folder.reason is None else folder.reason.value,
            **(
                {}
                if folder.command_line_only is None
                else {"command_line_only": folder.command_line_only.value}
            ),
        }
        for folder in ONTOLOGY_FOLDERS
    ]


_PIPELINE_STATUS_CORPUS: Final[int] = 1240
"""Example corpus size: more documents than one status page can list."""

_PIPELINE_STATUS_EMBEDDED: Final[int] = 900
"""Example count of older uploads an earlier ``linked:embeddings`` pass reached."""

_PIPELINE_STATUS_STAGE_TOTALS: Final[dict[PipelineStage, tuple[int, int, int]]] = {
    PipelineStage.INGESTED: (_PIPELINE_STATUS_CORPUS, 0, 0),
    PipelineStage.CLASSIFIED: (_PIPELINE_STATUS_CORPUS, 0, 0),
    PipelineStage.PRAXIS_SCANNED: (_PIPELINE_STATUS_CORPUS, 0, 0),
    PipelineStage.LINKED_EMBEDDINGS: (_PIPELINE_STATUS_EMBEDDED, 0, 0),
    PipelineStage.LINKED_EDDIES: (0, _PIPELINE_STATUS_CORPUS, 0),
}
"""Example ``(covered, partial, failed)`` counts for the stages that have run.

Consistent with the one listed document, which is the newest: every stage in
its trail has reached the whole corpus under the same outcome, and
``linked:embeddings``, absent from its trail, has reached only older uploads.
"""


def _pipeline_totals(
    documents: int, reached: dict[PipelineStage, tuple[int, int, int]]
) -> dict[str, Any]:
    """Return a ``totals`` block listing every stage, zero rows included.

    Args:
        documents: The example corpus size.
        reached: Stage to ``(covered, partial, failed)``; every other stage
            is listed at zero.

    Returns:
        The block, its rows in pipeline order (contract 0.37, #2147).
    """
    rows = []
    for stage in PipelineStage:
        covered, partial, failed = reached.get(stage, (0, 0, 0))
        rows.append(
            {
                "stage": stage.value,
                "covered": covered,
                "partial": partial,
                "failed": failed,
            }
        )
    return {"documents": documents, "stages": rows}


_PIPELINE_STATUS_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "folders": _pipeline_folders(_PIPELINE_STATUS_FILLED),
    "documents": [
        {
            "external_id": "adepthood:upload:example-1",
            "filename": "on-attention.html",
            "fragment_path": "01-Fragments/Writing/Substack/on-attention.md",
            "fragment_count": 1,
            "stages": [
                {
                    "stage": "ingested",
                    "at": _PIPELINE_STATUS_LANDED,
                    "outcome": "ok",
                },
                {"stage": "classified", "at": "2026-11-20T17:03:40Z", "outcome": "ok"},
                {
                    "stage": "praxis_scanned",
                    "at": "2026-11-20T17:03:40Z",
                    "outcome": "ok",
                },
                {
                    "stage": "linked:eddies",
                    "at": "2026-11-20T17:05:02Z",
                    "outcome": "partial",
                },
            ],
        }
    ],
    "documents_withheld": 1,
    "jobs": [
        {
            "job_id": "00000000-0000-4000-8000-000000000001",
            "kind": "link",
            "method": LinkMethod.EMBEDDINGS.value,
            "state": "running",
            "failure_code": None,
            "updated_at": "2026-11-20T17:05:30Z",
        },
        {
            "job_id": "00000000-0000-4000-8000-000000000002",
            "kind": "voice",
            "method": "voice",
            "state": "succeeded",
            "failure_code": None,
            "updated_at": "2026-11-19T09:12:44Z",
        },
    ],
    "totals": _pipeline_totals(_PIPELINE_STATUS_CORPUS, _PIPELINE_STATUS_STAGE_TOTALS),
}
"""A landed upload part-way through linking, one withheld, one job running.

The older job is a finished voice pass, listed since contract 0.62 (#2359).

``totals`` counts the whole corpus behind the one listed row.
"""

_PIPELINE_STATUS_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "folders": _pipeline_folders({}),
    "documents": [],
    "documents_withheld": 0,
    "jobs": [],
    "totals": _pipeline_totals(0, {}),
}
"""A freshly scaffolded vault: every folder listed, each empty, none an error.

Its ``totals`` still list every stage, each at zero.
"""


_VOICE_PROFILES_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "profiles": 4,
    "samples_written": 37,
    "samples_removed": 2,
}
"""A voice pass's job result: four registers profiled, two stale copies pruned."""

_VOICE_PROFILES_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "profiles": 0,
    "samples_written": 0,
    "samples_removed": 0,
}
"""A voice pass over a corpus with no exemplar yet: all zeroes, and a success."""

_PRAXIS_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "pages": [
        {
            "praxis_id": "praxis-frag-abc",
            "cadence": "Daily",
            "praxis_type": "habit",
            "status": "proposed",
            "title": "From now on, I'm committing to a 10-minute morning sit.",
            "excerpt": (
                "Praxis `From now on, I'm committing to a 10-minute morning "
                "sit.` is a habit (proposed); review as_needed."
            ),
            "sources": [
                {
                    "fragment_id": "frag-abc",
                    "title": "Morning sit",
                    "external_id": "entry-42",
                }
            ],
            "derivation": {"potential": "model", "cadence": "model"},
        },
        {
            "praxis_id": "praxis-frag-def",
            "cadence": "Situational",
            "praxis_type": "insight",
            "status": "active",
            "title": "When I am tired, I mistake fatigue for failure.",
            "excerpt": (
                "Praxis `When I am tired, I mistake fatigue for failure.` is "
                "an insight (active); review as_needed."
            ),
            "sources": [
                {"fragment_id": "frag-def", "title": "Tired", "external_id": None}
            ],
            "derivation": {"potential": "keyword", "cadence": "keyword"},
        },
    ],
    "keyword_derived": 1,
}
"""Two admitted practices: one the model found, one written before the stamp."""

_PRAXIS_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "tier_ceiling": WireTierCeiling.PERSONAL.value,
    "pages": [],
    "keyword_derived": 0,
}
"""No admitted practice yet: an empty list, and a success."""

_STAND_IN_CATEGORIES: Final[tuple[str, ...]] = (
    "classifications",
    "praxis-pages",
    "decisions",
    "paradoxes",
    "voice-lexicon",
    "rhetorical-patterns",
    "register-samples",
    "voice-profiles",
    "cluster-names",
)
"""The reset's categories, in its fixed order (#2163)."""

_STAND_IN_PREVIEW: Final[dict[str, tuple[int, int]]] = {
    "classifications": (412, 0),
    "praxis-pages": (9, 1),
    "decisions": (6, 2),
    "paradoxes": (3, 0),
    "voice-profiles": (4, 1),
    "cluster-names": (0, 14),
}
"""A dry run over a vault the keyword classifier once touched."""

_STAND_IN_RESET_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "dry_run": True,
    "categories": [
        {
            "category": category,
            "cleared": _STAND_IN_PREVIEW.get(category, (0, 0))[0],
            "unverified": _STAND_IN_PREVIEW.get(category, (0, 0))[1],
        }
        for category in _STAND_IN_CATEGORIES
    ],
}
"""A dry run: what would be cleared, and what is only listed."""

_STAND_IN_RESET_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "dry_run": False,
    "categories": [
        {"category": category, "cleared": 0, "unverified": 0}
        for category in _STAND_IN_CATEGORIES
    ],
}
"""A vault no stand-in ever wrote to: all zeroes, and a success."""


def _chained_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return *rows* numbered from 1 and chained exactly as the vault chains them.

    Built with :func:`creek_mcp.access_log.canonical_line`, so the fixture's
    ``prev`` values and head hash are ones a consumer can re-derive.
    """
    chained: list[dict[str, Any]] = []
    previous = GENESIS_HASH
    for seq, row in enumerate(rows, start=1):
        linked = {"seq": seq, **row, "prev": previous}
        chained.append(linked)
        previous = hashlib.sha256(canonical_line(linked).encode("utf-8")).hexdigest()
    return chained


_ACCESS_LOG_ROWS: Final[list[dict[str, Any]]] = _chained_rows(
    [
        {
            "at": "2026-11-30T09:14:03Z",
            "consumer": "adepthood",
            "tool": "creek.reflect",
            "outcome": "admitted",
            "returns_content": True,
            "on_behalf_of": "s_7f3a9c",
        },
        {
            "at": "2026-11-30T09:20:41Z",
            "consumer": "adepthood",
            "tool": "creek.journal",
            "outcome": "admitted",
            "returns_content": False,
            "on_behalf_of": "s_7f3a9c",
        },
        {
            "at": "2026-11-30T11:02:17Z",
            "consumer": "claude-desktop",
            "tool": "creek.purge.vault",
            "outcome": "refused",
            "returns_content": False,
            "on_behalf_of": None,
        },
        {
            "at": "2026-11-30T14:40:09Z",
            "consumer": "operator-grant:g_41c9e2",
            "tool": "creek.wheel",
            "outcome": "admitted",
            "returns_content": True,
            "on_behalf_of": None,
            "operator_reason": "owner_requested_support",
        },
    ]
)
"""The app's own read and write, an agent refused (#2210), and a read under an
operator grant, which alone carries ``operator_reason`` (#2213)."""

_ACCESS_LOG_SUCCESS: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "rows": _ACCESS_LOG_ROWS,
    "head": {
        "seq": len(_ACCESS_LOG_ROWS),
        "hash": hashlib.sha256(
            canonical_line(_ACCESS_LOG_ROWS[-1]).encode("utf-8")
        ).hexdigest(),
    },
}
"""A first page from the start of the log: every row, and the head."""

_ACCESS_LOG_EMPTY: Final[dict[str, Any]] = {
    "status": OK_STATUS,
    "rows": [],
    "head": {"seq": 0, "hash": GENESIS_HASH},
}
"""A vault nothing has reached yet: no rows, the genesis head."""


# --------------------------------------------------------------------------
# The 11 x 7 matrix
# --------------------------------------------------------------------------

_SUCCESS_EXAMPLES: Final[dict[str, _Example]] = {
    Capability.COMPLETION_CHECKS.value: _Example(
        model="CompletionCheckResponse",
        payload={
            "status": "checked",
            "hits": [
                {
                    "index": 0,
                    "quote": "I drank 64 oz of water yesterday",
                    "amount": 64.0,
                    "unit": "oz",
                    "when": "yesterday",
                }
            ],
        },
    ),
    Capability.READING_RECOMMENDATIONS.value: _Example(
        model="ReadingRecommendationResponse",
        payload={
            "status": "ok",
            "recommendation": {
                "content_id": 24,
                "entry_id": 8,
                "quote": "Synthetic journal passage.",
                "reason": "This passage names a question the offered reading explores.",
                "benefit": "An exercise for considering that question.",
            },
        },
    ),
    Capability.CAPABILITIES.value: _Example(
        model="CapabilitiesResponse",
        payload=_CAPABILITIES_SUCCESS,
    ),
    Capability.JOURNAL_UPSERT.value: _Example(
        model="JournalUpsertResponse",
        payload=_JOURNAL_SUCCESS,
    ),
    Capability.REFLECTIONS.value: _Example(
        model="ReflectionResponse",
        payload=_REFLECTIONS_SUCCESS,
    ),
    Capability.WHEEL.value: _Example(
        model="WheelResponse",
        payload=_WHEEL_SUCCESS,
    ),
    Capability.UPLOAD.value: _Example(
        model="UploadResponse",
        payload=_UPLOAD_SUCCESS,
    ),
    Capability.DRIVE_CONNECTOR.value: _Example(
        model="DriveConnectorStatusResponse",
        payload=_DRIVE_STATUS_SUCCESS,
    ),
    Capability.PIPELINE.value: _Example(
        model="ClassificationResponse",
        payload=_CLASSIFICATION_SUCCESS,
    ),
    Capability.VOICE_DRAFTS.value: _Example(
        model="VoiceDraftUpsertResponse",
        payload=_VOICE_DRAFT_SUCCESS,
    ),
    Capability.JOURNAL_WITHDRAW.value: _Example(
        model="JournalWithdrawResponse",
        payload=_JOURNAL_WITHDRAW_SUCCESS,
    ),
    Capability.LETTERS.value: _Example(
        model="LetterResponse",
        payload=_LETTER_SUCCESS,
    ),
    Capability.AGENT_ACTIVITY.value: _Example(
        model="AgentActivityResponse",
        payload=_AGENT_ACTIVITY_SUCCESS,
    ),
    Capability.EXPORT.value: _Example(
        model="ExportResponse",
        payload=_EXPORT_SUCCESS,
    ),
    Capability.VOICE_PROFILES.value: _Example(
        model="VoiceProfilesResponse",
        payload=_VOICE_PROFILES_SUCCESS,
    ),
    Capability.PRAXIS.value: _Example(
        model="PraxisListResponse",
        payload=_PRAXIS_SUCCESS,
    ),
    Capability.STAND_IN_RESET.value: _Example(
        model="StandInResetResponse",
        payload=_STAND_IN_RESET_SUCCESS,
    ),
    Capability.ACCESS_LOG.value: _Example(
        model="AccessLogResponse",
        payload=_ACCESS_LOG_SUCCESS,
    ),
    Capability.UPLOAD_BUNDLE.value: _Example(
        model="UploadBundleResponse",
        payload=_UPLOAD_BUNDLE_SUCCESS,
    ),
}
"""The ``success`` column: one canonical happy response per capability.

``drive-connector`` is the one capability whose column spans three response
models, because it is one capability over three verbs. Its two success-ish
cells are chosen to be the two a client meets first: the connected *state*
here, and an unchanged *sync* in the ``empty`` column below. ``pipeline``
splits the same way over its two verbs — a worked classification here, an
empty link below — so both of its response models are shown somewhere.
"""

_EMPTY_EXAMPLES: Final[dict[str, _Example]] = {
    Capability.COMPLETION_CHECKS.value: _Example(
        model="CompletionCheckResponse",
        payload={"status": "checked", "hits": []},
    ),
    Capability.READING_RECOMMENDATIONS.value: _Example(
        model="ReadingRecommendationResponse",
        payload={"status": "empty", "recommendation": None},
    ),
    Capability.CAPABILITIES.value: _Example(
        model="CapabilitiesResponse",
        payload=_CAPABILITIES_EMPTY,
    ),
    Capability.JOURNAL_UPSERT.value: _Example(
        model="JournalUpsertResponse",
        payload=_JOURNAL_EMPTY,
    ),
    Capability.REFLECTIONS.value: _Example(
        model="ReflectionResponse",
        payload=_REFLECTIONS_EMPTY,
    ),
    Capability.WHEEL.value: _Example(
        model="WheelResponse",
        payload=_WHEEL_EMPTY,
    ),
    Capability.UPLOAD.value: _Example(
        model="UploadResponse",
        payload=_UPLOAD_EMPTY,
    ),
    Capability.DRIVE_CONNECTOR.value: _Example(
        model="DriveSyncResponse",
        payload=_DRIVE_SYNC_EMPTY,
    ),
    Capability.PIPELINE.value: _Example(
        model="LinkResponse",
        payload=_LINK_EMPTY,
    ),
    Capability.VOICE_DRAFTS.value: _Example(
        model="VoiceDraftUpsertResponse",
        payload=_VOICE_DRAFT_EMPTY,
    ),
    Capability.JOURNAL_WITHDRAW.value: _Example(
        model="JournalWithdrawResponse",
        payload=_JOURNAL_WITHDRAW_SUCCESS,
    ),
    Capability.LETTERS.value: _Example(
        model="LetterResponse",
        payload=_LETTER_EMPTY,
    ),
    Capability.AGENT_ACTIVITY.value: _Example(
        model="AgentActivityResponse",
        payload=_AGENT_ACTIVITY_EMPTY,
    ),
    Capability.EXPORT.value: _Example(
        model="ExportResponse",
        payload=_EXPORT_EMPTY,
    ),
    Capability.VOICE_PROFILES.value: _Example(
        model="VoiceProfilesResponse",
        payload=_VOICE_PROFILES_EMPTY,
    ),
    Capability.PRAXIS.value: _Example(
        model="PraxisListResponse",
        payload=_PRAXIS_EMPTY,
    ),
    Capability.STAND_IN_RESET.value: _Example(
        model="StandInResetResponse",
        payload=_STAND_IN_RESET_EMPTY,
    ),
    Capability.ACCESS_LOG.value: _Example(
        model="AccessLogResponse",
        payload=_ACCESS_LOG_EMPTY,
    ),
    Capability.UPLOAD_BUNDLE.value: _Example(
        model="UploadBundleResponse",
        payload=_UPLOAD_BUNDLE_EMPTY,
    ),
}
"""The ``empty`` column. Every cell is a success envelope, not an error."""


_REFUSAL_UNREACHABLE_PAYLOADS: Final[dict[str, dict[str, Any]]] = {
    Capability.JOURNAL_WITHDRAW.value: _WITHDRAWAL_REFUSAL_UNREACHABLE_PAYLOAD,
    Capability.AGENT_ACTIVITY.value: _AGENT_ACTIVITY_REFUSAL_UNREACHABLE_PAYLOAD,
}
"""Why each capability with no ``refusal`` shape has none, keyed by capability."""


def _unreachable_example(capability: str, state: str) -> _Example:
    """Return the reason-bearing marker for one unreachable matrix cell."""
    payload = (
        _REFUSAL_UNREACHABLE_PAYLOADS[capability]
        if state == _STATE_REFUSAL
        else _CARE_UNREACHABLE_PAYLOAD
    )
    return _Example(model="NotApplicableExample", payload=payload)


def _care_example(capability: str) -> _Example:
    """Return the ``care-escalation`` cell for *capability*.

    Args:
        capability: The capability whose cell is being filled.

    Returns:
        The real escalation envelope for ``reflections`` and ``letters``; an
        explicit unreachability marker for the nine that cannot escalate.
    """
    if (capability, _STATE_CARE_ESCALATION) in UNREACHABLE_CELLS:
        return _unreachable_example(capability, _STATE_CARE_ESCALATION)
    return _Example(model="CareEscalationResponse", payload=_CARE_PAYLOAD)


def _error_example(capability: str, state: str) -> _Example:
    """Return the error-envelope cell for *capability* / *state*.

    The message is looked up in :data:`~creek_mcp.api.models.ERROR_MESSAGES`
    rather than written here, so a published fixture cannot show a caller a
    refusal reason the server would never send.

    Args:
        capability: The capability whose cell is being filled.
        state: One of the four error states.

    Returns:
        The fixture for that cell.
    """
    code = _ERROR_STATE_CODES[state]
    return _Example(
        model="ErrorEnvelope",
        payload={
            "code": code.value,
            "message": ERROR_MESSAGES[code],
            "request_id": f"req-example-{capability}-{state}",
        },
    )


def _example_for(capability: str, state: str) -> _Example:
    """Return the fixture for one ``(capability, state)`` matrix cell.

    Args:
        capability: One of :data:`CAPABILITIES`.
        state: One of :data:`EXAMPLE_STATES`.

    Returns:
        The fixture for that cell.
    """
    if (capability, state) in UNREACHABLE_CELLS:
        return _unreachable_example(capability, state)
    if state == _STATE_SUCCESS:
        return _SUCCESS_EXAMPLES[capability]
    if state == _STATE_EMPTY:
        return _EMPTY_EXAMPLES[capability]
    if state == _STATE_CARE_ESCALATION:
        return _care_example(capability)
    return _error_example(capability, state)


EXAMPLES: Final[dict[tuple[str, str], _Example]] = {
    (capability, state): _example_for(capability, state)
    for capability in CAPABILITIES
    for state in EXAMPLE_STATES
}
"""Every cell of the matrix, built from the two axes so none can go missing."""


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

_JSON_INDENT: Final[int] = 2
"""Indent width for every file in the bundle."""

_SCHEMA_DIR: Final[str] = "schemas"
"""Bundle subdirectory holding one JSON Schema per published model."""

_EXAMPLE_DIR: Final[str] = "examples"
"""Bundle subdirectory holding the ``<capability>/<state>.json`` matrix."""

_RETRY_POLICY_FILENAME: Final[str] = "retry-policy.json"
"""The serialised retry table, at the bundle root."""

_MANIFEST_FILENAME: Final[str] = "manifest.json"
"""The manifest, which describes every other generated file but not itself."""


def _serialise(payload: object) -> str:
    """Render *payload* in the bundle's one canonical JSON form.

    Args:
        payload: Any JSON-serialisable object.

    Returns:
        Two-space-indented, key-sorted JSON with a trailing newline. Single
        form, everywhere, so a bundle diff shows content and never formatting.
    """
    return json.dumps(payload, indent=_JSON_INDENT, sort_keys=True) + "\n"


def _schema_files() -> list[_BundleFile]:
    """Return one JSON Schema file per published contract model.

    Returns:
        A file per entry in :data:`~creek_mcp.api.models.CONTRACT_MODELS`.
        Schemas are capability-agnostic, so both matrix axes are ``None``.
    """
    return [
        _BundleFile(
            path=f"{_SCHEMA_DIR}/{name}.schema.json",
            text=_serialise(model.model_json_schema()),
            model=name,
            capability=None,
            state=None,
        )
        for name, model in CONTRACT_MODELS.items()
    ]


def _example_files() -> list[_BundleFile]:
    """Return one fixture file per matrix cell.

    Returns:
        A file per entry in :data:`EXAMPLES`, each tagged with the model that
        governs it so a consumer — and a test — can validate it against its
        own named model rather than guessing.
    """
    return [
        _BundleFile(
            path=f"{_EXAMPLE_DIR}/{capability}/{state}.json",
            text=_serialise(example.payload),
            model=example.model,
            capability=capability,
            state=state,
        )
        for (capability, state), example in EXAMPLES.items()
    ]


def _retry_policy_file() -> _BundleFile:
    """Return the serialised retry table.

    Returns:
        :data:`~creek_mcp.api.models.RETRY_POLICY` rendered as
        ``code -> disposition``. Serialised from the runtime table rather than
        retold, so a client reading it is reading what the server enforces.
    """
    return _BundleFile(
        path=_RETRY_POLICY_FILENAME,
        text=_serialise({code.value: RETRY_POLICY[code].value for code in ErrorCode}),
        model=None,
        capability=None,
        state=None,
    )


def _agent_discovery_files() -> list[_BundleFile]:
    """Render both allocation states without adding capability-matrix cells.

    Returns:
        Current unversioned handshakes with ready and unavailable agent MCP
        metadata. Both retain a usable vault, isolating this optional feature.
    """
    payloads = {
        "agent-mcp-ready": _CAPABILITIES_SUCCESS,
        "agent-mcp-unavailable": _CAPABILITIES_SUCCESS | {"agent_mcp": None},
    }
    return [
        _BundleFile(
            path=f"discovery/{name}.json",
            text=_serialise(payload),
            model="CapabilitiesResponse",
            capability=None,
            state=None,
        )
        for name, payload in payloads.items()
    ]


_PIPELINE_STATUS_DIR: Final[str] = "pipeline-status"
"""Bundle subdirectory holding the ``GET /v1/pipeline/status`` examples."""


def _pipeline_status_files() -> list[_BundleFile]:
    """Render the status read's two shapes without adding matrix cells (#2124).

    ``pipeline``'s matrix column already shows its two write verbs; the status
    read is a third response model on the same capability, so its examples sit
    beside the matrix, as the discovery states do.

    Returns:
        A populated and an empty ``PipelineStatusResponse``.
    """
    payloads = {
        "success": _PIPELINE_STATUS_SUCCESS,
        "empty": _PIPELINE_STATUS_EMPTY,
    }
    return [
        _BundleFile(
            path=f"{_PIPELINE_STATUS_DIR}/{name}.json",
            text=_serialise(payload),
            model="PipelineStatusResponse",
            capability=None,
            state=None,
        )
        for name, payload in payloads.items()
    ]


def _manifest_entry(generated: _BundleFile) -> dict[str, Any]:
    """Return the manifest record describing one generated file.

    Args:
        generated: The file to describe.

    Returns:
        Its path, the sha256 of its UTF-8 bytes, and the model / capability /
        state it belongs to.
    """
    return {
        "path": generated.path,
        "sha256": hashlib.sha256(generated.text.encode("utf-8")).hexdigest(),
        "model": generated.model,
        "capability": generated.capability,
        "state": generated.state,
    }


def _manifest_file(generated: list[_BundleFile]) -> _BundleFile:
    """Return the manifest describing every other file in the bundle.

    Args:
        generated: Every generated file except the manifest itself. The
            manifest cannot list its own hash, so it is excluded by
            construction rather than filtered out later.

    Returns:
        The manifest file, with entries sorted by path.
    """
    ordered = sorted(generated, key=attrgetter("path"))
    payload: dict[str, Any] = {
        "bundle": BUNDLE_DIR_NAME,
        "contract_version": CONTRACT_VERSION,
        "ontology_version": ONTOLOGY_VERSION,
        "files": [_manifest_entry(item) for item in ordered],
    }
    return _BundleFile(
        path=_MANIFEST_FILENAME,
        text=_serialise(payload),
        model=None,
        capability=None,
        state=None,
    )


def build_bundle() -> dict[str, str]:
    """Return the whole bundle as ``bundle-relative posix path -> file text``.

    Returns:
        Every generated file: ``schemas/<Model>.schema.json`` for each
        published model, ``examples/<capability>/<state>.json`` for all 77
        matrix cells, the two optional-agent discovery states under
        ``discovery/``, the two pipeline-status examples under
        ``pipeline-status/``, ``retry-policy.json``, and ``manifest.json``. The
        committed bundle must equal this exactly, minus the docs-owned
        ``README.md``.
    """
    generated = [
        *_schema_files(),
        *_example_files(),
        *_agent_discovery_files(),
        *_pipeline_status_files(),
        _retry_policy_file(),
    ]
    manifest = _manifest_file(generated)
    return {item.path: item.text for item in [*generated, manifest]}


def write_bundle(dest: Path) -> None:
    """Materialise :func:`build_bundle` under *dest*.

    Args:
        dest: Directory to write into. Parent directories are created as
            needed; existing files are overwritten, because the bundle is a
            rendering of the code and never a place to hand-edit.
    """
    for relative_path, text in build_bundle().items():
        target = dest / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        # ``newline=""`` disables the platform line-ending translation
        # ``write_text`` would otherwise apply. ``manifest.json`` is the file
        # consumers are told to pin the sha256 of, so a CRLF rewrite on a
        # non-POSIX checkout would hand every downstream verifier a different
        # hash for identical content — and the round-trip test, which reads
        # back with universal-newline translation, would not notice.
        target.write_text(text, encoding="utf-8", newline="")
