"""Vault-side fragment reader — single source of truth for loading fragments.

The classify engine, review runner, and link engine all walk
``<vault>/01-Fragments/`` looking for files that parse as Creek
fragments. They differ only in what they want back:

- the classify engine needs ``(fragment, body, raw_metadata)`` so it
  can rewrite the file with updated frontmatter while preserving any
  non-Fragment keys;
- the review runner builds a :class:`ReviewEntry` around the same
  triple plus the source path;
- the link engine just needs the :class:`Fragment` itself.

Before this module existed the three sites carried independent copies
of the same three-step validation chain (``frontmatter.load`` → check
``type == "fragment"`` → :meth:`Fragment.model_validate`). A schema
change to :class:`Fragment` or a rename of the ``type`` sentinel
would have required keeping three implementations in lock-step. The
helpers here remove that drift risk by exposing one validation path. Callers
either load a document here or pass an already-parsed request snapshot, then
project the result into whatever shape they need.
"""

from __future__ import annotations

import logging
from pathlib import Path  # noqa: TC003  # no issue: runtime use in type hints
from typing import TYPE_CHECKING, Final

import frontmatter
import yaml
from pydantic import ValidationError

from creek._containment import contained_markdown
from creek.models import Fragment
from creek.vault.tier_reading import as_private_as

if TYPE_CHECKING:
    from collections.abc import Iterable

    from creek.models import PrivacyTier

logger = logging.getLogger(__name__)

FRONTMATTER_LOAD_ERRORS: Final[tuple[type[Exception], ...]] = (
    OSError,
    TypeError,
    ValueError,
    yaml.YAMLError,
)
"""What a hand-edited or corrupt vault file raises out of ``frontmatter.load``.

The one definition of "this file's frontmatter is unreadable", shared by every
loader in the package. A second, drifting copy of that answer is the bug this
constant exists to end: the tree carried three different tuples —
``(OSError, ValueError)``, ``(OSError, ValueError, yaml.YAMLError)``, and
:func:`creek.vault.links.read_header_meta`'s wider set — and a note that
crashed one walk was skipped by another.

Widens the house ``(OSError, ValueError, yaml.YAMLError)`` tuple with
``TypeError``, which is load-bearing and must never be dropped:
``frontmatter.load`` ends in ``Post(content, handler, **metadata)``, so a
header carrying a **non-string key** — a bare YAML date (``2024-05-01:``), a
bool (``true:``), or an int (``1:``), all three valid ``SafeLoader`` output and
all three plausible in a hand-authored Obsidian note — raises a plain
``TypeError: keywords must be strings`` that no other tuple in the tree caught
(#1475, #924; precedent PR #927 / issue #847).

``UnicodeDecodeError`` is a ``ValueError`` subclass and is therefore covered
deliberately: a file whose *body* carries non-UTF-8 bytes fails at read time,
before its (possibly byte-clean ASCII) frontmatter is ever parsed.

**Wrap the load statement, nothing else.** ``TypeError`` is the most common
symptom of a genuine programming error, so a tuple this wide around a loop body
— or around a ``model_validate`` call — would swallow real bugs and turn them
into silent skips.

Nearly every use in this package brackets a bare
``frontmatter.load``/``loads`` call and nothing else. The exceptions are
enumerated exhaustively here — :func:`iter_vault_fragments` below,
:func:`creek.classify.review_runner._read_entry`,
:func:`creek.author.checks._scan_subtree_for_cited`,
:func:`creek.author.checks._raw_tiers`,
:func:`creek.classify.praxis_writer._write_one`,
:func:`creek.link.link_engine._reload_member`, and
:func:`creek.classify.classify_engine._load_classifiable_fragment` — and they
bracket a single call to :func:`try_load_fragment` (or to
``classify_engine._read_fragment``, a thin alias for it) instead, because that
helper *is* their load. No tally of the remaining sites is written here on
purpose: a hand-counted number goes stale the moment a site moves (#1548 will
move several), and this paragraph carried a wrong one until #1546. Both
claims are instead checked mechanically by
``test_every_frontmatter_guard_brackets_exactly_one_load`` in
``tests/test_frontmatter_nonstring_key_guard.py``, which walks this package's
AST and fails if any guard brackets more than its load, or if a site outside
the four named above starts bracketing the helper. The extra surface
that buys is bounded and stated here rather than papered over: on top of the
load, ``try_load_fragment`` runs ``post.metadata.copy()``, one ``dict.get``,
and ``Fragment.model_validate``, whose own failure mode — ``ValidationError``,
a ``ValueError`` subclass — is already caught *inside* the helper and logged.
Nothing else in there can raise a member of this tuple without it being a real
bug, and no caller may widen the bracket further.

A reader that needs only the *metadata* should prefer
:func:`creek.vault.links.read_header_meta` over catching this at all: it parses
the header with ``yaml.safe_load`` and never splats, so the crash is
structurally impossible rather than merely handled.

Note that widening a guard converts a crash into a silent skip. #926 tracks
surfacing those skips to the operator, and must land after this.
"""

PARSER_FAULTS: Final[tuple[type[Exception], ...]] = (
    AttributeError,
    LookupError,
    MemoryError,
    RecursionError,
)
"""What PyYAML raises on a header beyond :data:`FRONTMATTER_LOAD_ERRORS` (#1406).

Its constructors index into the scalar they were handed, so
``draft: !!bool maybe`` is a ``KeyError``, ``n: !!int ''`` an ``IndexError`` and
``at: !!timestamp soon`` an ``AttributeError``. A header nested past the stack is
a ``RecursionError``, and one that expands its aliases without end a
``MemoryError``.

For a reader that must answer for *any* file, which used to say so with
``except Exception``: an import reading an export, or a whole-vault scan that
promises not to stop. Write
``except (*FRONTMATTER_LOAD_ERRORS, *PARSER_FAULTS)``. The rule above holds here
too, and matters more: **wrap the load, nothing else**.
"""

CORPUS_SUBDIRS: Final[tuple[str, ...]] = (
    "01-Fragments",
    "09-Reference",
    "11-Other-Authors",
)
"""The vault subtrees that hold Creek fragments, in walk order.

One definition with two consumers that must never disagree:

* the Writing Desk specialists gather their evidence from these subtrees
  (:func:`creek.author.agents._load_corpus`), and
* the HARD ``privacy_compliance`` leak gate resolves each cited fragment's tier
  by walking exactly the same ones
  (:func:`creek.author.checks._resolve_cited_tiers`).

While those were two separate literals the gate fell a subtree behind the
specialists it polices, and a draft could reproduce the protected body of an
``intimate`` fragment filed under ``09-Reference`` or ``11-Other-Authors`` and
still review as ``PASS`` (#1341). Anything that reads part of the corpus reads
this tuple; a second list is a second thing to forget to update.

Index 2 is the folder :data:`creek.vault.authors.OTHER_AUTHORS_DIR` already
names. That module is deliberately *not* imported here — the dependency inside
:mod:`creek.vault` runs toward the reader, not away from it — so the equality is
pinned by ``tests/test_vault_reader.py`` rather than by an import.
"""


def try_validate_fragment(metadata: dict[str, object], source: Path) -> Fragment | None:
    """Build a fragment from parsed metadata, or return ``None`` if invalid.

    This is the single schema-validation boundary for parsed vault documents.
    Callers that already own a parsed request snapshot use it directly;
    :func:`try_load_fragment` uses the same path after reading from disk.

    Args:
        metadata: Parsed front-matter mapping.
        source: Source path, used only in the content-free debug diagnostic.

    Returns:
        The validated fragment, or ``None`` for a non-fragment/schema mismatch.
    """
    if metadata.get("type") != "fragment":
        return None
    try:
        return Fragment.model_validate(metadata)
    except ValidationError:
        logger.debug("Skipping invalid fragment frontmatter: %s", source)
        return None


def try_load_fragment(
    md_file: Path,
) -> tuple[Fragment, str, dict[str, object]] | None:
    """Load a single fragment file, returning ``None`` for non-fragments.

    The function distinguishes two failure modes:

    * **Real I/O / parse failures** propagate as ``OSError``,
      ``ValueError``, or :class:`yaml.YAMLError` so the caller can
      record them on its summary's ``errors`` list.
    * **Non-fragment markdown** (no ``type: fragment`` field, or a
      schema mismatch) returns ``None`` so the caller silently skips
      it. Markdown notes coexist with fragments in a vault and aren't
      errors.

    Args:
        md_file: Path to a markdown file inside ``<vault>/01-Fragments``.

    Returns:
        ``(fragment, body, raw_metadata)`` for a valid Creek fragment,
        or ``None`` when the file is well-formed YAML but not a
        fragment.

    This loader deliberately does **not** catch
    :data:`FRONTMATTER_LOAD_ERRORS` itself. It needs ``post.content``, so it
    cannot use the splat-free :func:`creek.vault.links.read_header_meta`, and
    each caller's tolerance for an unreadable file differs: a lint walk skips
    it, ``creek classify`` records it on ``errors``, and the HARD leak gate in
    :mod:`creek.author.checks` logs a warning because a fragment it cannot read
    is a fragment it cannot police. Swallowing here would impose the lint
    walk's policy on all three.

    Raises:
        OSError: When the file cannot be read.
        TypeError: When the frontmatter carries a non-string key, which
            ``frontmatter.load``'s ``**metadata`` splat rejects (#1475).
        ValueError: When the YAML cannot be parsed.
        yaml.YAMLError: When the YAML parser rejects the document.
    """
    post = frontmatter.load(str(md_file))
    metadata = post.metadata.copy()
    fragment = try_validate_fragment(metadata, md_file)
    if fragment is None:
        return None
    return fragment, post.content, metadata


def iter_vault_fragments(
    fragments_root: Path,
) -> list[tuple[Path, Fragment, str, dict[str, object]]]:
    """Walk ``fragments_root`` and yield every valid Creek fragment.

    Convenience wrapper for callers that want every loadable fragment
    without manually distinguishing real I/O failures from
    non-fragment skips. I/O failures are logged at DEBUG level and
    skipped — callers that need to surface them to the operator
    should iterate manually with :func:`try_load_fragment`.

    **Containment (#1373).** A ``.md`` file under *fragments_root* that is
    itself a symlink resolving OUTSIDE that root is skipped and logged, via
    the one shared walk :func:`creek._containment.contained_markdown`.
    Without it, dropping a single link into ``01-Fragments/`` puts
    attacker-chosen content — and the ``privacy_tier`` it is admitted under,
    since that field is read from the planted file's own frontmatter — into
    the Writing Desk corpus, the link graph, the compiled pages and every
    cloud LLM prompt built from them.

    Three deliberate choices, each the answer to a way this could go wrong:

    * **The guard lives here, not in the caller that reported it.** This
      function is the single loader for 25-odd consumers — classify's
      privacy filter, the link engine, the compile engine, every lint check,
      the MCP read gate. Guarding :func:`creek.author.agents._load_corpus`
      alone would leave all of them reading the planted file and guarantee
      the next consumer re-invents the check, which is the drift #1294
      closed.
    * **It skips, it never raises.** Hard-erroring in the shared loader
      would turn one planted symlink into a hard failure of classify, link,
      compile and every MCP read tool — a denial of service handed to anyone
      with write access to the vault, which is worse than the injection
      being closed. Skipping is also the direction :mod:`creek._containment`
      permits: a containment helper may only ever cause a caller to read
      *less*.
    * **WARNING, not the DEBUG used by the unreadable-file skip below.** An
      unreadable markdown file is common and benign in a live Obsidian
      vault; a fragment symlinked out of the vault cannot happen by
      accident. Occurrences are ~zero, so the line costs nothing, and #1087's
      lesson was that a silent skip in a safety path is its own hazard.

    ACCEPTED NARROWING: containment is judged against the root the CALLER
    named, so ``01-Fragments/x.md -> ../09-Reference/y.md`` — inside the
    vault but outside *this* root — is skipped. Machine-written Creek
    fragments never take that shape, and an intra-root alias
    (``01-Fragments/alias.md -> 01-Fragments/real.md``) is still loaded, so
    the guard cannot quietly become "drop every symlink".

    Args:
        fragments_root: Path to ``<vault>/01-Fragments`` (or any
            directory tree containing fragment files).

    A part of a split note is returned at least as private as the note above it,
    in the fragment and in its metadata alike (:func:`_covered_by_the_note_above`).

    Returns:
        Sorted list of ``(path, fragment, body, raw_metadata)``
        tuples — one per valid fragment.
    """
    out: list[tuple[Path, Fragment, str, dict[str, object]]] = []
    for md_file in contained_markdown(fragments_root):
        try:
            record = try_load_fragment(md_file)
        except FRONTMATTER_LOAD_ERRORS:
            logger.debug("Skipping unreadable markdown file: %s", md_file)
            continue
        if record is None:
            continue
        fragment, body, raw = record
        out.append((md_file, fragment, body, raw))
    return _covered_by_the_note_above(out)


def _covered_by_the_note_above(
    records: list[tuple[Path, Fragment, str, dict[str, object]]],
) -> list[tuple[Path, Fragment, str, dict[str, object]]]:
    """Return *records* with each part at least as private as its note (#2620)."""
    tiers = tiers_from_above(fragment for _path, fragment, _body, _raw in records)
    return [
        (path, marked, body, header)
        for path, fragment, body, raw in records
        for marked, header in (at_tier(fragment, raw, tiers.get(fragment.id)),)
    ]


def tiers_from_above(fragments: Iterable[Fragment]) -> dict[str, PrivacyTier]:
    """Return the tier of each part whose note is marked more private than it is.

    The owner marks the note they know, and its parts are files of their own
    (#2620). Marks are carried down until nothing changes, so a part of a part
    is covered too, and a ring of parents ends. A note above that isn't among
    *fragments* says nothing.

    Args:
        fragments: Fragments of one vault, each with its own tier.

    Returns:
        The stricter tier by fragment id, for those that need one.
    """
    tiers: dict[str, str] = {}
    above: dict[str, str] = {}
    for fragment in fragments:
        held = tiers.setdefault(fragment.id, fragment.privacy_tier)
        tiers[fragment.id] = as_private_as(held, fragment.privacy_tier) or held
        if fragment.parent_id is not None:
            above[fragment.id] = fragment.parent_id
    raised: dict[str, PrivacyTier] = {}
    while found := {
        part: tier
        for part, note in above.items()
        if (tier := as_private_as(tiers[part], tiers.get(note, tiers[part])))
        is not None
    }:
        raised.update(found)
        tiers.update(found)
    return raised


def at_tier(
    fragment: Fragment, raw: dict[str, object], tier: str | None
) -> tuple[Fragment, dict[str, object]]:
    """Return *fragment* and its header at *tier*, where that is stricter.

    Args:
        fragment: The fragment as its file has it.
        raw: Its front matter, which privacy gates read as well.
        tier: A tier from above (:func:`tiers_from_above`), or ``None``.

    Returns:
        The two as they were, or copies that both hold the stricter tier.
    """
    stricter = None if tier is None else as_private_as(fragment.privacy_tier, tier)
    if stricter is None:
        return fragment, raw
    marked = fragment.model_copy(update={"privacy_tier": stricter.value})
    return marked, raw | {"privacy_tier": stricter.value}


def load_post_or_raise(path: Path) -> frontmatter.Post:
    """Load *path*, re-raising an unreadable header with *path* in the message.

    The three fragment-lifecycle write paths — :meth:`VaultWriter.update_fragment`,
    :meth:`VaultWriter.tomb_fragment`, and :meth:`VaultWriter.restore_fragment` —
    each need the file's *body* as well as its header, so none of them can use
    the splat-free :func:`creek.vault.links.read_header_meta`. They also must
    not adopt the read paths' skip-and-continue policy: silently declining to
    update, tomb, or restore a fragment loses an operator's edit and reports
    success (#926 is the general form of that hazard).

    So this fails, as it did before — but it says *which* file. Previously
    these three loads were unguarded, and a hand-edited note with a bare-date
    frontmatter key surfaced as a bare ``TypeError: keywords must be strings``
    with no path anywhere in the traceback, leaving the operator to find the
    offending file by hand across a 35k-note vault (#1475).

    The window this actually covers is now two things. The first is a file
    whose header genuinely will not parse: since #1543
    :func:`creek.vault.writer._file_declares_id` reads the ``id`` by bounded
    byte-scan rather than by parsing the whole header, so such a file is
    *located* instead of resolving to "not found", and reaching this loader is
    how the operator learns which note to repair. The second is the original
    verify-then-load gap: the writer holds ``self._lock``,
    which is a lock over *this process*, and a Creek vault is a live Obsidian
    folder. An editor, a sync client, or a sibling ``creek`` run can rewrite
    the file in between. That is exactly the class of race #1083 built the
    verifier for, and leaving the load bare would report it as an unpathed
    ``TypeError``.

    **The OS-level failures keep their ``OSError`` identity**, and that split
    is the whole reason this is two ``except`` clauses rather than one over
    :data:`~creek.vault.reader.FRONTMATTER_LOAD_ERRORS` (which contains
    ``OSError``). All three callers are reached from the per-unit loop in
    :mod:`creek.ingest.pipeline`, whose handlers are ``except (OSError,
    KeyError)``: an unreadable file is reported against *that unit* and the
    batch continues. Re-raising the race described above — a vanished or
    half-rewritten file, i.e. an ``OSError`` — as a ``ValueError`` would walk
    straight past that handler and out through ``_run_ingest``, which catches
    only ``FileNotFoundError``/``EscapingSymlinkError``, ending the whole
    ``creek ingest`` run on one file an editor happened to be touching. That
    is strictly narrower than the bare ``frontmatter.load`` this replaced. So
    ``ValueError`` is reserved for the parse-shaped failures — the non-string
    key (``TypeError``), malformed YAML, undecodable bytes — which were never
    catchable per-unit anyway, and which no concurrent editor can conjure out
    of a file that was fine a moment ago.

    Args:
        path: The live vault file to parse.

    Returns:
        The parsed document, body included.

    Raises:
        OSError: When the file itself could not be read — vanished, replaced,
            permission-denied. Re-raised as an ``OSError`` so the ingest
            loop's per-unit handler still catches it, with *path* named.
        ValueError: When the bytes were read but the frontmatter will not
            parse, naming *path* and quoting the underlying error.
    """
    try:
        return frontmatter.load(str(path))
    except OSError as exc:
        # Deliberately ahead of the wider tuple below, which also contains
        # ``OSError``: the family must stay an ``OSError`` for the ingest
        # loop's ``except (OSError, KeyError)`` per-unit handler. See above.
        msg = f"Unreadable frontmatter in {path}: {exc}"
        raise OSError(msg) from exc
    except FRONTMATTER_LOAD_ERRORS as exc:
        msg = f"Unreadable frontmatter in {path}: {exc}"
        raise ValueError(msg) from exc
