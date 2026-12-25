"""``creek.upload`` MCP tool — Adepthood document bytes → fragment (#1023).

Lets Adepthood hand one document's bytes (base64 + a filename + a STABLE
external id) to the vault, exactly as :mod:`creek_mcp.tools.journal` does for
text. The bytes are staged verbatim under
:data:`creek.ingest.journal_staging.UPLOAD_STAGING_RELDIR`, dispatched by
extension through :func:`creek.ingest.route_to_ingestor`, and ingested by the
ordinary ledger-backed :func:`creek.ingest.pipeline.run_ingest` — so
idempotent re-send, edit-in-place, ``source.origin_key`` and therefore RTBF
coverage all come from the shared pipeline rather than a parallel one.

Three limits are stated here rather than left for a reader to discover:

1. **The staged bytes are not redacted; the fragment made from them is.** The
   text is scanned after it is parsed (:mod:`creek.ingest.intake`, #1228),
   because rewriting a ``.docx`` or ``.xlsx`` ZIP container in place would
   corrupt it. The original keeps its plaintext under the staging dir until it
   is purged.
2. **A binary fragment's tier arrives only through**
   ``run_ingest(privacy_tier=...)``. No ingestor emits ``privacy_tier`` and a
   ``.docx`` / ``.pdf`` / ``.xlsx`` has no frontmatter to carry one, so the
   caller's declared tier is the only channel — and it is escalate-only, so
   an uploaded ``.md`` that declares ``intimate`` in its own frontmatter is
   never lowered to the caller's ``open``. It is also effectively a
   **create-time** channel: :meth:`creek.vault.writer.VaultWriter.update_fragment`
   preserves the on-disk frontmatter by design, so re-uploading at another
   tier does not rewrite the persisted one through this path.
3. **Image uploads run OCR on whatever this host has.** ``.png`` and friends
   route to the ``image`` ingestor and an image-only PDF to the same engine,
   page by page, under the vault's own ``ocr`` block (#2406). Until then this
   surface passed no block, which the PDF reader takes as "off" and the picture
   reader as "on": a scan was stored as an empty note, and a vault with
   ``ocr.enabled: false`` had its pictures read anyway. The ``pytesseract``
   backend needs the ``tesseract`` system binary and fails the unit (recorded
   on ``errors``) when it is absent.

Gate ordering, all of it load-bearing and asserted from outside:

1. malformed calls (blank ``filename`` / ``external_id`` / ``content_base64``,
   missing ``tier``, unknown ``tier``) refuse without an audit entry — there
   is no meaningful tier to record yet;
2. ``write_tier_allowed`` on the *incoming* tier — audited, then refused;
3. the encoded-length cap, then the decode, then the decoded-size cap;

   — then the vault content-mutation lock is taken, **once** (#2069). Every
   step below runs inside that one hold, so the tier the #970 gate reads and
   the overwrite it admits cannot be split by a concurrent ``creek classify``
   escalation. Contention past the lock's bound refuses with
   :data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON`, **unaudited**
   and before anything is staged; the catch covers acquiring the lock and
   nothing else, so a timeout raised *under* the hold (the writer's
   ``.id-index.lock``) still propagates rather than being reported as a busy
   vault over bytes that were already staged. The same unaudited refusal
   answers, under the lock, a write of an ``external_id`` whose earlier
   upload was staged by ``POST /v1/uploads`` and has not yet run (#2129):
   written now, it would be overwritten by the older copy. ``creek.upload``
   keeps this wait-and-refuse where ``/v1`` stages (#2325): an MCP call ends
   with its answer, and no tool reads an upload job back —

4. the #970 overwrite gate on the tier of the *resolved existing* fragment —
   audited, then refused;
5. the archive fork (#1525) — a ``.zip`` leaves the single-document path
   here for :func:`_archive_outcome`, which unpacks it under containment and
   size bounds, identifies the export from its **contents**, and erases every
   extracted byte before returning. It sits below all four gates above it, so
   an archive is admitted by exactly what a document is, and above the
   format gate below it, since that gate's only answer for a ``.zip`` was the
   refusal this fork replaces;
   Just below it, a loose conversation export (#2148): a ``.json`` whose
   **contents** are a ChatGPT, Claude or Discord export takes that same
   archive path, with the one file laid out where its directory ingestor
   looks in place of an extraction. A ``.json`` matching no export falls
   through to gate 6 untouched;
   Then a loose Substack export file (#2123): a ``posts.csv``
   manifest is kept as metadata and answered ``status: "manifest"`` without
   being staged, and a ``<post_id>.<slug>.html`` post with Substack's markup
   (or listed in an admitted manifest row) is routed to the Substack ingestor
   rather than by its extension. Its subscriber lists (#2133) —
   ``email_list*.csv``, ``*.delivers.csv`` and ``*.opens.csv``, by the
   predicate the ``.zip`` path filters with — are refused here, audited, with
   :data:`SUBSCRIBER_DATA_REASON`: third parties' addresses are never staged
   and never become a spreadsheet fragment;
6. the unsupported-format gate — an unrecognised ``.json``, a ``.jsonl``, a
   ``.tar`` or a legacy ``.doc`` is refused *with a remedy* rather than routed to
   ``generic`` (#1526), and it sits here, above the write, so the refused
   bytes never reach the staging directory at all;
7. **only then** :func:`_stage_upload` writes anything, and the ingest, the
   unreferenced-bytes discard and the success audit follow it inside the
   same hold.

Gate 2 sitting above gate 3 is the sharp edge: an ``intimate`` upload at
``ceiling=open`` must never decode a byte, and a refused overwrite must leave
the previously staged bytes untouched — a gate placed after the staging write
returns a correct refusal over an already-destroyed staged document.
"""

from __future__ import annotations

import base64
import binascii
import shutil
from contextlib import ExitStack
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from creek._fslock import (
    NO_WAIT_LOCK_TIMEOUT_SECONDS,
    VaultLockTimeoutError,
    vault_lock,
)
from creek.classify.privacy_filter import max_source_tier, source_tiers
from creek.config import CONFIG_LOAD_FAILURES, load_vault_config
from creek.ingest import (
    INGESTOR_REGISTRY,
    UnsupportedSourceError,
    route_to_ingestor,
)
from creek.ingest.archive import (
    UNRECOGNISED_EXPORT_REASON,
    ArchiveRefusedError,
    detect_document_export_type,
    detect_export_type,
    extract_archive,
    is_supported_archive,
)
from creek.ingest.images import OCR_SETTINGS_REASON, OcrConfigError
from creek.ingest.journal_staging import (
    ARCHIVE_UNPACK_RELDIR,
    UPLOAD_LEDGER_SOURCE,
    UPLOAD_STAGING_RELDIR,
)
from creek.ingest.json_loose import lay_out_loose_export, may_be_loose_export
from creek.ingest.ledger import SourceLedger
from creek.ingest.pipeline import derive_source_key, run_ingest
from creek.ingest.source_unit import split_source_unit
from creek.ingest.staged_uploads import is_staged, pending_before
from creek.ingest.substack import is_subscriber_csv, single_post_ingestor
from creek.ingest.substack_loose import (
    SUBSTACK_MANIFEST_RELPATH,
    is_substack_manifest,
    load_manifest,
    parse_manifest_rows,
    record_manifest,
    substack_post_identity,
)
from creek.ingest.upload_receipts import record_upload_receipts
from creek.models import PrivacyTier
from creek.vault.mutations import (
    CONTENT_MUTATION_BUSY_REASON,
    content_mutation_lock_path,
)
from creek_mcp.audit import MCPAuditLog
from creek_mcp.config_refusal import config_unavailable_refusal
from creek_mcp.read_gate import refuse_above_ceiling
from creek_mcp.staged_names import safe_stem, safe_suffix
from creek_mcp.tier_ceiling import (
    TIER_REQUIRED_REASON,
    TierCeiling,
    refusal_response,
    write_tier_allowed,
)
from creek_mcp.vault_index import FRAGMENTS_SUBDIR, in_subtree, read_through_index

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from creek.ingest.base import Ingestor
    from creek.ingest.pipeline import IngestRunResult

    # The ingest runner seam — production is ``run_ingest``; tests inject a
    # stub to exercise the failure path.
    _Runner = Callable[..., IngestRunResult]

    # Fills an export scratch directory from the upload's bytes and names the
    # export: ``(source_type, ingest_root)``, or a content-free refusal reason.
    _Unpacker = Callable[[bytes, Path], tuple[str, Path] | str]

TOOL_NAME = "creek.upload"

CONFIG_UNAVAILABLE_PREFIX = "upload unavailable: "
"""How an upload to a vault whose settings cannot be loaded is refused."""

MAX_UPLOAD_BYTES: Final[int] = 10 * 1024 * 1024
"""Largest decoded document this tool will stage."""

_MAX_ENCODED_CHARS: Final[int] = 4 * ((MAX_UPLOAD_BYTES + 2) // 3)
"""Pre-decode guard on the base64 string.

Base64 of *N* bytes is exactly ``4 * ceil(N / 3)`` characters, and
``validate=True`` rejects embedded whitespace, so any longer string MUST
decode above :data:`MAX_UPLOAD_BYTES`. Checking the encoded length first is
what stops a remote caller forcing a 100 MB allocation to learn that its
upload was too big.
"""

MAX_ENCODED_UPLOAD_CHARS: Final[int] = _MAX_ENCODED_CHARS
"""The pre-decode guard on a base64 payload, for the bundle route (#2309).

The same bound :func:`upload_tool` applies, published so
:mod:`creek_mcp.tools.upload_bundle` refuses an oversize bundle by exactly the
rule an oversize document meets, rather than by a restated formula.
"""

# Where uploaded fragments are routed by the writer — recorded as the audit
# ``created_path``. Deliberately dir-level (matching ingest_tool) rather than
# per-platform: a per-platform table here would duplicate and drift from
# ``creek/vault/writer.py``'s own routing map.
_FRAGMENT_ROUTING_DIR = Path("01-Fragments")


MANIFEST_STATUS: Final[str] = "manifest"
"""``status`` of an upload recognised as a Substack export manifest (#2123).

Neither ``ok`` nor a refusal: the file was understood and kept, but as the
metadata a later post upload is dated from, never as a fragment — so there is
no ``fragment_id`` to report. See :func:`_manifest_outcome`.
"""

SUBSTACK_SOURCE_TYPE: Final[str] = "substack"
"""The :data:`creek.ingest.INGESTOR_REGISTRY` key of a loose Substack file."""

SUBSCRIBER_DATA_REASON: Final[str] = (
    "this file is a Substack subscriber list, which Creek deliberately skips"
)
"""Refusal for a loose Substack subscriber CSV (#2133).

``email_list*.csv`` and the per-post ``*.delivers.csv`` / ``*.opens.csv`` hold
other people's email addresses. A zipped export drops them during discovery;
sent loose, each is refused with this reason, and nothing is staged or
written. A *constant*, naming neither the file nor anything in it, so the HTTP
adapter can recognise it by equality and answer ``415 unsupported_source`` —
the terminal, non-5xx outcome a client counts as skipped rather than failed.
"""

ARCHIVE_NO_FRAGMENTS_REASON: Final[str] = (
    "the archive was recognised as an export but produced no fragments"
)
"""Refusal for an archive Creek identified but could read no content from.

The archive twin of the single-file ``produced no fragment`` backstop, and a
*constant* rather than an f-string so the HTTP adapter can recognise it: it is
a caller-fixable outcome (an export that was emptied, or truncated before it
was zipped), not the server fault the single-file backstop's fall-through
treats it as.
"""

IF_EXISTS_REPLACE: Final[str] = "replace"
"""``if_exists`` default: a different document under a held id replaces it (#2308).

Today's behaviour, and the only one before contract 0.57: the same
``external_id`` updates its fragment in place.
"""

IF_EXISTS_REFUSE: Final[str] = "refuse"
"""``if_exists`` value that refuses to replace a different document (#2308).

On the single-document path, an upload that would have answered ``updated``
is refused with :data:`DOCUMENT_EXISTS_REASON` instead, and nothing is
written. ``created`` and ``unchanged`` are answered exactly as under
:data:`IF_EXISTS_REPLACE`. The archive, loose-export and Substack-manifest
paths never replace anything, so there it changes nothing.
"""

IF_EXISTS_CHOICES: Final[frozenset[str]] = frozenset(
    {IF_EXISTS_REPLACE, IF_EXISTS_REFUSE}
)
"""Every ``if_exists`` this tool accepts; anything else is a malformed call."""

DOCUMENT_EXISTS_REASON: Final[str] = (
    "a different document is already held under this external_id"
)
"""Refusal for ``if_exists="refuse"`` over a held, different document (#2308).

A *constant*, naming neither the id, the filename, a hash nor which bytes
differ, so the HTTP adapter recognises it by exact equality and answers
``409 document_exists``. Reached only below the write-ceiling gate, the #970
overwrite gate and the one-id-one-extension rule, so it tells a caller only
what a caller admitted to that id's content could already learn.
"""

UNKNOWN_IF_EXISTS_REASON: Final[str] = "if_exists must be replace or refuse"
"""Refusal for an ``if_exists`` outside :data:`IF_EXISTS_CHOICES` (#2308).

A malformed call, refused unaudited before anything is decoded, exactly as an
unknown ``tier`` is.
"""

STAGED_UPLOAD_WITHDRAWN_REASON: Final[str] = "staged upload withdrawn"
"""Refusal for a staged item erased after the drain read it (#2129).

Only the drain passes ``staged_seq``, so only the drain can meet it, and it
ends that job ``purged`` or, without an erasure mark, with no code. A
*constant* that names nothing about the document.
"""

NOT_A_LOOSE_DOCUMENT_REASON: Final[str] = (
    "this bundle member is an export or a manifest, not a loose document; "
    "send it alone to /v1/uploads"
)
"""Refusal for a bundle member a lone upload would not ingest as a document (#2309).

An export archive, a loose export ``.json`` or a Substack ``posts.csv``
manifest takes a ledger-free or metadata path on ``/v1/uploads``, never the
single-document one a bundle member must take. A *constant*, naming nothing
about the member, so the bundle route answers it ``unsupported_source`` by
exact equality.
"""

_ARCHIVE_PARTIAL_TEMPLATE: Final[str] = (
    "This archive's {source_type} export held {discovered} source document(s); "
    "{failed} of them could not be read and were skipped. {written} "
    "fragment(s) were written from the rest."
)
"""The partial-failure advisory, in counts and a source type and nothing else.

Requirement 6 of #1525 is that a partial ingest *says so* — 900 of 1000
conversations landing must not be reported as a plain success. It is stated in
tallies because this string crosses a tier ceiling: the pipeline's own
``errors`` name the file that failed to parse, and an archive member's name is
the caller's content. So the count travels and the names do not, which is the
same trade :attr:`creek.ingest.pipeline.IngestRunResult.ceiling_safe_warnings`
already makes.
"""


def _upload_staged_path(vault_path: Path, external_id: str, filename: str) -> Path:
    """Return the stable staged path this ``(external_id, filename)`` maps to.

    Pure — it computes, and never creates. Split out for the same reason
    :func:`creek_mcp.tools.journal._staged_path` was (#970): the overwrite
    gate has to derive the ledger source key *before* deciding whether the
    caller may write anything at all.

    Args:
        vault_path: Vault root.
        external_id: The caller's idempotency key.
        filename: The caller's original filename; only its extension survives.

    Returns:
        ``<vault>/00-Creek-Meta/adepthood/uploads/<safe stem><safe suffix>``.
    """
    stem = safe_stem(external_id)
    return vault_path / UPLOAD_STAGING_RELDIR / f"{stem}{safe_suffix(filename)}"


def _stage_upload(
    vault_path: Path, external_id: str, filename: str, raw: bytes
) -> Path:
    """Write *raw* to its stable staged path and return it, skipping no-op writes.

    The identical-bytes short-circuit avoids a pointless write on an
    idempotent re-send: an ingestor without an embedded date derives its parse
    timestamp from the file's ``st_mtime``, and
    :func:`creek.ingest.base.generate_fragment_id` hashes that timestamp, so
    rewriting the same bytes would bump the mtime and derive a different id.

    It is no longer load-bearing against *duplication*, and this docstring
    should not be read as claiming otherwise. Uploads run under a borrowed
    ledger (``UPLOAD_LEDGER_SOURCE``), and since #1329
    ``write_fragment_idempotent`` assigns ``fragment.id = record.fragment_id``
    on **every** branch — including the unchanged one, which previously wrote
    whatever id had just been derived. A shifted derivation is therefore
    absorbed by the ledger rather than turning into an orphan. Keeping the
    short-circuit is still worth it; keeping a comment that asserts a hazard
    the ledger now closes is how the hazard gets reopened.

    Args:
        vault_path: Vault root.
        external_id: The caller's idempotency key.
        filename: The caller's original filename.
        raw: The decoded document bytes, written verbatim in binary mode.

    Returns:
        The staged path, whose bytes now equal *raw*.
    """
    staged = _upload_staged_path(vault_path, external_id, filename)
    staged.parent.mkdir(parents=True, exist_ok=True)
    if staged.is_file() and staged.read_bytes() == raw:
        return staged
    staged.write_bytes(raw)
    return staged


def _resolve_fragment_ids(vault_path: Path, staged: Path) -> list[str]:
    """Return every fragment id the upload ledger maps this staged file to.

    Plural since #1305. One staged document can hold several independently
    identified units — an uploaded ``.xlsx`` routes to ``SpreadsheetIngestor``,
    which emits one fragment per sheet and ledgers each under its own
    ``<staged path>#<sheet>`` key. The singular predecessor asked
    :meth:`~creek.ingest.ledger.SourceLedger.get` for the bare staged path
    and got ``None`` for exactly those uploads, and every one of this
    module's four callers reads a ``None`` as *this id owns nothing*:

    * :func:`_refuse_unadmitted_overwrite` would compute ``existing=None``
      and admit a caller at ``ceiling=open`` to overwrite an intimate
      workbook — the #970 gate defeated;
    * :func:`_discard_unreferenced` would unlink a staged workbook that N
      live fragments still reach through ``origin_key``, which is the RTBF
      sweep's only route to those bytes;
    * :func:`_refuse_extension_conflict` would report no conflict and fork
      one ``external_id`` onto two live fragments;
    * the response and audit entry would name one sheet out of N.

    Args:
        vault_path: Vault root.
        staged: The staged file's path.

    Returns:
        The mapped fragment ids in ledger-key order, or ``[]`` when the
        ledger knows nothing about this staged file.
    """
    ledger = SourceLedger.load(vault_path, source=UPLOAD_LEDGER_SOURCE)
    base_key = derive_source_key(str(staged), vault_path)
    return [record.fragment_id for _key, record in ledger.records_for(base_key)]


def _existing_tier(vault_path: Path, fragment_ids: list[str]) -> PrivacyTier:
    """Return the most sensitive CURRENT vault tier across *fragment_ids*.

    A deliberate local twin of :func:`creek_mcp.tools.journal._existing_tier`,
    whose docstring carries the full rationale (read the tier out of the
    vault, not off the caller's argument; reduce an empty tier set to
    ``INTIMATE``; look the ids up by id, so the refusal cannot leak *where*
    the protected fragment sits through timing). It is not imported from
    there because each tool module must itself call
    :func:`creek_mcp.read_gate.refuse_above_ceiling` for the read-gate
    manifest's AST check; de-duplicating the pair into a shared helper is a
    follow-up, not a change to make while the gate ordering is in flight.

    Takes the whole set an ``external_id`` owns rather than one id, because
    the same id can hold staged files under several extensions and the gate
    must rank against the most sensitive of them.

    **An id lookup, not a walk (#2327).** The tiers come from the sidecar
    index: every fresh row carrying one of the ids under ``01-Fragments``,
    ranked by its ``declared_tier``, without a whole-corpus refresh first.
    This is the journal gate's reading since #1081, and its strictness is the
    same:

    * :meth:`~creek.vault.index.VaultIndex.find` stats each row carrying the
      id and re-reads any whose file changed, so a tier raised outside Creek
      is seen by the very next call.
    * Ids with no fresh row add no tier, and a set with none at all reduces to
      ``INTIMATE``.
    * When the index cannot answer, the walk runs
      (:func:`creek_mcp.vault_index.read_through_index`), never an "allow".
    * The gate never builds an index (``create=False``): a refused upload
      writes nothing into the vault, so a vault with no index yet is walked,
      as before, until a route that may write builds one.

    It used to call :func:`~creek.classify.privacy_filter.source_tiers`
    directly, which stats and parses every fragment file on every update and
    idempotent re-send: about 14 seconds at 35,000 fragments.

    Args:
        vault_path: Vault root.
        fragment_ids: Every id the upload ledger resolved for this
            ``external_id``.

    Returns:
        The most sensitive current tier, or ``INTIMATE`` when none of the ids
        resolves to a readable fragment.
    """
    tiers = read_through_index(
        vault_path,
        lambda index: [
            PrivacyTier(row.declared_tier)
            for fragment_id in fragment_ids
            for row in in_subtree(index.find(fragment_id), FRAGMENTS_SUBDIR)
        ],
        lambda: source_tiers(vault_path, fragment_ids),
        refresh=False,
        create=False,
    )
    return max_source_tier(tiers)


def _ledgered_names_for_id(vault_path: Path, external_id: str) -> dict[str, list[str]]:
    """Return the fragment ids the upload LEDGER holds for *external_id* (#1305).

    Grouped by staged filename, so a caller can ask both "does this id own
    anything" and "does it own something under a *different* extension".

    The ledger, not the staging directory, is the authority on what an
    ``external_id`` owns — and after #1305 the difference is a privacy
    ratchet rather than a nicety.

    Purging **one** sheet of an N-sheet upload deletes the shared staged
    workbook (that is the RTBF contract: the source bytes go) while the
    other N-1 sheet fragments stay live, still ledgered, still possibly
    ``intimate``. A survey keyed on :meth:`~pathlib.Path.iterdir` then sees
    an empty staging dir, reports that the id owns nothing, and lets a
    caller at ``ceiling=open`` through as a *creation*. The re-upload
    restages to the same deterministic path, ``write_fragment_idempotent``
    matches the surviving siblings by their intact ledger keys, and
    overwrites intimate fragments with the low-ceiling caller's bytes —
    reachable through two individually legitimate operations.

    A ledger record survives the file it points at, so this survey does not
    go blind at exactly the moment it matters.

    Tombed records are counted too (:meth:`~creek.ingest.ledger.SourceLedger.all_keys`,
    not ``live_keys``): a soft-tombed fragment still exists, under
    ``10-Liminal/Orphaned/``, and for a gate whose failure mode is
    *admitting* a caller, over-counting is the safe error.

    Args:
        vault_path: Vault root.
        external_id: The caller's idempotency key.

    Returns:
        Staged filename mapped to the fragment ids ledgered under it (the
        bare key and every ``…#<unit>`` child), ordered by ledger key.
        Empty when the ledger knows nothing about this id.
    """
    stem = safe_stem(external_id)
    staging = UPLOAD_STAGING_RELDIR.as_posix()
    grouped: dict[str, list[str]] = {}
    ledger = SourceLedger.load(vault_path, source=UPLOAD_LEDGER_SOURCE)
    for key in sorted(ledger.all_keys()):
        base, _unit = split_source_unit(key)
        parent, _, name = base.rpartition("/")
        if parent != staging:
            continue
        if name != stem and not name.startswith(f"{stem}."):
            continue
        record = ledger.get(key)
        if record is not None:
            grouped.setdefault(name, []).append(record.fragment_id)
    return grouped


def _refuse_unadmitted_overwrite(
    vault_path: Path, external_id: str, filename: str, ceiling: TierCeiling
) -> dict[str, Any] | None:
    """Refuse an upload that would destroy content *ceiling* cannot read (#970).

    The tier surveyed is the **most sensitive** across every fragment this
    ``external_id`` already owns, not merely the one at the incoming
    extension's path. Surveying only the exact target path would let a caller
    at ``ceiling=open`` reach an id whose intimate fragment is staged under a
    different extension, and be admitted as a creation.

    Args:
        vault_path: Vault root.
        external_id: The caller's idempotency key.
        filename: Accepted for signature symmetry with the staging helpers;
            the survey is id-wide and deliberately does not depend on it.
        ceiling: The caller's admission ceiling.

    Returns:
        ``None`` when the write is admitted — including when the id maps to
        no ledger record at all, which is a *creation* and must keep working
        at every ceiling. Otherwise the canonical four-key refusal, which
        names neither the resolved fragment nor its tier.
    """
    del filename
    # Surveyed from the LEDGER, not from a staging-directory listing
    # (#1305). One staged workbook owns one fragment per sheet, so the
    # survey is a flat union over units; and a ledger record outlives the
    # staged file, so purging one sheet — which deletes the shared workbook
    # while its siblings stay live and intimate — cannot blind this gate.
    ids = list(
        chain.from_iterable(_ledgered_names_for_id(vault_path, external_id).values())
    )
    existing = None if not ids else _existing_tier(vault_path, ids)
    return refuse_above_ceiling(tool=TOOL_NAME, content_tier=existing, ceiling=ceiling)


def _discard_unreferenced(vault_path: Path, staged: Path) -> None:
    """Delete *staged* when the ingest it was written for produced no fragment.

    An ingest can refuse after the bytes are on disk — ``run_ingest`` reports
    ``written=0`` for content the binary heuristic drops or an extension no
    ingestor claims, and can report ``errors`` for a malformed document. The
    staged file is then left with **no ledger record**, and therefore no
    ``source.origin_key`` on any fragment.

    That is not merely untidy: the RTBF sweep finds staged bytes *through*
    ``origin_key`` (:meth:`creek.purge.engine.PurgeEngine._purge_staged_source_entry`),
    so an unreferenced staged file is unreachable by every purge the vault
    offers — a copy of the caller's document that survives the erasure meant
    to remove it. Deleting it here is what keeps "every staged upload is
    purgeable" true for the refusal paths as well as the happy one.

    Keyed on the ledger rather than on "did this call create the file", so a
    re-send whose ingest fails over an *already-recorded* staged file leaves
    that file alone — its fragment still references it.

    Args:
        vault_path: Vault root.
        staged: The staged path the failed ingest was pointed at.
    """
    # Deleted only when the ledger maps this staged path to NOTHING. A
    # workbook whose sheets are ledgered under `<path>#<sheet>` keys has an
    # empty *exact*-key lookup but a non-empty unit list, and unlinking it
    # would destroy the bytes N live fragments still reach through
    # `origin_key` (#1305).
    if not _resolve_fragment_ids(vault_path, staged):
        staged.unlink(missing_ok=True)


def _refuse_extension_conflict(
    vault_path: Path, external_id: str, filename: str, ceiling: TierCeiling
) -> dict[str, Any] | None:
    """Refuse a re-send that would fork *external_id* onto a second extension.

    The contract is that one ``external_id`` maps to one fragment. Because the
    ingestor is chosen from the staged file's suffix, the staged path — and so
    the ledger key — must carry that suffix, so a re-send under a different
    extension lands on a path with no ledger record and reads as a *creation*.
    The result would be two live fragments for one id, with the earlier one's
    staged bytes orphaned: still on disk, but no longer reachable from the
    ``fragment_id`` the caller holds, so a purge by that id leaves them behind.

    Refusing is the honest resolution. Genuinely re-typing a document means
    purging the existing fragment or choosing a new id, and either is one
    explicit call the caller can make.

    Runs **after** the #970 gate so it cannot answer a question that gate would
    have refused: the existence of a conflicting upload is disclosed only to a
    caller already admitted to that id's content.

    Args:
        vault_path: Vault root.
        external_id: The caller's idempotency key.
        filename: The caller's original filename, whose extension decides the
            staged path.
        ceiling: The caller's admission ceiling, echoed in the refusal.

    Returns:
        ``None`` when no conflicting extension is staged, otherwise a
        structured refusal naming the extension already bound to the id.
    """
    target = _upload_staged_path(vault_path, external_id, filename)
    # Ledger-backed only, and now read straight off the ledger rather than
    # off a directory listing (#1305). An unreferenced staged file is not a
    # fragment anyone can purge, so treating it as a conflict would refuse
    # with a remedy — "purge the existing fragment" — that cannot be carried
    # out. Conversely a ledgered fragment whose staged bytes a sibling's
    # purge already removed IS still a conflict, and a listing-based survey
    # would miss exactly that case.
    conflicting = [
        name
        for name in _ledgered_names_for_id(vault_path, external_id)
        if name != target.name
    ]
    if not conflicting:
        return None
    bound = ", ".join(
        sorted({Path(name).suffix or "(no extension)" for name in conflicting})
    )
    return refusal_response(
        tool=TOOL_NAME,
        ceiling=ceiling,
        reason=(
            f"external_id is already bound to {bound}; re-sending it as "
            f"{target.suffix or '(no extension)'} would create a second fragment "
            "and orphan the first one's staged bytes. Purge the existing fragment "
            "or use a new external_id."
        ),
    )


def _refuse_with_audit(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    ceiling: TierCeiling,
    consumer: str,
    reason: str,
    created_tier: str | None = None,
) -> dict[str, Any]:
    """Record the attempt in the audit trail, then return its refusal.

    Every gate that fires *after* the call was well-formed enough to carry a
    tier audits before refusing, because the audit trail is how a
    privacy-tier violation would later be investigated.

    Args:
        vault_path: Vault root holding the MCP audit log.
        audit_args: The already-sanitised argument summary; the document
            bytes are never among its values.
        ceiling: The caller's admission ceiling, echoed in the refusal.
        consumer: Free-form consumer id for the audit log.
        reason: The refusal reason.
        created_tier: Tier of the content the call was attempting to write,
            recorded only once the attempt got as far as an ingest.

    Returns:
        The canonical four-key refusal payload.
    """
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args=audit_args,
        tier_ceiling=ceiling,
        consumer=consumer,
        created_tier=created_tier,
    )
    return refusal_response(tool=TOOL_NAME, ceiling=ceiling, reason=reason)


def _validated_upload(
    *,
    filename: str,
    external_id: str,
    content_base64: str,
    tier: str | None,
    ceiling: TierCeiling,
) -> PrivacyTier | dict[str, Any]:
    """Return the parsed upload tier, or the refusal a malformed call earns.

    Malformed calls refuse **without** an audit entry, mirroring ``save_tool``
    and :func:`creek_mcp.tools.journal._validated_entry_tier`: there is no
    meaningful tier to record yet.

    Args:
        filename: The caller's original filename.
        external_id: The caller's idempotency key.
        content_base64: The base64 payload, checked here only for emptiness.
        tier: The caller's declared tier, as the raw string it arrived as, or
            ``None`` when the caller named no tier at all. Absence is
            **refused, never defaulted** (#1494): only the caller knows what
            the document it is uploading holds, so a default here filed
            intimate-derived bytes in the clear — and did, until it was
            removed.
        ceiling: The caller's admission ceiling, echoed in a refusal.

    Returns:
        The parsed :class:`~creek.models.PrivacyTier`, or a structured
        refusal naming which malformation was found. None of the three
        reasons is derived from vault content, so none is an oracle.

        Their order is load-bearing and mirrors ``save_tool``'s — the
        argument-shape check first (there, an unknown ``target``), then the
        missing tier, then the parse. Hoisting the missing-tier guard above
        the blank check would answer a call that is wrong in both ways with
        the tier complaint, leaving nothing to prove a blank payload is
        refused at all.
    """
    if not filename.strip() or not external_id.strip() or not content_base64.strip():
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason="filename, external_id and content_base64 are required",
        )
    if tier is None:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason=TIER_REQUIRED_REASON,
        )
    try:
        return PrivacyTier(tier)
    except ValueError:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason=f"unknown tier {tier!r}",
        )


def _admit_payload(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    content_base64: str,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
) -> bytes | dict[str, Any]:
    """Return the decoded document bytes, or the refusal that stops them.

    The order is the feature. ``write_tier_allowed`` runs **before** the
    decode, so an ``intimate`` upload at ``ceiling=open`` never turns a byte
    of above-ceiling content into memory; the encoded-length guard runs
    before it too, so an oversize payload is refused without the allocation
    it was trying to force.

    Args:
        vault_path: Vault root holding the MCP audit log.
        audit_args: The sanitised argument summary for the audit trail.
        content_base64: The caller's base64 payload.
        upload_tier: The parsed tier the caller declared.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.

    Returns:
        The decoded bytes, or a structured refusal. A malformed payload
        refuses *without* an audit entry, like the other malformations.
    """
    if not write_tier_allowed(upload_tier, ceiling):
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=f"upload tier {upload_tier.value} exceeds the ceiling",
        )
    if len(content_base64) > _MAX_ENCODED_CHARS:
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=f"encoded upload exceeds the {MAX_UPLOAD_BYTES}-byte cap",
        )
    try:
        raw = base64.b64decode(content_base64, validate=True)
    except binascii.Error:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason="content_base64 is not valid base64",
        )
    if len(raw) > MAX_UPLOAD_BYTES:
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=f"decoded upload exceeds the {MAX_UPLOAD_BYTES}-byte cap",
        )
    return raw


def _ingest_outcome(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    staged: Path,
    filename: str,
    source_type: str,
    ingestor_cls: type[Ingestor],
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    run: _Runner | None,
) -> IngestRunResult | dict[str, Any]:
    """Run the ingest for the staged file, or return the refusal it earned.

    ``written == 0`` is a refusal, not a success. ``GenericIngestor`` returns
    no fragments for content its binary heuristic flags, and ``run_ingest``
    then reports ``written=0, errors=[]``, which is indistinguishable from
    success unless ``written`` is inspected. Reporting ``ok`` there would tell
    a caller its document is in the vault when the pipeline silently dropped
    it.

    It is a *backstop*, not the format gate. Since #1526 the extensions whose
    ``written=0`` was really a routing mistake — ``.json``, ``.zip`` and the
    rest of :data:`creek.ingest.gdrive._EXTENSION_ROUTES`' refusals — never
    reach here: they are refused above the staging write, with guidance, in
    place of the format-blind ``produced no fragment`` reason this branch
    can only offer.

    Args:
        vault_path: Vault root.
        audit_args: The sanitised argument summary for the audit trail.
        staged: The staged file to ingest.
        filename: The caller's name for it, which titles the note.
        source_type: Registry key chosen by ``route_to_ingestor``, or
            ``substack`` for a loose Substack post (#2123).
        ingestor_cls: The ingestor to run — the registry's class for
            *source_type*, or a single-post Substack ingestor.
        upload_tier: The tier declared for this content.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        run: Ingest-runner seam; ``None`` selects
            :func:`creek.ingest.pipeline.run_ingest`.

    Returns:
        The :class:`~creek.ingest.pipeline.IngestRunResult` on success, or a
        structured refusal.
    """
    runner = run if run is not None else run_ingest
    try:
        ocr = load_vault_config(vault_path).ocr
    except CONFIG_LOAD_FAILURES as exc:
        return config_unavailable_refusal(
            tool=TOOL_NAME,
            ceiling=ceiling,
            prefix=CONFIG_UNAVAILABLE_PREFIX,
            exc=exc,
        )
    try:
        result = runner(
            ingestor_cls=ingestor_cls,
            source_type=source_type,
            input_path=staged,
            vault_path=vault_path,
            ledger_source=UPLOAD_LEDGER_SOURCE,
            privacy_tier=upload_tier,
            ocr=ocr,
            source_name=filename,
        )
    except FileNotFoundError:
        return refusal_response(
            tool=TOOL_NAME, ceiling=ceiling, reason="vault unavailable"
        )
    except OcrConfigError:
        return refusal_response(
            tool=TOOL_NAME, ceiling=ceiling, reason=OCR_SETTINGS_REASON
        )
    if result.errors:
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=f"ingest failed: {result.errors[0]}",
            created_tier=upload_tier.value,
        )
    if result.written == 0:
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=f"{source_type} ingest produced no fragment from this file",
            created_tier=upload_tier.value,
        )
    return result


def _action_of(result: IngestRunResult) -> str:
    """Collapse the single-file run tally into one action word."""
    if result.created:
        return "created"
    if result.updated:
        return "updated"
    return "unchanged"


def _routed_source_type(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    external_id: str,
    filename: str,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
) -> str | dict[str, Any]:
    """Return the ingestor key for this upload, or the refusal it earned.

    Routes on the *derived* staged path rather than an already-written one,
    because :func:`_upload_staged_path` is pure: a refused ``.json`` must
    leave no staged bytes behind, and the surest way to guarantee that is to
    decide before :func:`_stage_upload` runs. The suffix is identical either
    way — ``_stage_upload`` derives its path from the same helper.

    Args:
        vault_path: Vault root holding the MCP audit log.
        audit_args: The sanitised argument summary for the audit trail.
        external_id: The caller's idempotency key.
        filename: The caller's original filename, whose extension decides
            the ingestor.
        upload_tier: The tier declared for this content, recorded on the
            refusal's audit entry.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.

    Returns:
        The :data:`creek.ingest.INGESTOR_REGISTRY` key on success, or the
        structured refusal carrying
        :class:`~creek.ingest.UnsupportedSourceError`'s guidance verbatim —
        the whole point of the gate is that the caller is told what to do
        instead.
    """
    try:
        return route_to_ingestor(_upload_staged_path(vault_path, external_id, filename))
    except UnsupportedSourceError as exc:
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=str(exc),
            created_tier=upload_tier.value,
        )


def _fragment_count(vault_path: Path) -> int:
    """Return how many fragment files the vault currently holds.

    Used only to decide an archive upload's ``action`` word. An archive runs
    ledger-free (see :func:`_archive_outcome`), so there is no per-unit record
    to compare against and ``write_fragment_idempotent`` reports ``created``
    for every fragment on every run — including a re-upload that wrote nothing
    new, because the writer's id dedup absorbed it silently. Counting the
    corpus on both sides of the run is what makes the reported word true.

    Args:
        vault_path: Vault root.

    Returns:
        The number of ``.md`` files under ``01-Fragments``, or ``0`` when that
        directory does not exist yet.
    """
    fragments = vault_path / _FRAGMENT_ROUTING_DIR
    if not fragments.is_dir():
        return 0
    return sum(1 for _path in fragments.rglob("*.md"))


def _unpacked_export(raw: bytes, root: Path) -> tuple[str, Path] | str:
    """Unpack *raw* under *root* and name the export it holds, or refuse.

    Args:
        raw: The archive's decoded bytes.
        root: The per-upload extraction directory, already created and empty.

    Returns:
        ``(source_type, ingest_root)`` on success, or the content-free refusal
        reason — one of :mod:`creek.ingest.archive`'s constants — as a plain
        string. A string return is the refusal; the tuple is the success. The
        two are told apart by type at the one call site rather than by an
        error-code convention, matching how every other helper in this module
        returns "value or refusal".
    """
    try:
        extract_archive(raw, root)
    except ArchiveRefusedError as refusal:
        return refusal.reason
    detected = detect_export_type(root)
    if detected is None:
        return UNRECOGNISED_EXPORT_REASON
    return detected


def _loose_export_unpacker(source_type: str) -> _Unpacker:
    """Return the "unpack" step for one loose export document (#2148).

    The archive path's seam for a file that needs no extraction: the bytes are
    written where *source_type*'s directory ingestor discovers them, under the
    same per-``external_id`` scratch directory an archive unpacks into. That
    directory being shared is what makes the two paths agree — a
    ``conversations.json`` sent loose derives the fragment ids the same file
    derives inside a ``.zip`` — and what gets the copy erased in
    :func:`_archive_outcome`'s ``finally``.

    Args:
        source_type: The export family
            :func:`creek.ingest.archive.detect_document_export_type` named.

    Returns:
        A callable with :func:`_unpacked_export`'s signature that cannot
        refuse: detection has already succeeded.
    """

    def unpack(raw: bytes, root: Path) -> tuple[str, Path]:
        """Lay *raw* out under *root* and name its export."""
        return source_type, lay_out_loose_export(source_type, raw, root)

    return unpack


def _archive_run(
    *,
    vault_path: Path,
    ingest_root: Path,
    source_type: str,
    upload_tier: PrivacyTier,
    run: _Runner | None,
) -> IngestRunResult:
    """Run the detected directory ingestor over the unpacked export.

    **Deliberately ledger-free** — no ``ledger_source``, which is the single
    most consequential decision in the archive path and the one a reviewer
    should check first. Borrowing ``UPLOAD_LEDGER_SOURCE`` here, as the
    single-file path does, is *destructive*: none of the four export ingestors
    emits a ``source_unit``, so every turn parsed out of one
    ``conversations.json`` composes the same ``origin_key``, and
    :func:`creek.ingest.pipeline.write_fragment_idempotent` then assigns each
    successive turn the first turn's id and overwrites it. Measured on a
    six-turn conversation: ``written=6`` reported, **one** file on disk. That
    is the #1305 collapse, reached by a different road.

    Ledger-free is also exactly what ``creek ingest --type chatgpt`` does —
    :func:`creek.ingest.pipeline.ledger_for_source` ledgers only ``markdown``
    — so the archive path produces the same corpus the CLI does. Identity
    comes from :func:`creek.ingest.base.generate_fragment_id`, which hashes
    the source path, timestamp and content; the extraction directory is
    derived from the ``external_id`` and is therefore stable across
    re-uploads, so the same archive sent twice derives the same ids and the
    writer's dedup makes the second send a no-op.

    Args:
        vault_path: Vault root.
        ingest_root: The directory :func:`detect_export_type` chose.
        source_type: The detected :data:`creek.ingest.INGESTOR_REGISTRY` key.
        upload_tier: The caller's declared tier, merged escalate-only onto
            every fragment by :func:`creek.ingest.intake.take_in`
            exactly as on the single-file path.
        run: Ingest-runner seam; ``None`` selects
            :func:`creek.ingest.pipeline.run_ingest`.

    Returns:
        The run's result.
    """
    runner = run if run is not None else run_ingest
    return runner(
        ingestor_cls=INGESTOR_REGISTRY[source_type],
        source_type=source_type,
        input_path=ingest_root,
        vault_path=vault_path,
        privacy_tier=upload_tier,
    )


def _archive_warnings(result: IngestRunResult, source_type: str) -> list[str]:
    """Return the ceiling-safe advisories an archive ingest earned.

    The run's own content-free advisories, plus the partial-failure line when
    documents inside the archive failed to parse. Requirement 6: a run that
    read 900 of 1000 conversations must say so rather than answer ``ok`` and
    let the caller believe it got everything.

    Args:
        result: The completed run.
        source_type: The detected export type, named in the advisory.

    Returns:
        Advisory strings, none of which names an archive member or a path.
    """
    advisories = result.ceiling_safe_warnings.copy()
    if result.errors:
        advisories.append(
            _ARCHIVE_PARTIAL_TEMPLATE.format(
                source_type=source_type,
                discovered=result.discovered,
                failed=len(result.errors),
                written=result.written,
            )
        )
    return advisories


def _archive_response(
    *,
    external_id: str,
    filename: str,
    timestamp: str | None,
    source_type: str,
    result: IngestRunResult,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    size_bytes: int,
    action: str,
) -> dict[str, Any]:
    """Assemble the success payload for an archive upload.

    Every key the single-file path publishes, so the HTTP projection needs no
    branch, plus three tallies an archive needs and one document does not:
    ``discovered`` / ``written`` / ``failed_documents``. They are counts, never
    the pipeline's ``errors`` strings, which interpolate the failing member's
    path.

    Args:
        external_id: The caller's idempotency key.
        filename: The caller's original filename.
        timestamp: Echoed back unchanged.
        source_type: The detected export type.
        result: The completed run.
        upload_tier: The declared tier.
        ceiling: The caller's admission ceiling.
        size_bytes: The archive's decoded size.
        action: ``created`` or ``unchanged`` for the corpus as a whole.

    Returns:
        The success payload.
    """
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": ceiling.value,
        "external_id": external_id,
        "filename": filename,
        "timestamp": timestamp,
        "source_type": source_type,
        "fragment_id": result.fragment_ids[0] if result.fragment_ids else None,
        "affected_fragment_ids": result.fragment_ids.copy(),
        "action": action,
        "tier": upload_tier.value,
        "size_bytes": size_bytes,
        "discovered": result.discovered,
        "written": result.written,
        "failed_documents": len(result.errors),
        "warnings": _archive_warnings(result, source_type),
    }


def _archive_outcome(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    external_id: str,
    filename: str,
    raw: bytes,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    timestamp: str | None,
    run: _Runner | None,
    unpack: _Unpacker | None = None,
) -> dict[str, Any]:
    """Unpack an export archive, ingest it, and delete every extracted byte.

    The archive's own bytes are **never staged**. The single-file path writes
    the upload verbatim under ``uploads/<stem><suffix>`` so the RTBF sweep can
    reach it through each fragment's ``origin_key``; an archive cannot take
    that shape, because the staging directory is documented flat precisely so
    the sweep's non-recursive walk can see everything in it, and an unpacked
    export is a tree. Rather than widen the sweep to a layout it was designed
    to exclude, this path leaves nothing behind to sweep: the extraction root
    is removed however the upload ends, success or refusal or exception.

    The whole unpack root — not merely this ``external_id``'s directory — is
    cleared on the way in as well, so a previous run killed between its
    extraction and its ``finally`` cannot leave another caller's export
    readable in the vault indefinitely.

    Args:
        vault_path: Vault root.
        audit_args: The sanitised argument summary for the audit trail.
        external_id: The caller's idempotency key, which names the extraction
            directory (via :func:`~creek_mcp.staged_names.safe_stem`) and so
            keeps derived fragment ids stable across re-uploads.
        filename: The caller's original filename, echoed in the response.
        raw: The archive's decoded bytes.
        upload_tier: The declared tier.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        timestamp: Echoed back unchanged.
        run: Ingest-runner seam.
        unpack: What fills the extraction directory and names the export.
            ``None`` selects :func:`_unpacked_export`, the ``.zip`` reader; a
            loose export document (#2148) passes the layout its ingestor
            expects instead, and shares everything else here.

    Returns:
        The success payload, or a structured four-key refusal.
    """
    # Scoped to THIS upload's own directory, never the shared parent.
    # Clearing the whole unpack root here destroyed a concurrently-running
    # upload's extraction tree: /v1/uploads runs this in a threadpool, so two
    # overlapping archive POSTs raced. The victim's valid export came back
    # either as UNRECOGNISED_EXPORT with an inapplicable remedy, or — when the
    # wipe landed after discovery — as status=ok with a smaller `written` and
    # NO advisory. Silent truncation reported as success, on the seeding path.
    #
    # exist_ok because the directory is deterministic per external_id: two
    # concurrent uploads of the SAME id previously interleaved as
    # A.rmtree, B.rmtree, A.mkdir, B.mkdir and the second raised
    # FileExistsError out of upload_tool, landing as a 500 for a caller's own
    # well-formed archive.
    unpack_root = vault_path / ARCHIVE_UNPACK_RELDIR
    root = unpack_root / safe_stem(external_id)
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    try:
        detected = (unpack if unpack is not None else _unpacked_export)(raw, root)
        if isinstance(detected, str):
            return _refuse_with_audit(
                vault_path=vault_path,
                audit_args=audit_args,
                ceiling=ceiling,
                consumer=consumer,
                reason=detected,
                created_tier=upload_tier.value,
            )
        source_type, ingest_root = detected
        before = _fragment_count(vault_path)
        try:
            result = _archive_run(
                vault_path=vault_path,
                ingest_root=ingest_root,
                source_type=source_type,
                upload_tier=upload_tier,
                run=run,
            )
        except FileNotFoundError:
            return refusal_response(
                tool=TOOL_NAME, ceiling=ceiling, reason="vault unavailable"
            )
        action = "created" if _fragment_count(vault_path) > before else "unchanged"
    finally:
        # This upload's tree only — see the entry comment. A sibling upload
        # may be mid-extraction under the same parent.
        shutil.rmtree(root, ignore_errors=True)

    # ``written == 0`` is a refusal here for the same reason it is on the
    # single-file path: a response of ``ok`` over an empty run tells the
    # caller its export is in the vault when nothing was read. Unlike that
    # path, a *partial* run is NOT a refusal — the fragments that landed are
    # real, and the shortfall travels as an advisory instead (#1525 req. 6).
    if result.written == 0:
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=ARCHIVE_NO_FRAGMENTS_REASON,
            created_tier=upload_tier.value,
        )
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args=audit_args,
        tier_ceiling=ceiling,
        consumer=consumer,
        created_path=str(_FRAGMENT_ROUTING_DIR),
        created_tier=upload_tier.value,
        affected_fragment_ids=result.fragment_ids.copy(),
    )
    return _archive_response(
        external_id=external_id,
        filename=filename,
        timestamp=timestamp,
        source_type=source_type,
        result=result,
        upload_tier=upload_tier,
        ceiling=ceiling,
        size_bytes=len(raw),
        action=action,
    )


def _admitted_upload_outcome(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    external_id: str,
    filename: str,
    raw: bytes,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    timestamp: str | None,
    run: _Runner | None,
    if_exists: str,
) -> dict[str, Any]:
    """Run gates 4-7 and the ingest for a decoded upload; call under the lock.

    **Must be called only while the vault content-mutation lock is held**
    (:func:`creek.vault.mutations.content_mutation_lock_path`), which
    :func:`upload_tool` takes once, directly above this call (#2069). That
    one hold is the point: ``creek classify`` escalates tiers under the same
    lock, so the tier the #970 gate reads here is still the tier on disk when
    the overwrite it admitted lands. Nothing below re-takes that lock —
    :func:`creek._fslock.vault_lock` is non-reentrant, so doing so would time
    out — and the writer's own ``.id-index.lock`` is only ever taken *inside*
    it, the order ``creek classify`` uses too.

    The body is :func:`upload_tool`'s gate ordering 4-7, verbatim and in the
    same order: the #970 overwrite gate, the extension-conflict check, the
    archive fork, the unsupported-format gate, then staging, ingest, the
    unreferenced-bytes discard and the success audit.

    Args:
        vault_path: Vault root.
        audit_args: The sanitised argument summary for the audit trail.
        external_id: The caller's idempotency key.
        filename: The caller's original filename.
        raw: The decoded document bytes, already admitted by gates 1-3.
        upload_tier: The parsed tier the caller declared.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        timestamp: The caller's upload time, echoed only.
        run: Ingest-runner seam; ``None`` selects
            :func:`creek.ingest.pipeline.run_ingest`.
        if_exists: :data:`IF_EXISTS_REPLACE` or :data:`IF_EXISTS_REFUSE`;
            honoured on the single-document path only, because the archive,
            loose-export and manifest paths never replace anything (#2308).

    Returns:
        :func:`upload_tool`'s success response, or a structured refusal.
    """
    refusal = _id_gate_refusal(
        vault_path=vault_path,
        audit_args=audit_args,
        external_id=external_id,
        filename=filename,
        ceiling=ceiling,
        consumer=consumer,
    )
    if refusal is not None:
        return refusal

    # The archive fork (#1525), below every privacy gate above it and above
    # the single-document format gate below it. Placed here, not earlier, so
    # an archive is admitted by exactly the gates a document is: the write
    # ceiling, the #970 overwrite gate on whatever this id already owns, and
    # the one-id-one-extension rule. Placed here, not later, so it is reached
    # before `route_to_ingestor` — which still refuses ``.zip``, correctly, as
    # a *single document*, and whose refusal was the only answer this surface
    # had until now.
    if is_supported_archive(filename):
        return _archive_outcome(
            vault_path=vault_path,
            audit_args=audit_args,
            external_id=external_id,
            filename=filename,
            raw=raw,
            upload_tier=upload_tier,
            ceiling=ceiling,
            consumer=consumer,
            timestamp=timestamp,
            run=run,
        )

    # The loose conversation export (#2148): a ``.json`` whose CONTENTS are a
    # ChatGPT, Claude or Discord export, or a Discord channel saved as a web
    # page (#2397), takes the archive path with a
    # one-file "unpack". Decided here, above the format gate, because that
    # gate's only answer for a ``.json`` is the refusal; a ``.json`` that
    # matches no export falls through to it and is refused exactly as before.
    loose_export = (
        detect_document_export_type(raw) if may_be_loose_export(filename) else None
    )
    if loose_export is not None:
        return _archive_outcome(
            vault_path=vault_path,
            audit_args=audit_args,
            external_id=external_id,
            filename=filename,
            raw=raw,
            upload_tier=upload_tier,
            ceiling=ceiling,
            consumer=consumer,
            timestamp=timestamp,
            run=run,
            unpack=_loose_export_unpacker(loose_export),
        )

    # The loose Substack export (#2123): a ``posts.csv`` manifest is kept as
    # metadata and never staged, and a post is routed by its content to the
    # Substack ingestor rather than by its extension to ``document``. Below
    # every privacy gate above, exactly as the archive fork is.
    # Its subscriber lists (#2133) are other people's addresses. The zip path
    # drops them in discovery; here they are refused by the same predicate,
    # above the staging write, so no byte of them reaches the vault. The
    # audit entry is the caller's own arguments and nothing else.
    if is_subscriber_csv(Path(filename)):
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=SUBSCRIBER_DATA_REASON,
        )
    if is_substack_manifest(filename, raw):
        return _manifest_outcome(
            vault_path=vault_path,
            audit_args=audit_args,
            external_id=external_id,
            filename=filename,
            raw=raw,
            upload_tier=upload_tier,
            ceiling=ceiling,
            consumer=consumer,
            timestamp=timestamp,
        )
    return _single_document_outcome(
        vault_path=vault_path,
        audit_args=audit_args,
        external_id=external_id,
        filename=filename,
        raw=raw,
        upload_tier=upload_tier,
        ceiling=ceiling,
        consumer=consumer,
        timestamp=timestamp,
        run=run,
        if_exists=if_exists,
    )


def _id_gate_refusal(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    external_id: str,
    filename: str,
    ceiling: TierCeiling,
    consumer: str,
) -> dict[str, Any] | None:
    """Run gate 4 — the #970 overwrite gate, then the extension rule — audited.

    Shared by :func:`_admitted_upload_outcome` and
    :func:`bundle_member_outcome`, so a bundle member is admitted to its id by
    exactly what a lone upload is.

    Args:
        vault_path: Vault root.
        audit_args: The sanitised argument summary for the audit trail.
        external_id: The caller's idempotency key.
        filename: The caller's original filename.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.

    Returns:
        ``None`` when both gates admit the write, otherwise the refusal.
    """
    # The #970 overwrite gate, above the staging write below it: a refusal
    # must leave the previously staged bytes intact as well as the fragment.
    # Its audit entry carries the caller's own arguments and nothing else —
    # no created_tier, no ids — because the resolved fragment id and the
    # protected tier must not enter a trail served onward through other
    # surfaces. Then, below it so a conflicting extension is disclosed only
    # to a caller already admitted to this id's content, and above the
    # staging write so the refusal leaves no second staged file behind, the
    # one-id-one-extension rule.
    refusal = _refuse_unadmitted_overwrite(
        vault_path, external_id, filename, ceiling
    ) or _refuse_extension_conflict(vault_path, external_id, filename, ceiling)
    if refusal is not None:
        MCPAuditLog(vault_path).append(
            tool=TOOL_NAME,
            args=audit_args,
            tier_ceiling=ceiling,
            consumer=consumer,
        )
    return refusal


def _not_a_loose_document_reason(filename: str, raw: bytes) -> str | None:
    """Return why a bundle member may not take the document path, or ``None``.

    The forks :func:`_admitted_upload_outcome` takes *instead of* the
    single-document path, decided by the same predicates: a Substack
    subscriber list is refused as a lone upload refuses it; an export archive,
    a loose export ``.json`` and a Substack manifest are refused with
    :data:`NOT_A_LOOSE_DOCUMENT_REASON`.

    Args:
        filename: The member's basename.
        raw: The member's bytes.

    Returns:
        The refusal reason, or ``None`` for a loose document.
    """
    if is_subscriber_csv(Path(filename)):
        return SUBSCRIBER_DATA_REASON
    loose_export = may_be_loose_export(filename) and detect_document_export_type(raw)
    if (
        is_supported_archive(filename)
        or loose_export
        or is_substack_manifest(filename, raw)
    ):
        return NOT_A_LOOSE_DOCUMENT_REASON
    return None


def bundle_member_outcome(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    external_id: str,
    filename: str,
    raw: bytes,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    timestamp: str | None,
    run: _Runner | None,
) -> dict[str, Any]:
    """Ingest one bundle member exactly as a lone upload of it would be (#2309).

    **Must be called under the vault content-mutation lock**, which
    :func:`creek_mcp.tools.upload_bundle.upload_bundle_tool` takes once for
    the whole bundle, as :func:`upload_tool` does for one document. The
    member's payload is already admitted (write-tier gate, size caps); from
    here it meets gates 4-7 in the lone order: the #970 overwrite gate and the
    one-id-one-extension rule, then — where a lone upload would fork to the
    archive, loose-export or manifest path — a refusal for this member alone,
    then the single-document path with ``if_exists`` ``replace``, so a re-sent
    member updates in place. A landed member is receipted for
    ``GET /v1/pipeline/status`` as a lone upload is.

    Args:
        vault_path: Vault root.
        audit_args: The member's sanitised argument summary.
        external_id: The member's idempotency key.
        filename: The member's basename; only its extension is trusted.
        raw: The member's bytes.
        upload_tier: The declared tier.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        timestamp: The caller's upload time, echoed only.
        run: Ingest-runner seam; ``None`` selects
            :func:`creek.ingest.pipeline.run_ingest`.

    Returns:
        :func:`upload_tool`'s single-document success, or a structured
        refusal.
    """
    refusal = _id_gate_refusal(
        vault_path=vault_path,
        audit_args=audit_args,
        external_id=external_id,
        filename=filename,
        ceiling=ceiling,
        consumer=consumer,
    )
    if refusal is not None:
        return refusal
    reason = _not_a_loose_document_reason(filename, raw)
    if reason is not None:
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=reason,
        )
    outcome = _single_document_outcome(
        vault_path=vault_path,
        audit_args=audit_args,
        external_id=external_id,
        filename=filename,
        raw=raw,
        upload_tier=upload_tier,
        ceiling=ceiling,
        consumer=consumer,
        timestamp=timestamp,
        run=run,
        if_exists=IF_EXISTS_REPLACE,
    )
    _record_receipts(vault_path, outcome, consumer)
    return outcome


def _holds_a_different_document(
    vault_path: Path, external_id: str, filename: str, raw: bytes
) -> bool:
    """Return whether *external_id* already holds a document other than *raw*.

    Called only after the one-id-one-extension rule has passed, so the only
    ledgered name this id can have is the staged path *filename* maps to. An
    id the ledger knows nothing about holds nothing — the upload is a
    creation. One it knows holds a different document when the staged bytes
    differ from *raw*, or are gone altogether (a sibling's purge can remove a
    staged file whose ledger record outlives it): the ingest is never run to
    find out whether the extracted text would have come out the same.

    Args:
        vault_path: Vault root.
        external_id: The caller's idempotency key.
        filename: The caller's original filename.
        raw: The decoded upload bytes.

    Returns:
        ``True`` when sending *raw* would replace a different document.
    """
    if not _ledgered_names_for_id(vault_path, external_id):
        return False
    staged = _upload_staged_path(vault_path, external_id, filename)
    return not staged.is_file() or staged.read_bytes() != raw


def _single_document_outcome(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    external_id: str,
    filename: str,
    raw: bytes,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    timestamp: str | None,
    run: _Runner | None,
    if_exists: str,
) -> dict[str, Any]:
    """Route, stage and ingest one document; call under the content lock.

    The single-document tail of :func:`_admitted_upload_outcome`: the
    unsupported-format gate, then — under ``if_exists="refuse"`` — the
    replacement refusal (#2308), then staging, ingest, the unreferenced-bytes
    discard and the success audit. The replacement refusal sits below every
    gate above it and above the staging write, so a refused upload leaves the
    staged bytes, ledger, fragment and index exactly as they were.

    Args:
        vault_path: Vault root.
        audit_args: The sanitised argument summary for the audit trail.
        external_id: The caller's idempotency key.
        filename: The caller's original filename.
        raw: The decoded document bytes.
        upload_tier: The parsed tier the caller declared.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        timestamp: The caller's upload time, echoed only.
        run: Ingest-runner seam; ``None`` selects
            :func:`creek.ingest.pipeline.run_ingest`.
        if_exists: :data:`IF_EXISTS_REPLACE` or :data:`IF_EXISTS_REFUSE`.

    Returns:
        :func:`upload_tool`'s success response, or a structured refusal.
    """
    route = _document_route(
        vault_path=vault_path,
        audit_args=audit_args,
        external_id=external_id,
        filename=filename,
        raw=raw,
        upload_tier=upload_tier,
        ceiling=ceiling,
        consumer=consumer,
    )
    if isinstance(route, dict):
        return route
    source_type, ingestor_cls = route

    if if_exists == IF_EXISTS_REFUSE and _holds_a_different_document(
        vault_path, external_id, filename, raw
    ):
        return _refuse_with_audit(
            vault_path=vault_path,
            audit_args=audit_args,
            ceiling=ceiling,
            consumer=consumer,
            reason=DOCUMENT_EXISTS_REASON,
        )

    staged = _stage_upload(vault_path, external_id, filename, raw)
    result = _ingest_outcome(
        vault_path=vault_path,
        audit_args=audit_args,
        staged=staged,
        filename=filename,
        source_type=source_type,
        ingestor_cls=ingestor_cls,
        upload_tier=upload_tier,
        ceiling=ceiling,
        consumer=consumer,
        run=run,
    )
    if isinstance(result, dict):
        _discard_unreferenced(vault_path, staged)
        return result
    return _document_success(
        vault_path=vault_path,
        audit_args=audit_args,
        staged=staged,
        result=result,
        external_id=external_id,
        filename=filename,
        timestamp=timestamp,
        source_type=source_type,
        upload_tier=upload_tier,
        ceiling=ceiling,
        consumer=consumer,
        size_bytes=len(raw),
    )


def _document_route(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    external_id: str,
    filename: str,
    raw: bytes,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
) -> tuple[str, type[Ingestor]] | dict[str, Any]:
    """Return the source type and ingestor for one document, or its refusal.

    A loose Substack post (#2123) — a ``<post_id>.<slug>.html`` name with
    Substack's markup, or listed in a manifest this tier may read — goes to a
    :func:`~creek.ingest.substack.single_post_ingestor`. Everything else goes
    through the unsupported-format gate (#1526) to the registry ingestor its
    extension names.

    Args:
        vault_path: Vault root.
        audit_args: The sanitised argument summary for the audit trail.
        external_id: The caller's idempotency key.
        filename: The caller's original filename.
        raw: The decoded document bytes.
        upload_tier: The tier declared for this content.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.

    Returns:
        ``(source_type, ingestor_cls)``, or the unsupported-format refusal.
    """
    post = substack_post_identity(filename, raw, load_manifest(vault_path), upload_tier)
    if post is not None:
        return SUBSTACK_SOURCE_TYPE, single_post_ingestor(post)
    # The unsupported-format gate (#1526), above the staging write: an
    # extension the ``generic`` fallback would flatten into one blob is
    # refused with a remedy, and refused before its bytes touch disk. It is
    # decidable from the caller's own filename, so it discloses nothing
    # about the vault; it sits below the #970 gate anyway, so it cannot
    # answer for an id whose content the ceiling may not read.
    routed = _routed_source_type(
        vault_path=vault_path,
        audit_args=audit_args,
        external_id=external_id,
        filename=filename,
        upload_tier=upload_tier,
        ceiling=ceiling,
        consumer=consumer,
    )
    if not isinstance(routed, str):
        return routed
    return routed, INGESTOR_REGISTRY[routed]


def _document_success(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    staged: Path,
    result: IngestRunResult,
    external_id: str,
    filename: str,
    timestamp: str | None,
    source_type: str,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    size_bytes: int,
) -> dict[str, Any]:
    """Audit a successful single-document ingest and build its response.

    Args:
        vault_path: Vault root.
        audit_args: The sanitised argument summary for the audit trail.
        staged: The staged file the ingest read.
        result: The completed run.
        external_id: The caller's idempotency key.
        filename: The caller's original filename.
        timestamp: Echoed back unchanged.
        source_type: The ingestor's registry key.
        upload_tier: The declared tier.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        size_bytes: The document's decoded size.

    Returns:
        :func:`upload_tool`'s success response.
    """
    # Every fragment the staged document produced, in ledger-key order, so
    # an RTBF request answered from this audit entry reaches all of them
    # (#1305). ``fragment_id`` keeps its singular contract by naming the
    # first in that order — deterministic across runs, and for the
    # one-fragment-per-file majority it is still simply *the* fragment.
    affected = _resolve_fragment_ids(vault_path, staged)
    fragment_id = affected[0] if affected else None
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args=audit_args,
        tier_ceiling=ceiling,
        consumer=consumer,
        created_path=str(_FRAGMENT_ROUTING_DIR),
        created_tier=upload_tier.value,
        affected_fragment_ids=affected,
    )
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": ceiling.value,
        "external_id": external_id,
        "filename": filename,
        "timestamp": timestamp,
        "source_type": source_type,
        "fragment_id": fragment_id,
        "affected_fragment_ids": affected,
        "action": _action_of(result),
        "tier": upload_tier.value,
        "size_bytes": size_bytes,
        # ``ceiling_safe_warnings``, never ``warnings``: it is the only ingest
        # advisory channel that may cross this boundary, because the operator
        # channel interpolates real vault fragment ids this caller's ceiling
        # may not admit. See the ``warn`` doctrine in creek/ingest/pipeline.py
        # for why that call is made at the producer (#1372). This is the
        # surface that most needs it — the collapsed-unit advisory reports
        # actual data loss and fires on the multi-sheet-workbook path.
        "warnings": result.ceiling_safe_warnings.copy(),
    }


def _manifest_outcome(
    *,
    vault_path: Path,
    audit_args: dict[str, Any],
    external_id: str,
    filename: str,
    raw: bytes,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    timestamp: str | None,
) -> dict[str, Any]:
    """Keep a Substack ``posts.csv`` as manifest rows, never as a fragment.

    The rows are merged into
    :data:`~creek.ingest.substack_loose.SUBSTACK_MANIFEST_RELPATH` at the
    declared tier, so a post uploaded afterwards is titled and dated from them
    when its own tier admits them. Nothing is staged and nothing is written
    under ``01-Fragments``; the call is audited with no affected fragment.

    Args:
        vault_path: Vault root.
        audit_args: The sanitised argument summary for the audit trail.
        external_id: The caller's idempotency key.
        filename: The caller's original filename.
        raw: The manifest's bytes.
        upload_tier: The declared tier, stored with every row.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        timestamp: Echoed back unchanged.

    Returns:
        The ``status: "manifest"`` response.
    """
    rows = parse_manifest_rows(raw)
    record_manifest(vault_path, rows, upload_tier)
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args=audit_args,
        tier_ceiling=ceiling,
        consumer=consumer,
        created_path=str(SUBSTACK_MANIFEST_RELPATH),
        created_tier=upload_tier.value,
        affected_fragment_ids=[],
    )
    return {
        "status": MANIFEST_STATUS,
        "tool": TOOL_NAME,
        "tier_ceiling": ceiling.value,
        "external_id": external_id,
        "filename": filename,
        "timestamp": timestamp,
        "source_type": SUBSTACK_SOURCE_TYPE,
        "manifest_posts": len(rows),
        "tier": upload_tier.value,
        "size_bytes": len(raw),
    }


def _content_lock(vault_path: Path, *, wait: bool) -> AbstractContextManager[None]:
    """Return the content-mutation lock, waited for or tried once (#2129).

    Args:
        vault_path: The vault root.
        wait: ``True`` for the default wait; ``False`` for one try.

    Returns:
        The unentered lock context.
    """
    path = content_mutation_lock_path(vault_path)
    if wait:
        return vault_lock(path)
    return vault_lock(path, timeout=NO_WAIT_LOCK_TIMEOUT_SECONDS)


def upload_tool(
    *,
    vault_path: Path,
    filename: str,
    content_base64: str,
    external_id: str,
    timestamp: str | None = None,
    tier: str | None = None,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
    run: _Runner | None = None,
    if_exists: str = IF_EXISTS_REPLACE,
    wait_for_lock: bool = True,
    staged_seq: int | None = None,
) -> dict[str, Any]:
    """Ingest one uploaded document — or one export ARCHIVE — as fragments.

    There is still deliberately **no** ``source_type`` override, and #1525 is
    what made that rule affordable rather than merely strict. The ``chatgpt``,
    ``claude``, ``discord`` and ``substack`` ingestors are directory-only —
    each bails on a non-directory input — so an override would let a caller
    name an ingestor that discovers nothing and have the silent no-op reported
    as a success. Until archives were accepted, honouring that rule also meant
    the four richest sources a person owns had no upload path at all; now a
    caller sends the platform's own ``.zip`` and the export type is decided
    from the archive's **contents**, by
    :func:`creek.ingest.archive.detect_export_type`, which is the same
    guarantee the missing override was protecting.

    The dispatch paths, then:

    * a ``.zip`` goes to :func:`_archive_outcome` — unpacked containment-first
      and under entry/byte bounds, identified from its contents, ingested by
      the matching directory ingestor, and erased from the vault before the
      call returns;
    * a ``.json`` whose contents are a ChatGPT, Claude or Discord export
      (#2148) takes that same path with nothing to unpack — the export type
      is again decided from the bytes, by
      :func:`creek.ingest.archive.detect_document_export_type`, never from
      the filename;
    * a loose Substack subscriber list (#2133) — ``email_list*.csv``,
      ``*.delivers.csv``, ``*.opens.csv`` — is refused with
      :data:`SUBSCRIBER_DATA_REASON` and never staged;
    * anything else keeps the single-document path: dispatch by extension
      through :func:`creek.ingest.route_to_ingestor`, and an extension that
      function refuses (any other ``.json``, ``.tar``, ``.doc``, …) refused
      here too, with its guidance, rather than flattened into one
      ``generic`` fragment (#1526).

    Args:
        vault_path: Vault root.
        filename: The caller's original filename. Only its extension is
            trusted, and only to choose an ingestor.
        content_base64: The document's bytes, base64-encoded. Never written
            to the audit log — see :func:`creek_mcp.audit.summarise_args`,
            which passes any string of 64 characters or fewer through
            verbatim, so a small document handed to it would be logged whole.
        external_id: The Adepthood-side stable id — the idempotency key. The
            same id updates in place (unless *if_exists* refuses it); a new id
            creates a new fragment. One id
            maps to exactly one fragment: because the ingestor is chosen from
            the staged file's extension, re-sending an id under a *different*
            extension is refused rather than allowed to fork into a second
            fragment that would orphan the first one's staged bytes.
        timestamp: ISO-8601 upload time, accepted for contract symmetry with
            ``creek.journal`` and echoed in the response only. It is **not**
            written into the staged file — a binary document has nowhere to
            put it — so the fragment's timestamp comes from the ingestor.
        tier: The document's privacy tier (``open``/``personal``/``intimate``).
            **Required**: it has no default, and omitting it is refused rather
            than filled in as ``open`` (#1494). Only the caller knows what the
            document holds, so a default here staged and filed
            intimate-derived bytes in the clear.
        privacy_tier_ceiling: The caller's admission ceiling — an upload whose
            tier exceeds it is refused, not downgraded, and so is an update
            that would overwrite a fragment the ceiling could not read.
        consumer: Free-form consumer id for the audit log.
        run: Ingest-runner seam; production passes ``None`` and gets
            :func:`creek.ingest.pipeline.run_ingest`.
        if_exists: What to do when *external_id* already holds a different
            document (#2308). :data:`IF_EXISTS_REPLACE`, the default, updates
            it in place, as every upload always has. :data:`IF_EXISTS_REFUSE`
            refuses with :data:`DOCUMENT_EXISTS_REASON`, audited, and leaves
            the staged bytes, ledger, fragment and index exactly as they were;
            a first upload still answers ``created`` and identical bytes still
            answer ``unchanged``. "Different" is decided on the decoded bytes
            against those already staged for the id, before anything is
            staged, so differing bytes are refused without an ingest. The
            check runs below the write-ceiling gate, the #970 overwrite gate
            and the one-id-one-extension rule, inside the same content lock
            as the write. On the archive, loose-export and Substack-manifest
            paths it is accepted and changes nothing: they never replace.
            Any other value is refused unaudited with
            :data:`UNKNOWN_IF_EXISTS_REASON`.
        wait_for_lock: Whether to wait for a held content-mutation lock, up
            to :data:`~creek._fslock.DEFAULT_LOCK_TIMEOUT_SECONDS`, before
            refusing busy. ``POST /v1/uploads`` passes ``False`` from contract
            0.59, so an upload meeting a held lock is staged at once rather
            than holding a request thread for the wait (#2129).
        staged_seq: The :attr:`~creek.ingest.staged_uploads.StagedUpload.seq` of
            the staged item being run, when the drain is the caller; ``None``
            otherwise. Under the lock, a write is refused busy, unaudited and
            with nothing written, while an earlier staged upload of
            *external_id* is still pending (#2129): it would land first and be
            overwritten by the older copy. And a staged item no longer in
            the store — erased by a purge after the drain read it — is
            refused with :data:`STAGED_UPLOAD_WITHDRAWN_REASON`, unaudited
            and with nothing written: the bytes the drain holds are a
            document the owner has had erased.

    Returns:
        For an archive or a recognised loose export, the same keys plus
        ``discovered`` / ``written`` / ``failed_documents``, and a
        ``warnings`` list that names the shortfall
        in counts when only part of the export could be read.

        ``{status, tool, tier_ceiling, external_id, filename, timestamp,
        source_type, fragment_id, affected_fragment_ids, action, tier,
        size_bytes, warnings}`` on
        success (``action`` ∈ ``created``/``updated``/``unchanged``;
        ``warnings`` is the run's content-free advisory channel, an empty list
        when the run was quiet), or a structured four-key refusal — carrying
        :data:`~creek_mcp.read_gate.GENERIC_ABOVE_CEILING_REASON`, naming
        neither the protected fragment nor its tier, when the overwrite gate
        fires (#970) — or carrying
        :data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON`, unaudited
        and with nothing staged, when another writer held the vault
        content-mutation lock past its bound (#2069; retry).
    """
    upload_tier = _validated_upload(
        filename=filename,
        external_id=external_id,
        content_base64=content_base64,
        tier=tier,
        ceiling=privacy_tier_ceiling,
    )
    # A non-tier answer is the refusal a malformed call earned; from here down
    # ``upload_tier`` is narrowed to the parsed tier.
    if not isinstance(upload_tier, PrivacyTier):
        return upload_tier
    if if_exists not in IF_EXISTS_CHOICES:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=UNKNOWN_IF_EXISTS_REASON,
        )

    # A missing vault is refused BEFORE anything can recreate it. ``run_ingest``
    # would eventually raise ``FileNotFoundError`` and yield the same refusal,
    # but not before ``_stage_upload``'s ``mkdir(parents=True)`` had rebuilt the
    # staging tree and written the caller's bytes into a vault this very
    # response calls unavailable — ``SourceLedger.load`` returns an EMPTY ledger
    # rather than raising when the vault is gone, so the #970 gate reads the
    # call as a creation and admits it. Every other refusal here is
    # side-effect-free; this one was not. It is also above the audit append,
    # which would otherwise mint ``00-Creek-Meta/audit/`` in the same way.
    if not vault_path.is_dir():
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason="vault unavailable",
        )

    # The payload is represented by its LENGTH and nothing else. Putting
    # ``content_base64`` in here would put the document in the audit log.
    audit_args = {
        "filename": filename[:64],
        "external_id": external_id[:64],
        "tier": tier,
        "encoded_len": len(content_base64),
    }
    raw = _admit_payload(
        vault_path=vault_path,
        audit_args=audit_args,
        content_base64=content_base64,
        upload_tier=upload_tier,
        ceiling=privacy_tier_ceiling,
        consumer=consumer,
    )
    if not isinstance(raw, bytes):
        return raw

    with ExitStack() as hold:
        # ACQUISITION only (#2069). Everything under the hold may raise its own
        # VaultLockTimeoutError — the writer's `.id-index.lock` — after
        # `_stage_upload` has written; that must propagate as it always has,
        # not be reported as a busy vault over bytes that are already staged.
        try:
            hold.enter_context(_content_lock(vault_path, wait=wait_for_lock))
        except VaultLockTimeoutError:
            return _busy(privacy_tier_ceiling)
        # Under the lock, so the drain cannot finish the earlier copy between
        # this check and the write it guards (#2129).
        if staged_seq is not None and not is_staged(
            vault_path, external_id, staged_seq
        ):
            return refusal_response(
                tool=TOOL_NAME,
                ceiling=privacy_tier_ceiling,
                reason=STAGED_UPLOAD_WITHDRAWN_REASON,
            )
        if pending_before(vault_path, external_id, staged_seq):
            return _busy(privacy_tier_ceiling)
        outcome = _admitted_upload_outcome(
            vault_path=vault_path,
            audit_args=audit_args,
            external_id=external_id,
            filename=filename,
            raw=raw,
            upload_tier=upload_tier,
            ceiling=privacy_tier_ceiling,
            consumer=consumer,
            timestamp=timestamp,
            run=run,
            if_exists=if_exists,
        )
        _record_receipts(vault_path, outcome, consumer)
        return outcome


def _busy(ceiling: TierCeiling) -> dict[str, Any]:
    """Return the unaudited busy refusal; nothing has been staged or written.

    Args:
        ceiling: The caller's admission ceiling, echoed.

    Returns:
        The structured refusal carrying
        :data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON`.
    """
    return refusal_response(
        tool=TOOL_NAME, ceiling=ceiling, reason=CONTENT_MUTATION_BUSY_REASON
    )


def _record_receipts(vault_path: Path, outcome: dict[str, Any], consumer: str) -> None:
    """Receipt a landed upload for ``GET /v1/pipeline/status`` (#2124).

    Only an upload that wrote or updated something is receipted: a refusal
    landed nothing, and an ``unchanged`` re-send landed nothing *new*, so its
    earlier receipt — and every stage that has run since — still stands.
    Called under the content-mutation hold, so the receipt's instant is before
    any classify or link pass that later takes the lock.

    Args:
        vault_path: Vault root.
        outcome: :func:`_admitted_upload_outcome`'s return dict.
        consumer: The authenticated caller.
    """
    if outcome.get("status") != "ok" or outcome.get("action") == "unchanged":
        return
    record_upload_receipts(
        vault_path,
        consumer=consumer,
        external_id=str(outcome["external_id"]),
        filename=str(outcome["filename"]),
        tier=str(outcome["tier"]),
        fragment_ids=list(outcome["affected_fragment_ids"]),
        at=datetime.now(UTC),
    )
