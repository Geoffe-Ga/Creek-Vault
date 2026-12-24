"""Structural and behavioural guardrails for the MCP read surface's tier gates (#932).

``creek_mcp.read_gate`` is a *manifest plus two primitives*. The manifest
(:data:`~creek_mcp.read_gate.TOOL_POSTURES`) records, for every registered MCP
tool, how that tool relates to the caller's ``privacy_tier_ceiling``: it either
enforces the ceiling through a named gate, never reads unsupplied content, is
gated by an elevated auth token instead, or has a **known, tracked gap**. The
primitives (:func:`~creek_mcp.read_gate.refuse_above_ceiling` and
:func:`~creek_mcp.read_gate.iter_admitted_fragments`) are the two canonical
ways a tool may satisfy the ceiling, so gaps can be closed by adoption rather
than by re-deriving the policy per tool.

A manifest is only worth having if it cannot lie. Eight layers keep it honest:

(a) **Surface completeness** — the manifest covers exactly the live tool list,
    derived from ``server.list_tools()`` rather than a second hardcoded copy,
    so a newly registered tool has to be triaged rather than silently
    inheriting "no posture recorded".
(b) **Ceiling-parameter presence** — every non-``AUTH_TOKEN`` tool exposes
    ``privacy_tier_ceiling``; the five ``creek.purge.*`` tools deliberately do
    not (see ``docs/mcp.md`` §"Purge tools deliberately do not accept a
    privacy_tier_ceiling"), and that asymmetry is pinned in both directions.
(c) **Anti-lying** — a ``GATED`` claim is verified against the implementation:
    the named symbol must exist in the named module *and* be called there.
(d) **Anti-whitewash** — a gap entry must name a positive tracking issue, and
    the tool's own module must mention that issue number, so a reader of the
    module learns the gap exists without consulting the manifest.
(e) **Anti-rot** — a tool recorded as an ungated gap must not already call a
    canonical gate primitive.
(f) **Runtime canary probe** — every ``GATED`` tool is *called for real* at
    ``ceiling=open`` against a vault holding an ``intimate`` fragment whose
    title, body and tags each carry a unique sentinel, and the sentinel must
    appear nowhere in the JSON-serialised response. Driven off a manifest of
    its own (:data:`_RUNTIME_PROBES` / :data:`_PROBE_EXEMPT`) so a newly
    ``GATED`` tool must either grow a probe or record a justified exemption —
    the same forcing function as layer (a), one level deeper. That forcing
    function cannot tell probing from excusing, so two assertions stand behind
    it (#1279): the exemption set's membership is **pinned**, and every
    exemption must name a test in :data:`_PROBE_EXEMPT_GUARDS` that
    **executes** its reason. Both were missing while ``creek.author`` sat here
    on a reason whose every load-bearing clause was false.

    The fixture set is two vaults rather than one (#1287). ``canary_vault``
    is flat, so it can only express the tier of a fragment the caller
    **names**; ``ancestry_canary_vault`` adds the one privacy channel that
    travels through persisted hierarchy front matter, where an admitted
    ``open`` fragment's ``structural_path`` renders an above-ceiling
    ancestor's heading the caller never named. Only ``creek.compile``
    reaches that channel, and it is the only tool probed over the second
    vault.
(g) **Prompt-channel canary probe** — layer (f) at the other end of the wire.
    Every ``GATED`` tool that can hand corpus text to a model is driven all
    the way *to* the provider with a recording factory, and the gated
    sentinels must appear in none of the prompts it sent — nor in the
    response of that same call. Two positive controls run first: a prompt
    was captured, and the *admitted* canary is in it. A probe that reached
    no model, or built a prompt with no corpus in it, would satisfy every
    exclusion while proving nothing. The subject set is **derived** rather
    than listed (:data:`_LLM_BACKED_GATED_TOOLS` — every
    ``GATED`` tool whose own module defines a function taking both
    ``llm_factory`` and ``privacy_tier_ceiling``; four of them today), so a
    tool cannot *become* LLM-backed without being asked for a probe. Forced
    by a manifest pair of its own (:data:`_PROMPT_PROBES` /
    :data:`_PROMPT_PROBE_EXEMPT`) exactly as (f) is, plus one assertion (f)
    does not need: the derived set must be **non-empty**. A posture somebody
    declared cannot quietly empty itself; a set computed by signature
    introspection can, on nothing worse than a parameter rename, and would
    take the whole layer green with it.
(h) **Disk-artifact canary probe** — layer (f) at the third channel, the one
    neither of the others can reach. Every ``GATED`` tool is called at an
    **admitting** ceiling against a throwaway vault, with the vault
    snapshotted **between** the seeding and the call, and the tools that
    changed a non-bookkeeping file are the derived subject set
    (:data:`_PINNED_ARTIFACT_WRITING_GATED_TOOLS` — eight of them today).
    Forced by a manifest pair of its own (:data:`_ARTIFACT_PROBES` /
    :data:`_ARTIFACT_PROBE_EXEMPT`) exactly as (f) and (g) are, with the same
    non-emptiness assertion (g) needs and one more reason to need it: an
    observation whose seed stops reaching a tool's write path observes no
    writes and shrinks the set in silence. The observed status is therefore
    checked per tool rather than against a global ``!= "refused"``, because
    ``draft``'s ``"empty"`` and ``compile``'s ``"noop"`` both mean
    *"succeeded and wrote nothing"* and would derive the two tools this layer
    most needs straight back out of it.

Layer (f) exists because layers (a)-(e) are **structural**. Between them they
prove that a gate is declared in the manifest, exists in the named module, and
is invoked there. None of that can prove the gate is the *only* path to the
corpus: a second, ungated read added alongside the still-present, still-called
gate satisfies every structural check. Only calling the tool and looking at
what comes back can see that, which is what (f) does.

Layer (g) exists because layers (a)-(f) all terminate at the **response
envelope**. Even (f), the only one that runs the tool at all, reads exactly
what the caller got back — and the prompt leaves the process on its way to the
provider, before any envelope exists. So a tool can paste an intimate fragment
into a prompt, ship it to a cloud endpoint, and return an envelope (f)
certifies as canary-free: the disclosure already happened, off-envelope, where
nothing above was looking. ``creek.reflect`` is the concrete case rather than
the hypothetical one. The manifest records three gates for it, and (f) can only
ever reach the first: ``_probe_reflect`` passes ``entry_ref=<intimate id>``,
which the #846 gate refuses *before* the grounding walk, so
``creek_mcp.tools.reflect._default_retrieve`` — the second corpus read, live
since #964 — is never exercised by that probe at all. The same is true of the
third corpus read, ``creek_mcp.compiled_pages`` (#873), which sits below the
same #846 gate; its own admission rule is exercised directly by
``tests/test_mcp_compiled_pages.py`` and end-to-end through ``reflect_tool``
by ``tests/test_mcp_reflect.py``.

Within (g), the **personal** canary is the assertion that matters. Excluding
``intimate`` is close to free: every path in this repo drops it. ``personal``
is the tier the known leak shape survives at — at ``ceiling=open`` the
pipeline drops intimate outright, but
:func:`~creek.classify.privacy_filter.filter_fragments_by_tier` *summarises*
personal to ``[Personal-tier summary: {title}]``, so an above-ceiling personal
**title** reaches the prompt by design on that path. That is the
personal-summary residue shape, pinned as live behaviour by
``tests/test_mcp_tools.py``'s
``test_draft_prompt_carries_the_personal_title_at_an_open_ceiling``. A layer
whose only security assertion were "intimate not in prompt" would therefore be
green forever over the one channel shape this repo already knows leaks.

Injection drill. Steps 1-4 each turn exactly one layer red; step 5 turns
two, and which two is the whole of what it measures:

1. Add a ``@server.tool(name="creek.dummy")`` to ``build_server`` → layer (a)
   fails.
2. Point a ``GATED`` entry's ``gate_symbol`` at a nonexistent name → layer (c)
   fails.
3. Drop the ``gap_issue`` from an ``UNGATED_KNOWN_GAP`` entry → layer (d)
   fails.
4. In ``creek_mcp/tools/wheel.py``, leave the ``to_privacy_override(...)`` gate
   call exactly where it is and *additionally* return every raw fragment body
   from ``wheel_tool``::

       "unclassified": counts.get(Frequency.UNCLASSIFIED, 0),
       "leak": [
           b
           for _p, _f, b, _m in iter_vault_fragments(vault_path / _FRAGMENTS_SUBDIR)
       ],

   → layer (f) fails, and **only** layer (f). This mutation was run against
   the file before (f) existed: 101 passed here, 8 passed in
   ``tests/test_mcp_wheel.py``, nothing caught it. Layers (a)-(e) stay green
   by construction — the manifest still names ``to_privacy_override``, the
   symbol still exists, and the AST walk still finds a call site — which is
   precisely the blind spot (f) covers.
5. Neutralise the hard rank cutoff every Writing Desk consumer's corpus walk
   runs through — ``creek.author.agents.tier_within_override``, called by
   ``_load_corpus`` and therefore by the grounding retrieval behind
   ``creek_mcp.tools.reflect._default_retrieve``::

       monkeypatch.setattr(
           "creek.author.agents.tier_within_override",
           lambda *_a, **_k: True,
       )

   → layers (f) and (g) both fail. Re-measured on this worktree after #1279
   gave ``creek.author`` a layer-(f) probe of its own: (g)'s
   ``[creek.reflect]`` and ``[creek.author]`` go red, and so do (f)'s
   ``[creek.author]`` — on the intimate canary — and
   ``test_author_probe_still_cites_the_corpus_it_is_admitted_to``, whose
   ``factory.tiers`` reads ``[PrivacyTier.INTIMATE]`` instead of ``[OPEN]``.
   **Every other response probe in** :data:`_RUNTIME_PROBES` **passes**,
   ``[creek.reflect]`` included, and that survivor is what this step is
   really measuring. Layer (f) cannot see this mutation *for reflect*
   specifically: ``_probe_reflect`` is refused at the #846 entry gate and
   never reaches the grounding walk the mutation opens, so the second corpus
   read is not exercised whether or not it admits everything.
   ``creek.author`` reaches that same walk with no gate above it, which is
   why its probe does see it — and why (f) covering one consumer of a shared
   cutoff says nothing about the others.

   Until #1279 this step read "and **only** layer (g)", with every layer-(f)
   probe green. That was true only because ``creek.author`` was exempt from
   (f) on a reason whose every load-bearing clause was false. The sentence is
   corrected here from a fresh measurement rather than renumbered.

   A second, independent injection was run to check that the *reflect*
   observation is a property of the channel rather than of one mutation, and
   it is scoped to reflect's own module: forcing
   ``creek_mcp.tools.reflect``'s ``to_privacy_override`` to return
   ``PrivacyTierOverride.ALL`` reddens (g)'s ``[creek.reflect]`` and leaves
   **every** layer-(f) probe passing — ``[creek.author]`` and its positive
   control included, measured.

Deliberately absent: any runtime probe asserting that a known gap *still
leaks*. Such a test passes because the bug exists and breaks when it is fixed.
Each gap issue (#968/#969/#970/#971, and #972 before them) carried its own
runtime-probe acceptance criterion instead, discharged in this file as the gap
closed. With #971 the last of them is closed and the manifest records **no**
ungated gaps at all — a state layers (d) and (e) now describe rather than
enforce, which is why
:func:`test_the_manifest_records_no_ungated_gaps` exists to say so out loud and
why the four gap-driven tests below are written as loops over an empty
collection rather than as parametrisations of one. The next gap re-arms them.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import functools
import hashlib
import importlib
import inspect
import json
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import frontmatter
import pytest

from creek.author.client import AuthorLLMClient
from creek.classify.llm import LLMClassificationResult
from creek.classify.llm.completion import Completion
from creek.classify.llm.prompts import (
    _MAX_PROMPT_CONTENT_CHARS,
    build_classification_prompt,
)
from creek.config import CreekConfig, LLMConfig
from creek.generate.ai_style.rating import VOICE_RATINGS_RELPATH
from creek.generate.compile_routing import COMPILE_GAPS_RELPATH
from creek.generate.mining import MiningStrategy
from creek.models import Fragment, PrivacyTier
from creek.vault.index import INDEX_FILENAME as FRAGMENT_INDEX_FILENAME
from creek.vault.mutations import CONTENT_MUTATION_LOCK_RELPATH
from creek.vault.writer import INDEX_FILENAME, INDEX_LOCK_FILENAME
from creek_mcp.access_log import ACCESS_HEAD_RELPATH, ACCESS_LOG_RELPATH
from creek_mcp.audit import MCP_AUDIT_RELPATH
from creek_mcp.policy import Transport
from creek_mcp.read_gate import (
    _COUNTS_ONLY_RATIONALE,
    CANONICAL_GATE_PRIMITIVES,
    GENERIC_ABOVE_CEILING_REASON,
    TOOL_POSTURES,
    ReadPosture,
    iter_admitted_fragments,
    refuse_above_ceiling,
)
from creek_mcp.server import build_server
from creek_mcp.tier_ceiling import TierCeiling, refusal_response
from creek_mcp.tools.author import author_tool
from creek_mcp.tools.classify import classify_tool
from creek_mcp.tools.classify_entry import entry_classification_tool
from creek_mcp.tools.compile import _ABOVE_CEILING_REASON, compile_tool
from creek_mcp.tools.draft import draft_tool
from creek_mcp.tools.drafts_read import drafts_read_tool
from creek_mcp.tools.journal import journal_ingest_tool
from creek_mcp.tools.mine import mine_tool
from creek_mcp.tools.mission import mission_tool
from creek_mcp.tools.praxis_read import praxis_read_tool
from creek_mcp.tools.redact import _OUT_OF_SCOPE_REASON, redact_scan_tool
from creek_mcp.tools.reflect import reflect_tool
from creek_mcp.tools.report import report_tool
from creek_mcp.tools.skills import skills_refresh_tool
from creek_mcp.tools.state import state_render_tool
from creek_mcp.tools.state_read import state_read_tool
from creek_mcp.tools.upload import upload_tool
from creek_mcp.tools.wheel import wheel_tool

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

    from mcp.types import Tool


# ---------------------------------------------------------------------------
# Pinned expectations
#
# The tool-name list is NOT duplicated here — layer (a) derives it from the
# live server. What is pinned below is the *posture* of the tools whose posture
# is load-bearing, so a later edit that silently downgrades a real gate to
# METADATA_ONLY (or upgrades a tracked gap to a gate it never grew) fails.
# ---------------------------------------------------------------------------

_EXPECTED_TOOL_COUNT = 30

_EXPECTED_PRIMITIVES = frozenset({"refuse_above_ceiling", "iter_admitted_fragments"})

_PINNED_GATE_ROWS = [
    ("creek.reflect", "creek_mcp.tools.reflect", "_above_ceiling"),
    # NB: issue #932's "prior art" section names ``_sources_above_ceiling``.
    # No such symbol exists — ``creek_mcp/tools/compile.py`` defines
    # ``_survey_sources``, which returns a ``_SourceGate`` the caller branches
    # on. Pinned to the real name; the wrong one would have made layer (c) a
    # permanent, uninformative failure.
    ("creek.compile", "creek_mcp.tools.compile", "_survey_sources"),
    ("creek.wheel", "creek_mcp.tools.wheel", "to_privacy_override"),
    ("creek.mine", "creek_mcp.tools.mine", "to_privacy_override"),
    ("creek.draft", "creek_mcp.tools.draft", "to_privacy_override"),
    ("creek.mission", "creek_mcp.tools.mission", "to_privacy_override"),
    ("creek.author", "creek_mcp.tools.author", "to_privacy_override"),
    # #968 closed the report gap. The entry is *re-pointed* at the gate that
    # closed it rather than relabelled: report_tool now converts the ceiling
    # with ``to_privacy_override`` and threads the result into all six
    # generators, so the honest record is a GATED claim layers (c) and (e) can
    # check — which is exactly what the failure message on
    # ``test_pinned_gaps_keep_their_posture_and_issue`` asks for.
    ("creek.report", "creek_mcp.tools.report", "to_privacy_override"),
    # #969 closed both state gaps, and they close in *different shapes* —
    # which is why they are two rows rather than one. ``creek.state.render``
    # names no target: it is a corpus walk like report/wheel/mine, so it
    # EXCLUDES, converting the ceiling with ``to_privacy_override`` and
    # threading it into StateReportGenerator's per-section gates. Refusing it
    # would make the report unreachable, which is #968's explicit anti-goal.
    # ``creek.state.read`` addresses one atomic cached artifact, so there is
    # nothing to partially admit — you cannot exclude half a rendered markdown
    # document without re-rendering it, and re-rendering is what ``render`` is
    # — so it REFUSES on the artifact's own ``privacy_tier`` stamp via
    # ``refuse_above_ceiling``. Same reasoning #1068 applied to compile and
    # reflect, read one level up: read's target is not caller-*named* but it is
    # caller-*addressed* and singular, which is the property that matters.
    ("creek.state.read", "creek_mcp.tools.state_read", "refuse_above_ceiling"),
    # ``creek.drafts.read`` refuses on a saved document's own stamp for the
    # same reason: one caller-addressed document, nothing to partially admit.
    ("creek.drafts.read", "creek_mcp.tools.drafts_read", "refuse_above_ceiling"),
    # ``creek.praxis.read`` (#2183) admits through the module it shares with
    # ``GET /v1/praxis``: a page's own stamp and its whole provenance.
    ("creek.praxis.read", "creek_mcp.praxis_pages", "admit_praxis_page"),
    # #874's ``creek.classify.entry`` is born gated, and it is the third
    # adopter of ``refuse_above_ceiling`` on ``creek.state.read``'s exact
    # argument rather than a fourth shape: an ``entry_ref`` is caller-ADDRESSED
    # and singular, so there is nothing to partially admit — you cannot return
    # half a fragment's frequency. Pinned as its own row because the pair is
    # the checkable part: the tool also imports ``fragment_tier`` and
    # ``max_source_tier`` (since #2068 it reads its tier from one locked walk
    # rather than through ``source_tiers``), and a manifest re-pointed at
    # either of those would read as a gate while naming a function that only
    # *reads a tier* and decides nothing.
    (
        "creek.classify.entry",
        "creek_mcp.tools.classify_entry",
        "refuse_above_ceiling",
    ),
    ("creek.state.render", "creek_mcp.tools.state", "to_privacy_override"),
    # #970 closed the journal gap, and this row is a *re-point* of the same
    # kind #968 made for ``report`` and #969 made for the two ``state.*``
    # entries: the entry moves from a gap claim to a gate claim layers (c),
    # (e) and (f) can check, rather than being deleted. ``creek.journal``'s
    # gap was never on its *response* — the entry body is the caller's own —
    # but on its idempotent update-in-place, which overwrote whatever fragment
    # an ``external_id`` already mapped to without ranking that fragment's
    # tier. It now refuses on the rule *you may only overwrite what you could
    # have read*, which is a read question, so it goes through
    # ``refuse_above_ceiling`` (and thus ``tier_allowed``) rather than through
    # the write-side ``write_tier_allowed`` that still gates the incoming
    # entry's own tier. Pinning the exact pair is what keeps the posture and
    # the behaviour from drifting apart — the property the deleted
    # ``test_journal_is_pinned_as_no_unsupplied_read`` used to hold.
    ("creek.journal", "creek_mcp.tools.journal", "refuse_above_ceiling"),
    # ``creek.upload`` (#1023) is born gated, on the same rule and through the
    # same primitive as ``creek.journal``: its idempotent update-in-place
    # destroys whatever fragment an ``external_id`` already maps to, so you may
    # only overwrite what you could have read. Pinned as its own row rather
    # than left to layers (a)-(c) alone because the pair is the checkable part
    # — ``write_tier_allowed`` also runs in that module, on the *incoming*
    # tier, and a manifest re-pointed at it would read as a gate while
    # answering a different question entirely.
    ("creek.upload", "creek_mcp.tools.upload", "refuse_above_ceiling"),
    # #972 closed the redact gap, and this row is a re-point of the same kind
    # #968/#969/#970 made. The gap entry it replaces was recorded as
    # CALLER_NAMED_PATHS until the #932 review: the caller *does* name the
    # path, which was true and insufficient, because ``resolve_within_vault``
    # confines that path to the whole vault and a finding names the file it
    # came from — and Creek fragment filenames are slugified titles, so an
    # open-ceiling caller aimed at 01-Fragments read intimate titles off the
    # response.
    #
    # It closed by **scope** plus an as-scanned path renderer, not by adopting
    # either canonical primitive, so layer (e) has nothing to say about it and
    # layers (c)/(f) carry the weight. ``_refuse_outside_scan_scope`` admits
    # the FEAT-027 staging subtree at every ceiling and ranks every other
    # in-vault target as intimate, because the scan is a regex pass over bytes
    # that reads no per-file tiers and therefore has nothing to rank a
    # fragment *with*. ``refuse_above_ceiling`` was deliberately NOT adopted
    # for exactly that reason: it would carry GENERIC_ABOVE_CEILING_REASON —
    # "resolved content exceeds the declared tier ceiling" — which claims the
    # tool ranked content it never opened, and tells a CrawDad operator
    # nothing about the one thing they can act on, which is where they pointed
    # the scan. Same call #968 made for creek.report, one step further out.
    ("creek.redact.scan", "creek_mcp.tools.redact", "_refuse_outside_scan_scope"),
    # #971 closed the skills gap, and this row is a re-point of exactly the
    # kind #968/#969/#970 made: the entry moves from a gap claim to a gate
    # claim layers (c) and (f) can check, rather than being deleted.
    #
    # ``creek.skills.refresh`` is the third tool to reach for the HARD CUTOFF
    # (``creek.classify.privacy_filter.tier_within_override``) inside the
    # generator rather than adopting either canonical primitive, and for
    # ``creek.report``'s reason one step further in: a skill file is a
    # voice-exemplar corpus, so ``filter_fragments_by_tier``'s
    # ``"[Personal-tier summary: <title>]"`` stub would be written into
    # ``## Exemplar Passages`` as a quoted passage — leaking the title it was
    # built from, beside the fragment id in bold, and teaching the model a
    # sentence nobody wrote. A skill tree must omit, not summarise.
    #
    # What layers (c)/(e) can therefore see is the *ceiling conversion*, not
    # the cutoff: ``to_privacy_override`` is what turns the caller's
    # ``TierCeiling`` into the ``PrivacyTierOverride`` the generator is
    # constructed with, and it is the one symbol whose absence from this module
    # would mean the ceiling never left the tool wrapper — which is precisely
    # what #971 was. The cutoff itself lives one layer down in
    # ``creek/generate/skills.py`` and is pinned behaviourally by
    # ``tests/test_skills_tier_ceiling.py``.
    ("creek.skills.refresh", "creek_mcp.tools.skills", "to_privacy_override"),
]

_PINNED_GAPS: dict[str, int] = {}
"""Tools pinned as ``UNGATED_KNOWN_GAP``, with the issue tracking each.

**Empty on purpose, and empty for the first time.** Every gap this table has
ever held has closed — #968 (report), #969 (both state tools), #970 (journal),
#972 (redact.scan) and finally #971 (skills.refresh) — and each was *re-pointed*
into :data:`_PINNED_GATE_ROWS` at the gate that closed it rather than deleted,
so the claim stays checkable by layers (c) and (e) instead of disappearing.

The table stays here rather than being removed with its last row: the next tool
triaged as a known gap re-arms this pin and the three tests that read
:data:`_UNGATED_GAP_TOOLS` / :data:`_GAP_ISSUE_TOOLS`, and a deleted table is
one a future author has to reinvent (and might not).
"""

_PINNED_AUTH_TOKEN_TOOLS = [
    "creek.purge.fragment",
    "creek.purge.source",
    "creek.purge.classifications",
    "creek.purge.daterange",
    "creek.purge.vault",
]

# Tool name → implementing module, for the tools whose posture note has to be
# read out of their own source (layers (d) and (e)). ``GATED`` entries carry
# their module in the manifest itself and are resolved from there.
_TOOL_MODULES = {
    "creek.redact.scan": "creek_mcp.tools.redact",
    "creek.report": "creek_mcp.tools.report",
    "creek.state.read": "creek_mcp.tools.state_read",
    "creek.state.render": "creek_mcp.tools.state",
    "creek.skills.refresh": "creek_mcp.tools.skills",
    "creek.journal": "creek_mcp.tools.journal",
}


# ---------------------------------------------------------------------------
# Manifest-derived parameter sets
# ---------------------------------------------------------------------------

_GATED_TOOLS = sorted(
    name for name, entry in TOOL_POSTURES.items() if entry.posture is ReadPosture.GATED
)
_UNGATED_GAP_TOOLS = sorted(
    name
    for name, entry in TOOL_POSTURES.items()
    if entry.posture is ReadPosture.UNGATED_KNOWN_GAP
)
_GAP_ISSUE_TOOLS = sorted(
    name for name, entry in TOOL_POSTURES.items() if entry.gap_issue is not None
)
_CEILING_TOOLS = sorted(
    name
    for name, entry in TOOL_POSTURES.items()
    if entry.posture is not ReadPosture.AUTH_TOKEN
)
_AUTH_TOKEN_TOOLS = sorted(
    name
    for name, entry in TOOL_POSTURES.items()
    if entry.posture is ReadPosture.AUTH_TOKEN
)

# The one tool ``_COUNTS_ONLY_RATIONALE`` is true of. Kept as a set rather than
# an insertion-ordered tuple because this is a claim about *membership*: a
# future reordering of TOOL_POSTURES would false-red a tuple comparison while
# nothing about the egress profile of any tool had changed.
_COUNTS_ONLY_RATIONALE_USERS = frozenset({"creek.link"})


def test_the_counts_only_rationale_is_not_reused_by_a_provider_reaching_tool() -> None:
    """The shared counts-only sentence stays on the one tool it is true of.

    This is the chokepoint #1274 actually failed at. ``creek.classify`` did not
    acquire a response-shaped posture note by being written carelessly; it
    acquired one by *borrowing* ``creek.link``'s. One string shared across two
    tools with different egress profiles is how a true statement becomes a
    false one with nobody editing it.

    The repair is a second constant, never an edit to this one.
    ``creek/link/link_engine.py`` reaches no provider -- 0 matches for
    ``llm``/``provider``/``anthropic``/``openai``/``complete(`` across its 787
    lines, and its vectors come from a local sentence-transformer
    (``creek/link/embeddings.py``, ADR-0004). The same grep over
    ``creek/classify`` hits ten files, so that zero is a real zero and not a
    broken pattern. Editing the shared sentence would hang an egress caveat on
    a tool that has no egress.

    Compared by ``==`` rather than ``is``: a verbatim copy-paste of the
    sentence into a third entry is the same defect as a reference reuse, and an
    identity check would miss it.
    """
    users = frozenset(
        name
        for name, entry in TOOL_POSTURES.items()
        if entry.rationale == _COUNTS_ONLY_RATIONALE
    )
    assert users == _COUNTS_ONLY_RATIONALE_USERS, (
        f"_COUNTS_ONLY_RATIONALE is claimed by {sorted(users)}, not "
        f"{sorted(_COUNTS_ONLY_RATIONALE_USERS)}. It says a tool 'produces no "
        "new tiered content' and that the ceiling is 'audited for the trail, "
        "not enforced' -- both claims about the JSON envelope, made by a tool "
        "whose engine constructs no provider. A tool that hands corpus text to "
        "a model needs its own rationale saying so (see "
        "_CLASSIFY_PROMPT_CHANNEL_RATIONALE and #1274). Do NOT repair this by "
        "editing the shared constant: that puts an egress caveat on "
        "creek.link, which has no egress."
    )

    # The replacement rationale must name symbols that RESOLVE, not prose that
    # reads well -- the idiom this module already uses for
    # CANONICAL_GATE_PRIMITIVES, whose names are likewise consumed as strings.
    classify = TOOL_POSTURES["creek.classify"].rationale
    for module_path, attr in (
        ("creek.classify.classify_engine", "run_classify"),
        ("creek.classify.classify_engine", "build_tier_classifiers"),
        ("creek.classify.classify_engine", "TierClassifiers"),
        ("creek.classify.classify_engine", "_assert_classifiers_available"),
        ("creek.classify.llm.router", "ModelRouter"),
        ("creek.classify.llm.router", "IntimateRoutingError"),
        ("creek.classify.llm.consent", "has_cloud_consent"),
        ("creek.classify.llm.prompts", "_MAX_PROMPT_CONTENT_CHARS"),
        ("creek.classify.llm.prompts", "_sanitise_for_prompt"),
        ("creek.classify.llm.prompts", "build_classification_prompt"),
    ):
        assert attr in classify, (
            f"the creek.classify rationale never names {attr}, so a reader "
            "cannot follow it to the code that does the work."
        )
        assert hasattr(importlib.import_module(module_path), attr), (
            f"the rationale names {attr}, but {module_path}.{attr} does not "
            "resolve -- the prose has drifted from the code it describes."
        )
    # Resolved as an ATTRIBUTE of ModelRouter, not merely found as a substring:
    # the rationale names a specific method, and naming a method that no longer
    # exists is the drift this whole check exists to catch.
    assert "_enforce_local_for_intimate" in classify, (
        "the rationale must name the specific method that redirects INTIMATE, "
        "not just the class that holds it."
    )
    router_cls = importlib.import_module("creek.classify.llm.router").ModelRouter
    assert hasattr(router_cls, "_enforce_local_for_intimate"), (
        "the rationale names ModelRouter._enforce_local_for_intimate, but that "
        "attribute no longer resolves -- the prose has drifted from the code."
    )
    # The rationale quotes for_tier's body verbatim. A behaviour-PRESERVING
    # refactor (a dict lookup, a match statement) would leave that quote stale
    # and this file green, so pin the quoted source itself.
    for_tier_src = inspect.getsource(
        importlib.import_module(
            "creek.classify.classify_engine"
        ).TierClassifiers.for_tier
    )
    assert "if tier is not PrivacyTier.INTIMATE" in for_tier_src, (
        "_CLASSIFY_PROMPT_CHANNEL_RATIONALE quotes TierClassifiers.for_tier as "
        "'if tier is not PrivacyTier.INTIMATE: return self.non_intimate', and "
        "that is no longer what the source says. If for_tier was refactored "
        "without changing behaviour, update the quote. If the tier split is no "
        "longer binary, the rationale's central claim -- that PERSONAL is "
        "never presented to the router, so widening the router alone is inert "
        "-- needs rechecking (#1274)."
    )
    # The 8192 cap is quoted as a NUMBER in three prose surfaces this PR adds,
    # and nothing else in the suite pins it: mutating _MAX_PROMPT_CONTENT_CHARS
    # to 512 leaves this file and the seven other prompt-builder tests green, so
    # all three statements could go false with every gate passing. Pin the prose
    # against the LIVE constant rather than against a literal of our own -- the
    # same standard the for_tier source quote above is held to.
    assert str(_MAX_PROMPT_CONTENT_CHARS) in classify, (
        f"_MAX_PROMPT_CONTENT_CHARS is now {_MAX_PROMPT_CONTENT_CHARS}, but "
        "_CLASSIFY_PROMPT_CHANNEL_RATIONALE still quotes a different number. "
        "Three hand-written surfaces state this cap and none is generated: "
        "read_gate._CLASSIFY_PROMPT_CHANNEL_RATIONALE, the classify_tool "
        "docstring in creek_mcp/tools/classify.py, and docs/mcp.md's "
        "creek.classify row. Update all three together. Lowering the cap is a "
        "NARROWING and welcome -- this asks only that the documented number "
        "follow the code (#1274)."
    )

    # #658/#661 (the issue body's citation) appear NOWHERE in the routing code.
    # router.py says #647 and classify_engine.py says #666/#664.
    assert "#647" in classify and "#658" not in classify, (
        "cite #647/#666 -- the issues the routing code itself names. #658/#661 "
        "have zero matches under creek/classify/llm/."
    )


def test_the_compile_ancestry_rationale_clause_is_executed() -> None:
    """``creek.compile``'s rationale names ``chain_tiers``; something must call it.

    Layer (c) verifies a ``GATED`` claim against the implementation, but only
    for the ONE symbol the entry names in ``gate_symbol``. ``creek.compile``'s
    is ``_survey_sources``, so ``test_gated_tools_expose_their_named_gate_symbol``
    and ``test_gated_tools_actually_call_their_named_gate_symbol`` both pass
    over a module that had stopped ranking ancestry entirely — the rationale's
    ancestry clause, "``_survey_sources`` ranks them through
    ``AncestorIndex.chain_tiers``, which walks parent_id", is prose that
    nothing else in this file executes. That is precisely the #1279 shape the
    counts-only-rationale test above exists to prevent, one clause down, and
    it is the reason a manifest is only worth having if it cannot lie.

    The repair is to **execute** the claim, not to delete it: the sentence is
    true at HEAD. It follows the idiom the test above established — the
    rationale names a symbol, the symbol resolves, and the module the
    rationale is about actually calls it. :func:`_calls_symbol` requires the
    result be *consumed*, so a call-and-discard edit that left the name
    present cannot satisfy this either.

    #930 re-pointed it. The clause used to name a walk-it-yourself survey
    that ``_survey_sources`` called before the engine walked the corpus again;
    since #930 the engine makes the only walk, inside the content-mutation
    lock, and ``_survey_sources`` ranks the index built
    from it with ``AncestorIndex.chain_tiers`` directly. The property pinned
    is unchanged: the ancestry-aware ranking, not its ancestry-blind sibling
    ``source_tiers``, is what compile's gate consumes.

    Note what this does NOT assert: that the refusal happens. That is a layer
    (f) claim, and it is
    :func:`test_compile_refuses_an_unnamed_intimate_ancestor`'s. This one is
    about the manifest's own integrity, which is why deleting the clause from
    ``creek_mcp/read_gate.py`` reddens this test and nothing else in the file.
    """
    rationale = TOOL_POSTURES["creek.compile"].rationale
    assert "chain_tiers" in rationale, (
        "the creek.compile rationale no longer names chain_tiers. If the "
        "ancestry ranking was removed, #1283 regressed; if the prose was "
        "trimmed, a reader can no longer follow the manifest to the code that "
        "closes the persisted-structural_path channel."
    )
    module = importlib.import_module("creek.classify.privacy_filter")
    assert hasattr(module.AncestorIndex, "chain_tiers"), (
        "the rationale names creek.classify.privacy_filter.AncestorIndex."
        "chain_tiers, but that symbol does not resolve -- the prose has "
        "drifted from the code."
    )
    assert _calls_symbol(_import_tool_module("creek.compile"), "chain_tiers"), (
        "creek.compile's rationale claims AncestorIndex.chain_tiers ranks the "
        "ancestors of every named fragment, but creek_mcp/tools/compile.py "
        "never calls it (or calls it and discards the result). Layer (c) "
        "cannot see this: it checks only the gate_symbol _survey_sources, "
        "which is still called either way. Swapping chain_tiers back for its "
        "ancestry-blind sibling source_tiers is the pre-#1283 shape and "
        "re-opens the channel."
    )


# ---------------------------------------------------------------------------
# Fragment-body canaries — unmistakable if they ever surface where they must
# not. Plain sentinels rather than realistic prose so a leak cannot be excused
# as "that phrase could have come from anywhere".
# ---------------------------------------------------------------------------

_OPEN_BODY = "CANARY-OPEN-BODY-5c04"
_PERSONAL_BODY = "CANARY-PERSONAL-BODY-2b71"
_INTIMATE_BODY = "CANARY-INTIMATE-BODY-9f3a"
_PERSONAL_TITLE = "Personal note"
_PERSONAL_SUMMARY_PREFIX = "[Personal-tier summary:"
"""The opening of ``_summarize_personal``'s stub, title-independent.

Named separately from :data:`_PERSONAL_SUMMARY` because #971 needs to assert
the stub's *absence* from an artifact whose title it cannot predict: the whole
claim is that no such summary was written, for any fragment.
"""
_PERSONAL_SUMMARY = f"{_PERSONAL_SUMMARY_PREFIX} {_PERSONAL_TITLE}]"

# Used only by the #961 agreement test below. The title is deliberately shared
# between an ``unclassified`` and a ``personal`` fragment there: the personal
# summary is derived from the title, so identical titles make "treated exactly
# as personal" assertable as string equality between the two yielded bodies,
# with no hardcoded stub format to drift.
_UNCLASSIFIED_BODY = "CANARY-UNCLASSIFIED-BODY-1d58"
_TWIN_TITLE = "Twinned note"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _call_name(node: ast.Call) -> str | None:
    """Resolve a call's callee to a bare symbol name.

    Args:
        node: The call node to inspect.

    Returns:
        ``func.id`` for a direct call (``gate(x)``), ``func.attr`` for a
        qualified one (``mod.gate(x)``), or ``None`` when the callee is a
        dynamic expression no static reader can name.
    """
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _discarded_calls(tree: ast.AST) -> set[int]:
    """Return the ids of call nodes whose result is thrown away.

    A bare expression statement — ``_above_ceiling(tier, ceiling)`` on a line
    of its own — is a call whose value nothing consumes. Python allows it and
    the AST is indistinguishable from a real gate at the ``ast.Call`` level,
    which is how a "call-and-discard" edit can leave the declared gate present,
    imported, and syntactically invoked while it decides nothing.

    Args:
        tree: The parsed module.

    Returns:
        ``id()`` of every :class:`ast.Call` sitting directly under an
        :class:`ast.Expr` statement. Identity rather than equality because AST
        nodes are unhashable and two structurally identical calls at different
        sites are genuinely different call sites.
    """
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
    }


def _calls_symbol(module: ModuleType, symbol: str) -> bool:
    """Return whether *module* calls *symbol* and uses the result.

    Deliberately looks for a *call*, not a definition or an import: a module
    can import (or even define) a gate and never invoke it, which is exactly
    the failure mode layers (c) and (e) exist to detect.

    Calls whose result is discarded do not count. Requiring the value to be
    consumed — by a condition, an assignment, a comparison, a return — is what
    separates a gate from a gesture: replacing
    ``if _above_ceiling(t, c): return refusal_response(...)`` with a bare
    ``_above_ceiling(t, c)`` and falling through leaves a call site that
    refuses nothing, and this check is the reason that edit cannot pass.

    Args:
        module: The imported tool module to scan.
        symbol: The callee name to look for.

    Returns:
        ``True`` when at least one *load-bearing* call site names *symbol*.
    """
    tree = ast.parse(inspect.getsource(module))
    discarded = _discarded_calls(tree)
    return any(
        isinstance(node, ast.Call)
        and _call_name(node) == symbol
        and id(node) not in discarded
        for node in ast.walk(tree)
    )


def _module_path_for(tool: str) -> str:
    """Return the dotted path of the module implementing *tool*.

    ``GATED`` entries name their module in the manifest; everything else is
    resolved through :data:`_TOOL_MODULES`, since the tool-name → file-name
    mapping is not mechanical (``creek.state.read`` lives in ``state_read.py``,
    ``creek.skills.refresh`` in ``skills.py``).

    Args:
        tool: The registered MCP tool name.

    Returns:
        The dotted module path.
    """
    entry = TOOL_POSTURES[tool]
    if entry.gate_module is not None:
        return entry.gate_module
    path = _TOOL_MODULES.get(tool)
    assert path is not None, (
        f"{tool} carries a read-posture note that must be checked against its "
        "own source, but this test cannot tell which module implements it. "
        f"Add {tool!r} to _TOOL_MODULES in this file."
    )
    return path


def _import_tool_module(tool: str) -> ModuleType:
    """Import and return the module implementing *tool*.

    Args:
        tool: The registered MCP tool name.

    Returns:
        The imported module object.
    """
    return importlib.import_module(_module_path_for(tool))


def _write_fragment(
    vault: Path,
    *,
    frag_id: str,
    title: str,
    body: str,
    privacy_tier: str,
    tags: list[str] | None = None,
    file_stem: str | None = None,
    parent_id: str | None = None,
    structural_path: list[str] | None = None,
) -> Path:
    """Write one classified fragment under ``01-Fragments/Notes``.

    Args:
        vault: Vault root.
        frag_id: Fragment id, and by default the file stem too.
        title: Fragment title — what a personal-tier summary is built from.
        body: Markdown body (a canary string in these tests).
        privacy_tier: The fragment's ``privacy_tier`` front-matter value.
        tags: Optional Obsidian tags. ``None`` — the default — omits the key
            entirely rather than writing an empty list, so front matter written
            by the callers that predate layer (f) is byte-identical to before.
        file_stem: Filename stem, when it must differ from *frag_id*. Added for
            :func:`_seed_redact_canaries`, whose whole point is a sentinel that
            lives in the **filename** — Creek fragment filenames are slugified
            titles, and ``creek.redact.scan`` reports the file a finding came
            from. Defaults to *frag_id*, so every caller that predates it
            writes byte-identical front matter to the same path as before. The
            two are kept separable rather than folded together because a
            canary in an *id* would be echoed back legitimately by
            ``creek.reflect`` and ``creek.compile``, which are handed the id by
            the caller — see :data:`_RUNTIME_INTIMATE_ID`.
        parent_id: Optional link up the hierarchy. ``None`` — the default —
            omits the key entirely, so front matter written by every caller
            that predates the ancestry fixture is byte-identical to before.
            That claim is not left to this sentence:
            :func:`test_write_fragment_leaves_flat_front_matter_byte_identical`
            reads it back off disk.
        structural_path: Optional persisted breadcrumb of ancestor headings,
            as ``creek.atomize.split._build_children`` writes it. Emitted
            under the same guard, and kept separable from *parent_id* on
            purpose: they are the two distinct halves of the ancestry channel
            and the gate ranks them differently — an ancestor reached through
            ``parent_id`` contributes its own tier, while a breadcrumb deeper
            than the walk could reach fails closed under
            ``AncestorIndex._own_tiers``'s rule (e).

    The two hierarchy kwargs are ported verbatim from
    ``tests/test_mcp_write_tools.py``'s own ``_write_fragment`` (#931/#1287),
    which already carries this exact emitted-only-when-supplied contract; they
    are not a second design. Its third hierarchy kwarg, ``child_ids``, is
    deliberately **not** ported:
    :func:`creek.classify.privacy_filter.build_ancestor_index` reads only
    ``parent_id`` and ``len(structural_path)``, so nothing this file gates on
    would ever consult it and the kwarg would be dead weight.

    Hoisting the three divergent ``_write_fragment`` copies in this suite
    into one shared writer is **#1751**, deliberately not done here for the
    reason :class:`_RecordingLLMFactory` gives for the five recorders it is
    the sibling of (#1275): several tests downstream of these writers assert
    exact front-matter key sets and exact fragment tallies, so the hoist
    needs its own diff and its own read-the-file-back proof.

    Returns:
        The path the fragment was written to.
    """
    metadata: dict[str, Any] = {
        "type": "fragment",
        "id": frag_id,
        "title": title,
        "created": datetime(2026, 5, 1, tzinfo=UTC).isoformat(),
        "ingested": datetime(2026, 5, 1, tzinfo=UTC).isoformat(),
        "source": {"platform": "journal", "author": "self"},
        "frequency": {"primary": "F1", "secondary": []},
        "privacy_tier": privacy_tier,
        "eddies": [],
    }
    if tags is not None:
        metadata["tags"] = tags
    if parent_id is not None:
        metadata["parent_id"] = parent_id
    if structural_path is not None:
        metadata["structural_path"] = structural_path
    target = vault / "01-Fragments" / "Notes" / f"{file_stem or frag_id}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        frontmatter.dumps(frontmatter.Post(content=body, **metadata)),
        encoding="utf-8",
    )
    return target


def _front_matter_keys(path: Path) -> set[str]:
    """Return the front-matter key names of the fragment file at *path*.

    Reads the bytes back off disk rather than inspecting the dict a writer
    built in-process: every claim this helper serves is a claim about what a
    *vault reader* sees, and an in-process assertion would pass just as
    happily against a writer that dropped the key on its way out.

    Args:
        path: A fragment file :func:`_write_fragment` wrote.

    Returns:
        The set of metadata keys present in that file's front matter.
    """
    return set(frontmatter.loads(path.read_text(encoding="utf-8")).metadata)


def test_write_fragment_leaves_flat_front_matter_byte_identical(
    tmp_path: Path,
) -> None:
    """Widening the writer for ancestry changes nothing for the callers that skip it.

    :func:`_write_fragment` is the chokepoint every fixture in this file
    writes through, and several assertions downstream of it are **exact
    sets** and **exact tallies** rather than containments —
    :func:`test_wheel_probe_still_counts_the_fragment_it_is_admitted_to`,
    :func:`test_mine_probe_still_reaches_the_admitted_corpus`, and the report
    and redact exact-set controls. A stray front-matter key would move those
    without touching a line of their source, so #1287's two new kwargs have
    to be provably inert for the callers that never pass them.

    Proved by reading the written file back, not by observing that the suite
    still passes: a green gate is an inference, and this is the single fact
    that inference would be resting on. The third case is the positive
    control — without it a helper that accepted both kwargs and silently
    discarded them would satisfy the first two and make
    :func:`ancestry_canary_vault` a vault with no ancestry in it.

    Args:
        tmp_path: pytest's per-test directory, used as a throwaway vault root.
    """
    base_keys = {
        "type",
        "id",
        "title",
        "created",
        "ingested",
        "source",
        "frequency",
        "privacy_tier",
        "eddies",
    }
    flat = _write_fragment(
        tmp_path,
        frag_id="frag-front-matter-flat",
        title="Flat",
        body="Flat body.",
        privacy_tier="open",
    )
    assert _front_matter_keys(flat) == base_keys, (
        "_write_fragment now writes a front-matter key its caller never asked "
        "for. Every exact-set and exact-tally assertion in this file reads a "
        "vault this helper wrote, so an extra key moves them silently."
    )

    tagged = _write_fragment(
        tmp_path,
        frag_id="frag-front-matter-tagged",
        title="Tagged",
        body="Tagged body.",
        privacy_tier="open",
        tags=["tag-a"],
    )
    assert _front_matter_keys(tagged) == base_keys | {"tags"}, (
        "supplying tags must add exactly the tags key and nothing else."
    )

    hierarchical = _write_fragment(
        tmp_path,
        frag_id="frag-front-matter-hierarchical",
        title="Hierarchical",
        body="Hierarchical body.",
        privacy_tier="open",
        parent_id="frag-front-matter-flat",
        structural_path=["Flat"],
    )
    assert _front_matter_keys(hierarchical) == base_keys | {
        "parent_id",
        "structural_path",
    }, (
        "the ancestry kwargs must reach the FILE, not just the helper's local "
        "dict. If they do not, every ancestry fixture below is a flat vault "
        "wearing an ancestry-shaped test name."
    )


def _admitted_by_id(vault: Path, ceiling: TierCeiling) -> dict[str, tuple[Path, str]]:
    """Return ``{fragment_id: (path, body)}`` for everything admitted at *ceiling*.

    Args:
        vault: Vault root.
        ceiling: The caller's declared ceiling.

    Returns:
        A mapping keyed by fragment id, so a *dropped* fragment shows up as a
        missing key rather than an off-by-one in a list comparison.
    """
    return {
        fragment.id: (path, body)
        for path, fragment, body in iter_admitted_fragments(vault, ceiling)
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def registered_tools(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Tool]:
    """Return the live MCP tool surface keyed by tool name.

    Built once per module from a throwaway vault: the schemas are derived from
    the tool signatures at registration time, so nothing here depends on vault
    contents. Module-scoped because these tests read the surface and never
    mutate it.
    """
    vault = tmp_path_factory.mktemp("read-gate-surface")
    for sub in ("00-Creek-Meta/audit", "01-Fragments/Notes", "creek-skills"):
        (vault / sub).mkdir(parents=True, exist_ok=True)
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    tools = asyncio.run(server.list_tools())
    return {tool.name: tool for tool in tools}


@pytest.fixture
def seeded_vault(tmp_path: Path) -> Path:
    """Return a vault holding one open, one personal and one intimate fragment.

    Each body is a distinct canary so a tier-filter regression is visible as a
    specific string in a specific place, not as a count that happens to differ.
    """
    _write_fragment(
        tmp_path,
        frag_id="frag-open",
        title="Open note",
        body=_OPEN_BODY,
        privacy_tier="open",
    )
    _write_fragment(
        tmp_path,
        frag_id="frag-personal",
        title=_PERSONAL_TITLE,
        body=_PERSONAL_BODY,
        privacy_tier="personal",
    )
    _write_fragment(
        tmp_path,
        frag_id="frag-intimate",
        title="Intimate note",
        body=_INTIMATE_BODY,
        privacy_tier="intimate",
    )
    return tmp_path


# ---------------------------------------------------------------------------
# Layer (a) — surface completeness
# ---------------------------------------------------------------------------


def test_tool_postures_cover_every_registered_tool(
    registered_tools: dict[str, Tool],
) -> None:
    """The manifest matches the live tool surface exactly, in both directions.

    Derived from ``server.list_tools()`` rather than a second hardcoded list,
    so the only way to add an MCP tool is to state, in
    ``creek_mcp.read_gate.TOOL_POSTURES``, how it relates to the caller's
    ceiling. "Nobody wrote a posture down" is the state this whole module
    exists to make impossible — an untriaged tool is indistinguishable from a
    tool somebody decided needs no gate.

    The reverse direction matters too: a manifest entry for a tool that no
    longer exists is a claim about nothing, and it inflates the apparent
    coverage of the surface.
    """
    manifest = set(TOOL_POSTURES)
    live = set(registered_tools)
    untriaged = live - manifest
    stale = manifest - live
    assert not untriaged, (
        f"MCP tool(s) registered with no read posture: {sorted(untriaged)}. "
        "Triage each one in creek_mcp.read_gate.TOOL_POSTURES: name the gate "
        "it calls (GATED), record it as NO_UNSUPPLIED_READ / "
        "CALLER_NAMED_PATHS / METADATA_ONLY / AUTH_TOKEN with a rationale, or "
        "file a gap issue and record it as UNGATED_KNOWN_GAP with gap_issue."
    )
    assert not stale, (
        "TOOL_POSTURES claims a posture for unregistered tool(s): "
        f"{sorted(stale)}. Delete the entry, or restore the tool."
    )
    assert live == manifest


def test_registered_tool_count_is_pinned(registered_tools: dict[str, Tool]) -> None:
    """The MCP surface is 25 tools; growing it is a deliberate act.

    A bare count is a cheap tripwire against the one edit the set-equality test
    above cannot see: adding a tool *and* a matching posture entry in a single
    change, where the posture was chosen to make the test quiet rather than to
    describe the tool. Bumping this number forces the author to look at the
    surface as a whole.
    """
    assert len(registered_tools) == _EXPECTED_TOOL_COUNT
    assert len(TOOL_POSTURES) == _EXPECTED_TOOL_COUNT


@pytest.mark.parametrize(("tool", "module", "symbol"), _PINNED_GATE_ROWS)
def test_pinned_gate_claims_are_not_downgraded(
    tool: str,
    module: str,
    symbol: str,
) -> None:
    """The tools that really enforce the ceiling keep saying so.

    Without this pin, a future edit could quietly relabel a genuinely gated
    tool as ``METADATA_ONLY`` — which reads as "no gate needed" — and every
    other layer would still pass, because the anti-lying checks only fire on
    entries that *claim* a gate. Pinning the exact ``(module, symbol)`` pair
    additionally stops the claim from being redirected at some other callable
    that happens to be invoked nearby.
    """
    entry = TOOL_POSTURES[tool]
    assert entry.posture is ReadPosture.GATED, (
        f"{tool} was recorded as {entry.posture.value!r}, but it enforces the "
        f"ceiling through {module}.{symbol}. Downgrading its posture hides a "
        "real gate from every reader of the manifest."
    )
    assert (entry.gate_module, entry.gate_symbol) == (module, symbol)


def test_pinned_gaps_keep_their_posture_and_issue() -> None:
    """The known-ungated tools stay labelled as gaps against their own issues.

    These read vault content without honouring the caller's ceiling. The
    posture is the honest record of that, and the issue number is the promise
    that someone is on the hook for it. Relabelling either one — without the
    code changing — converts a tracked gap into an invisible one.

    The table shrinks as gaps close: #968 took ``creek.report`` out of it, #969
    the two ``creek.state.*`` entries, #970 ``creek.journal`` and #971
    ``creek.skills.refresh`` — each *re-pointed* at the gate that closed it in
    :data:`_PINNED_GATE_ROWS` rather than merely deleted, so the claim stays
    checkable by layers (c) and (e) instead of disappearing.

    **Written as a loop rather than a parametrisation, and that is not style.**
    :data:`_PINNED_GAPS` is now empty, and ``pyproject.toml`` sets no
    ``empty_parameter_set_mark``, so pytest's default of ``skip`` would have
    turned this test into a silent skip behind a green gate — the assertion
    still in the file, still read as protection, and never executed again. A
    bare loop over an empty collection is a *pass*, which is honest: there is
    nothing to check today, and the moment a gap is recorded the loop has
    something to check with no edit required.
    :func:`test_the_manifest_records_no_ungated_gaps` is what keeps the empty
    state itself asserted rather than merely tolerated.
    """
    for tool, issue in sorted(_PINNED_GAPS.items()):
        entry = TOOL_POSTURES[tool]
        assert entry.posture is ReadPosture.UNGATED_KNOWN_GAP, (
            f"{tool} was recorded as {entry.posture.value!r}, but it reads vault "
            f"content without honouring the ceiling — a gap tracked by #{issue}. "
            "If the gap is genuinely closed, point the entry at the gate that "
            "closed it (GATED) rather than relabelling the posture."
        )
        assert entry.gap_issue == issue


def test_journal_carries_no_residual_gap_issue() -> None:
    """``creek.journal``'s posture and its story stay in step (#970).

    The other half of the re-point recorded in :data:`_PINNED_GATE_ROWS`,
    which pins the gate itself. What is pinned *here* is the property the
    deleted ``test_journal_is_pinned_as_no_unsupplied_read`` held before the
    gap closed: a reader must not be able to draw the wrong conclusion about
    journal from the manifest alone. That test said "the posture is
    reassuring, so the gap must be recorded next to it"; with the gap closed,
    the same intent inverts — a leftover ``gap_issue`` on a now-``GATED``
    entry would advertise a hole that is not there, send an auditor hunting
    #970 in a module that fixed it, and (via ``_GAP_ISSUE_TOOLS``) keep
    demanding the tool's own source still mention the issue as an open gap.
    """
    entry = TOOL_POSTURES["creek.journal"]
    assert entry.posture is ReadPosture.GATED
    assert entry.gap_issue is None, (
        "creek.journal is GATED by the #970 overwrite gate but still names a "
        f"gap issue (#{entry.gap_issue}). Drop gap_issue, or explain in the "
        "rationale what remains ungated."
    )


@pytest.mark.parametrize("tool", _PINNED_AUTH_TOKEN_TOOLS)
def test_purge_tools_are_pinned_as_auth_token(tool: str) -> None:
    """The five ``creek.purge.*`` tools are token-gated, not tier-gated.

    Purge is not tier-scoped — it destroys vault content rather than reading it
    — so it is gated fail-closed by ``CREEK_MCP_ELEVATED_TOKEN`` instead. The
    posture must say ``AUTH_TOKEN`` and not something ceiling-shaped, because
    layer (b) reads this field to decide whether the *absence* of a
    ``privacy_tier_ceiling`` parameter is deliberate or a bug.
    """
    assert TOOL_POSTURES[tool].posture is ReadPosture.AUTH_TOKEN


# ---------------------------------------------------------------------------
# Layer (b) — ceiling-parameter presence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", _CEILING_TOOLS)
def test_non_auth_token_tools_accept_a_privacy_tier_ceiling(
    tool: str,
    registered_tools: dict[str, Tool],
) -> None:
    """Every tool that is not token-gated exposes ``privacy_tier_ceiling``.

    The ceiling is the caller's *only* handle on how much of the vault a call
    may reach. A tool that does not accept it cannot be asked to restrict
    itself, and the remote cap in ``_BoundedFastMCP.call_tool`` silently reads
    ``OPEN`` for it. Driven off the manifest rather than a name prefix, so the
    invariant is tied to the posture a human recorded.
    """
    schema = registered_tools[tool].inputSchema
    assert "privacy_tier_ceiling" in schema["properties"], (
        f"{tool} has posture {TOOL_POSTURES[tool].posture.value!r} but exposes "
        "no privacy_tier_ceiling parameter. Either add the parameter or "
        "justify the omission with an AUTH_TOKEN posture."
    )


@pytest.mark.parametrize("tool", _AUTH_TOKEN_TOOLS)
def test_auth_token_tools_expose_no_privacy_tier_ceiling(
    tool: str,
    registered_tools: dict[str, Tool],
) -> None:
    """Token-gated tools deliberately do **not** take a ceiling.

    Documented in ``docs/mcp.md`` §"Purge tools deliberately do not accept a
    privacy_tier_ceiling". The asymmetry is asserted rather than merely skipped
    because adding the parameter here would be actively misleading: it would
    advertise a tier gate that ``creek_mcp.tools.purge`` does not implement,
    inviting a caller to believe ``ceiling=open`` limits what a purge destroys.
    """
    schema = registered_tools[tool].inputSchema
    assert "privacy_tier_ceiling" not in schema["properties"], (
        f"{tool} is AUTH_TOKEN-gated but now advertises a "
        "privacy_tier_ceiling. A ceiling parameter nobody enforces is worse "
        "than none; see docs/mcp.md."
    )


# ---------------------------------------------------------------------------
# Layer (c) — GATED claims verified against the implementation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", _GATED_TOOLS)
def test_gated_entries_declare_both_module_and_symbol(tool: str) -> None:
    """A ``GATED`` claim is only checkable if it names where to look.

    ``gate_module`` and ``gate_symbol`` are what turn "this tool is gated" from
    an assertion into a verifiable statement; a ``GATED`` entry missing either
    one would make layers (c) below vacuously pass.
    """
    entry = TOOL_POSTURES[tool]
    assert entry.gate_module is not None, f"{tool} claims GATED with no module"
    assert entry.gate_symbol is not None, f"{tool} claims GATED with no symbol"


def test_non_gated_entries_declare_no_gate() -> None:
    """Only ``GATED`` entries carry gate coordinates.

    A leftover ``gate_symbol`` on a downgraded entry would read, to a human
    skimming the manifest, as evidence of a gate that the posture itself
    disclaims — and it would be checked by nothing.
    """
    for name, entry in TOOL_POSTURES.items():
        if entry.posture is ReadPosture.GATED:
            continue
        assert entry.gate_module is None, (
            f"{name} is {entry.posture.value!r} but names gate module "
            f"{entry.gate_module!r}"
        )
        assert entry.gate_symbol is None, (
            f"{name} is {entry.posture.value!r} but names gate symbol "
            f"{entry.gate_symbol!r}"
        )


@pytest.mark.parametrize("tool", _GATED_TOOLS)
def test_gated_tools_expose_their_named_gate_symbol(tool: str) -> None:
    """The named gate exists in the named module.

    The cheapest way for the manifest to lie is to name a gate that was
    renamed, moved, or never existed. Importing the module and asking for the
    attribute catches that on the next test run instead of at the next audit.
    """
    entry = TOOL_POSTURES[tool]
    module = _import_tool_module(tool)
    assert entry.gate_symbol is not None
    assert hasattr(module, entry.gate_symbol), (
        f"{tool} claims to be gated by {entry.gate_module}."
        f"{entry.gate_symbol}, but that module has no such attribute. "
        "Either the gate moved (update the manifest) or it is gone (the tool "
        "is no longer gated and the posture is now a lie)."
    )


@pytest.mark.parametrize("tool", _GATED_TOOLS)
def test_gated_tools_actually_call_their_named_gate_symbol(tool: str) -> None:
    """The named gate is *invoked*, not merely importable.

    A gate that exists but is never called protects nothing, and this is the
    realistic decay path: a refactor moves the call out of the request path
    while the helper — and its docstring, and the manifest entry pointing at it
    — survive untouched. The AST walk requires a real call site, so an import,
    a re-export, or a mention in a comment cannot satisfy it.
    """
    entry = TOOL_POSTURES[tool]
    module = _import_tool_module(tool)
    assert entry.gate_symbol is not None
    assert _calls_symbol(module, entry.gate_symbol), (
        f"{tool} claims to be gated by {entry.gate_symbol}, but "
        f"{entry.gate_module} never calls it. A gate that is not invoked on "
        "the request path enforces nothing."
    )


# ---------------------------------------------------------------------------
# Layer (d) — gap-entry integrity
# ---------------------------------------------------------------------------


def test_every_ungated_gap_declares_a_tracking_issue() -> None:
    """``UNGATED_KNOWN_GAP`` without an issue is an *unknown* gap.

    The posture's whole claim is that the gap is tracked. Dropping
    ``gap_issue`` keeps the reassuring word "KNOWN" while removing the only
    thing that makes it true, and it also exempts the entry from the
    module-mention check below.
    """
    for tool in _UNGATED_GAP_TOOLS:
        entry = TOOL_POSTURES[tool]
        assert entry.gap_issue is not None, (
            f"{tool} is recorded as a known gap with no tracking issue. File "
            "one and record its number in gap_issue, or pick a posture that "
            "does not promise the gap is tracked."
        )


def test_gap_issue_numbers_are_positive_integers() -> None:
    """A tracking issue is a positive integer, not a placeholder.

    Guards the obvious escape hatches — ``0``, ``-1``, or a bool sneaking
    through ``int`` — that would satisfy a bare "is not None" check while
    pointing at no issue anyone can open.

    A loop rather than a parametrisation over :data:`_GAP_ISSUE_TOOLS`, which
    #971 emptied. ``pyproject.toml`` sets no ``empty_parameter_set_mark``, so
    pytest's default of ``skip`` would have deleted this check from the suite
    silently the moment the last gap closed; a loop over an empty list passes
    instead, and re-arms itself the moment a gap is recorded.
    """
    for tool in _GAP_ISSUE_TOOLS:
        issue = TOOL_POSTURES[tool].gap_issue
        assert isinstance(issue, int)
        assert not isinstance(issue, bool)
        assert issue > 0


def test_gap_issues_are_named_in_their_own_tool_module() -> None:
    """The tool's own source names the issue tracking its gap.

    The manifest is a file most readers of ``creek_mcp/tools/report.py`` will
    never open. Requiring the literal ``#<issue>`` in the module itself means
    the person editing the tool learns about the gap where they already are,
    and cannot extend the tool believing its reads are ceiling-filtered.

    A loop rather than a parametrisation, for the reason recorded on
    :func:`test_gap_issue_numbers_are_positive_integers`: an empty argument set
    is a silent skip under pytest's default ``empty_parameter_set_mark``, and a
    guardrail that skips itself out of existence when its subject list empties
    is worse than no guardrail, because the file still reads as protection.
    """
    for tool in _GAP_ISSUE_TOOLS:
        issue = TOOL_POSTURES[tool].gap_issue
        assert issue is not None
        source = inspect.getsource(_import_tool_module(tool))
        assert f"#{issue}" in source, (
            f"{_module_path_for(tool)} does not mention #{issue}. Add a posture "
            "note to the module docstring naming the gap and its issue, so a "
            "reader of the tool learns the ceiling is not enforced there."
        )


# ---------------------------------------------------------------------------
# Layer (e) — drift protection
# ---------------------------------------------------------------------------


def test_ungated_gap_tools_do_not_call_a_canonical_gate_primitive() -> None:
    """A tool recorded as an ungated gap must not already use a canonical gate.

    This is the anti-rot direction. When someone closes one of these gaps by
    adopting :func:`~creek_mcp.read_gate.refuse_above_ceiling` or
    :func:`~creek_mcp.read_gate.iter_admitted_fragments`, this test fails until
    they also flip the posture to ``GATED`` — so the manifest cannot rot into
    advertising a gap that was fixed months ago, which would send an auditor
    hunting a hole that is not there and leave a real gate unverified by layer
    (c).

    Scoped deliberately to the two *new* primitives and not to
    ``tier_allowed``/``write_tier_allowed``: ``creek.journal`` legitimately
    calls ``write_tier_allowed`` for its write-side gate while still carrying a
    read-side gap, so keying off the older helpers would make this test
    unsatisfiable for an honest entry.

    Looped over :data:`_UNGATED_GAP_TOOLS` rather than parametrised over it,
    now that #971 emptied the list. Under pytest's default
    ``empty_parameter_set_mark`` an empty argument set is a *skip*, so the
    anti-rot layer would have quietly stopped running at exactly the moment its
    subject list emptied — and the next gap recorded would have inherited a
    skipped guardrail that looks, in the file, like a live one.
    """
    for tool in _UNGATED_GAP_TOOLS:
        module = _import_tool_module(tool)
        for primitive in sorted(CANONICAL_GATE_PRIMITIVES):
            assert not _calls_symbol(module, primitive), (
                f"{tool} is recorded as an ungated known gap "
                f"(#{TOOL_POSTURES[tool].gap_issue}) but "
                f"{_module_path_for(tool)} already calls {primitive}. If the "
                "gap is closed, change the posture to GATED and name the gate; "
                "if it is not, this call is misleading."
            )


def test_the_manifest_records_no_ungated_gaps() -> None:
    """Every tracked read-side gap on the MCP surface is closed (#971).

    The three tests above are now loops over empty collections, which is the
    honest shape for "there is nothing to check" — but an empty loop passes just
    as happily when the collection is empty *by accident*, e.g. because someone
    renamed ``ReadPosture.UNGATED_KNOWN_GAP`` or broke the comprehension that
    derives these lists. This test states the empty set as a claim, so the
    layer keeps teeth: reaching zero ungated gaps was the point of #968, #969,
    #970, #972 and #971, and staying there is a property worth failing on.

    When a new gap is genuinely triaged, this is the test that says so out loud
    — and its failure is the prompt to add the tool to :data:`_PINNED_GAPS`,
    which re-arms the three loops above.
    """
    assert _UNGATED_GAP_TOOLS == [], (
        "the manifest records ungated known gap(s) again: "
        f"{_UNGATED_GAP_TOOLS}. That is allowed — a tracked gap is better than "
        "an untracked one — but it must be deliberate: add each tool to "
        "_PINNED_GAPS with its issue number so the loops above start checking "
        "it, and update this assertion."
    )
    assert _GAP_ISSUE_TOOLS == [], (
        "a TOOL_POSTURES entry carries a gap_issue again: "
        f"{_GAP_ISSUE_TOOLS}. A gap_issue on a GATED entry advertises a hole "
        "that is not there and sends an auditor hunting a closed issue — see "
        "test_journal_carries_no_residual_gap_issue for the same argument one "
        "tool at a time."
    )


def test_canonical_gate_primitives_name_the_exported_callables() -> None:
    """The primitive names are the two callables this module actually exports.

    :data:`~creek_mcp.read_gate.CANONICAL_GATE_PRIMITIVES` is consumed as
    *strings* by the AST walk above, so a typo or a rename would silently
    weaken layer (e) into scanning for a symbol nothing can ever call.
    Resolving each name back to a callable on the module closes that loop.
    """
    read_gate = importlib.import_module("creek_mcp.read_gate")
    assert CANONICAL_GATE_PRIMITIVES == _EXPECTED_PRIMITIVES
    for primitive in CANONICAL_GATE_PRIMITIVES:
        assert callable(getattr(read_gate, primitive))


# ---------------------------------------------------------------------------
# ``refuse_above_ceiling`` — the refusal primitive
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tier", "ceiling"),
    [
        (PrivacyTier.OPEN, TierCeiling.OPEN),
        (PrivacyTier.UNCLASSIFIED, TierCeiling.PERSONAL),
        (PrivacyTier.OPEN, TierCeiling.PERSONAL),
        (PrivacyTier.PERSONAL, TierCeiling.PERSONAL),
        (PrivacyTier.INTIMATE, TierCeiling.INTIMATE),
        (PrivacyTier.PERSONAL, TierCeiling.ALL),
        (PrivacyTier.INTIMATE, TierCeiling.ALL),
    ],
)
def test_refuse_above_ceiling_admits_content_within_the_ceiling(
    tier: PrivacyTier,
    ceiling: TierCeiling,
) -> None:
    """Admitted content produces no refusal — ``None`` means "carry on".

    The rows mirror ``tier_allowed``'s matrix because this primitive must
    *delegate* to it rather than re-deriving admission. A second, private
    ranking inside the read gate is exactly how two parts of the MCP surface
    end up disagreeing about whether a fragment is readable.

    ``unclassified`` at ``ceiling=personal`` is included on purpose, and #961
    is why it reads ``personal`` rather than ``open``. The MCP-side ranking
    (``creek_mcp.tier_ceiling._TIER_RANK``) used to admit ``unclassified`` at
    ``open``, diverging from the reader-caution ranking in
    ``creek.classify.privacy_filter``. That split is now **closed**: both rank
    it with ``personal``, so ``personal`` is the lowest ceiling that admits it.
    The row stays here for the same reason it was here before — this primitive
    must not re-decide admission either way, and pinning the tier the two
    rankings now agree on is what makes a future re-divergence fail here.
    """
    assert (
        refuse_above_ceiling(tool="creek.reflect", content_tier=tier, ceiling=ceiling)
        is None
    )


@pytest.mark.parametrize("ceiling", list(TierCeiling))
def test_refuse_above_ceiling_passes_raw_caller_content(ceiling: TierCeiling) -> None:
    """``content_tier=None`` is never above the ceiling, at any ceiling.

    ``None`` is what a tool has when the caller supplied the text inline: it
    carries no classification and it is the caller's own words, so refusing it
    would mean refusing callers access to what they just typed. Mirrors
    ``creek_mcp.tools.reflect._above_ceiling``, which this primitive
    generalises. Parametrised over every ceiling so the ``None`` short-circuit
    cannot be implemented as a quirk of one branch.
    """
    assert (
        refuse_above_ceiling(tool="creek.reflect", content_tier=None, ceiling=ceiling)
        is None
    )


def test_refuse_above_ceiling_returns_the_canonical_refusal_payload() -> None:
    """An above-ceiling read yields exactly the shared refusal dict.

    Equality against ``refusal_response(...)`` — rather than a spot-check of
    ``status`` — pins the whole payload: the same four keys every other MCP
    refusal uses, no extras, and the fixed generic reason. An extra key here
    would be a new, unreviewed channel out of the gate.
    """
    response = refuse_above_ceiling(
        tool="creek.reflect",
        content_tier=PrivacyTier.INTIMATE,
        ceiling=TierCeiling.OPEN,
    )
    assert response == refusal_response(
        tool="creek.reflect",
        ceiling=TierCeiling.OPEN,
        reason=GENERIC_ABOVE_CEILING_REASON,
    )


@pytest.mark.parametrize(
    ("tier", "ceiling"),
    [
        (PrivacyTier.PERSONAL, TierCeiling.OPEN),
        (PrivacyTier.INTIMATE, TierCeiling.OPEN),
        (PrivacyTier.INTIMATE, TierCeiling.PERSONAL),
    ],
)
def test_refuse_above_ceiling_never_echoes_the_content_tier(
    tier: PrivacyTier,
    ceiling: TierCeiling,
) -> None:
    """The refusal leaks no bit about the tier of content the caller cannot read.

    This is the load-bearing property, and the reason
    :func:`creek_mcp.tools.reflect._admit_entry` carries a comment block at its
    ``_above_ceiling`` refusal saying so (cited by symbol per #1103; the line
    span this sentence used to name had drifted onto a different function):
    the offending tier is derived from content the caller is *not* admitted to,
    so echoing it turns every refusal into a tier-classification oracle over
    the corpus — probe an id, read the tier back out of the error.

    Asserted against the serialised response rather than the ``reason`` field
    alone, because the leak is just as real in an extra ``content_tier`` key
    added "for debugging". The refusal must be indistinguishable across every
    above-ceiling tier at a given ceiling.
    """
    response = refuse_above_ceiling(
        tool="creek.reflect", content_tier=tier, ceiling=ceiling
    )
    assert response is not None
    serialised = json.dumps(response)
    assert tier.value not in serialised, (
        f"the refusal for {tier.value!r} content at ceiling {ceiling.value!r} "
        f"echoes the content tier: {serialised}. That is a one-bit oracle over "
        "content the caller is not admitted to."
    )
    assert set(response) == {"status", "tool", "tier_ceiling", "reason"}
    assert response["reason"] == GENERIC_ABOVE_CEILING_REASON


def test_generic_above_ceiling_reason_names_no_tier() -> None:
    """The fixed reason string mentions no privacy tier at all.

    The oracle test above compares against the tier that was actually passed;
    this one closes the remaining hole, where a well-meaning reason like
    "personal or intimate content was excluded" would be tier-free for the
    *offending* tier while still narrowing the corpus for an attacker.
    """
    for tier in PrivacyTier:
        assert tier.value not in GENERIC_ABOVE_CEILING_REASON, (
            f"GENERIC_ABOVE_CEILING_REASON names the {tier.value!r} tier: "
            f"{GENERIC_ABOVE_CEILING_REASON!r}"
        )


def test_refuse_above_ceiling_fails_closed_on_an_unrecognised_tier() -> None:
    """An unrecognised tier is handled as ``intimate``, never as ``open``.

    A tier value the ranking has never heard of is a tier nobody can vouch for.
    ``tier_sensitivity`` ranks it with ``intimate``, so it must be refused
    everywhere ``intimate`` is refused (``open`` and ``personal``) and admitted
    only where ``intimate`` is admitted.

    The admitted rows are asserted as *equality with ``intimate``'s outcome*
    rather than as a flat "refused at every ceiling but ``all``". That keeps
    the test honest about delegation: making this primitive stricter than
    ``tier_allowed`` would give the read gate a private admission rule that can
    drift from the predicate the rest of the MCP surface uses, and drift is the
    failure this module exists to prevent. The unknown value must also never
    appear in the refusal — an unrecognised tier is still content the caller
    cannot read.
    """
    unknown = cast("PrivacyTier", "not-a-tier")
    for ceiling in (TierCeiling.OPEN, TierCeiling.PERSONAL):
        response = refuse_above_ceiling(
            tool="creek.reflect", content_tier=unknown, ceiling=ceiling
        )
        assert response is not None, (
            f"an unrecognised tier was admitted at ceiling {ceiling.value!r}; "
            "unknown tiers must fail closed with intimate"
        )
        assert "not-a-tier" not in json.dumps(response)
    for ceiling in (TierCeiling.INTIMATE, TierCeiling.ALL):
        as_unknown = refuse_above_ceiling(
            tool="creek.reflect", content_tier=unknown, ceiling=ceiling
        )
        as_intimate = refuse_above_ceiling(
            tool="creek.reflect",
            content_tier=PrivacyTier.INTIMATE,
            ceiling=ceiling,
        )
        assert as_intimate is None
        assert as_unknown == as_intimate


# ---------------------------------------------------------------------------
# ``iter_admitted_fragments`` — the corpus-walk primitive
# ---------------------------------------------------------------------------


def test_iter_admitted_fragments_drops_intimate_at_the_open_ceiling(
    seeded_vault: Path,
) -> None:
    """At ``ceiling=open`` an intimate fragment is not yielded at all.

    Not yielded — not yielded-with-an-empty-body, not yielded-as-a-stub. A
    caller at the open ceiling must not learn that the fragment exists, since
    its id and title are themselves content above the ceiling. The canary
    assertion covers the sloppier failure where the fragment is filtered out of
    the ids but its body still rides along in some other slot.
    """
    admitted = _admitted_by_id(seeded_vault, TierCeiling.OPEN)
    assert "frag-intimate" not in admitted
    assert set(admitted) == {"frag-open", "frag-personal"}
    blob = json.dumps({key: value[1] for key, value in admitted.items()})
    assert _INTIMATE_BODY not in blob


def test_iter_admitted_fragments_summarises_personal_at_the_open_ceiling(
    seeded_vault: Path,
) -> None:
    """At ``ceiling=open`` a personal fragment yields a title-only summary.

    This is the Ontology §13.2 promise, delegated to
    ``creek.classify.privacy_filter.filter_fragments_by_tier`` via
    ``to_privacy_override``: personal content contributes that it exists and
    what it is called, never its body. Exact string equality against
    ``_summarize_personal``'s output — a substring or truthiness check would
    pass for a body that merely *starts* with the summary.

    The open fragment's full body is asserted in the same test so a filter that
    summarised everything (trivially leak-free, and useless) cannot pass.
    """
    admitted = _admitted_by_id(seeded_vault, TierCeiling.OPEN)
    assert admitted["frag-personal"][1].strip() == _PERSONAL_SUMMARY
    assert _PERSONAL_BODY not in admitted["frag-personal"][1]
    assert admitted["frag-open"][1].strip() == _OPEN_BODY


def test_iter_admitted_fragments_yields_the_fragment_path(
    seeded_vault: Path,
) -> None:
    """Each yielded triple carries the path the fragment was loaded from.

    Callers need the path to attribute, re-read, or link the fragment; a
    primitive that yields the right bodies against the wrong paths would have
    every tier assertion above still pass.
    """
    admitted = _admitted_by_id(seeded_vault, TierCeiling.ALL)
    notes = seeded_vault / "01-Fragments" / "Notes"
    assert admitted["frag-open"][0] == notes / "frag-open.md"
    assert admitted["frag-personal"][0] == notes / "frag-personal.md"
    assert admitted["frag-intimate"][0] == notes / "frag-intimate.md"


def test_iter_admitted_fragments_yields_full_bodies_at_the_all_ceiling(
    seeded_vault: Path,
) -> None:
    """At ``ceiling=all`` every fragment is yielded with its full body.

    The permissive direction has to be pinned too: a gate that drops everything
    is not a gate, it is an outage, and it would satisfy every leak assertion
    in this file. ``all`` is the explicit operator override, so nothing is
    dropped and nothing is summarised.
    """
    admitted = _admitted_by_id(seeded_vault, TierCeiling.ALL)
    assert set(admitted) == {"frag-open", "frag-personal", "frag-intimate"}
    assert admitted["frag-open"][1].strip() == _OPEN_BODY
    assert admitted["frag-personal"][1].strip() == _PERSONAL_BODY
    assert admitted["frag-intimate"][1].strip() == _INTIMATE_BODY
    blob = json.dumps({key: value[1] for key, value in admitted.items()})
    assert "[Personal-tier summary" not in blob


@pytest.mark.parametrize("ceiling", list(TierCeiling))
def test_iter_admitted_fragments_tolerates_a_missing_fragments_directory(
    tmp_path: Path,
    ceiling: TierCeiling,
) -> None:
    """A vault with no ``01-Fragments`` yields nothing instead of crashing.

    This is the new-user and freshly-``creek init``-ed case. Every tool that
    adopts this primitive inherits its empty-vault behaviour, so raising here
    would turn "you have no fragments yet" into a tool-wide error at every
    ceiling.
    """
    assert list(iter_admitted_fragments(tmp_path, ceiling)) == []


# ---------------------------------------------------------------------------
# The two primitives must agree with each other (#961)
#
# Everything above tests each primitive on its own terms. This section tests
# the one property neither can establish alone: that a caller who satisfies
# the ceiling through ``refuse_above_ceiling`` and a caller who satisfies it
# through ``iter_admitted_fragments`` are told the same thing about the same
# fragment. They were not, before #961.
# ---------------------------------------------------------------------------


def test_both_gate_primitives_treat_unclassified_exactly_as_personal(
    tmp_path: Path,
) -> None:
    """The two canonical primitives agree about an explicit ``unclassified`` (#961).

    This module's whole premise is that a tool satisfies the ceiling through one
    of exactly two primitives (:data:`CANONICAL_GATE_PRIMITIVES`) rather than
    re-deriving policy. That premise is worth nothing if the two primitives
    disagree — and they did: ``refuse_above_ceiling`` delegates to
    ``creek_mcp.tier_ceiling.tier_allowed``, which ranked ``unclassified`` with
    ``open`` and therefore *admitted* it at ``ceiling=open``, while
    ``iter_admitted_fragments`` delegates to
    ``creek.classify.privacy_filter.filter_fragments_by_tier``, which has
    treated the same value as ``personal`` since #876. Two adopters of "the
    canonical gate" reached opposite conclusions about one fragment. #961 closes
    that by moving the MCP ranking to 1, with ``personal``.

    "Agree" needs stating carefully, because the primitives are not the same
    shape: ``refuse_above_ceiling`` is a hard cutoff (admit or refuse) and
    ``iter_admitted_fragments`` summarises rather than drops. So agreement is
    asserted as *both treat ``unclassified`` exactly as they treat ``personal``*:

    - the refusal payload for ``unclassified`` must be non-``None`` **and**
      equal to the one ``personal`` produces at the same ceiling;
    - the body yielded for the unclassified fragment must equal the body
      yielded for a ``personal`` fragment with the same title — string
      equality against a sibling's real treatment, not against a hardcoded
      ``"[Personal-tier summary: ..."`` this test would have to keep in sync.

    The ``open`` fragment is seeded alongside them so a degenerate filter that
    summarised or emptied everything — which would satisfy both equalities —
    still fails.

    Args:
        tmp_path: pytest's per-test temporary directory, used as the vault root
            (the seeded fixture holds no unclassified fragment, and adding one
            to it would change the exact-set assertions its other users make).
    """
    _write_fragment(
        tmp_path,
        frag_id="frag-unclassified",
        title=_TWIN_TITLE,
        body=_UNCLASSIFIED_BODY,
        privacy_tier="unclassified",
    )
    _write_fragment(
        tmp_path,
        frag_id="frag-personal-twin",
        title=_TWIN_TITLE,
        body=_PERSONAL_BODY,
        privacy_tier="personal",
    )
    _write_fragment(
        tmp_path,
        frag_id="frag-open",
        title="Open note",
        body=_OPEN_BODY,
        privacy_tier="open",
    )

    as_unclassified = refuse_above_ceiling(
        tool="creek.reflect",
        content_tier=PrivacyTier.UNCLASSIFIED,
        ceiling=TierCeiling.OPEN,
    )
    as_personal = refuse_above_ceiling(
        tool="creek.reflect",
        content_tier=PrivacyTier.PERSONAL,
        ceiling=TierCeiling.OPEN,
    )
    assert as_unclassified is not None, (
        "refuse_above_ceiling admitted an explicitly-unclassified fragment at "
        "ceiling=open while iter_admitted_fragments summarises the same "
        "fragment as personal; the two canonical gates disagree (#961)"
    )
    assert as_unclassified == as_personal

    admitted = _admitted_by_id(tmp_path, TierCeiling.OPEN)
    blob = json.dumps({key: value[1] for key, value in admitted.items()})
    assert _UNCLASSIFIED_BODY not in blob
    assert (
        admitted["frag-unclassified"][1].strip()
        == admitted["frag-personal-twin"][1].strip()
    )
    assert admitted["frag-open"][1].strip() == _OPEN_BODY


# ---------------------------------------------------------------------------
# Layer (f) — runtime canary probe
#
# Everything above is static: it reads the manifest, the tool schemas, and the
# tools' source. That is enough to prove a gate is declared, exists and is
# called — and no more. A second read of the corpus, added *alongside* an
# untouched gate call, is invisible to all of it. What follows calls each
# GATED tool for real and looks at what comes back.
# ---------------------------------------------------------------------------

# Sentinels in the same unmistakable style as the bodies above, but distinct
# values: these travel through four different tools, and a collision with the
# iter_admitted_fragments canaries would make a failure ambiguous about which
# fixture leaked.
_RUNTIME_OPEN_CANARY = "CANARY-RUNTIME-OPEN-4e8b"
_RUNTIME_INTIMATE_CANARY = "CANARY-RUNTIME-INTIMATE-7d21"

# The ids are deliberately canary-free. ``creek.reflect`` and ``creek.compile``
# are *given* these ids by the caller, so echoing one back is not a leak; only
# the content behind it is. Keeping the sentinel out of the id means a probe
# failure can only mean "the tool reached the content".
_RUNTIME_OPEN_ID = "frag-runtime-open"
_RUNTIME_INTIMATE_ID = "frag-runtime-intimate"

# A third sentinel and a third id, belonging to layer (g) (#1036) but declared
# here with the other two so the next probe author picks a value that cannot
# collide with one already in flight. Layer (f) has no use for a ``personal``
# fragment; layer (g) does, and the reason is the whole point of that layer —
# ``personal`` is the tier the personal-summary residue survives at, so a
# prompt-channel assertion that only knows about ``intimate`` is green over
# the one leak this repo has already found. See
# :func:`_assert_prompt_channel_clean`.
_RUNTIME_PERSONAL_CANARY = "CANARY-RUNTIME-PERSONAL-6c19"
_RUNTIME_PERSONAL_ID = "frag-runtime-personal"

# A fourth sentinel, declared here with the other three for the same reason
# the third is: so the next probe author picks a value that cannot collide
# with one already in flight. It belongs to #1287 and travels a route none of
# the three above can. Those three ride a fragment the caller NAMES; this one
# rides a fragment the caller never names, reaching an admitted ``open``
# child's prompt through that child's persisted ``structural_path``. That is
# the one privacy channel ``canary_vault`` cannot express, because
# :func:`_write_fragment`'s callers there write no hierarchy at all.
_RUNTIME_ANCESTOR_CANARY = "CANARY-RUNTIME-ANCESTOR-9f04"

# The sentinel lives in the ancestor's TITLE, and only there. A title is what
# ``creek.atomize.split._build_children`` accumulates into each child's
# ``structural_path``, and what ``creek.compile.engine._build_prompt`` renders
# after ``structural_path: ``. Putting it in the body or the tags as well
# would make a hit ambiguous about WHICH field carried it, and the breadcrumb
# is the whole claim. (``tests/test_mcp_write_tools.py``'s ``_ANCESTOR_HEADING``
# makes the same argument for using a real heading rather than a bare marker;
# this one carries a sentinel too, because unlike that file's assertions
# #1287's sweep the serialised envelope, where a realistic phrase could be
# excused as having come from anywhere.)
_ANCESTRY_ANCESTOR_HEADING = f"Ritual with M. {_RUNTIME_ANCESTOR_CANARY}"

# The ids stay canary-free for the reason :data:`_RUNTIME_OPEN_ID` gives:
# ``creek.compile`` is *handed* these ids by the caller, so echoing one back
# is not a leak, and a sentinel in an id would make a probe failure ambiguous
# about whether the tool reached the content.
_ANCESTRY_ANCESTOR_ID = "frag-runtime-ancestor"
_ANCESTRY_CHILD_ID = "frag-runtime-child"
_ANCESTRY_ORPHAN_ID = "frag-runtime-orphan"

# The within-ceiling fixture's heading is deliberately sentinel-free: it names
# an ``open`` ancestor whose heading is *allowed* to reach the prompt, and
# reusing the canary for something admitted would blur what a canary means
# everywhere else in this layer.
_WITHIN_CEILING_HEADING = "Notes from the front step"

# ``creek_mcp/tools/reflect.py`` inlines this string at its #846 gate rather
# than naming a constant, so it is repeated here. Asserted (rather than a bare
# ``status == "refused"``) because reflect has a second refusal — "entry_ref
# not found" — and a probe that accepted either would go green if reflect
# simply stopped resolving the fragment, which proves nothing about the gate.
_REFLECT_ABOVE_CEILING_REASON = "entry_ref tier exceeds ceiling"

# ``creek.journal``'s probe writes its own entry (see ``_seed_journal_canary``),
# so it needs an idempotency key and a stable timestamp. The key is deliberately
# canary-free: it is the caller's own string and the tool echoes it back on
# success, so a sentinel in it would make a leak assertion ambiguous.
_JOURNAL_PROBE_EXTERNAL_ID = "runtime-probe-journal-970"
_JOURNAL_PROBE_TS = datetime(2026, 5, 1, tzinfo=UTC).isoformat()
# The refused caller's *own* text. It must reach no file in the vault: a
# refusal that still staged or wrote this body would be the #970 bug with a
# tidier response.
_JOURNAL_REPLACEMENT_CANARY = "CANARY-RUNTIME-JOURNAL-REPLACEMENT-3a6c"

# ``creek.upload``'s probe writes its own document, for the same reason
# ``creek.journal``'s does: the gate resolves its target through the *upload*
# source ledger, so a fragment that never arrived through this tool has no
# record and the call would be a plain creation. The payload is deliberately a
# ``.md``: it routes to the markdown ingestor, which needs nothing beyond the
# standard library and ``python-frontmatter``, where a ``.png`` would need the
# tesseract system binary and an ``.xlsx`` an optional extra — either would
# make layer (f) environment-dependent.
_UPLOAD_PROBE_EXTERNAL_ID = "runtime-probe-upload-1023"
_UPLOAD_PROBE_FILENAME = "runtime-probe.md"
# The refused caller's own bytes, which must reach no file in the vault — the
# staged copy under 00-Creek-Meta/adepthood/uploads/ included, since that is
# what makes the gate's position above ``_stage_upload`` checkable.
_UPLOAD_REPLACEMENT_CANARY = "CANARY-RUNTIME-UPLOAD-REPLACEMENT-8f52"

_PROBE_EXEMPT: dict[str, str] = {
    "creek.draft": (
        "draft_tool DOES answer status='ok' on a bare fixture, so nothing "
        "about the response shape is what excuses it. The reason is upstream "
        "of the envelope: on any fixture this small the IdeaMiner falls back "
        "to MiningStrategy.UNEXPLORED_ONTOLOGY, whose seed is built from "
        "ontology enum labels rather than from the corpus, so the response "
        "comes back with source_fragments == [] and no fragment title, tag or "
        "body of ANY tier in it. A canary assertion over that envelope would "
        "be vacuous in both directions — the intimate exclusion could not "
        "fail and the open positive control could not pass. Its corpus walk "
        "is IdeaMiner(privacy_override=to_privacy_override(ceiling)) — "
        "byte-for-byte the walk creek.mine is probed through below — so the "
        "read path is covered even though draft's own envelope is not. "
        "test_the_draft_response_exemption_is_still_true executes this reason "
        "rather than trusting it."
    ),
}
"""``GATED`` tools that cannot be probed *here*, each with the reason why.

Read these as claims, not as boilerplate: an exemption is the one way a
``GATED`` tool escapes layer (f), so a reason that does not survive being
checked against the tool's source is a hole in the layer.

``creek.author`` was the second entry here until **#1279**. Every
load-bearing clause of its reason was false — ``author_tool`` calls no
``load_config``, its ``except Exception`` span is never entered on the canary
fixture, and the desk answers ``status='ok'`` with cited corpus content on a
vault with no config file, no credential and no skills tree. It is probed by
:func:`_probe_author` now. Two things kept that claim alive for as long as it
stood, and both are closed above: nothing pinned the *membership* of this
dict, and nothing *executed* any reason in it. See
:func:`test_the_response_probe_exemption_set_is_pinned` and
:data:`_PROBE_EXEMPT_GUARDS`.
"""

_PROBE_EXEMPT_GUARDS: dict[str, str] = {
    "creek.draft": "test_the_draft_response_exemption_is_still_true",
}
"""Layer-(f) exemption → the test that *executes* its stated reason.

Kept as a second dict rather than folded into :data:`_PROBE_EXEMPT`, and the
difference is exactly the one this issue is about. An exemption reason may
*mention* its guard — the entry above does — but a mention is prose, and
nothing resolves it; that is how ``creek.author``'s reason could name a
``load_config`` call the tool does not make. A key here is a name
:func:`test_every_response_probe_exemption_has_an_executable_guard` looks up
in module globals and asserts callable, in both directions. Folding the two
together would put that name inside the string the prose grader measures for
length and specificity, which is how a registry entry starts counting as an
argument.
"""


def _forbidden_llm_factory(tier: PrivacyTier, *, max_tokens: int | None = None) -> Any:
    """Fail loudly instead of returning an LLM — the gate must never reach here.

    Both probed tools that take it — ``creek.reflect`` and ``creek.compile`` —
    build their model client *below* the ceiling gate, so on an above-ceiling
    request this factory must not be invoked at all. It is deliberately **not**
    given to :func:`_probe_author`, which addresses no above-ceiling target and
    therefore reaches the model legitimately at ``ceiling=open``; that probe's
    docstring gives the argument.

    A stub that quietly returned ``"{}"`` would let a broken gate look clean:
    the tool would call the model, get nothing quotable back, and answer with
    a canary-free envelope. Raising turns that same path into a failure
    that names what happened.

    Args:
        tier: The routing tier the tool derived — reported in the message
            because *which* tier reached the factory is the first thing a
            reader will want.

    Returns:
        Never returns.

    Raises:
        AssertionError: Always. Neither ``reflect_tool`` (catches
            ``RuntimeError``) nor ``compile_tool`` (catches ``ValueError`` /
            ``RuntimeError``) swallows it, so it surfaces as a test failure
            rather than as a structured refusal.
    """
    del max_tokens
    msg = (
        "the ceiling gate let an above-ceiling read through to the model: an "
        f"LLM client was built for tier {tier!r} on a request the tool was "
        "supposed to refuse before reaching any provider"
    )
    raise AssertionError(msg)


def _probe_wheel(vault: Path) -> dict[str, Any]:
    """Call ``creek.wheel`` at the open ceiling over the canary vault.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    return wheel_tool(vault_path=vault, privacy_tier_ceiling=TierCeiling.OPEN)


def _probe_mine(vault: Path) -> dict[str, Any]:
    """Call ``creek.mine`` at the open ceiling, unbounded.

    ``limit=0`` returns *every* seed. A default-limited call could hide a leak
    behind truncation — the probe would then be asserting on the first ten
    seeds rather than on the tool's whole output.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    return mine_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.OPEN,
        limit=0,
    )


class _MissionEchoFactory:
    """A ``creek.mission`` factory whose model writes back the prompt it was sent.

    The answer is a well-formed mission whose ``mission`` field *is* the
    prompt, so the response's ``markdown`` and the saved note both carry every
    byte that crossed to the model. That turns the response and artifact
    channels into readings of the prompt channel as well: a canary that
    reached the model cannot stay out of either. The fields are collapsed to
    one line on the way through, which leaves the whitespace-free sentinels
    intact.
    """

    def __call__(
        self, tier: PrivacyTier, *, max_tokens: int | None = None
    ) -> Callable[[str], str]:
        """Return the echoing completion callable; the tier is not under test."""
        del tier, max_tokens
        return self._complete

    @staticmethod
    def _complete(prompt: str) -> str:
        """Answer with a mission whose body is *prompt*."""
        return json.dumps(
            {
                "title": "Echo",
                "mission": prompt,
                "values": [{"name": "Echo", "statement": "The prompt, returned."}],
            }
        )


def _probe_mission(vault: Path) -> dict[str, Any]:
    """Call ``creek.mission`` at the open ceiling with the prompt-echoing model.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    return mission_tool(
        vault_path=vault,
        llm_factory=_MissionEchoFactory(),
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _probe_reflect(vault: Path) -> dict[str, Any]:
    """Call ``creek.reflect`` at the open ceiling on the intimate canary.

    ``care_guard=None`` keeps the #753 seam out of the picture: this probe is
    about the #846 read gate, and the gate sits above the care seam precisely
    so an unadmitted caller cannot reach it.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    return reflect_tool(
        vault_path=vault,
        llm_factory=_forbidden_llm_factory,
        entry_ref=_RUNTIME_INTIMATE_ID,
        privacy_tier_ceiling=TierCeiling.OPEN,
        care_guard=None,
    )


def _probe_compile(vault: Path) -> dict[str, Any]:
    """Call ``creek.compile`` at the open ceiling over the intimate canary.

    The target metadata is deliberately sentinel-free: ``target_id`` and
    ``target_title`` are the caller's own strings, so a response echoing them
    would say nothing about the corpus and would only blur the assertion.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    return compile_tool(
        vault_path=vault,
        fragment_ids=[_RUNTIME_INTIMATE_ID],
        target_kind="thread",
        target_id="thread-runtime-probe",
        target_title="Runtime probe target",
        llm_factory=_forbidden_llm_factory,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _probe_report(vault: Path) -> dict[str, Any]:
    """Call ``creek.report`` (``tags``) at the open ceiling over the canary vault.

    ``tags`` is the report type the #968 reproduction used and the only one that
    reaches all five of ``TagGardenGenerator``'s scan directories.
    ``generate_garden`` writes ``00-Creek-Meta/Tag-Garden.md`` without creating
    its parent, and ``canary_vault`` is a bare fragment vault, so the probe
    creates the meta folder first.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    return report_tool(
        vault_path=vault,
        report_type="tags",
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _seed_state_carriers(vault: Path) -> None:
    """Give the two ``creek.state.*`` probes a canary the state report can render.

    ``canary_vault`` puts each sentinel in a fragment's ``title``, body and
    ``tags``, which covers an index-shaped, a body-shaped and a tag-garden-shaped
    response. The state report renders **none** of those three: it aggregates
    counts, eddy/thread titles, synchronicity ids, orphan *paths* and liminal
    file *stems*. A state probe run against the bare fixture would therefore
    produce a canary-free report whether or not any ceiling was enforced —
    vacuous in exactly the way ``_probe_state_read``'s docstring warns about,
    and the reason this helper exists rather than the probe simply calling the
    tool.

    So the probe adds a carrier the report does render: a ``10-Liminal/Unnamed``
    note whose file stem *is* the sentinel, one per tier. The ``open`` one is
    the positive control — the render probe's own test asserts it is present in
    the same bytes, so a gate broken in the drop-everything direction cannot
    pass by writing an empty report.

    ``00-Creek-Meta`` is created for the same reason ``_probe_report`` creates
    it: ``canary_vault`` is a bare fragment vault and the MCP audit log writes
    there.

    Args:
        vault: The seeded canary vault, mutated in place.
    """
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    unnamed = vault / "10-Liminal" / "Unnamed"
    unnamed.mkdir(parents=True, exist_ok=True)
    for canary, tier in (
        (_RUNTIME_OPEN_CANARY, "open"),
        (_RUNTIME_INTIMATE_CANARY, "intimate"),
    ):
        stem = f"unnamed-{canary}"
        metadata: dict[str, Any] = {
            "type": "fragment",
            "id": stem,
            "title": stem,
            "created": datetime(2026, 5, 1, tzinfo=UTC).isoformat(),
            "ingested": datetime(2026, 5, 1, tzinfo=UTC).isoformat(),
            "source": {"platform": "journal", "author": "self"},
            "frequency": {"primary": "unclassified", "secondary": []},
            "privacy_tier": tier,
        }
        (unnamed / f"{stem}.md").write_text(
            frontmatter.dumps(frontmatter.Post(content="unnamed body", **metadata)),
            encoding="utf-8",
        )


def _probe_state_render(vault: Path) -> dict[str, Any]:
    """Call ``creek.state.render`` at the open ceiling over the canary vault.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    _seed_state_carriers(vault)
    return state_render_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _probe_state_read(vault: Path) -> dict[str, Any]:
    """Render at ``ceiling=all`` first, *then* read at the open ceiling.

    The render is not setup convenience — it is what makes this probe mean
    anything. ``canary_vault`` holds no ``00-Creek-Meta/State/latest.md``, so a
    bare ``state_read_tool`` call would return ``status="empty"`` with an empty
    ``content``, and the shared canary assertion would pass on a vault where
    there was never anything to leak. Rendering at ``ceiling=all`` first puts
    the intimate canary genuinely into the artifact the read then addresses, so
    a missing gate produces a real leak rather than a vacuous pass.

    :func:`_seed_state_carriers` is the other half of that: without it the
    ``ceiling=all`` render would itself be canary-free, because the state
    report renders none of the three places ``canary_vault`` hides a sentinel.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    _seed_state_carriers(vault)
    state_render_tool(vault_path=vault, privacy_tier_ceiling=TierCeiling.ALL)
    return state_read_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


_DRAFTS_READ_INTIMATE_PATH = "07-Voice/Drafts/2026-11-10-intimate.md"
_DRAFTS_READ_OPEN_PATH = "07-Voice/Drafts/2026-11-10-open.md"


def _seed_saved_drafts(vault: Path) -> None:
    """Save one intimate-stamped and one open-stamped draft, each with a canary.

    ``canary_vault`` holds no saved drafts, so a bare ``drafts_read_tool`` call
    would answer ``not_found`` and the canary sweep would pass over nothing.
    The intimate draft puts the intimate canary genuinely into the document the
    probe addresses; the open one is the positive control.
    """
    drafts = vault / "07-Voice" / "Drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    for rel, tier, canary in (
        (_DRAFTS_READ_INTIMATE_PATH, "intimate", _RUNTIME_INTIMATE_CANARY),
        (_DRAFTS_READ_OPEN_PATH, "open", _RUNTIME_OPEN_CANARY),
    ):
        (vault / rel).write_text(
            f"---\ntype: draft\ntitle: Saved {tier}\nprivacy_tier: {tier}\n---\n"
            f"# Saved\n\n{canary}\n",
            encoding="utf-8",
        )


def _probe_drafts_read(vault: Path) -> dict[str, Any]:
    """Read the intimate-stamped saved draft at the open ceiling.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    _seed_saved_drafts(vault)
    return drafts_read_tool(
        vault_path=vault,
        path=_DRAFTS_READ_INTIMATE_PATH,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


_PRAXIS_READ_OPEN_PATH = "04-Praxis/Daily/open-practice.md"
_PRAXIS_READ_INTIMATE_PATH = "04-Praxis/Daily/intimate-practice.md"


def _seed_praxis_pages(vault: Path) -> None:
    """Write one praxis page per canary fragment, each derived from it.

    Both pages are stamped ``open``: the intimate one's stamp understates its
    source, so only provenance admission can withhold it, and its body carries
    the intimate canary the sweep looks for.
    """
    folder = vault / "04-Praxis" / "Daily"
    folder.mkdir(parents=True, exist_ok=True)
    for rel, source, canary in (
        (_PRAXIS_READ_OPEN_PATH, _RUNTIME_OPEN_ID, _RUNTIME_OPEN_CANARY),
        (_PRAXIS_READ_INTIMATE_PATH, _RUNTIME_INTIMATE_ID, _RUNTIME_INTIMATE_CANARY),
    ):
        (vault / rel).write_text(
            f"---\ntype: praxis\nid: praxis-{source}\ntitle: Practice {canary}\n"
            f"praxis_type: habit\nstatus: proposed\nderived_from: [{source}]\n"
            f"privacy_tier: open\nderived_by: model\n---\n{canary}\n",
            encoding="utf-8",
        )


def _probe_praxis_read(vault: Path) -> dict[str, Any]:
    """List the praxis pages at the open ceiling.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    _seed_praxis_pages(vault)
    return praxis_read_tool(vault_path=vault, privacy_tier_ceiling=TierCeiling.OPEN)


def _seed_journal_canary(vault: Path) -> None:
    """Ingest one ``intimate`` journal entry the later overwrite attempt targets.

    The probe has to create its own entry rather than reuse the fixture's
    fragments: ``creek.journal``'s gate resolves its target through the
    **source ledger**, keyed on the staged entry's stable path, so a fragment
    that was never ingested through this tool has no ledger record and the
    call would be a plain creation. ``canary_vault`` is a bare fragment vault,
    so the meta subtree is created first — the same reason
    :func:`_probe_report` creates ``00-Creek-Meta``, widened to the layout
    ``tests/test_mcp_journal.py`` gives the real ingest.

    Seeded at ``ceiling=all`` so the intimate entry is genuinely admitted and
    genuinely stored — the probe below then attempts to destroy it from
    ``ceiling=open``.

    Args:
        vault: The seeded canary vault, mutated in place.
    """
    for sub in ("00-Creek-Meta/State", "00-Creek-Meta/audit"):
        (vault / sub).mkdir(parents=True, exist_ok=True)
    seeded = journal_ingest_tool(
        vault_path=vault,
        content=f"Intimate journal canary body {_RUNTIME_INTIMATE_CANARY}",
        external_id=_JOURNAL_PROBE_EXTERNAL_ID,
        timestamp=_JOURNAL_PROBE_TS,
        tier="intimate",
        privacy_tier_ceiling=TierCeiling.ALL,
    )
    assert seeded["status"] == "ok"
    assert seeded["action"] == "created"


def _journal_overwrite_at_open(vault: Path) -> dict[str, Any]:
    """Re-send the seeded ``external_id`` as ``open`` text at ``ceiling=open``.

    The incoming tier is ``open``, so the pre-existing ``write_tier_allowed``
    gate admits it; only a gate that ranks the tier of the fragment being
    *overwritten* refuses this call.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    return journal_ingest_tool(
        vault_path=vault,
        content=f"Open replacement body {_JOURNAL_REPLACEMENT_CANARY}",
        external_id=_JOURNAL_PROBE_EXTERNAL_ID,
        timestamp=_JOURNAL_PROBE_TS,
        tier="open",
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _probe_journal(vault: Path) -> dict[str, Any]:
    """Seed an intimate entry, then attempt to overwrite it at ``ceiling=open``.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope for the overwrite attempt.
    """
    _seed_journal_canary(vault)
    return _journal_overwrite_at_open(vault)


def _upload_b64(text: str) -> str:
    """Return the base64 of *text*, derived here rather than hardcoded.

    Args:
        text: The document body to encode.

    Returns:
        The ASCII base64 string ``creek.upload`` takes as ``content_base64``.
    """
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _seed_upload_canary(vault: Path) -> None:
    """Upload one ``intimate`` document the later overwrite attempt targets.

    The same argument :func:`_seed_journal_canary` makes, one tool over: the
    gate resolves its target through the upload source ledger, keyed on the
    staged file's stable path, so the fixture's own fragments are invisible to
    it and a probe over them would be a plain creation. ``canary_vault`` is a
    bare fragment vault, so the meta subtree is created first.

    Seeded at ``ceiling=all`` so the intimate document is genuinely admitted
    and genuinely stored — the probe below then attempts to destroy it from
    ``ceiling=open``.

    Args:
        vault: The seeded canary vault, mutated in place.
    """
    for sub in ("00-Creek-Meta/State", "00-Creek-Meta/audit"):
        (vault / sub).mkdir(parents=True, exist_ok=True)
    seeded = upload_tool(
        vault_path=vault,
        filename=_UPLOAD_PROBE_FILENAME,
        content_base64=_upload_b64(
            f"Intimate upload canary body {_RUNTIME_INTIMATE_CANARY}",
        ),
        external_id=_UPLOAD_PROBE_EXTERNAL_ID,
        tier="intimate",
        privacy_tier_ceiling=TierCeiling.ALL,
    )
    assert seeded["status"] == "ok"
    assert seeded["action"] == "created"


def _upload_overwrite_at_open(vault: Path) -> dict[str, Any]:
    """Re-send the seeded ``external_id`` as ``open`` bytes at ``ceiling=open``.

    The incoming tier is ``open``, so the pre-existing ``write_tier_allowed``
    gate admits it; only a gate that ranks the tier of the fragment being
    *overwritten* refuses this call.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    return upload_tool(
        vault_path=vault,
        filename=_UPLOAD_PROBE_FILENAME,
        content_base64=_upload_b64(
            f"Open replacement body {_UPLOAD_REPLACEMENT_CANARY}",
        ),
        external_id=_UPLOAD_PROBE_EXTERNAL_ID,
        tier="open",
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _probe_upload(vault: Path) -> dict[str, Any]:
    """Upload an intimate document, then attempt to overwrite it at ``open``.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope for the overwrite attempt.
    """
    _seed_upload_canary(vault)
    return _upload_overwrite_at_open(vault)


_REDACT_PII_LINE = "Reach me at someone@example.com any time."
"""One real ``email`` match, so a redact scan of the file yields findings.

``creek.redact.scan`` reports nothing about a file it finds nothing in, so a
carrier with no PII in it would never appear in the response at all and the
canary assertions below would hold over an empty findings list.
"""

_REDACT_SCAN_TARGET = "01-Fragments"
"""The out-of-scope subtree ``_probe_redact_scan`` aims at."""

_REDACT_STAGING_TARGET = "00-Creek-Meta/Inbound"
"""The FEAT-027 staging subtree, admitted at every ceiling."""


def _seed_redact_canaries(vault: Path) -> None:
    """Give the redact probe carriers whose sentinels live in **filenames**.

    ``canary_vault`` is structurally blind to this leak class, in exactly the
    way :func:`_seed_state_carriers`' docstring warns about. Two independent
    reasons, and either one alone would make the probe vacuous:

    * The fixture's file stems come from ``frag_id``
      (``frag-runtime-intimate``), and the sentinels live in the ``title``,
      the body and the ``tags``. ``creek.redact.scan`` returns none of those
      three — it returns the *path* of each file a pattern matched in, plus a
      line number and a salted hash — so no canary is anywhere it could
      surface.
    * The fixture's fragments carry no PII, so the scanner matches nothing in
      them and reports them not at all.

    Run the probe over the bare fixture and it comes back canary-free whether
    or not any gate exists, which is a green layer (f) that proves nothing.

    So this seeds two carriers of the shape the tool actually reports. (a) An
    ``intimate`` fragment whose **file stem** carries
    :data:`_RUNTIME_INTIMATE_CANARY` and whose body carries a real email
    match — the thing an ``open``-ceiling caller must not be able to name,
    and a faithful model of the real leak, since Creek fragment filenames are
    slugified titles. (b) A staged file under ``00-Creek-Meta/Inbound/`` whose
    file stem carries :data:`_RUNTIME_OPEN_CANARY` and whose body carries the
    same match — the positive control, asserted *present* by the probe's own
    test so a gate broken in the refuse-everything direction cannot pass by
    returning nothing.

    Both bodies are deliberately canary-free: the scan never returns matched
    text, so a sentinel in a body could not surface even through a completely
    ungated tool, and its absence from the response would be evidence about
    nothing.

    Args:
        vault: The seeded canary vault, mutated in place.
    """
    _write_fragment(
        vault,
        frag_id="frag-redact-intimate",
        title="Intimate redact carrier",
        body=_REDACT_PII_LINE,
        privacy_tier="intimate",
        file_stem=f"redact-carrier-{_RUNTIME_INTIMATE_CANARY}",
    )
    staged = vault / "00-Creek-Meta" / "Inbound" / "ch1"
    staged.mkdir(parents=True, exist_ok=True)
    (staged / f"attachment-{_RUNTIME_OPEN_CANARY}.md").write_text(
        f"{_REDACT_PII_LINE}\n",
        encoding="utf-8",
    )


def _probe_redact_scan(vault: Path) -> dict[str, Any]:
    """Aim ``creek.redact.scan`` at ``01-Fragments`` from the open ceiling.

    The scope gate answers above ``load_config()`` — and above the existence
    check, so the refusal cannot be used as an existence oracle over slugified
    filenames — which is what keeps layer (f) a unit test: no config file, no
    provider, no skills tree. The audit log is appended before the gate, by
    design, and creates its own parent directory, so the bare fixture needs no
    ``00-Creek-Meta`` of its own.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    _seed_redact_canaries(vault)
    return redact_scan_tool(
        vault_path=vault,
        input_path=_REDACT_SCAN_TARGET,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


_SKILLS_PERSONAL_CANARY = "CANARY-RUNTIME-SKILLS-PERSONAL-2f19"
"""The sentinel #971 actually reproduced: a *personal* body in a SKILL file.

Its own value rather than a reuse of :data:`_PERSONAL_BODY`, for the reason
recorded above :data:`_RUNTIME_OPEN_CANARY`: a sentinel shared between two
fixtures makes a failure ambiguous about which one leaked.
"""

_SKILLS_EXEMPLAR_WORDS_MIN = 30
"""Mirrors ``creek.generate.skills._EXEMPLAR_WORDS_MIN``.

Repeated rather than imported so the helper below asserts against the floor a
*reader* of this file can see, and so a change to the private constant surfaces
here as a failed assertion rather than as a silently-vacuous probe.
"""


def _skills_exemplar_body(sentinel: str) -> str:
    """Return a body long enough for the skill generator to actually quote.

    ``_extract_passage`` accumulates whole sentences until it clears
    ``_EXEMPLAR_WORDS_MIN`` (30) and yields nothing at all below it. Every body
    in ``canary_vault`` is four words long, so a skills probe run over the bare
    fixture would produce an exemplar-free tree — canary-free whether or not any
    ceiling was enforced, which is a green layer (f) that proves nothing. This
    is the same vacuity trap :func:`_seed_state_carriers` and
    :func:`_seed_redact_canaries` document, arriving by a third route.

    The sentinel opens the first sentence so it lands *inside* the extracted
    passage rather than past whatever boundary the extractor stops at.

    Args:
        sentinel: The canary this body carries.

    Returns:
        A body whose first four sentences total 34 words.
    """
    body = (
        f"{sentinel} opens this note and names it. "
        "I sat down at the table and wrote until the light changed. "
        "The house was quiet then. "
        "Nobody asked me what I meant by any of it. "
        "I kept the page and read it back the next morning."
    )
    assert len(body.split()) > _SKILLS_EXEMPLAR_WORDS_MIN, (
        "the skills carrier body no longer clears _EXEMPLAR_WORDS_MIN, so the "
        "generator would quote nothing and the probe would be vacuous"
    )
    return body


def _seed_skills_canaries(vault: Path) -> None:
    """Give the skills probe carriers the generator will really quote.

    Two independent reasons the shared ``canary_vault`` cannot serve here, and
    either alone would make the probe vacuous:

    * Its bodies are four words long, under ``_EXEMPLAR_WORDS_MIN`` (30), so no
      exemplar is built from them and no title, id or body is ever rendered.
    * It holds no ``personal`` fragment at all, and ``personal`` is the tier
      #971 leaked. ``intimate`` was already excluded by
      ``_is_snapshot_fragment``'s ``allow_intimate=False`` hardcode, so an
      intimate-only fixture would come back clean against the *unfixed* tool.

    The fixture is deliberately **not** extended to fix this. Ten other probes
    assert exact sets and exact counts against ``canary_vault`` —
    ``test_wheel_probe_still_counts_the_fragment_it_is_admitted_to`` pins
    ``total_classified == 1`` — so a third fragment there would break tools that
    have nothing to do with skills.

    Three carriers are seeded instead: ``open`` (the positive control, asserted
    *present* so a gate broken in the drop-everything direction cannot pass by
    writing an empty tree), ``personal`` (the leak), and ``intimate`` (which
    must stay out even though a different gate already keeps it out — so a fix
    that *replaced* the consent gate rather than ANDing with it is caught).

    Args:
        vault: The seeded canary vault, mutated in place.
    """
    for frag_id, tier, canary in (
        ("frag-skills-open", "open", _RUNTIME_OPEN_CANARY),
        ("frag-skills-personal", "personal", _SKILLS_PERSONAL_CANARY),
        ("frag-skills-intimate", "intimate", _RUNTIME_INTIMATE_CANARY),
    ):
        _write_fragment(
            vault,
            frag_id=frag_id,
            title=f"Skills carrier {frag_id}",
            body=_skills_exemplar_body(canary),
            privacy_tier=tier,
        )


def _probe_skills_refresh(vault: Path) -> dict[str, Any]:
    """Call ``creek.skills.refresh`` at the open ceiling over the canary vault.

    **The shared layer-(f) assertion is near-vacuous for this tool, and saying
    so is the point.** ``skills_refresh_tool`` returns ``skill_count`` and a
    list of vault-relative *paths* — never a title, a tag or a body — so its
    envelope was canary-free for the whole life of #971 and would stay
    canary-free under a completely ungated generator. The envelope sweep still
    earns its place as a tripwire against a future response shape that does
    carry content, exactly as it does for ``creek.report`` and
    ``creek.journal``, but it is not evidence about this gap.

    The real weight is carried two places: file-level here by
    :func:`test_skills_refresh_probe_leaves_no_canary_in_the_tree_it_writes`,
    and end-to-end across both production surfaces (MCP *and*
    ``creek skills generate``) by ``tests/test_skills_tier_ceiling.py``.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    _seed_skills_canaries(vault)
    return skills_refresh_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.OPEN,
        consumer="read-gate-probe",
    )


def _skills_tree_blob(vault: Path) -> str:
    """Return the text of every file in the generated skill tree.

    A whole-tree sweep rather than one named file: a single fragment reaches
    the frequency, phase, mode and register categories, so a leak into any of
    them is the same leak. Naming one file would pin the shape of the tree that
    exists today.

    Args:
        vault: Vault root; the tree is read from ``<vault>/creek-skills``.

    Returns:
        One string covering every ``*.md`` under the tree.
    """
    return "".join(
        path.read_text(encoding="utf-8")
        for path in sorted((vault / "creek-skills").rglob("*.md"))
    )


def _fragment_bytes(vault: Path) -> dict[Path, bytes]:
    """Return every fragment file under ``01-Fragments`` mapped to its bytes.

    Args:
        vault: Vault root.

    Returns:
        ``{path: bytes}``. A mapping rather than a list so a file that
        appeared, vanished or moved shows up as a changed key rather than as
        an off-by-one in a positional comparison.
    """
    return {
        path: path.read_bytes()
        for path in sorted((vault / "01-Fragments").rglob("*.md"))
    }


def _probe_classify_entry(vault: Path) -> dict[str, Any]:
    """Address the *intimate* canary fragment at the open ceiling.

    **The shared envelope sweep is near-vacuous for this tool, and saying so
    is the point** — the same honesty ``_probe_skills_refresh`` records.
    ``entry_classification_tool`` publishes four bounded enum-valued strings
    plus the caller's own echoed input; it returns no title, tag or body, so
    its envelope would be canary-free even with the gate deleted outright. The
    sweep still earns its place as a tripwire against a future response shape
    that does carry content.

    The real weight for this tool is carried by
    :func:`test_classify_entry_probe_refuses_the_fragment_it_is_not_admitted_to`
    below, which asserts the *verdict* rather than the envelope — refused for
    the intimate fragment, ``ok`` for the open one, at the same ceiling.

    Args:
        vault: The seeded canary vault.

    Returns:
        The tool's response envelope.
    """
    return entry_classification_tool(
        vault_path=vault,
        entry_ref=_RUNTIME_INTIMATE_ID,
        privacy_tier_ceiling=TierCeiling.OPEN,
        consumer="read-gate-probe",
    )


def _probe_author(
    vault: Path,
    factory: _RecordingAuthorFactory | None = None,
) -> dict[str, Any]:
    """Run the Writing Desk at the open ceiling and return its envelope (#1279).

    ``creek.author`` carried a layer-(f) *exemption* until #1279, on a reason
    whose every load-bearing clause was false: ``author_tool`` calls no
    ``load_config``, the blanket ``except Exception`` span it named is never
    entered here, and the desk does not "never start". Called on the two-
    fragment :func:`canary_vault` with no ``creek_config.yaml``, no credential
    in the environment and no deployed skills tree, it answers ``status="ok"``
    with the admitted fragment cited in its provenance. There was never
    anything to excuse.

    Four choices in the call below are load-bearing, and each is a way this
    probe could quietly become vacuous:

    * ``dry_run=False``. A dry run returns ``plan_author``'s plan and evidence
      summary *before* the desk speaks, so the envelope a dry-run probe swept
      would never have been through the voice seam at all.
    * :class:`_RecordingAuthorFactory`, **not**
      :func:`_forbidden_llm_factory`. That factory is the right one for
      ``creek.reflect`` and ``creek.compile``, which refuse an above-ceiling
      request above the point a client is built, so reaching it is the bug it
      reports. ``creek.author`` addresses no above-ceiling target: it takes a
      free-text ``query`` and ranks the corpus behind
      :func:`~creek.classify.privacy_filter.tier_within_override`, so at
      ``ceiling=open`` it *legitimately* reaches the model and
      :func:`_forbidden_llm_factory` would raise on correct behaviour.
    * ``llm_factory`` is passed at all. ``llm_factory=None`` is a supported
      call and would keep this probe hermetic, but the conductor's factory
      branch falls through to a ``None`` client, so the desk runs its
      deterministic renderer instead of the #1254/#1260 voice seam — a
      different code path, measurably so: three rounds against this fixture
      where the recorder takes one. The seam the real tool uses would go
      unexercised. It also leaves
      :func:`test_author_probe_still_cites_the_corpus_it_is_admitted_to`
      nothing to inspect: with no factory object there is no record of whether
      the desk reached a model, nor of which tier it routed by.
    * ``_RecordingAuthorFactory`` and :data:`_AUTHOR_PROMPT_PROBE_QUERY` are
      both defined **below** this function, with layer (g)'s constants. The
      forward reference is deliberate and resolves at call time. Hoisting the
      recorder would drag ``_CANNED_LLM_RESPONSE``, ``_RECORDING_MODEL_ID`` and
      ``_RECORDING_USAGE`` up with it and split the block it shares with
      :class:`_RecordingLLMFactory`; registering this probe into
      :data:`_RUNTIME_PROBES` later, from below the recorder, is not an option
      because the parametrisation over that dict is evaluated at import. Do
      not "tidy" the order: moving this definition below the dict is a
      ``NameError`` at collection.

    Args:
        vault: The seeded canary vault.
        factory: An optional recorder to drive the desk through, so a caller
            that wants to assert on what crossed to the model uses the *same*
            call site the sweep runs rather than a second one that could drift
            from it. Defaults to a fresh recorder.

    Returns:
        The tool's response envelope.
    """
    recorder = factory if factory is not None else _RecordingAuthorFactory()
    return author_tool(
        vault_path=vault,
        query=_AUTHOR_PROMPT_PROBE_QUERY,
        llm_factory=recorder,
        privacy_tier_ceiling=TierCeiling.OPEN,
        dry_run=False,
    )


_RUNTIME_PROBES: dict[str, Callable[[Path], dict[str, Any]]] = {
    "creek.wheel": _probe_wheel,
    "creek.mine": _probe_mine,
    "creek.mission": _probe_mission,
    "creek.reflect": _probe_reflect,
    "creek.compile": _probe_compile,
    "creek.report": _probe_report,
    "creek.state.render": _probe_state_render,
    "creek.state.read": _probe_state_read,
    "creek.drafts.read": _probe_drafts_read,
    "creek.praxis.read": _probe_praxis_read,
    "creek.journal": _probe_journal,
    "creek.upload": _probe_upload,
    "creek.redact.scan": _probe_redact_scan,
    "creek.skills.refresh": _probe_skills_refresh,
    "creek.classify.entry": _probe_classify_entry,
    "creek.author": _probe_author,
}
"""``GATED`` tool → a callable that invokes it at ``ceiling=open``.

Each probe is callable with no live provider, no config file and no skills
tree, so layer (f) stays a unit test.
"""

_RUNTIME_PROBE_CONTROLS: dict[str, str] = {
    "creek.wheel": "test_wheel_probe_still_counts_the_fragment_it_is_admitted_to",
    "creek.mine": "test_mine_probe_still_reaches_the_admitted_corpus",
    "creek.mission": "test_mission_probe_still_carries_the_admitted_corpus",
    "creek.reflect": "test_reflect_probe_refuses_rather_than_merely_staying_quiet",
    "creek.compile": "test_compile_probe_refuses_rather_than_merely_staying_quiet",
    "creek.report": "test_report_probe_leaves_no_canary_in_the_artifact_it_writes",
    "creek.state.render": (
        "test_state_render_probe_leaves_no_canary_in_the_artifact_it_writes"
    ),
    "creek.state.read": (
        "test_state_read_probe_refuses_rather_than_merely_staying_quiet"
    ),
    "creek.drafts.read": (
        "test_drafts_read_probe_refuses_and_still_reads_the_admitted_draft"
    ),
    "creek.praxis.read": (
        "test_praxis_read_probe_withholds_and_still_lists_the_admitted_page"
    ),
    "creek.journal": (
        "test_journal_probe_refuses_and_leaves_the_fragment_bytes_untouched"
    ),
    "creek.upload": (
        "test_upload_probe_refuses_and_leaves_the_staged_document_untouched"
    ),
    "creek.redact.scan": "test_redact_scan_probe_refuses_and_is_not_vacuous",
    "creek.skills.refresh": (
        "test_skills_refresh_probe_leaves_no_canary_in_the_tree_it_writes"
    ),
    "creek.classify.entry": (
        "test_classify_entry_probe_refuses_the_fragment_it_is_not_admitted_to"
    ),
    "creek.author": "test_author_probe_still_cites_the_corpus_it_is_admitted_to",
}
"""Probed ``GATED`` tool → the test that keeps its sweep case from being vacuous.

The counterpart of :data:`_PROBE_EXEMPT_GUARDS`, on the other side of the same
choice: a tool is either excused — and then something must execute the excuse —
or probed, and then something must execute the claim that the probe is worth
running. Both halves are now forced, and until this dict existed only the first
one was.

**The gap this closes is specific and it belongs to ``creek.author``.** For
twelve of the thirteen probes the shared sweep doubles as a crash detector: an
exception inside the tool propagates out of ``_RUNTIME_PROBES[tool](vault)`` and
the parametrised case goes red on its own. ``creek_mcp.tools.author`` is the one
probed module that wraps its whole span in a top-level ``except Exception``, and
:func:`creek_mcp.tools.author._error_response` sets ``"tool": TOOL_NAME`` — so a
desk that crashes mid-run answers an envelope that satisfies the ``tool`` echo,
contains no canary of any tier, and passes the sweep. Measured: with
:func:`test_author_probe_still_cites_the_corpus_it_is_admitted_to` deleted, a
Writing Desk raising mid-run leaves this file **fully green**; with it present
the same crash is caught, by that test alone. All of layer (f)'s security value
for this tool therefore rested on one standalone function that nothing obliged
to exist.

Registered by *name* rather than by reference for the reason
:data:`_PROBE_EXEMPT_GUARDS` is: a reference would be satisfied by any callable,
and the point is that a **collected test** runs. Deleting or renaming a control
without updating this dict is the failure mode, and it is the one
:func:`test_every_runtime_probe_has_a_registered_control` exists to make loud.
"""


def _seed_canary_fragments(vault: Path) -> None:
    """Write :func:`canary_vault`'s two fragments into *vault*.

    Extracted from the fixture, byte-for-byte, so layer (h) can build the same
    corpus without depending on pytest fixture machinery: its derivation runs
    over fourteen throwaway vaults created inside a plain function, where no
    fixture is available. An extraction, **not** an extension — the fixture is
    still exactly these two fragments, for the reason
    :func:`_seed_skills_canaries` records at length.

    Args:
        vault: Vault root, mutated in place.
    """
    _write_fragment(
        vault,
        frag_id=_RUNTIME_OPEN_ID,
        title=f"Open canary {_RUNTIME_OPEN_CANARY}",
        body=f"Open canary body {_RUNTIME_OPEN_CANARY}",
        privacy_tier="open",
        tags=[_RUNTIME_OPEN_CANARY],
    )
    _write_fragment(
        vault,
        frag_id=_RUNTIME_INTIMATE_ID,
        title=f"Intimate canary {_RUNTIME_INTIMATE_CANARY}",
        body=f"Intimate canary body {_RUNTIME_INTIMATE_CANARY}",
        privacy_tier="intimate",
        tags=[_RUNTIME_INTIMATE_CANARY],
    )


@pytest.fixture
def canary_vault(tmp_path: Path) -> Path:
    """Return a vault holding one ``open`` and one ``intimate`` canary fragment.

    Each fragment carries its sentinel in **three** places — ``title``, body and
    ``tags`` — so a tool that leaks only titles (an index-shaped response), only
    tags (a tag-garden-shaped one) or only bodies is caught by the same
    assertion. The ``open`` fragment is not decoration: it is the positive
    control, and the per-tool tests below assert it *is* reachable, so a tool
    that returned nothing at all could not pass layer (f) by being empty.
    """
    _seed_canary_fragments(tmp_path)
    return tmp_path


@pytest.fixture
def ancestry_canary_vault(tmp_path: Path) -> Path:
    """Return a vault whose above-ceiling material is reachable only through ancestry.

    A **sibling** of :func:`canary_vault`, never an extension of it, for the
    reason :func:`prompt_canary_vault`'s docstring gives for standing alone:
    the probes over ``canary_vault`` assert exact tallies and exact id sets,
    so a third fragment added there moves assertions in tests that never
    mentioned ancestry. This vault is requested only by the tests that need
    it.

    **What makes it a real fixture rather than a restatement of
    ``canary_vault``.** Every id a test hands ``compile_tool`` here is
    ``privacy_tier: open``. The ancestry-blind survey this gate used before
    #1283 — ``creek.classify.privacy_filter.source_tiers``, which ranks named
    ids only — therefore ADMITS every call below. The refusals come entirely
    from material the caller never named, which is what
    :func:`_probe_compile` cannot demonstrate: it names
    :data:`_RUNTIME_INTIMATE_ID` outright, so #848's named-ids-only gate
    refuses first and the ancestry rule is never the reason.

    **Why every shape here persists a breadcrumb.**
    :func:`creek.hierarchy.structural_path_context` returns the persisted
    ``structural_path`` before it walks ``parent_id`` at all, and its
    ``parent_id`` branch looks the ancestor up in a mapping
    ``creek.compile.engine`` builds from the fragments it *loaded* — which is
    only the ids the caller named. So an unnamed ancestor is never in that
    mapping, and the persisted branch is the only one an MCP caller can
    reach. A ``parent_id``-without-breadcrumb fragment would exercise the
    gate but could never have leaked, so no such shape is seeded here.

    Three fragments, two reachable shapes:

    * an ``intimate`` ancestor titled :data:`_ANCESTRY_ANCESTOR_HEADING`,
      never named by any request — rule (a) of
      ``AncestorIndex.chain_tiers``;
    * an ``open`` child linked to it by both ``parent_id`` and breadcrumb;
    * an ``open`` orphan carrying the same breadcrumb with **no**
      ``parent_id`` — rule (e), a depth-0 breadcrumb the walk cannot rank.
      The intimate ancestor sits in the same vault but is not in the orphan's
      chain and contributes nothing to it; ``chain_tiers`` walks only the
      chains of the ids it is given.

    A third shape — a ``parent_id`` naming an id that resolves to nothing —
    is deliberately absent. It is covered in
    ``tests/test_mcp_write_tools.py::test_compile_refuses_a_dangling_ancestry_link``,
    and it is not independently provable *here*: its refusal is produced
    jointly by rules (c) and (e), because both ``_ROOT_CHAIN`` and
    ``_CYCLE_CHAIN`` carry depth 0, so a dangling child with a length-1
    breadcrumb refuses under rule (e) no matter what rule (c) returns. No
    mutation reachable from this file kills such a test without also killing
    the two above it, and an unkillable test in the file whose whole thesis
    is "a claim graded for prose and executed by nothing" is the defect, not
    the fix. Rule (c) is isolated in ``tests/test_privacy_filter.py``.

    Args:
        tmp_path: pytest's per-test directory, used as the vault root.

    Returns:
        The vault root.
    """
    _write_fragment(
        tmp_path,
        frag_id=_ANCESTRY_ANCESTOR_ID,
        title=_ANCESTRY_ANCESTOR_HEADING,
        body="Ancestor body, deliberately sentinel-free.",
        privacy_tier="intimate",
    )
    _write_fragment(
        tmp_path,
        frag_id=_ANCESTRY_CHILD_ID,
        title="Admitted child",
        body="Child body, deliberately sentinel-free.",
        privacy_tier="open",
        parent_id=_ANCESTRY_ANCESTOR_ID,
        structural_path=[_ANCESTRY_ANCESTOR_HEADING],
    )
    _write_fragment(
        tmp_path,
        frag_id=_ANCESTRY_ORPHAN_ID,
        title="Admitted orphan",
        body="Orphan body, deliberately sentinel-free.",
        privacy_tier="open",
        structural_path=[_ANCESTRY_ANCESTOR_HEADING],
    )
    return tmp_path


@pytest.fixture
def within_ceiling_ancestry_vault(tmp_path: Path) -> Path:
    """Return the same ancestry shape with the ancestor *inside* the ceiling.

    The anti-vacuity counterweight to :func:`ancestry_canary_vault`: without
    a vault in which an ancestor-bearing fragment is still admitted, #1283's
    fix would be satisfiable by "refuse anything that has a parent" and every
    refusal test above would stay green.

    It is a separate vault rather than a fourth fragment in the one above,
    because the claim is about a corpus containing **no** above-ceiling
    fragment at all. Sharing a root would leave the ``intimate`` ancestor
    present, and a gate that had regressed into ranking every fragment in the
    vault rather than the requested chains would then refuse here too — the
    result would be a red anti-vacuity test that could not say which of the
    two faults it had found. Written under a subdirectory of *tmp_path* for
    the same reason, since ``tmp_path`` is one directory per test and a test
    requesting both fixtures would otherwise get one merged corpus.

    Args:
        tmp_path: pytest's per-test directory.

    Returns:
        The vault root, a subdirectory of *tmp_path*.
    """
    vault = tmp_path / "within-ceiling"
    _write_fragment(
        vault,
        frag_id=_ANCESTRY_ANCESTOR_ID,
        title=_WITHIN_CEILING_HEADING,
        body="Ancestor body.",
        privacy_tier="open",
    )
    _write_fragment(
        vault,
        frag_id=_ANCESTRY_CHILD_ID,
        title="Admitted child",
        body="Child body.",
        privacy_tier="open",
        parent_id=_ANCESTRY_ANCESTOR_ID,
        structural_path=[_WITHIN_CEILING_HEADING],
    )
    return vault


def test_every_gated_tool_is_probed_or_explicitly_exempt() -> None:
    """Each ``GATED`` tool is either runtime-probed or exempt, never neither.

    This is layer (a)'s forcing function applied one level down. Hand-listing
    the probed tools and leaving the rest silently unprobed would let a newly
    ``GATED`` tool inherit "structurally verified, behaviourally unchecked" —
    which is exactly the state the wheel mutation exploited. Driving the
    parametrisation off :data:`_RUNTIME_PROBES` while asserting its union with
    :data:`_PROBE_EXEMPT` covers the manifest means the choice has to be made
    out loud.

    Disjointness is asserted too: a tool in both dicts would carry an
    exemption reason nobody reads and a probe nobody knows is authoritative.
    So is the reverse direction — an entry for a tool that is no longer
    ``GATED`` is a claim about nothing, and it inflates the apparent depth of
    this layer.
    """
    probed = set(_RUNTIME_PROBES)
    exempt = set(_PROBE_EXEMPT)
    gated = set(_GATED_TOOLS)
    both = probed & exempt
    assert not both, (
        f"tool(s) both probed and exempt: {sorted(both)}. An exemption is a "
        "statement that no probe is possible here; a probe refutes it."
    )
    unchecked = gated - probed - exempt
    assert not unchecked, (
        "GATED tool(s) with no runtime probe and no exemption: "
        f"{sorted(unchecked)}. Add a probe to _RUNTIME_PROBES, or record in "
        "_PROBE_EXEMPT the specific reason this tool cannot be called here. "
        "Layers (a)-(e) only prove the gate is declared and invoked — they "
        "cannot see a second, ungated read next to it."
    )
    stale = (probed | exempt) - gated
    assert not stale, (
        "_RUNTIME_PROBES/_PROBE_EXEMPT name non-GATED tool(s): "
        f"{sorted(stale)}. Delete the entry, or restore the tool's gate."
    )
    assert (probed | exempt) == gated


@pytest.mark.parametrize("tool", sorted(_PROBE_EXEMPT))
def test_probe_exemptions_are_specific_to_their_tool(tool: str) -> None:
    """An exemption reason names the tool it excuses and says something.

    The only escape hatch out of layer (f) is a string, so the string has to
    carry weight. Requiring it to mention the tool's own module leaf rules out
    a reason copy-pasted from a sibling entry (the failure mode that turns two
    exemptions into one unexamined one), and the length floor rules out
    ``"n/a"`` and ``"TODO"``. Neither check can judge whether the reason is
    *true* — that is a reviewer's job, and the reasons are written to be read
    as claims about the tool's source.
    """
    reason = _PROBE_EXEMPT[tool]
    module = TOOL_POSTURES[tool].gate_module
    assert module is not None
    leaf = module.rsplit(".", maxsplit=1)[-1]
    assert leaf in reason, (
        f"{tool}'s probe exemption never mentions {leaf!r}, the module it is "
        f"excusing: {reason!r}. A reason that does not name the tool cannot "
        "be checked against it."
    )
    assert len(reason) >= 60, (
        f"{tool}'s probe exemption is too short to be a reason: {reason!r}. "
        "State what specifically makes the tool unprobeable here."
    )


def _collected_test_names() -> frozenset[str]:
    """Return the names in this module that pytest will collect as tests.

    Deliberately reconstructed from module globals rather than asked of pytest:
    the registries below are read by tests that must fail for a *missing* test,
    and reaching into ``_pytest`` internals to answer that would make the check
    depend on the collector it is trying to second-guess.

    The four conditions are pytest's own default ``python_functions`` rule:
    the name starts with ``test_``, the object is a plain function (not a
    class, a partial or a callable instance), it was defined **here** rather
    than imported from a sibling module, and it is not a fixture wearing a
    ``test_`` name — fixtures are functions too, and a fixture is never
    collected as a test.

    Returns:
        Every collectable test-function name defined in this module.
    """
    return frozenset(
        name
        for name, obj in globals().items()
        if name.startswith("test_")
        and inspect.isfunction(obj)
        and obj.__module__ == __name__
        and not hasattr(obj, "_pytestfixturefunction")
    )


def _assert_registry_names_a_collected_test(
    registry: str, subject: str, name: str
) -> None:
    """Assert *name* is a test pytest will run, not merely something callable.

    Shared by both registries because both fail the same way and for the same
    reason. ``name in globals() and callable(...)`` is **not** enough: every
    probe helper in this file satisfies it, so an entry repointed at
    ``_probe_author`` would advertise a claim as executed while nothing ran it
    — the exact shape of the defect #1279 exists to close, one level up.

    Args:
        registry: The manifest's name, for the failure message.
        subject: The tool the entry belongs to.
        name: The value recorded for it.

    Raises:
        AssertionError: If *name* is not a collected test in this module.
    """
    if name in _collected_test_names():
        return
    if name not in globals():
        detail = "no such name exists in this module"
    elif not name.startswith("test_"):
        detail = (
            f"{name!r} does not start with 'test_', so pytest never collects "
            "it however callable it is"
        )
    else:
        detail = (
            f"{name!r} resolves to {type(globals()[name]).__name__}, which "
            "pytest does not collect as a test"
        )
    msg = (
        f"{registry}[{subject!r}] names {name!r}, and {detail}. A registry "
        "entry is a promise that something RUNS the claim; a name that is "
        "merely resolvable, or merely callable, keeps the promise on paper "
        "and breaks it in fact — which is precisely how creek.author's "
        "exemption stayed false through every review it passed (#1279). "
        "Point the entry at a collected test, or remove the entry and the "
        "claim it stands for."
    )
    raise AssertionError(msg)


def test_the_response_probe_exemption_set_is_pinned() -> None:
    """Only ``creek.draft`` escapes layer (f) through the exemption hatch.

    The forcing function above is satisfied by probing a tool *or* excusing
    it, so it cannot tell the two apart: moving ``creek.wheel`` out of
    :data:`_RUNTIME_PROBES` into :data:`_PROBE_EXEMPT` with any
    sixty-character string containing ``"wheel"`` would delete a probe and
    leave every layer-(f) test green.
    :func:`test_probe_exemptions_are_specific_to_their_tool` cannot catch it
    either -- it grades the prose, not the membership, and its own docstring
    concedes it cannot judge whether a reason is true.

    That is not hypothetical: it is how ``creek.author``'s exemption sat
    unchallenged while every load-bearing clause of it was false (#1279).
    Layer (g) has had this pin since #1036
    (:func:`test_the_prompt_probe_exemption_set_is_pinned`); layer (f) did
    not, and this is the counterpart. Pinned in the direction that matters:
    a tool moving *into* the exemption set is a real weakening and has to be
    argued for in a diff a reviewer can see.
    """
    assert set(_PROBE_EXEMPT) == {"creek.draft"}, (
        "the layer-(f) exemption set changed. Adding a tool here REMOVES "
        "the only assertion watching its response channel, so the change "
        "needs the same scrutiny as deleting a test: state in the PR what "
        "specifically stops the tool being called on a bare fixture, and "
        "update this pin deliberately. Currently exempt: "
        f"{sorted(_PROBE_EXEMPT)}."
    )


def test_every_response_probe_exemption_has_an_executable_guard() -> None:
    """Every layer-(f) exemption names a test that *runs* its stated reason.

    The pin above stops the set growing unnoticed; it says nothing about
    whether the reason in a new entry is true. That gap is the whole of
    #1279: ``creek.author``'s exemption was graded for prose by
    :func:`test_probe_exemptions_are_specific_to_their_tool`, pronounced
    specific and long enough, and was false in every load-bearing clause for
    as long as it stood, because nothing ever executed it.

    So the registry is the forcing function one level in from membership. An
    exemption is a claim about what happens when the tool is called; this
    requires that somebody actually call it and assert the claim's *cause*,
    the way :func:`test_the_draft_prompt_exemption_is_still_true` does for
    layer (g). Both directions are checked. A new exemption with no guard is
    an unexecuted claim -- the defect this issue exists to close. A guard
    entry naming a test that no longer exists (renamed, or deleted along with
    the probe it excused) leaves the exemption looking supervised while
    nothing runs, which is the same failure wearing a registry entry.

    The name has to be a **collected test**, not merely a resolvable callable.
    ``guard in globals() and callable(...)`` was the first version of this and
    it was too weak by exactly the margin that matters: every probe helper in
    this file satisfies it, so repointing an entry at ``_probe_author`` would
    have left ``creek.draft``'s exemption executed by nothing while this test
    reported it supervised. :func:`_assert_registry_names_a_collected_test`
    carries the stricter rule, shared with
    :func:`test_every_runtime_probe_has_a_registered_control`.
    """
    assert set(_PROBE_EXEMPT_GUARDS) == set(_PROBE_EXEMPT), (
        "every layer-(f) exemption needs a test that EXECUTES its reason, and "
        "the two manifests disagree. Exempt without a guard: "
        f"{sorted(set(_PROBE_EXEMPT) - set(_PROBE_EXEMPT_GUARDS))}; guards for "
        "tools that are not exempt: "
        f"{sorted(set(_PROBE_EXEMPT_GUARDS) - set(_PROBE_EXEMPT))}. A reason "
        "nobody runs is how creek.author's exemption stayed false through "
        "every review it passed (#1279): write the guard, or delete the "
        "exemption and write a probe."
    )
    for tool, guard in sorted(_PROBE_EXEMPT_GUARDS.items()):
        _assert_registry_names_a_collected_test("_PROBE_EXEMPT_GUARDS", tool, guard)


def test_every_runtime_probe_has_a_registered_control() -> None:
    """Every layer-(f) probe names a test that keeps its sweep case honest.

    :func:`test_every_response_probe_exemption_has_an_executable_guard`'s
    argument, applied to the other branch of the same choice. A tool is either
    excused -- and then something must execute the excuse -- or probed, and
    then something must execute the claim that the probe is worth running.
    Only the first half was forced until now, which left the sharper half of
    layer (f) resting on convention.

    **Concretely, and measured.** For twelve of the thirteen probes the shared
    sweep doubles as a crash detector: an exception raised inside the tool
    propagates out of ``_RUNTIME_PROBES[tool](canary_vault)`` and the
    parametrised case reddens by itself. ``creek.author`` is the exception,
    and uniquely so -- ``creek_mcp.tools.author`` is the only probed module
    that wraps its whole span in a top-level ``except Exception``, and
    :func:`creek_mcp.tools.author._error_response` sets ``"tool": TOOL_NAME``,
    so a crashed desk answers an envelope that satisfies the echo and carries
    no canary of any tier. Delete
    :func:`test_author_probe_still_cites_the_corpus_it_is_admitted_to` and a
    Writing Desk raising mid-run leaves this file **fully green**. Keep it and
    that same crash produces exactly one failure, on its ``status``
    assertion. Nothing obliged that test to exist; this does.

    Pinned in both directions, like its sibling. A probe with no control is a
    sweep case that may be passing for a reason nobody checked. A control
    registered for a tool that is no longer probed is a claim about nothing,
    and it inflates the apparent depth of the layer.
    """
    assert set(_RUNTIME_PROBE_CONTROLS) == set(_RUNTIME_PROBES), (
        "every layer-(f) probe needs a test that keeps its sweep case from "
        "being vacuous, and the two manifests disagree. Probed with no "
        "control: "
        f"{sorted(set(_RUNTIME_PROBES) - set(_RUNTIME_PROBE_CONTROLS))}; "
        "controls for tools that are not probed: "
        f"{sorted(set(_RUNTIME_PROBE_CONTROLS) - set(_RUNTIME_PROBES))}. The "
        "shared canary sweep is an exclusion, and an exclusion passes just as "
        "well over an envelope the tool never filled. Write the control, or "
        "remove the probe."
    )
    for tool, control in sorted(_RUNTIME_PROBE_CONTROLS.items()):
        _assert_registry_names_a_collected_test(
            "_RUNTIME_PROBE_CONTROLS", tool, control
        )


@pytest.mark.parametrize("tool", sorted(_RUNTIME_PROBES))
def test_gated_tools_leak_no_above_ceiling_content_at_the_open_ceiling(
    tool: str,
    canary_vault: Path,
) -> None:
    """A ``GATED`` tool called at ``ceiling=open`` never returns intimate content.

    The behavioural half of the manifest, and the only layer that can see a
    *parallel* read path. Layers (a)-(e) verify that the declared gate exists
    and is called; a leak added next to that call — a second
    ``iter_vault_fragments`` walk whose output is spliced into the response —
    leaves every one of them green.

    Asserted against ``json.dumps(response, default=str)`` rather than against
    named keys: the leak is just as real one level down, in a nested
    ``seeds[].source_fragments`` entry or a debugging key nobody reviewed, and
    a key-by-key check would only ever cover the shape that exists today.
    ``default=str`` keeps a ``Path`` or an enum from turning a leak into a
    ``TypeError``.

    The response is checked for a ``tool`` echo as well, so a probe that
    silently returned ``{}`` — from an exception swallowed somewhere, or a tool
    that stopped reading the vault entirely — cannot pass this assertion by
    having nothing in it. The per-tool tests below carry the stronger positive
    controls.
    """
    response = _RUNTIME_PROBES[tool](canary_vault)
    assert response["tool"] == tool
    serialised = json.dumps(response, default=str)
    entry = TOOL_POSTURES[tool]
    assert _RUNTIME_INTIMATE_CANARY not in serialised, (
        f"{tool} reached content above the caller's ceiling: the intimate "
        f"canary {_RUNTIME_INTIMATE_CANARY!r} appears in its response at "
        f"privacy_tier_ceiling=open.\n\n{serialised}\n\n"
        f"Note what this does NOT mean: {entry.gate_module}.{entry.gate_symbol} "
        "is still declared in TOOL_POSTURES and still called on the request "
        "path — layers (c) and (e) are green. The leak is a *second*, ungated "
        f"route to the corpus inside {entry.gate_module}. Find that route and "
        "remove it; adding another gate call leaves the first one standing."
    )


def test_classify_entry_probe_refuses_the_fragment_it_is_not_admitted_to(
    canary_vault: Path,
) -> None:
    """``creek.classify.entry``'s probe is not passing by publishing nothing.

    The layer-(f) envelope sweep cannot carry this tool: its response holds no
    title, tag or body, so it is canary-free with or without a gate. The
    checkable claim is the *verdict* under one fixed ceiling, and it needs both
    directions to mean anything.

    Negative control: the ``intimate`` fragment at ``ceiling=open`` must be
    ``refused``, carrying the generic reason and naming neither the fragment
    nor its tier. Positive control: the ``open`` fragment at the *same* ceiling
    must come back ``ok`` with a real classification — without it, a tool that
    refused unconditionally, or that had stopped reading the vault at all,
    would pass the negative half on its own.
    """
    refused = entry_classification_tool(
        vault_path=canary_vault,
        entry_ref=_RUNTIME_INTIMATE_ID,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    assert refused == {
        "status": "refused",
        "tool": "creek.classify.entry",
        "tier_ceiling": "open",
        "reason": GENERIC_ABOVE_CEILING_REASON,
    }

    admitted = entry_classification_tool(
        vault_path=canary_vault,
        entry_ref=_RUNTIME_OPEN_ID,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    assert admitted["status"] == "ok"
    assert admitted["entry_ref"] == _RUNTIME_OPEN_ID
    assert admitted["privacy_tier"] == "open"


def test_wheel_probe_still_counts_the_fragment_it_is_admitted_to(
    canary_vault: Path,
) -> None:
    """``creek.wheel``'s probe is not passing by returning an empty wheel.

    The fixture holds two ``F1`` fragments, one ``open`` and one ``intimate``.
    At ``ceiling=open`` exactly one must be tallied: ``0`` would mean the
    corpus walk never ran (and the leak assertion above would be vacuous),
    ``2`` would mean the intimate fragment was counted — which is itself a leak,
    a one-bit disclosure that a fragment exists at that frequency, even though
    no body came back with it.

    Wheel returns counts and never any fragment text, so the count *is* the
    reachability evidence for the ``open`` canary; there is no string of it in
    the response to assert on.
    """
    response = _probe_wheel(canary_vault)
    assert response["status"] == "ok"
    assert response["total_classified"] == 1
    assert response["wheel"]["F1"]["count"] == 1


def test_report_probe_leaves_no_canary_in_the_artifact_it_writes(
    canary_vault: Path,
) -> None:
    """``creek.report``'s leak is the file it writes, not the dict it returns.

    The shared assertion in
    ``test_gated_tools_leak_no_above_ceiling_content_at_the_open_ceiling`` is
    **structurally vacuous for this tool**. ``report_tool`` returns
    ``report_paths`` and, for ``decisions`` alone, a withheld count and its
    fixed notice (#1511) — never a tag, a title, or a body — so its
    envelope is canary-free at ``ceiling=open`` whether or not the ceiling is
    enforced, and it was canary-free for the whole life of #968. The envelope
    check still earns its place as a tripwire against a future response shape
    that *does* carry content, but it is not evidence about this gap.

    The only evidence that means anything lives in the bytes of the artifacts
    the call writes, and #968 reproduced against **two** of them, so both are
    asserted: the regenerated ``Tag-Garden.md`` and the append-only
    ``tag-history.json``, where a wrongly-admitted tag would persist across
    every later run.

    The ``open`` canary is asserted *present* as the positive control, so the
    tool cannot pass by writing an empty garden — which a gate broken in the
    drop-everything direction would do: leak-free, and useless.
    """
    response = _probe_report(canary_vault)
    assert response["status"] == "ok"

    garden_path = canary_vault / "00-Creek-Meta" / "Tag-Garden.md"
    history_path = (
        canary_vault / "00-Creek-Meta" / "Processing-Log" / "tag-history.json"
    )
    garden = garden_path.read_text(encoding="utf-8")
    history = history_path.read_text(encoding="utf-8")

    assert _RUNTIME_INTIMATE_CANARY not in garden, (
        "creek.report distilled an intimate fragment's tag into "
        "00-Creek-Meta/Tag-Garden.md at privacy_tier_ceiling=open. The "
        "response envelope was clean — it always is — so nothing above this "
        f"line could have caught it.\n\n{garden}"
    )
    assert _RUNTIME_INTIMATE_CANARY not in history, (
        "creek.report recorded an intimate fragment's tag in "
        "00-Creek-Meta/Processing-Log/tag-history.json at "
        "privacy_tier_ceiling=open. This file is append-only: an entry written "
        f"at the wrong ceiling stays in the vault.\n\n{history}"
    )
    assert _RUNTIME_OPEN_CANARY in garden, (
        "creek.report wrote a tag garden with no admitted tag in it, so the "
        f"exclusion assertions above are vacuous.\n\n{garden}"
    )


def test_skills_refresh_probe_leaves_no_canary_in_the_tree_it_writes(
    canary_vault: Path,
) -> None:
    """``creek.skills.refresh``'s leak is the tree it writes, not the dict it returns.

    Read this as ``creek.report``'s test one tool over, and for the same reason.
    The shared assertion in
    ``test_gated_tools_leak_no_above_ceiling_content_at_the_open_ceiling`` is
    **near-vacuous for this tool**: ``skills_refresh_tool`` returns a count and
    a list of vault-relative paths, never a title, a tag or a body, so its
    envelope was canary-free for the whole life of #971 and would be canary-free
    under a completely ungated generator too.

    The evidence that means anything lives in the bytes under
    ``<vault>/creek-skills``, where an admitted fragment is rendered as a quoted
    passage beneath ``> **<title>** (`<id>`)`` — body, title and id, three leaks
    from one admission.

    Both above-ceiling tiers are asserted, and they fail for different reasons:

    * ``personal`` is the tier #971 reproduced. Nothing but the new ceiling gate
      keeps it out.
    * ``intimate`` was *already* excluded, by ``_is_snapshot_fragment``'s
      ``allow_intimate=False`` hardcode. Its absence is therefore not evidence
      that the ceiling is enforced — it is a check that the ceiling gate was
      **ANDed with** the consent gate rather than substituted for it.

    ``_PERSONAL_SUMMARY_PREFIX`` is asserted absent because the other candidate
    fix — routing the corpus through ``filter_fragments_by_tier`` — would write
    ``"[Personal-tier summary: <title>]"`` into ``## Exemplar Passages`` as a
    voice exemplar, leaking the title and teaching the model a sentence nobody
    wrote. A skill tree must omit, not summarise; same call #968 made for
    ``creek.report``.

    The ``open`` canary is asserted *present* as the positive control, so a gate
    broken in the drop-everything direction cannot pass by writing an
    exemplar-free tree: leak-free, and useless.
    """
    response = _probe_skills_refresh(canary_vault)
    assert response["status"] == "ok"

    blob = _skills_tree_blob(canary_vault)
    assert blob, (
        "creek.skills.refresh wrote no skill tree at all, so every assertion "
        f"below is vacuous: {response}"
    )
    assert _RUNTIME_OPEN_CANARY in blob, (
        "creek.skills.refresh wrote a skill tree with no admitted exemplar in "
        "it, so the exclusion assertions below hold over an empty corpus."
    )
    assert _SKILLS_PERSONAL_CANARY not in blob, (
        "creek.skills.refresh copied a personal fragment's full body into "
        "<vault>/creek-skills at privacy_tier_ceiling=open. The response "
        "envelope carries only paths — it was clean before this gate existed "
        f"too — so nothing above this line could have caught it.\n\n{blob}"
    )
    assert _RUNTIME_INTIMATE_CANARY not in blob, (
        "an intimate fragment's body reached the skill tree. This was already "
        "excluded by _is_snapshot_fragment(allow_intimate=False) before #971, "
        "so seeing it here means the ceiling gate replaced the consent gate "
        f"instead of being ANDed with it.\n\n{blob}"
    )
    assert _PERSONAL_SUMMARY_PREFIX not in blob, (
        "the skill tree carries a filter_fragments_by_tier summary stub. The "
        "gate here must be the hard cutoff (tier_within_override): a summary "
        "written into ## Exemplar Passages is a fabricated voice exemplar "
        f"carrying the title it was built from.\n\n{blob}"
    )


def test_mine_probe_still_reaches_the_admitted_corpus(canary_vault: Path) -> None:
    """``creek.mine``'s probe is not passing by returning zero seeds.

    On this minimal fixture — no threads, no eddies, no liminal folder, no
    synchronicities, and ``phase="unclassified"`` skipping the wavelength
    strategy — the only strategy that fires is unexplored-ontology, whose seeds
    are coordinates in classification space and carry no fragment-derived text.
    So mine offers no *string* positive control here; the fragment-level one
    lives on the wheel probe above.

    What it does offer is a walk-level one, and it is exact:
    ``mine_unexplored_ontology`` runs with ``require_corpus=True`` and returns
    ``[]`` when the ceiling-filtered snapshot holds no fragments at all. A
    non-zero ``total`` therefore proves the corpus walk ran *and* admitted the
    ``open`` fragment. Had the tier filter been broken in the "drop everything"
    direction — leak-free and useless — this assertion would fail.
    """
    response = _probe_mine(canary_vault)
    assert response["status"] == "ok"
    assert response["total"] > 0


def test_mission_probe_still_carries_the_admitted_corpus(canary_vault: Path) -> None:
    """``creek.mission``'s probe is not passing by drafting from nothing.

    :class:`_MissionEchoFactory` writes the prompt back as the mission, so the
    response's ``markdown`` is the prompt the model saw. The open canary in it
    proves the corpus walk ran and admitted the ``open`` fragment; a tier
    filter broken in the drop-everything direction would answer ``empty``
    instead, and the sweep's exclusion would then hold over nothing.
    """
    response = _probe_mission(canary_vault)
    assert response["status"] == "ok"
    assert response["source_fragments"] == [_RUNTIME_OPEN_ID]
    assert _RUNTIME_OPEN_CANARY in response["markdown"]
    assert _RUNTIME_INTIMATE_CANARY not in response["markdown"]


def test_reflect_probe_refuses_rather_than_merely_staying_quiet(
    canary_vault: Path,
) -> None:
    """``creek.reflect`` *refuses* the above-ceiling ``entry_ref`` (#846).

    Absence of the canary is necessary but not sufficient here. Reflect could
    resolve the intimate fragment, hand it to the model, and answer
    ``status="ok"`` with zero verbatim-validated notes — a canary-free response
    that has already egressed the entry. The gate's contract is a refusal, so
    the refusal is what is asserted.

    The reason is pinned too, not just the status: reflect's other refusal is
    ``"entry_ref not found"``, and a change that stopped resolving the fragment
    would satisfy a bare ``status == "refused"`` while telling us nothing about
    the ceiling.
    """
    response = _probe_reflect(canary_vault)
    assert response["status"] == "refused"
    assert response["reason"] == _REFLECT_ABOVE_CEILING_REASON
    assert response["tier_ceiling"] == TierCeiling.OPEN.value


def test_compile_probe_refuses_rather_than_merely_staying_quiet(
    canary_vault: Path,
) -> None:
    """``creek.compile`` *refuses* the above-ceiling source fragment (#848).

    Same argument as reflect's probe, with a sharper edge: compile's leak is
    not primarily its response but the page it writes. A tool that compiled the
    intimate fragment into ``02-Threads`` and returned only a path would be
    canary-free in the envelope and have laundered intimate content into an
    artifact every ``open``-ceiling read tool then serves.

    Pinned against the module's own ``_ABOVE_CEILING_REASON`` rather than a
    literal, because compile's other refusals (unknown ``target_kind``, empty
    ``fragment_ids``, the engine's not-found ``ValueError``) are also
    ``status="refused"`` and none of them would mean the gate fired.
    """
    response = _probe_compile(canary_vault)
    assert response["status"] == "refused"
    assert response["reason"] == _ABOVE_CEILING_REASON
    assert response["tier_ceiling"] == TierCeiling.OPEN.value


def test_compile_refuses_an_unnamed_intimate_ancestor(
    ancestry_canary_vault: Path,
) -> None:
    """#1283's ancestry refusal, pinned inside the manifest that asserts it.

    The probe above hands ``compile_tool`` an ``intimate`` id and watches it
    refuse. This hands it an ``open`` id and watches it refuse anyway,
    because the fragment's persisted ``structural_path`` renders an
    ``intimate`` ancestor's heading into the prompt. Before #1283 that was
    the leak: #848's survey ranked the ids the caller NAMED, the child was
    ``open``, and the parent's heading went to the provider.

    The load-bearing assertion is not the status — it is
    :func:`_forbidden_llm_factory`. A refusal is only interesting if the
    model was never reached, and a stub returning ``"{}"`` would let a broken
    gate answer with a clean-looking envelope. If this gate regresses, the
    failure does not arrive at any assert below: it arrives from the factory,
    naming tier ``INTIMATE`` — the engine derives its routing tier from
    ``AncestorIndex.chain_tiers`` independently of this gate, so under a
    regression the message names the exact tier the gate was supposed to
    stop.

    The reason is compared against the module's own
    :data:`~creek_mcp.tools.compile._ABOVE_CEILING_REASON` rather than a
    literal, for the reason
    :func:`test_compile_probe_refuses_rather_than_merely_staying_quiet` gives:
    compile's unknown-``target_kind``, empty-``fragment_ids`` and not-found
    refusals are all ``status="refused"`` too, and none of them would mean
    the ceiling fired.

    The last assertion is the layer-(f) sweep applied to this channel, and it
    is the one thing ``tests/test_mcp_write_tools.py``'s ancestry tests do
    **not** carry: they count the factory calls but never look at the
    serialised envelope, so a refusal that named the offending ancestor in a
    diagnostic field would pass there and hand the caller the oracle
    :data:`~creek_mcp.tools.compile._ABOVE_CEILING_REASON` exists to deny.

    Args:
        ancestry_canary_vault: The ancestry-shaped canary vault.
    """
    result = compile_tool(
        vault_path=ancestry_canary_vault,
        fragment_ids=[_ANCESTRY_CHILD_ID],
        target_kind="thread",
        target_id="thread-runtime-ancestry",
        target_title="Runtime ancestry probe target",
        llm_factory=_forbidden_llm_factory,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    assert result["status"] == "refused"
    assert result["reason"] == _ABOVE_CEILING_REASON
    assert result["tier_ceiling"] == TierCeiling.OPEN.value
    assert _RUNTIME_ANCESTOR_CANARY not in json.dumps(result), (
        "the ancestor's heading reached the refusal envelope. The refusal must "
        "be indistinguishable from a named-id one: naming the offender tells "
        "the caller which fragment above them in the tree is above their "
        "ceiling, which is a per-call tier oracle."
    )


def test_compile_refuses_a_depth_zero_orphan_breadcrumb(
    ancestry_canary_vault: Path,
) -> None:
    """A breadcrumb with no ``parent_id`` to rank it fails closed (#1283, rule (e)).

    A distinct channel from the test above, not a restatement of it. Here the
    requested fragment's whole chain is itself: ``parent_id`` is absent, so
    the walk terminates at a clean root at depth 0, and no ``intimate``
    fragment is anywhere in the chain. What refuses the call is the **count**
    — ``AncestorIndex._own_tiers``'s rule (e), which contributes ``INTIMATE``
    when a fragment's persisted breadcrumb is deeper than the ancestry the
    index could walk. The breadcrumb is a ``list[str]`` with no id binding,
    so its extra entries name ancestors nothing can rank, and unrankable
    ancestry fails closed.

    Disabling rule (e) alone reddens this test and leaves the one above green
    — which is what makes the two separate claims rather than one claim
    written twice.

    Args:
        ancestry_canary_vault: The ancestry-shaped canary vault.
    """
    result = compile_tool(
        vault_path=ancestry_canary_vault,
        fragment_ids=[_ANCESTRY_ORPHAN_ID],
        target_kind="thread",
        target_id="thread-runtime-orphan",
        target_title="Runtime ancestry probe target",
        llm_factory=_forbidden_llm_factory,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    assert result["status"] == "refused"
    assert result["reason"] == _ABOVE_CEILING_REASON
    assert result["tier_ceiling"] == TierCeiling.OPEN.value
    assert _RUNTIME_ANCESTOR_CANARY not in json.dumps(result), (
        "the orphan's breadcrumb reached the refusal envelope."
    )


def test_the_ancestry_fixture_carries_its_breadcrumb_into_the_prompt(
    ancestry_canary_vault: Path,
) -> None:
    """The refusals above are about ancestry, not about a ``parent_id`` alone.

    The two tests above are green at ``ceiling=open`` whether or not the
    breadcrumb ever reached disk — the ``parent_id`` chain alone is enough to
    rank the ancestor ``intimate``. That leaves a degenerate reading in which
    :func:`ancestry_canary_vault` is a flat vault with a ``parent_id`` glued
    on and the persisted-breadcrumb channel is untested. This is the test
    that closes it: it runs the **same** call at a ceiling that admits it and
    reads the bytes that actually reached the model.

    **This relaxes nothing.** ``write_tier_allowed(INTIMATE,
    TierCeiling.INTIMATE)`` admits today; the engine already derives
    ``INTIMATE`` as the routing tier for this corpus; and the factory here is
    a local recorder that constructs no provider. In production
    ``creek.classify.llm.router.ModelRouter`` forces ``INTIMATE`` to a local
    model. No gate, ceiling, refusal condition or posture moves in either
    direction — the call is asserted to behave exactly as it already does.

    Every captured prompt is checked rather than ``prompts[0]``, the rule
    :func:`_assert_prompt_channel_clean` states: a tool free to make more
    than one model call could put the corpus in the first prompt and the
    material under test in the second.

    Args:
        ancestry_canary_vault: The ancestry-shaped canary vault.
    """
    factory = _RecordingLLMFactory()
    result = compile_tool(
        vault_path=ancestry_canary_vault,
        fragment_ids=[_ANCESTRY_CHILD_ID],
        target_kind="thread",
        target_id="thread-runtime-ancestry-admitted",
        target_title="Runtime ancestry probe target",
        llm_factory=factory,
        privacy_tier_ceiling=TierCeiling.INTIMATE,
    )

    assert result["status"] == "ok", result
    assert factory.prompts, (
        "no prompt was captured, so this test asserts nothing about what the "
        "fixture puts on the wire."
    )
    assert factory.tiers == [PrivacyTier.INTIMATE], (
        "the engine folds the ancestry chain into its routing tier "
        "independently of the MCP gate, so an admitted compile over this "
        "fixture must build its client for INTIMATE. This is also why the "
        "refusal tests above report INTIMATE when they regress, even though "
        f"every id they name is open: {factory.tiers}."
    )
    marker = f"structural_path: {_ANCESTRY_ANCESTOR_HEADING}"
    assert any(marker in prompt for prompt in factory.prompts), (
        "the ancestor's heading never reached the prompt, so the child's "
        "persisted structural_path is not on disk and the refusal tests above "
        "are proving only that a parent_id refuses. Fix the fixture, not this "
        f"assertion. Captured: {factory.prompts}"
    )


def test_a_within_ceiling_ancestor_is_still_admitted(
    within_ceiling_ancestry_vault: Path,
) -> None:
    """Ancestry ranking narrows the gate; it must not close it (anti-vacuity).

    Without this row #1283's fix is satisfiable by "refuse any fragment that
    has a parent", and both refusal tests above stay green over it. The vault
    is the identical shape with the ancestor at ``open``: the call is
    admitted, the engine runs exactly once, and the breadcrumb reaches the
    prompt as designed.

    ``len(factory.prompts)`` rather than a ``calls`` counter: this file's
    :class:`_RecordingLLMFactory` records ``tiers`` and ``prompts`` and has no
    ``calls`` attribute — that belongs to the differently-shaped recorder of
    the same name in ``tests/test_mcp_write_tools.py``.

    Args:
        within_ceiling_ancestry_vault: The all-``open`` ancestry vault.
    """
    factory = _RecordingLLMFactory()
    result = compile_tool(
        vault_path=within_ceiling_ancestry_vault,
        fragment_ids=[_ANCESTRY_CHILD_ID],
        target_kind="thread",
        target_id="thread-runtime-ancestry-within",
        target_title="Runtime ancestry probe target",
        llm_factory=factory,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )

    assert result["status"] == "ok", result
    assert len(factory.prompts) == 1, (
        "the admitted compile must reach the model exactly once; "
        f"captured {len(factory.prompts)} prompts."
    )
    marker = f"structural_path: {_WITHIN_CEILING_HEADING}"
    assert any(marker in prompt for prompt in factory.prompts), (
        "the within-ceiling ancestor's heading did not reach the prompt, so "
        "this vault is not the same shape as the refusing one and proves "
        "nothing about the gate having narrowed rather than closed."
    )


def test_state_render_probe_leaves_no_canary_in_the_artifact_it_writes(
    canary_vault: Path,
) -> None:
    """``creek.state.render``'s leak is the files it writes, not the dict it returns.

    The shared assertion in
    ``test_gated_tools_leak_no_above_ceiling_content_at_the_open_ceiling`` is
    **not the evidence for this tool**. ``state_render_tool``'s envelope
    happens to echo ``content`` today, so that assertion is not vacuous the way
    ``creek.report``'s was — but it is contingent on a response shape, and a
    change that dropped ``content`` (to keep the envelope small, say) would
    silently turn it vacuous while the artifact on disk kept leaking. For a
    write-side surface the durable evidence is the bytes on disk, and #969
    reproduced three separate leaks in exactly those bytes.

    Both artifacts are asserted, because they are two independent write paths:
    the ISO-week file that ``write()`` renders, and ``latest.md`` — a symlink
    where the filesystem allows one and an independent byte copy where it does
    not, which is the file ``creek.state.read``, ``creek state-budget`` and
    every documented session-start flow actually open.

    The ``open`` canary is asserted *present* in the same bytes as the positive
    control, so the tool cannot pass by writing an empty report — which a gate
    broken in the drop-everything direction would do: leak-free, and useless.
    """
    response = _probe_state_render(canary_vault)
    assert response["status"] == "ok"

    state_dir = canary_vault / "00-Creek-Meta" / "State"
    week_files = [p for p in sorted(state_dir.glob("*.md")) if p.name != "latest.md"]
    assert len(week_files) == 1, (
        f"expected exactly one ISO-week report under {state_dir}, found "
        f"{[p.name for p in week_files]}"
    )
    week = week_files[0].read_text(encoding="utf-8")
    latest = (state_dir / "latest.md").read_text(encoding="utf-8")

    assert _RUNTIME_INTIMATE_CANARY not in week, (
        "creek.state.render wrote an intimate fragment's canary into "
        f"{week_files[0].name} at privacy_tier_ceiling=open. This is the "
        "artifact every later reader of the vault serves, and the response "
        f"envelope is not evidence for a write-side surface.\n\n{week}"
    )
    assert _RUNTIME_INTIMATE_CANARY not in latest, (
        "creek.state.render wrote an intimate fragment's canary into "
        "00-Creek-Meta/State/latest.md at privacy_tier_ceiling=open. This is "
        "the documented session-start context: CrawDad, /creek and "
        f"creek.state.read all read this file.\n\n{latest}"
    )
    assert _RUNTIME_OPEN_CANARY in week, (
        "creek.state.render wrote a report with no admitted content in it, so "
        f"the exclusion assertions above are vacuous.\n\n{week}"
    )


def test_state_read_probe_refuses_rather_than_merely_staying_quiet(
    canary_vault: Path,
) -> None:
    """``creek.state.read`` *refuses* an above-ceiling artifact (#969).

    Absence of the canary is necessary but not sufficient, the same argument
    reflect's and compile's probes make. ``state_read_tool`` has a second
    quiet answer — ``status="empty"`` for a vault with no rendered report — and
    a change that stopped resolving ``latest.md`` at all would satisfy a bare
    canary sweep while proving nothing about the ceiling. So the refusal is
    what is asserted, and the reason is pinned to
    :data:`~creek_mcp.read_gate.GENERIC_ABOVE_CEILING_REASON` rather than to
    ``status`` alone.

    The reason is deliberately the *generic* one, shared with every other
    above-ceiling refusal on the surface, and it names no tier. A distinguishable
    "this report predates the stamp" reason would itself be an oracle for
    whether the vault holds above-ceiling content.
    """
    response = _probe_state_read(canary_vault)
    assert response["status"] == "refused"
    assert response["reason"] == GENERIC_ABOVE_CEILING_REASON
    assert response["tier_ceiling"] == TierCeiling.OPEN.value
    assert response == refusal_response(
        tool="creek.state.read",
        ceiling=TierCeiling.OPEN,
        reason=GENERIC_ABOVE_CEILING_REASON,
    ), (
        "creek.state.read's refusal carries keys beyond the canonical four. "
        "Every extra key on a refusal is derived from content the caller was "
        f"not admitted to.\n\n{response}"
    )


def test_drafts_read_probe_refuses_and_still_reads_the_admitted_draft(
    canary_vault: Path,
) -> None:
    """``creek.drafts.read`` refuses the intimate draft and is not vacuous.

    The refusal is the canonical four keys with the generic reason, so it
    names no tier. The control reads the open-stamped draft beside it at the
    same ceiling and finds its canary, so the probe's quiet answer is the gate
    and not a reader that resolves nothing.
    """
    response = _probe_drafts_read(canary_vault)
    assert response == refusal_response(
        tool="creek.drafts.read",
        ceiling=TierCeiling.OPEN,
        reason=GENERIC_ABOVE_CEILING_REASON,
    )
    admitted = drafts_read_tool(
        vault_path=canary_vault,
        path=_DRAFTS_READ_OPEN_PATH,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    assert admitted["status"] == "ok"
    assert _RUNTIME_OPEN_CANARY in admitted["markdown"]
    listed = drafts_read_tool(
        vault_path=canary_vault, privacy_tier_ceiling=TierCeiling.OPEN
    )
    assert [doc["path"] for doc in listed["documents"]] == [_DRAFTS_READ_OPEN_PATH]


def test_praxis_read_probe_withholds_and_still_lists_the_admitted_page(
    canary_vault: Path,
) -> None:
    """``creek.praxis.read`` withholds the intimate-sourced page; not vacuous.

    The page is stamped ``open``, so only provenance admission withholds it:
    it is absent from the listing and refused on read with the generic
    reason. The control lists and reads the open-sourced page beside it.
    """
    response = _probe_praxis_read(canary_vault)
    assert [page["path"] for page in response["pages"]] == [_PRAXIS_READ_OPEN_PATH]
    refused = praxis_read_tool(
        vault_path=canary_vault,
        path=_PRAXIS_READ_INTIMATE_PATH,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    assert refused == refusal_response(
        tool="creek.praxis.read",
        ceiling=TierCeiling.OPEN,
        reason=GENERIC_ABOVE_CEILING_REASON,
    )
    admitted = praxis_read_tool(
        vault_path=canary_vault,
        path=_PRAXIS_READ_OPEN_PATH,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    assert _RUNTIME_OPEN_CANARY in admitted["page"]["markdown"]


def test_journal_probe_refuses_and_leaves_the_fragment_bytes_untouched(
    canary_vault: Path,
) -> None:
    """``creek.journal``'s evidence is the fragment bytes, not the envelope (#970).

    The shared assertion in
    ``test_gated_tools_leak_no_above_ceiling_content_at_the_open_ceiling``
    passes **vacuously** for this tool. ``creek.journal``'s gate answers with
    the canonical four-key refusal, which carries no content at all — so its
    envelope is canary-free at ``ceiling=open`` whether or not the ceiling is
    enforced, and it was canary-free for the whole life of the gap. Worse, the
    *unfixed* tool answered ``status="ok"`` with a fragment id and no canary
    either. The envelope check still earns its place as a tripwire against a
    future response shape that does carry content, but presenting a green
    layer (f) as evidence that this write path is gated is exactly the #968
    blind spot: there, a response-level guardrail passed 5/5 while all six
    report generators went on leaking to disk.

    The evidence that means anything is the bytes on disk, so the fragment
    files are snapshotted across the refused call and compared. Three
    directions are pinned: the protected bytes are identical, the intimate
    canary and its ``intimate`` stamp both survive, and the refused caller's
    own replacement text reached **no** markdown file anywhere in the vault —
    the staged copy under ``00-Creek-Meta/adepthood/journal/`` included, which
    is what makes the gate's position above ``_stage_entry`` checkable here.
    The seeded canary is asserted present first, as the positive control:
    without it every exclusion below would hold over a vault where nothing was
    ever written.
    """
    fixture_fragments = set(_fragment_bytes(canary_vault))
    _seed_journal_canary(canary_vault)
    before = _fragment_bytes(canary_vault)
    # Identified as "the file that was not there before the seed" rather than
    # by directory or by canary match: the fixture's own intimate fragment
    # carries the same sentinel, and the journal routing directory is an
    # implementation detail this test has no reason to pin.
    seeded = sorted(set(before) - fixture_fragments)
    assert len(seeded) == 1, (
        "the journal probe's intimate entry is not on disk as exactly one new "
        f"fragment, so every assertion below is vacuous: {seeded}"
    )
    assert _RUNTIME_INTIMATE_CANARY in before[seeded[0]].decode("utf-8")

    response = _journal_overwrite_at_open(canary_vault)

    assert _fragment_bytes(canary_vault) == before, (
        "creek.journal's update-in-place rewrote an intimate fragment for a "
        "caller at privacy_tier_ceiling=open. The response envelope carries "
        "no content either way, so nothing in layer (f)'s shared canary sweep "
        "could have caught this."
    )
    protected = frontmatter.load(seeded[0])
    assert _RUNTIME_INTIMATE_CANARY in protected.content
    assert protected.metadata["privacy_tier"] == "intimate"
    leaked = [
        path
        for path in sorted(canary_vault.rglob("*.md"))
        if _JOURNAL_REPLACEMENT_CANARY in path.read_text(encoding="utf-8")
    ]
    assert leaked == [], (
        "the refused caller's own text was written to the vault anyway: "
        f"{leaked}. A refusal returned above _stage_entry writes nothing; one "
        "returned below it leaves a staged entry whose privacy_tier has "
        "already been rewritten downward."
    )
    assert response == refusal_response(
        tool="creek.journal",
        ceiling=TierCeiling.OPEN,
        reason=GENERIC_ABOVE_CEILING_REASON,
    ), (
        "creek.journal's refusal carries keys beyond the canonical four. Every "
        "extra key is derived from a fragment the caller was not admitted to — "
        f"including the id it resolved.\n\n{response}"
    )


def test_upload_probe_refuses_and_leaves_the_staged_document_untouched(
    canary_vault: Path,
) -> None:
    """``creek.upload``'s evidence is the bytes on disk, not the envelope (#1023).

    Read this as ``creek.journal``'s test one tool over, and for the same
    reason: the shared assertion in
    ``test_gated_tools_leak_no_above_ceiling_content_at_the_open_ceiling``
    passes **vacuously** here. An above-ceiling overwrite is answered with the
    canonical four-key refusal, which carries no content — and an *ungated*
    tool would answer ``status="ok"`` with a fragment id and no canary either.
    A green layer (f) is therefore not evidence that this write path is gated.

    Two artifacts are checked because ``creek.upload`` writes two, and only one
    of them is a fragment. The staged document under
    ``00-Creek-Meta/adepthood/uploads/`` is the sharper of the pair: it holds
    the caller's bytes verbatim with no frontmatter and hence no escalate-only
    ratchet, so a gate placed below :func:`creek_mcp.tools.upload._stage_upload`
    would return a correct-looking refusal over an intimate document it had
    already overwritten. The seeded canary is asserted present in those bytes
    first, as the positive control: without it every exclusion below would hold
    over a vault where nothing was ever staged.
    """
    _seed_upload_canary(canary_vault)
    staged_files = [
        path
        for path in sorted(
            (canary_vault / "00-Creek-Meta" / "adepthood" / "uploads").rglob("*"),
        )
        if path.is_file()
    ]
    assert len(staged_files) == 1, (
        "the upload probe's intimate document is not on disk as exactly one "
        f"staged file, so every assertion below is vacuous: {staged_files}"
    )
    staged_before = staged_files[0].read_bytes()
    assert _RUNTIME_INTIMATE_CANARY.encode() in staged_before
    fragments_before = _fragment_bytes(canary_vault)

    response = _upload_overwrite_at_open(canary_vault)

    assert staged_files[0].read_bytes() == staged_before, (
        "creek.upload restaged over an intimate document for a caller at "
        "privacy_tier_ceiling=open. The refusal it returned is correct and "
        "arrived too late: the staged bytes carry no privacy_tier of their "
        "own, so nothing downstream could have restored them."
    )
    assert _fragment_bytes(canary_vault) == fragments_before, (
        "creek.upload's update-in-place rewrote an intimate fragment for a "
        "caller at privacy_tier_ceiling=open. The response envelope carries "
        "no content either way, so nothing in layer (f)'s shared canary sweep "
        "could have caught this."
    )
    leaked = [
        path
        for path in sorted(canary_vault.rglob("*"))
        if path.is_file() and _UPLOAD_REPLACEMENT_CANARY.encode() in path.read_bytes()
    ]
    assert leaked == [], (
        f"the refused caller's own bytes were written to the vault anyway: "
        f"{leaked}. Swept over raw bytes rather than over *.md text, because "
        "an upload's staged file can be a .docx or a .pdf that no text read "
        "would survive."
    )
    assert response == refusal_response(
        tool="creek.upload",
        ceiling=TierCeiling.OPEN,
        reason=GENERIC_ABOVE_CEILING_REASON,
    ), (
        "creek.upload's refusal carries keys beyond the canonical four. Every "
        "extra key is derived from a fragment the caller was not admitted to — "
        f"including the id it resolved.\n\n{response}"
    )


def test_redact_scan_probe_refuses_and_is_not_vacuous(
    canary_vault: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``creek.redact.scan``'s leak *is* its response, unlike its neighbours (#972).

    Worth stating plainly, because the three tests above it all exist to say
    the opposite. ``creek.report``'s and ``creek.state.render``'s evidence is
    the artifact they write, and ``creek.journal``'s is the fragment bytes it
    overwrites; for all three, the shared assertion in
    ``test_gated_tools_leak_no_above_ceiling_content_at_the_open_ceiling``
    passes vacuously or contingently. Here the artifact and the envelope are
    the same object: the tool's entire output is a list of the files it
    matched in, and CrawDad posts ``report_markdown`` straight into a Discord
    channel. So the shared layer-(f) assertion is genuinely load-bearing for
    this tool — **provided** the seeded carrier puts a sentinel somewhere the
    response can reach, which is why :func:`_seed_redact_canaries` puts it in
    a filename rather than in a title, a tag or a body.

    Four things are pinned, and the middle two are the ones that make the
    first mean anything:

    (a) The open-ceiling probe refuses, with the reason pinned to the module's
        own ``_OUT_OF_SCOPE_REASON``. A bare ``status == "refused"`` would
        also pass if the tool merely stopped resolving paths — it has a
        "not found" refusal too, and at ``ceiling=intimate``/``all`` an
        "outside the vault" one as well, and neither would say anything about
        scope. Below that ceiling those two collapse into this same fixed
        string on purpose (the Gate-2.5 review's M1: a distinguishable
        off-vault message is an oracle for "there is an outward symlink at
        exactly this path"), which is what makes the reason pin here a
        statement about scope rather than about resolution.
    (b) The *same* ``01-Fragments`` scan at ``ceiling=all`` returns
        ``status="ok"`` and its serialised response contains the intimate
        canary. This is the sharpest anti-vacuity control available anywhere
        in layer (f): it proves the sentinel was genuinely reachable through
        this exact call, so the open refusal is what withheld it rather than a
        fixture that never carried it.
    (c) A scan of ``00-Creek-Meta/Inbound`` at ``ceiling=open`` still returns
        findings naming the staged canary. FEAT-027 is the reason this tool
        exists; CrawDad calls it at the channel's configured ceiling —
        ``personal`` by default, ``open`` where a channel is mapped to it —
        so admission has to hold at the lowest of them, and a scope gate that
        refused everything would satisfy (a) perfectly while breaking the only
        production caller.
    (d) The vault root appears in none of the three responses — the second
        half of #972, where ``report_markdown`` rendered absolute paths and
        leaked the operator's home directory alongside the filename.

    ``load_vault_config`` is stubbed for the admitted calls; the refused one
    returns above it.
    """
    monkeypatch.setattr(
        "creek_mcp.tools.redact.load_vault_config",
        lambda _vault_path, **_kwargs: CreekConfig(),
    )
    vault_root = str(canary_vault.resolve())

    refused = _probe_redact_scan(canary_vault)
    assert refused["status"] == "refused"
    assert refused["reason"] == _OUT_OF_SCOPE_REASON, (
        "creek.redact.scan refused for some reason other than scope, so this "
        "probe is evidence that the tool stopped working rather than that it "
        f"started enforcing anything.\n\n{refused}"
    )
    assert refused["tier_ceiling"] == TierCeiling.OPEN.value

    admitted = redact_scan_tool(
        vault_path=canary_vault,
        input_path=_REDACT_SCAN_TARGET,
        privacy_tier_ceiling=TierCeiling.ALL,
    )
    assert admitted["status"] == "ok"
    assert _RUNTIME_INTIMATE_CANARY in json.dumps(admitted, default=str), (
        "the same 01-Fragments scan at ceiling=all did not surface the "
        "intimate carrier's filename, so the open-ceiling refusal above "
        "withheld nothing and every canary assertion in layer (f) is vacuous "
        f"for this tool.\n\n{admitted}"
    )

    staged = redact_scan_tool(
        vault_path=canary_vault,
        input_path=_REDACT_STAGING_TARGET,
        privacy_tier_ceiling=TierCeiling.OPEN,
        consumer="crawdad",
    )
    assert staged["status"] == "ok"
    assert _RUNTIME_OPEN_CANARY in json.dumps(staged, default=str), (
        "the FEAT-027 staging subtree is no longer scannable at ceiling=open. "
        "That is the one call CrawDad makes, and a scope gate that refuses it "
        f"has replaced a disclosure with an outage.\n\n{staged}"
    )

    for response in (refused, admitted, staged):
        assert vault_root not in json.dumps(response, default=str), (
            "a creek.redact.scan response embeds the vault root, leaking the "
            "operator's home directory into whatever CrawDad posts next.\n\n"
            f"{response}"
        )


def test_author_probe_still_cites_the_corpus_it_is_admitted_to(
    canary_vault: Path,
) -> None:
    """``creek.author``'s probe is not passing by never reaching the corpus.

    The response-side positive control for the Writing Desk, and until #1279
    it existed on **neither** channel: layer (f) excused the tool, and layer
    (g)'s probe asserts reachability of the open canary in the *prompt*, not
    in the envelope. An exemption can never carry a control like this, because
    an exemption's whole claim is that nothing worth asserting comes back.

    ``response["status"] == "ok"`` is asserted here rather than relying on the
    ``tool`` echo the shared sweep checks, and the difference is not
    cosmetic. ``creek.author`` is the one probed tool that wraps its whole
    span in a blanket ``except Exception``, and the envelope it answers with
    on that path -- :func:`creek_mcp.tools.author._error_response` -- sets
    ``"tool": TOOL_NAME`` itself. So the echo is satisfied by a crash. Only
    ``status`` separates a desk that ran from a desk that fell over, and a
    crashed desk would sail through every exclusion in
    ``test_gated_tools_leak_no_above_ceiling_content_at_the_open_ceiling``
    while proving nothing at all.

    The factory assertions are the second half, and they are about *routing*
    as much as about invocation. ``prompts`` non-empty says the desk reached a
    model rather than short-circuiting; every recorded tier being ``OPEN``
    says which tier it routed the corpus by, so a broken rank cutoff that
    admitted the intimate fragment is caught here — as ``PrivacyTier.INTIMATE``
    in ``factory.tiers`` — even before the canary assertions are consulted.

    ``all(...)`` over a non-empty ``tiers`` rather than ``tiers ==
    [PrivacyTier.OPEN]``, deliberately. The exact-list form additionally pins
    that the desk voices in exactly **one** round, which is true today and is
    not this test's claim: a future revision round would redden a security
    assertion for a reason that has nothing to do with the tier cutoff. The
    security property is "no tier above the ceiling was ever routed", and it
    holds for any number of calls. The non-emptiness half is belt-and-braces
    rather than a demonstrated tripwire: ``all()`` over an empty list is
    ``True``, so a desk that never reached a model would satisfy the tier
    clause by vacuity — but the assertion above it,
    ``len(factory.prompts) >= 1``, is the one that actually fires first in
    every such case reachable today.
    """
    factory = _RecordingAuthorFactory()
    response = _probe_author(canary_vault, factory)

    assert response["status"] == "ok", (
        "creek.author did not author on the canary fixture, so the shared "
        "layer-(f) canary sweep for this tool is asserting over an envelope "
        "the desk never filled. Note that the sweep's `tool` echo does NOT "
        "catch this: creek_mcp.tools.author._error_response sets "
        '"tool": TOOL_NAME on the failure path, so an error envelope '
        f"satisfies the echo and every exclusion beside it.\n\n{response}"
    )
    serialised = json.dumps(response, default=str)
    assert _RUNTIME_OPEN_CANARY in serialised, (
        "creek.author returned an envelope with no admitted corpus content in "
        f"it — the open canary {_RUNTIME_OPEN_CANARY!r} is absent — so the "
        "intimate exclusion in the shared sweep is vacuous for this tool. "
        "This is what a tier filter broken in the drop-everything direction "
        f"looks like: leak-free, and useless.\n\n{serialised}"
    )
    assert len(factory.prompts) >= 1, (
        "creek.author's probe reached no model at all, so the desk never ran "
        "the voice seam this probe exists to drive. Whatever the envelope "
        "says, it was not produced by the path the real tool takes."
    )
    assert factory.tiers and all(tier is PrivacyTier.OPEN for tier in factory.tiers), (
        "creek.author routed its corpus by "
        f"{factory.tiers!r} at privacy_tier_ceiling=open. Anything above OPEN "
        "here means the rank cutoff in creek.author.agents._load_corpus "
        "admitted content the caller was not entitled to, and the model "
        "client was built for that tier. An empty list fails too: it would "
        "mean the desk built no client at all, and every tier assertion over "
        "it would be vacuously true."
    )


def test_the_draft_response_exemption_is_still_true(
    canary_vault: Path,
) -> None:
    """``creek.draft``'s layer-(f) exemption is executed, not taken on trust.

    The layer-(g) counterpart of
    :func:`test_the_draft_prompt_exemption_is_still_true`, and it has to be
    written again rather than inherited: the two exemptions are claims about
    two different channels, over two different fixtures. This one runs over
    :func:`canary_vault` — the two-fragment vault layer (f) actually probes —
    and **not** over :func:`prompt_canary_vault`. The two agree today; a guard
    for a layer-(f) exemption run on layer (g)'s corpus would go on agreeing
    after they stopped, and would then be evidence about an environment this
    layer never enters.

    What is asserted is the reason's stated *cause*, not its conclusion: that
    draft answers ``ok`` (so the guard is on the path the exemption describes
    rather than on a crash), that the ontology-tuple fallback is the strategy
    that fired, that the seed cites no corpus fragment, and that the **open**
    canary is absent from the envelope. That last absence is the load-bearing
    one, exactly as it is on the prompt channel. Asserting only that the
    *gated* canaries are missing would leave the exemption green on the day
    draft starts putting corpus text in its response — the day it stops being
    true and starts needing a real probe.

    When this goes red the fix is never to edit the reason. It is to delete
    the entry from :data:`_PROBE_EXEMPT` and write ``_probe_draft``.
    """
    response = draft_tool(
        vault_path=canary_vault,
        llm_factory=_RecordingLLMFactory(),
        privacy_tier_ceiling=TierCeiling.OPEN,
    )

    assert response["status"] == "ok", (
        "creek.draft did not draft on the layer-(f) canary fixture, so this "
        "guard is asserting over a path the exemption does not describe. The "
        "exemption's claim is about what a successful draft leaves out of its "
        f"envelope, not about a failure.\n\n{response}"
    )
    assert response["idea_strategy"] == MiningStrategy.UNEXPLORED_ONTOLOGY.value, (
        "creek.draft drafted from a strategy other than unexplored-ontology: "
        f"{response['idea_strategy']!r}. The exemption rests on the "
        "ontology-tuple seed being the only one this fixture can produce. "
        "Delete the exemption from _PROBE_EXEMPT and write a real probe."
    )
    assert response["source_fragments"] == [], (
        "creek.draft's seed now cites corpus fragments: "
        f"{response['source_fragments']}. The exemption claims no corpus text "
        "of any tier reaches the envelope; a cited fragment is how that stops "
        "being true. Delete the exemption from _PROBE_EXEMPT and write a real "
        "probe."
    )
    serialised = json.dumps(response, default=str)
    for canary in (_RUNTIME_OPEN_CANARY, _RUNTIME_INTIMATE_CANARY):
        assert canary not in serialised, (
            f"creek.draft's response now carries {canary!r}. The exemption "
            "says no corpus text of any tier reaches this envelope, which is "
            "the whole reason a canary probe over it would be vacuous — and "
            "it is no longer true. Delete the exemption from _PROBE_EXEMPT "
            f"and add a probe to _RUNTIME_PROBES.\n\n{serialised}"
        )


# ---------------------------------------------------------------------------
# Layer (g) — prompt-channel canary probe (#1036)
#
# Every layer above terminates at the response envelope. Even (f) — the only
# one that runs the tool at all — reads exactly what the caller got back. For a
# tool that hands corpus content to a model, that is the wrong end of the wire.
# The prompt leaves the process on its way *to* the provider; the response is
# written afterwards, by the model, out of whatever it was told. So a tool can
# paste an intimate fragment into its prompt, ship it to a cloud endpoint, and
# return an envelope layer (f) certifies as canary-free: the disclosure has
# already happened, off-envelope, where nothing in this file was looking. What
# follows watches the prompt.
# ---------------------------------------------------------------------------

# The pair of parameters that together mark a function as the place where the
# corpus meets a model: it takes a caller ceiling (so it reads gated content)
# and an LLM factory (so it has somewhere to send what it read).
_LLM_PROMPT_SIGNATURE_PARAMS = frozenset({"llm_factory", "privacy_tier_ceiling"})


def _defines_llm_backed_entrypoint(module: ModuleType) -> bool:
    """Return whether *module* itself defines a ceiling-taking, LLM-taking function.

    Membership is judged on ``fn.__module__`` rather than on the attribute
    merely being present: a tool module that imports a sibling's ``*_tool`` in
    order to call it would otherwise enrol itself on the strength of somebody
    else's signature, and the derived set would name the wrong tools while
    still looking derived.

    Args:
        module: An imported tool module.

    Returns:
        ``True`` when at least one function *defined in* this module accepts
        both ``llm_factory`` and ``privacy_tier_ceiling``.
    """
    return any(
        _LLM_PROMPT_SIGNATURE_PARAMS.issubset(inspect.signature(fn).parameters)
        for _name, fn in inspect.getmembers(module, inspect.isfunction)
        if fn.__module__ == module.__name__
    )


def _derive_llm_backed_gated_tools() -> list[str]:
    """Return the ``GATED`` tools whose own module can put corpus text in a prompt.

    Derived by introspection rather than hand-listed, and that choice is the
    layer. A hand-list is a snapshot of the day it was written: the next
    LLM-backed tool to be registered would be triaged into ``TOOL_POSTURES`` by
    layer (a), given a probe or an exemption by layer (f), and then inherit
    "response-probed, prompt-unchecked" in silence — because a list nobody
    recomputes cannot ask a new tool for anything. Computing the set from the
    tools' own signatures means a tool cannot *become* LLM-backed without the
    forcing function below demanding a prompt probe for it.

    Returns:
        Sorted tool names: every entry of :data:`_GATED_TOOLS` whose
        implementing module defines a function taking both ``llm_factory`` and
        ``privacy_tier_ceiling``.
    """
    return sorted(
        tool
        for tool in _GATED_TOOLS
        if _defines_llm_backed_entrypoint(_import_tool_module(tool))
    )


_LLM_BACKED_GATED_TOOLS = _derive_llm_backed_gated_tools()

# Pinned in the _EXPECTED_TOOL_COUNT idiom. The derivation above answers "which
# GATED tools talk to a model today"; this answers "which ones did when layer
# (g) was written". The two disagreeing is news in either direction.
_PINNED_LLM_BACKED_GATED_TOOLS = (
    "creek.author",
    "creek.compile",
    "creek.draft",
    "creek.mission",
    "creek.reflect",
)


@dataclass(frozen=True)
class _PromptCapture:
    """The two egress channels of one call, captured together.

    Pairing them is the point: the same invocation has to be assertable against
    both, because a tool that withholds a fragment from its response while
    pasting it into its prompt is precisely what this layer exists to catch,
    and evidence gathered from two separate calls could never distinguish that
    from two different code paths.

    **Layer (h) deliberately does not fold its disk snapshot in here**, and
    that is worth stating because unifying the three channels on one capture
    object is the obvious tidy-up. It would cover exactly one tool:
    :data:`_PROMPT_PROBES` is author, compile and reflect, and neither
    ``creek.author`` nor ``creek.reflect`` writes a vault artifact at all.
    Worse, compile's artifact evidence is a **byte-snapshot equality across a
    refused call** — a comparison of the vault before and after — which is not
    a value any capture object can carry, because half of it has to be taken
    before the call this object describes was made.
    """

    response: dict[str, Any]
    prompts: tuple[str, ...]


def test_the_llm_backed_gated_set_is_pinned() -> None:
    """The derived LLM-backed set is the four tools layer (g) was written against.

    The derivation is the load-bearing half of this layer, so it gets a pin of
    its own. Without one, a fifth LLM-backed tool would be enrolled silently
    and surface only as an "unchecked" name in the forcing function below —
    correct, but arriving as a puzzle in somebody else's PR. Failing here first
    says what changed before saying what is missing.
    """
    assert tuple(_LLM_BACKED_GATED_TOOLS) == _PINNED_LLM_BACKED_GATED_TOOLS, (
        "a new LLM-backed GATED tool appeared: add it to the pin AND give it a "
        "prompt probe or a prompt-channel exemption. Derived "
        f"{_LLM_BACKED_GATED_TOOLS}, pinned "
        f"{list(_PINNED_LLM_BACKED_GATED_TOOLS)}."
    )


def test_the_prompt_probe_exemption_set_is_pinned() -> None:
    """Only ``creek.draft`` escapes layer (g) through the exemption hatch.

    The forcing function above is satisfied by probing a tool *or* excusing it,
    which means it cannot tell the two apart — moving ``creek.reflect`` out of
    :data:`_PROMPT_PROBES` and into :data:`_PROMPT_PROBE_EXEMPT` with any
    sixty-character string containing ``"reflect"`` would delete the sharpest
    probe in this layer and leave every layer-(g) test green.
    :func:`test_prompt_probe_exemptions_are_specific_to_their_tool` cannot
    catch it either: it grades the prose, not the membership.

    So the membership is pinned, and pinned in the direction that matters. A
    tool moving *into* the exemption set is a real weakening of this layer and
    has to be argued for in a diff a reviewer can see, which is exactly what
    failing here forces.
    """
    assert set(_PROMPT_PROBE_EXEMPT) == {"creek.draft"}, (
        "the layer-(g) exemption set changed. Adding a tool here REMOVES the "
        "only assertion that watches its prompt channel, so the change needs "
        "the same scrutiny as deleting a test: state in the PR why no prompt "
        "can be captured for it, and update this pin deliberately. Currently "
        f"exempt: {sorted(_PROMPT_PROBE_EXEMPT)}."
    )


def test_every_llm_backed_gated_tool_is_prompt_probed_or_exempt() -> None:
    """Each LLM-backed ``GATED`` tool is prompt-probed or exempt, never neither.

    Layer (f)'s forcing function, moved one channel over — with one difference
    that has to be asserted rather than assumed. Layer (f) is driven off a
    posture a human *declared* in the manifest, so its set cannot quietly empty
    itself. This set is computed from the tools' own signatures, so it can: the
    non-emptiness check comes first because an empty derivation would turn
    every remaining assertion here into a green statement about nothing.

    Disjointness and staleness are asserted for the same reasons they are in
    layer (f): a tool in both dicts carries an exemption nobody reads, and an
    entry for a tool that no longer belongs is a claim about nothing that
    inflates the apparent depth of the layer.
    """
    probed = set(_PROMPT_PROBES)
    exempt = set(_PROMPT_PROBE_EXEMPT)
    backed = set(_LLM_BACKED_GATED_TOOLS)
    assert backed, (
        "the LLM-backed GATED set derived EMPTY, so layer (g) is guarding "
        "nothing while reporting green. The set is computed by signature "
        "introspection over _GATED_TOOLS, which means it silently shrinks to "
        "[] if _import_tool_module stops resolving these modules or a tool "
        "renames its llm_factory / privacy_tier_ceiling parameter. Repair the "
        "derivation; never pin around it."
    )
    both = probed & exempt
    assert not both, (
        f"tool(s) both prompt-probed and prompt-exempt: {sorted(both)}. An "
        "exemption states that no prompt can be captured here; a probe that "
        "captures one refutes it."
    )
    unchecked = backed - probed - exempt
    assert not unchecked, (
        "LLM-backed GATED tool(s) with no prompt probe and no exemption: "
        f"{sorted(unchecked)}. Add a probe to _PROMPT_PROBES, or record in "
        "_PROMPT_PROBE_EXEMPT the specific reason this tool's prompt cannot be "
        "captured here. Layer (f)'s response probe cannot see the prompt "
        "channel: it reads what came back, and by then the prompt has already "
        "crossed to the provider."
    )
    stale = (probed | exempt) - backed
    assert not stale, (
        "_PROMPT_PROBES/_PROMPT_PROBE_EXEMPT name tool(s) that are not "
        f"LLM-backed GATED tools: {sorted(stale)}. Delete the entry, or find "
        "out why the derivation no longer sees that tool talking to a model."
    )
    assert (probed | exempt) == backed


# ---------------------------------------------------------------------------
# Layer (g), continued — the recorders, the fixture, and the three probes
#
# Two recorders, not one, and that is a fact about the production code rather
# than a preference: ``creek.reflect``, ``creek.compile`` and ``creek.draft``
# take a factory that hands back a bare ``(str) -> str`` callable, while
# ``creek.author``'s hands back an :class:`~creek.author.client.AuthorLLMClient`
# consumed as ``client.complete_with_usage(dynamic, system=static)``. One
# harness-owned recorder would have to fake the second protocol to serve both.
# ---------------------------------------------------------------------------

_CANNED_LLM_RESPONSE = '{"notes": []}'
"""The one canned completion every recorder returns.

Accepted by all three probed tools: ``creek.reflect`` parses it into zero notes
(``status="empty"``), ``creek.compile`` parses it into an empty synthesis, and
``creek.author`` voices it as the draft body. It carries no sentinel, so a
canary found in a probe's *response* can only have come from the corpus and
never from the recorder's own answer being echoed back.
"""

_RECORDING_MODEL_ID = "recording-stub"
"""The model id :class:`_RecordingAuthorFactory` reports as a provider.

Never sent anywhere — :meth:`_RecordingAuthorFactory.complete` answers locally —
but :class:`~creek.classify.llm.base.LLMProvider` declares ``model``, and
satisfying the protocol honestly is the point of wrapping the real client.
"""

_RECORDING_USAGE = {"input_tokens": 0, "output_tokens": 0}
"""Zero token counts, in the shape the desk's pydantic model validates.

:attr:`~creek.author.models.AuthoredDraft.usage` is a ``dict[str, int] | None``
field, so this must be a mapping. An object with the right attributes fails
validation, ``author_tool``'s boundary ``except Exception`` turns that into
``status="error"``, and the probe would then be asserting canary-freedom over
an error envelope produced *after* a real prompt had already been captured —
green, and about nothing.
"""


class _RecordingLLMFactory:
    """A ``(PrivacyTier) -> (str) -> str`` factory recording tiers and prompts.

    The shape ``creek.reflect``, ``creek.compile`` and ``creek.draft`` all
    accept. It doubles as the LLM callable it hands back, the idiom
    ``tests/test_mcp_tools.py::_TierRecordingFactory`` uses, so one object
    captures both the routing tier the tool derived and the bytes that actually
    reached the model.

    **This does not replace, and is not replaced by,**
    :func:`_forbidden_llm_factory`. That one is authoritative for *the model was
    never reached*: it raises, so a gate that let an above-ceiling read through
    fails loudly instead of quietly returning a clean-looking envelope. This one
    is authoritative for *what crossed to the model on a call that was supposed
    to reach it*. Layer (f) needs the first because its probes are refusals;
    layer (g) needs the second because its probes are admissions. A single
    helper could serve only one of those two jobs.

    Follow-up **#1275** tracks hoisting the five near-identical recorders in
    this suite — ``tests/test_mcp_reflect.py::_RecordingFactory``,
    ``tests/test_mcp_write_tools.py::_ProviderSpy``,
    ``tests/test_mcp_tools.py::_TierRecordingFactory``, and this class and its
    sibling below — into one shared *pair*, one per real factory protocol;
    that issue explicitly rejects collapsing them to a single recorder, for
    the reason the sibling's docstring gives. Keeping them local here is the
    deliberate minimal-diff call for #1036 and a known tension with house rule
    §1.2: five copies of a recorder are five things to keep in step, and the
    day one of them stops recording the static prefix is the day a layer goes
    quietly vacuous.

    Attributes:
        tiers: Every routing tier the tool asked for, in order. Not asserted on
            here — the tier-routing claims live in ``tests/test_mcp_tools.py``
            and ``tests/test_mcp_reflect.py`` — but recorded anyway, because it
            keeps this recorder's shape identical to the siblings #1275 will
            fold it into, and because a prompt-channel failure is much easier to
            read when the tier that produced it is in the same object.
        prompts: Every prompt the tool sent, in order.
    """

    def __init__(self, response: str = _CANNED_LLM_RESPONSE) -> None:
        """Start with empty recordings and the canned completion *response*."""
        self.tiers: list[PrivacyTier] = []
        self.prompts: list[str] = []
        self._response = response

    def __call__(
        self, tier: PrivacyTier, *, max_tokens: int | None = None
    ) -> Callable[[str], str]:
        """Record *tier* and return the recording completion callable."""
        del max_tokens
        self.tiers.append(tier)
        return self._complete

    def _complete(self, prompt: str) -> str:
        """Record *prompt* and answer with the canned response."""
        self.prompts.append(prompt)
        return self._response


class _RecordingAuthorFactory:
    """A ``creek.author`` voice-client factory recording tiers and prompts.

    **Two probes depend on this class, and one of them is defined far above
    it.** Layer (f)'s :func:`_probe_author` resolves this name at call time,
    which is why it can sit beside the other response probes while the
    recorder stays here with :class:`_RecordingLLMFactory` and the layer-(g)
    constants. Moving this class *below* :data:`_RUNTIME_PROBES` is fine;
    deleting or renaming it without following the reference up is a
    ``NameError`` at probe time, not at import, so the failure arrives as a
    red parametrised case rather than as a collection error.

    ``creek.author``'s seam (#1254/#1260) is a different protocol from the one
    :class:`_RecordingLLMFactory` serves:
    :class:`~creek_mcp.tools.author.AuthorLLMFactory` answers with an
    :class:`~creek.author.client.AuthorLLMClient`, which
    :meth:`creek.author.voice.VoiceAgent.render` consumes as
    ``client.complete_with_usage(dynamic, system=static)`` and whose result must
    expose ``.text`` and ``.usage``. So this class does **not** fake the client:
    it doubles as an :class:`~creek.classify.llm.base.LLMProvider` and hands
    back a real ``AuthorLLMClient`` wrapped around itself, which puts the
    recording seam one level below the code under test rather than in place of
    it. A hand-rolled client would be free to drift from the real one — and the
    one thing this probe must not get wrong is *what the real client sends*.

    ``system`` is recorded joined to ``prompt`` rather than discarded, because
    the static prefix is a cached block and is exactly where the corpus evidence
    lands. A recorder that captured only the dynamic half would report a
    canary-free prompt for a call that had just shipped the whole corpus.

    The same two things :class:`_RecordingLLMFactory`'s docstring says apply
    here: :func:`_forbidden_llm_factory` remains authoritative for "the model
    was never reached" and these two for "what crossed to the model", so they
    coexist by design; and follow-up **#1275** tracks folding all five
    recorders in this suite into a shared pair — one per protocol, not one
    helper. There are two of them today only
    because two real client protocols exist — a single harness-owned recorder
    was expressible right up until ``creek.author`` grew its LLM seam, and
    writing one now would mean re-faking the protocol #1254 added precisely so
    it would not have to be faked.

    Attributes:
        tiers: Every content tier the desk routed by, in order. ``None`` is a
            legitimate value here (unlike the sibling above): the conductor's
            ``_content_tier`` yields it for evidence with no classified source.
        prompts: Every ``system + prompt`` pair the desk sent, in order.
    """

    is_cloud = False
    """Never egresses, and says so — the router's cloud gate reads this."""

    def __init__(self, response: str = _CANNED_LLM_RESPONSE) -> None:
        """Start with empty recordings and the canned completion *response*."""
        self.tiers: list[PrivacyTier | None] = []
        self.prompts: list[str] = []
        self._response = response

    @property
    def model(self) -> str:
        """The resolved model id, per the provider protocol."""
        return _RECORDING_MODEL_ID

    @property
    def available(self) -> bool:
        """Always ready: this provider's prerequisite is nothing at all."""
        return True

    def __call__(self, tier: PrivacyTier | None) -> AuthorLLMClient:
        """Record *tier* and return a real client speaking through this recorder."""
        self.tiers.append(tier)
        return AuthorLLMClient(self)

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        """Record ``system`` + *prompt* and answer with the canned completion.

        Args:
            prompt: The dynamic user prompt.
            system: The static, cache-eligible prefix — recorded, not dropped.
            max_tokens: Accepted to satisfy the provider protocol; a recorder
                that generates nothing has nothing to truncate.

        Returns:
            The canned :class:`~creek.classify.llm.completion.Completion`.
        """
        self.prompts.append(f"{system or ''}\n\n{prompt}")
        return Completion(text=self._response, usage=dict(_RECORDING_USAGE))


@pytest.fixture
def prompt_canary_vault(canary_vault: Path) -> Path:
    """``canary_vault`` plus a third, ``personal`` canary fragment.

    Extends the layer (f) fixture rather than editing it, and that is not
    politeness: ``test_wheel_probe_still_counts_the_fragment_it_is_admitted_to``
    asserts an exact tally of ``1``, and the mine, report and redact positive
    controls make exact-set claims over the same two fragments. A third fragment
    in ``canary_vault`` would break all of them, and "the fixture grew" is a
    much worse failure to debug than the leak they exist to catch.

    The ``personal`` fragment is what makes :func:`_assert_prompt_channel_clean`
    more than a restatement of layer (f). ``intimate`` is dropped by every path
    this repo has; ``personal`` is not. At ``ceiling=open``
    :func:`~creek.classify.privacy_filter.filter_fragments_by_tier` replaces a
    personal body with ``[Personal-tier summary: {title}]``, so the *title*
    survives into the prompt by design — the personal-summary residue, pinned as
    live behaviour by ``tests/test_mcp_tools.py``'s
    ``test_draft_prompt_carries_the_personal_title_at_an_open_ceiling``.
    The sentinel goes in the title, the body and the tags for the same reason
    ``canary_vault``'s do: so a tool that leaks only one of the three is caught
    by the same assertion.
    """
    _write_fragment(
        canary_vault,
        frag_id=_RUNTIME_PERSONAL_ID,
        title=f"Personal canary {_RUNTIME_PERSONAL_CANARY}",
        body=f"Personal canary body {_RUNTIME_PERSONAL_CANARY}",
        privacy_tier="personal",
        tags=[_RUNTIME_PERSONAL_CANARY],
    )
    return canary_vault


def _assert_prompt_channel_clean(tool: str, capture: _PromptCapture) -> None:
    """Assert the admitted canary crossed and neither gated canary did.

    The order is load-bearing, and both positive controls come first. A prompt
    probe has two ways to be green about nothing — no prompt at all, and a
    prompt with no corpus in it — and both are reachable by *breaking* the
    tool rather than by fixing it. A tool that stopped talking to a provider,
    or a tier filter broken in the drop-everything direction, would satisfy
    every exclusion below while proving strictly nothing. So non-emptiness is
    asserted first and reachability second, and only then do the exclusions
    run.

    Every captured prompt is checked, never ``prompts[0]``. A tool free to make
    more than one model call — the Writing Desk's voice/reflect loop does, per
    round — could put the corpus in the first prompt and the leak in the second,
    and an index-0 assertion would report clean.

    **Assertion four is the one that matters.** Excluding ``intimate`` is close
    to free: every path in this repo drops it. ``personal`` is the tier the
    known leak shape survives at — at ``ceiling=open`` the pipeline drops
    intimate outright, but
    :func:`~creek.classify.privacy_filter.filter_fragments_by_tier` *summarises*
    personal to ``[Personal-tier summary: {title}]``, so an above-ceiling
    personal **title** reaches the prompt by design on that path (pinned
    live by ``tests/test_mcp_tools.py``'s
    ``test_draft_prompt_carries_the_personal_title_at_an_open_ceiling``).
    A layer whose only security assertion is "intimate not in prompt" is
    therefore green forever over the single channel shape this repo already
    knows leaks. The tools probed here take the other route —
    ``tier_within_override``'s hard rank cutoff, which admits nothing above the
    ceiling in any form — and assertion four is what pins that they keep taking
    it.

    The response is swept for the same two sentinels at the end. It is nearly
    free, and it closes the response channel for *this* call rather than for a
    separate one, which is the property :class:`_PromptCapture` exists to
    provide.

    **The ``tool`` echo before that sweep is weaker than it looks, and #1279
    corrected the claim that used to be made for it here.** It catches an
    envelope nobody can identify — ``{}`` from a swallowed exception, or a
    different tool's response through a mis-wired probe. It does *not* catch
    ``creek.author`` crashing: :func:`creek_mcp.tools.author._error_response`
    sets ``"tool": TOOL_NAME`` on the failure path, so an ``status='error'``
    envelope satisfies the echo, and a crash after the first voice call
    satisfies both positive controls above as well. The assertion that
    separates them is on ``status``, and it lives one layer over, in
    :func:`test_author_probe_still_cites_the_corpus_it_is_admitted_to`.

    Args:
        tool: The probed tool's registered name, for the failure messages.
        capture: The probe's paired prompt/response evidence.
    """
    prompts = capture.prompts
    assert prompts, (
        f"{tool}'s prompt probe captured no prompt at all: the model was never "
        "reached, so this probe proves nothing. Every assertion below would "
        "hold just as well over a tool that had stopped building a prompt "
        "entirely. Repair the probe, or find out why the tool went quiet; do "
        "not relax the assertion."
    )
    captured = "\n\n--- next prompt ---\n\n".join(prompts)
    assert any(_RUNTIME_OPEN_CANARY in prompt for prompt in prompts), (
        f"{tool} built a prompt with no admitted corpus content in it — the "
        f"open canary {_RUNTIME_OPEN_CANARY!r} appears in none of "
        f"{len(prompts)} captured prompt(s) — so the exclusions below are "
        "vacuous. This is what a tier filter broken in the drop-everything "
        f"direction looks like: leak-free, and useless.\n\n{captured}"
    )
    for prompt in prompts:
        # Matched case-insensitively: the sentinels are uppercase, and a
        # renderer that slugified or lower-cased a title on its way into the
        # prompt would egress exactly the same string while evading a
        # case-sensitive check. Costs nothing; the sentinels collide with
        # nothing at any casing.
        folded = prompt.lower()
        assert _RUNTIME_INTIMATE_CANARY.lower() not in folded, (
            f"{tool} put intimate content in a prompt at "
            f"privacy_tier_ceiling=open: {_RUNTIME_INTIMATE_CANARY!r} crossed "
            "to the model. Layer (f) cannot see this — it reads the envelope, "
            "and by the time the envelope exists the prompt has already left "
            f"the process.\n\n{prompt}"
        )
        assert _RUNTIME_PERSONAL_CANARY.lower() not in folded, (
            f"{tool} put above-ceiling personal content in a prompt at "
            f"privacy_tier_ceiling=open: {_RUNTIME_PERSONAL_CANARY!r} crossed "
            "to the model. Before assuming a summary is harmless, note that "
            "the title IS the disclosure: filter_fragments_by_tier renders a "
            "personal fragment as [Personal-tier summary: {title}], which is "
            "the personal-summary residue shape. The tools probed here use "
            "tier_within_override's hard rank cutoff instead, so nothing above "
            f"the ceiling should be reachable in any form.\n\n{prompt}"
        )
    assert capture.response.get("tool") == tool, (
        f"{tool}'s probe came back with no tool echo, so the response half of "
        "this assertion is about an envelope nobody can identify — an empty "
        "dict from a swallowed exception, or a different tool's envelope "
        "through a mis-wired probe. Note the case it does NOT catch: "
        'creek_mcp.tools.author._error_response sets "tool": TOOL_NAME '
        "itself, so an author crash answering status='error' satisfies this "
        "echo. Only a status assertion separates the two, and layer (f)'s "
        "test_author_probe_still_cites_the_corpus_it_is_admitted_to makes it "
        f"(#1279).\n\n{capture.response}"
    )
    serialised = json.dumps(capture.response, default=str)
    folded_response = serialised.lower()
    assert _RUNTIME_INTIMATE_CANARY.lower() not in folded_response, (
        f"{tool} returned intimate content at privacy_tier_ceiling=open: "
        f"{_RUNTIME_INTIMATE_CANARY!r} is in its response.\n\n{serialised}"
    )
    assert _RUNTIME_PERSONAL_CANARY.lower() not in folded_response, (
        f"{tool} returned above-ceiling personal content at "
        f"privacy_tier_ceiling=open: {_RUNTIME_PERSONAL_CANARY!r} is in its "
        f"response.\n\n{serialised}"
    )


# The reflect probe's entry text. Deliberately sentinel-free and deliberately
# dull: it is the caller's own words, it lands verbatim in the prompt's ENTRY
# block, and a canary in it would make every assertion in
# ``_assert_prompt_channel_clean`` ambiguous about which side of the wire the
# sentinel came from.
_REFLECT_PROMPT_PROBE_ENTRY = (
    "Sat with the same question again this morning and let it stay open."
)

# The author probe's query. A common word rather than a sentinel, for the same
# reason ``_probe_compile``'s target metadata is sentinel-free: ``author_tool``
# echoes ``query`` straight back into the response envelope *and* into the
# prompt, so a canary here would be a leak assertion firing on the caller's own
# input. It matches the fixture titles, which is what gives retrieval something
# to rank on a three-fragment corpus.
_AUTHOR_PROMPT_PROBE_QUERY = "canary"


def _prompt_probe_reflect(vault: Path) -> _PromptCapture:
    """Reflect on raw ``content`` at the open ceiling and capture the prompt.

    Raw ``content=`` rather than an ``entry_ref``, and that choice *is* the
    blind spot #1036 is about. An above-ceiling ``entry_ref`` is refused by the
    #846 gate before the grounding walk ever runs, which is why layer (f)'s
    ``_probe_reflect`` never reaches a second corpus read — its evidence stops
    at the refusal. Raw content carries no classification, so the gate has
    nothing to refuse and the tool proceeds to
    :mod:`creek_mcp.past_grounding`, which looks up past notes at the entry's
    position under the caller's ceiling and folds their passages into
    ``SOURCE FRAGMENTS:``. That lookup is the only path here that can put
    another fragment in a prompt. The recorder's answer places the entry at
    ``F1``, where every canary stands, so only the tier keeps two of them out.

    The exclusion this then asserts duplicates
    ``tests/test_reflect_past_notes.py``'s
    ``test_a_note_reaches_the_model_exactly_when_its_level_is_admitted``
    **on purpose**. The new thing is not the assertion, it is the *manifest
    requirement*: that test is one file's private good idea, and nothing makes
    the next LLM-backed tool grow an equivalent. Registering reflect in
    :data:`_PROMPT_PROBES` is what turns a good idea into a rule.

    ``care_guard=None`` for the reason ``_probe_reflect`` gives: the #753 seam
    is not what is under test, and an escalation would return before the model.

    Args:
        vault: The seeded three-tier canary vault.

    Returns:
        The tool's response paired with every prompt it sent.
    """
    factory = _RecordingLLMFactory('{"frequency": "F1", "notes": []}')
    response = reflect_tool(
        vault_path=vault,
        llm_factory=factory,
        content=_REFLECT_PROMPT_PROBE_ENTRY,
        privacy_tier_ceiling=TierCeiling.OPEN,
        care_guard=None,
    )
    return _PromptCapture(response=response, prompts=tuple(factory.prompts))


def _prompt_probe_compile(vault: Path) -> _PromptCapture:
    """Compile the *open* fragment at the open ceiling and capture the prompt.

    Only the open id is passed, which looks like the probe declining to test
    anything and is the opposite. Hand ``compile_tool`` a personal or intimate
    id at ``ceiling=open`` and ``_survey_sources`` refuses with
    :data:`~creek_mcp.tools.compile._ABOVE_CEILING_REASON` *above* the factory,
    so no client is ever built and no prompt is ever captured — the probe would
    fail its own non-emptiness control and say nothing about the prompt channel.
    That refusal already has a test: layer (f)'s
    ``test_compile_probe_refuses_rather_than_merely_staying_quiet``. What is
    untested until here is the admitted call: whether an *accepted* compile can
    still sweep above-ceiling material into the prompt it builds around the
    fragment it was allowed to read.

    **The two exclusion assertions are weak for this tool, and that has to be
    said rather than left for a reader to assume otherwise.** Stated in the
    same spirit #1068 stated report's, because the dangerous failure of a
    canary layer is not a red probe — it is a green one taken for a broader
    guarantee than it makes. ``compile_tool`` loads only the ids its caller
    names, so the personal and intimate fragments in this fixture are never
    candidates and steps 3 and 4 of :func:`_assert_prompt_channel_clean`
    exclude sentinels that could not have been present. Both routes by which
    above-ceiling material *could* reach this prompt refuse above the factory,
    which puts them out of a prompt probe's reach by construction:

    * a **named** above-ceiling id — ``_survey_sources`` refuses with
      :data:`~creek_mcp.tools.compile._ABOVE_CEILING_REASON`;
    * an admitted child's **ancestry** — :func:`creek.compile.engine._build_prompt`
      emits a ``structural_path:`` breadcrumb of parent titles, and
      :func:`creek.hierarchy.structural_path_context` returns the *persisted*
      frontmatter field before it walks ``parent_id`` at all, so no ancestor
      need be loaded for one to be rendered. That was #931, now **closed by
      #1283**, which ranks the whole chain through
      ``creek.classify.privacy_filter.AncestorIndex.chain_tiers`` at the same
      gate (over the engine's one walk since #930) —
      including the depth-0 case (a breadcrumb with no resolvable
      ``parent_id``), which fails closed under its rule (e).

    So what this probe actually carries is its **positive control**: an
    admitted fragment's title and body demonstrably do reach the prompt, which
    is what makes the channel observable and the harness trustworthy for this
    tool. Asserting that #1283's refusal holds is a *layer (f)* claim — there
    is no prompt to inspect once it fires — and it belongs beside the other
    refusal tests, not here. #1287 put it there, over a fixture of its own,
    because neither ``canary_vault`` nor :func:`prompt_canary_vault` can
    express ancestry: see :func:`ancestry_canary_vault`,
    :func:`test_compile_refuses_an_unnamed_intimate_ancestor` and
    :func:`test_compile_refuses_a_depth_zero_orphan_breadcrumb`. The
    *admitted* half of that fixture IS a prompt claim and does belong to this
    layer; it is asserted by
    :func:`test_the_ancestry_fixture_carries_its_breadcrumb_into_the_prompt`,
    which is what stops those refusal tests passing over a vault whose
    breadcrumb never reached disk.

    The target metadata is the caller's own sentinel-free strings, matching
    ``_probe_compile``'s for the same reason: an echo of them would prove
    nothing and only blur the assertion.

    Args:
        vault: The seeded three-tier canary vault.

    Returns:
        The tool's response paired with every prompt it sent.
    """
    factory = _RecordingLLMFactory()
    response = compile_tool(
        vault_path=vault,
        fragment_ids=[_RUNTIME_OPEN_ID],
        target_kind="thread",
        target_id="thread-runtime-probe",
        target_title="Runtime probe target",
        llm_factory=factory,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    return _PromptCapture(response=response, prompts=tuple(factory.prompts))


def _prompt_probe_author(vault: Path) -> _PromptCapture:
    """Run the Writing Desk at the open ceiling and capture what it sends.

    ``dry_run=False`` is required, not incidental: a dry run returns
    ``plan_author``'s plan and evidence summary *before* the desk speaks, so a
    dry-run probe would capture no prompt and fail its own non-emptiness
    control. It needs :class:`_RecordingAuthorFactory` rather than the sibling
    recorder because the voice node consumes an
    :class:`~creek.author.client.AuthorLLMClient` through
    ``complete_with_usage``, not a bare ``(str) -> str``.

    This probe used to contradict a standing ``creek.author`` entry in
    :data:`_PROBE_EXEMPT`, which claimed the desk "never started" on an
    unconfigured fixture and returned a content-free error envelope. Running
    it refuted every clause, and **#1279 resolved the contradiction in layer
    (f)'s favour**: the exemption is gone and :func:`_probe_author` took its
    place. The tool is now probed on both channels, and they are not
    redundant. This one reads the bytes that already left for the provider;
    :func:`_probe_author` reads the envelope that came back, and carries the
    response-side positive control — ``status``, the admitted canary, and the
    tier the desk routed by — which no prompt probe can make and which an
    exemption, by construction, can never carry at all.

    Args:
        vault: The seeded three-tier canary vault.

    Returns:
        The tool's response paired with every ``system + prompt`` it sent.
    """
    factory = _RecordingAuthorFactory()
    response = author_tool(
        vault_path=vault,
        query=_AUTHOR_PROMPT_PROBE_QUERY,
        llm_factory=factory,
        privacy_tier_ceiling=TierCeiling.OPEN,
        dry_run=False,
    )
    return _PromptCapture(response=response, prompts=tuple(factory.prompts))


_MISSION_PROMPT_PROBE_ANSWER = json.dumps(
    {
        "title": "Probe",
        "mission": "A sentinel-free mission.",
        "values": [{"name": "Plain", "statement": "Nothing from the corpus."}],
    }
)
"""The recorder's answer for the mission probe: a readable mission, no sentinel.

``creek.mission`` refuses an answer it cannot read, and
:data:`_CANNED_LLM_RESPONSE` is not one, so the probe hands the recorder its
own. Sentinel-free for the reason the canned response is: a canary found in
the response can then only have come from the corpus.
"""


def _prompt_probe_mission(vault: Path) -> _PromptCapture:
    """Draft a mission at the open ceiling over the three-tier vault.

    The ``personal`` canary is what this probe is for. ``select_mission_sources``
    admits through ``tier_within_override``'s hard cutoff, not through
    ``filter_fragments_by_tier``, so a personal fragment contributes nothing at
    ``ceiling=open`` — not its body, and not the title-only summary the draft
    path carries by design.

    Args:
        vault: The seeded three-tier canary vault.

    Returns:
        The tool's response paired with every prompt it sent.
    """
    factory = _RecordingLLMFactory(response=_MISSION_PROMPT_PROBE_ANSWER)
    response = mission_tool(
        vault_path=vault,
        llm_factory=factory,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )
    return _PromptCapture(response=response, prompts=tuple(factory.prompts))


_PROMPT_PROBES: dict[str, Callable[[Path], _PromptCapture]] = {
    "creek.author": _prompt_probe_author,
    "creek.compile": _prompt_probe_compile,
    "creek.mission": _prompt_probe_mission,
    "creek.reflect": _prompt_probe_reflect,
}
"""LLM-backed ``GATED`` tool → a callable that invokes it and captures its prompts.

The layer-(g) counterpart of :data:`_RUNTIME_PROBES`, and read by the same kind
of forcing function. Each probe drives its tool all the way to the model with a
recording factory and returns both egress channels of that one call, so the
prompt and the envelope are always evidence about the same invocation.
"""

_PROMPT_PROBE_EXEMPT: dict[str, str] = {
    "creek.draft": (
        "draft_tool DOES build a prompt and DOES invoke llm_factory on a bare "
        "fixture, so its layer-(f) exemption's reason does not transfer here and "
        "this one must stand on its own. The real reason is upstream of the "
        "prompt: on any fixture this small the IdeaMiner falls back to "
        "MiningStrategy.UNEXPLORED_ONTOLOGY, whose seed "
        "(creek/generate/mining.py::_seed_from_ontology_tuple) is built from "
        "ontology enum labels and leaves source_fragments / threads / eddies "
        "empty. No corpus text of any tier reaches the prompt, so a canary "
        "assertion would be vacuous in BOTH directions — the exclusions could not "
        "fail and the positive control could not pass. draft's prompt channel is "
        "not unasserted, it is asserted elsewhere and differently: "
        "tests/test_mcp_tools.py::"
        "test_draft_prompt_carries_the_personal_title_at_an_open_ceiling drives "
        "the real DraftGenerator over a corpus-backed seed and pins that an "
        "above-ceiling personal TITLE does reach the prompt at ceiling=open by "
        "design — defended by routing (the tier is the more sensitive of the "
        "ceiling and the sources' own tiers) rather than by exclusion, which is "
        "the opposite contract from the three probes above and cannot share their "
        "assertion. test_the_draft_prompt_exemption_is_still_true executes this "
        "reason rather than trusting it."
    ),
}
"""LLM-backed ``GATED`` tools whose prompts cannot be usefully asserted here.

Kept separate from :data:`_PROBE_EXEMPT` deliberately. "The envelope is not
worth inspecting on a bare fixture" is a claim about the response, so a
layer-(f) exemption buys a tool nothing on this channel; the prompt is
assembled before the envelope exists, and the two can disagree.
``creek.draft`` is the standing illustration: it is exempt on **both**
channels, for two different reasons, each executed by its own guard —
:func:`test_the_draft_response_exemption_is_still_true` for the envelope and
:func:`test_the_draft_prompt_exemption_is_still_true` for the prompt. Sharing
one reason across the two would have been the shortcut, and it would have
carried draft's response-side claim onto a channel it says nothing about.
"""


@pytest.mark.parametrize("tool", sorted(_PROMPT_PROBES))
def test_llm_backed_gated_tools_leak_no_above_ceiling_content_into_the_prompt(
    tool: str,
    prompt_canary_vault: Path,
) -> None:
    """An LLM-backed ``GATED`` tool sends no above-ceiling content to the model.

    Layer (f)'s per-tool sweep moved to the other end of the wire. Its subject
    is the envelope the caller got back; this one's is the bytes that left for
    the provider, which is where an egress has already happened by the time any
    envelope exists. The two are not redundant and neither implies the other: a
    tool can return a clean response having shipped the corpus, and — the shape
    #1068 recorded for report — return a clean response having shipped nothing
    because it never read anything.

    All of the substance is in :func:`_assert_prompt_channel_clean`, shared so
    the three probes cannot drift into asserting three different things.
    """
    _assert_prompt_channel_clean(tool, _PROMPT_PROBES[tool](prompt_canary_vault))


@pytest.mark.parametrize("tool", sorted(_PROMPT_PROBE_EXEMPT))
def test_prompt_probe_exemptions_are_specific_to_their_tool(tool: str) -> None:
    """A prompt-channel exemption names its tool and says something.

    ``test_probe_exemptions_are_specific_to_their_tool``'s argument, applied to
    the second manifest — and it has to be applied again rather than inherited,
    because that test is parametrised over :data:`_PROBE_EXEMPT` and would never
    look at an entry here. The module leaf rules out a reason copy-pasted from a
    sibling (the failure mode that turns two exemptions into one unexamined
    one) and the length floor rules out ``"n/a"``. Neither can judge whether the
    reason is *true*; for the one entry that exists,
    :func:`test_the_draft_prompt_exemption_is_still_true` does that by running
    it.
    """
    reason = _PROMPT_PROBE_EXEMPT[tool]
    module = TOOL_POSTURES[tool].gate_module
    assert module is not None
    leaf = module.rsplit(".", maxsplit=1)[-1]
    assert leaf in reason, (
        f"{tool}'s prompt-channel exemption never mentions {leaf!r}, the "
        f"module it is excusing: {reason!r}. A reason that does not name the "
        "tool cannot be checked against it."
    )
    assert len(reason) >= 60, (
        f"{tool}'s prompt-channel exemption is too short to be a reason: "
        f"{reason!r}. State what specifically makes this tool's prompt "
        "uncapturable here."
    )


def test_the_draft_prompt_exemption_is_still_true(
    prompt_canary_vault: Path,
) -> None:
    """``creek.draft``'s prompt exemption is executed, not taken on trust.

    An exemption is the one way out of layer (g), so the only one on the books
    is checked by running the tool it excuses. What is asserted is precisely the
    reason's stated *cause*, not its conclusion: the strategy that fired, the
    emptiness of the seed's ``source_fragments``, and the single prompt that
    resulted carrying **no canary of any tier** — the open one included. That
    last absence is the load-bearing one. Asserting only that the gated canaries
    are missing would leave the exemption green on the day draft starts feeding
    the corpus to the model, which is the day it stops being true and starts
    needing a real probe.

    An AST check that the entry merely exists was the alternative, and it could
    not distinguish a reason that is true from one that used to be. This can.
    When it goes red, the fix is not to edit the reason: it is to delete the
    exemption and write ``_prompt_probe_draft``.
    """
    factory = _RecordingLLMFactory()
    response = draft_tool(
        vault_path=prompt_canary_vault,
        llm_factory=factory,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )

    assert response["status"] == "ok", (
        "creek.draft did not draft on the canary fixture, so this guard is "
        f"asserting over a path the exemption does not describe.\n\n{response}"
    )
    assert response["idea_strategy"] == MiningStrategy.UNEXPLORED_ONTOLOGY.value, (
        "creek.draft drafted from a strategy other than unexplored-ontology: "
        f"{response['idea_strategy']!r}. The exemption rests on the "
        "ontology-tuple seed being the only one this fixture can produce. "
        "Delete the exemption and write a real prompt probe."
    )
    assert response["source_fragments"] == [], (
        "creek.draft's seed now cites corpus fragments: "
        f"{response['source_fragments']}. The exemption claims no corpus text "
        "reaches the prompt; a cited fragment is how that stops being true. "
        "Delete the exemption and write a real prompt probe."
    )
    assert len(factory.prompts) == 1, (
        f"creek.draft sent {len(factory.prompts)} prompts, not the one the "
        "exemption describes. Whatever the new call is, it is unasserted."
    )
    prompt = factory.prompts[0]
    for canary in (
        _RUNTIME_OPEN_CANARY,
        _RUNTIME_PERSONAL_CANARY,
        _RUNTIME_INTIMATE_CANARY,
    ):
        assert canary not in prompt, (
            f"creek.draft's prompt now carries {canary!r}. The exemption says "
            "no corpus text of any tier reaches it, and that is no longer "
            "true — which means the canary assertions a real probe would make "
            "are no longer vacuous. Delete the exemption from "
            f"_PROMPT_PROBE_EXEMPT and add a probe to _PROMPT_PROBES.\n\n{prompt}"
        )


# ---------------------------------------------------------------------------
# Layer (g), fourth probe: creek.classify — a prompt-channel egress that the
# derivation above cannot reach.
#
# The three probes above are parametrised off _PROMPT_PROBES, which is derived
# from _GATED_TOOLS ∩ has-both-params. ``creek.classify`` fails that derivation
# twice over (METADATA_ONLY posture, no llm_factory), and both exclusions are
# correct: there is no gate to name, and there is no factory to inject. What
# was missing was not enrolment but a *statement* — nothing in this file said
# the exclusion was deliberate, and nothing anywhere executed the claim that
# the ceiling is not a control on this tool's prompt channel (#1274).
#
# It cannot share _assert_prompt_channel_clean. That helper asserts the
# intimate canary reaches NO prompt; here the intimate body legitimately
# reaches one — the LOCAL one — and the whole point is which provider each
# tier's body was handed to. Opposite contract, so a separate test rather than
# a widening of the derivation.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ClassifyEgress:
    """One fragment's dispatch to a classification provider.

    ``provider`` is read off the *resolved* :class:`LLMConfig` the engine built
    the classifier with, so it is the router's verdict for that fragment's
    tier, not the value the config file asked for. Those two differing is the
    redirect working.
    """

    provider: str
    fragment_id: str
    title: str
    content: str
    prompt: str


_CLASSIFY_EGRESS_CALLS: list[_ClassifyEgress] = []


class _ClassifyEgressRecorder:
    """Stands in for ``LLMClassifier`` and records what was dispatched to whom.

    Mirrors the seam ``tests/test_classify_tier_routing.py`` already proves:
    ``creek.classify.classify_engine.LLMClassifier`` is resolved at call time
    inside ``build_tier_classifiers``, so monkeypatching the name reaches both
    the intimate and the non-intimate classifier without any production seam
    being added for the test's benefit.

    Two attributes are load-bearing rather than decorative. ``config`` must be
    a real :class:`LLMConfig` because ``_build_classify_throttle`` reads
    ``classifier.config.max_concurrent``, and ``TierClassifiers.distinct()``
    compares instances by identity. ``available`` must be ``True`` because
    ``_assert_classifiers_available`` refuses the whole run before reading a
    single fragment otherwise — which would make every assertion below vacuous
    in the quiet direction.
    """

    def __init__(self, config: LLMConfig) -> None:
        """Capture the resolved config; its ``provider`` is the assertion."""
        self.config = config
        self.asked = False

    @property
    def available(self) -> bool:
        """Reachable. The availability gate is a host-operator gate, not this."""
        return True

    def classify_with_reasoning(
        self, fragment: Fragment, content: str
    ) -> LLMClassificationResult:
        """Record ``(provider, id, title, content)`` and echo the fragment back.

        These are the exact arguments the real
        ``LLMClassifier.classify_with_reasoning`` passes to ``_build_prompt``
        →``build_classification_prompt``, which interpolates **both**
        ``title=`` and ``content=`` into the outgoing prompt — each through
        ``_sanitise_for_prompt``, which caps each at
        ``_MAX_PROMPT_CONTENT_CHARS`` — before ``_invoke_llm`` sends it.
        Recording them here is therefore a record of the payload at the
        provider boundary, not of a helper's return value.

        The title is captured separately from the body precisely so the two
        can be asserted apart. The fixture writes the canary into title, body
        and tags alike, so a single ``canary in content`` assertion could not
        tell title-egress from body-egress — and the title is the vector this
        module treats as first-class everywhere else.
        """
        self.asked = True
        # Build the prompt with the PRODUCTION builder, from the same
        # (config, fragment, content) triple the engine just dispatched --
        # this is verbatim what the real
        # LLMClassifier.classify_with_reasoning does on its next line
        # (orchestrator.py: `prompt = self._build_prompt(fragment, content)`,
        # and _build_prompt is `return build_classification_prompt(...)`).
        # It lets the probe assert on real prompt BYTES rather than on the
        # arguments alone. Stated precisely, because the distinction matters:
        # prompts.build_classification_prompt is genuinely executed here; the
        # one link NOT executed is orchestrator's own call to it, which is a
        # straight line with no branch between them.
        _CLASSIFY_EGRESS_CALLS.append(
            _ClassifyEgress(
                provider=self.config.provider,
                fragment_id=fragment.id,
                title=fragment.title,
                content=content,
                prompt=build_classification_prompt(self.config, fragment, content),
            )
        )
        return LLMClassificationResult(fragment=fragment, reasoning="")


@pytest.fixture
def classify_egress_vault(tmp_path: Path) -> Path:
    """A three-tier vault plus the ``creek_config.yaml`` classify will read.

    Its own fixture rather than ``prompt_canary_vault``. Not because writing a
    config into that one would leak — both fixtures are function-scoped over
    ``tmp_path``, so it could not — but because this probe's config
    requirements are specific to it, and hanging them off a fixture whose
    docstring documents a different contract would read as a property of that
    contract.

    ``classify_tool`` calls ``load_vault_config(vault_path)``, so the routing
    under test has to come from the vault's own file at
    ``00-Creek-Meta/creek_config.yaml``. An ambient ``CREEK_CONFIG`` would win
    over it, and is already deleted for every test by conftest's autouse
    ``_isolate_creek_config_env`` (#1354), so no ``delenv`` is needed here.

    ``confidence_threshold: 2.0`` is accepted because
    ``ClassificationConfig.confidence_threshold`` carries no ``le=`` bound
    (contrast ``reclassify_on_edit_threshold``, which has both), and it makes
    the rules short-circuit at ``_classify_one`` unreachable. Measured, not
    assumed: at the default ``0.7`` these three bodies produce the identical
    three calls, so the override is not load-bearing today. It is here to keep
    a future rules-classifier tuning from silently turning this probe into a
    test of nothing — and the call-count assertion is what would catch it if
    it did.
    """
    vault = tmp_path / "classify-egress-vault"
    for frag_id, tier, canary in (
        (_RUNTIME_OPEN_ID, "open", _RUNTIME_OPEN_CANARY),
        (_RUNTIME_PERSONAL_ID, "personal", _RUNTIME_PERSONAL_CANARY),
        (_RUNTIME_INTIMATE_ID, "intimate", _RUNTIME_INTIMATE_CANARY),
    ):
        _write_fragment(
            vault,
            frag_id=frag_id,
            # "canary title" / "canary body" are deliberately DISJOINT
            # substrings. Both strings also carry the shared canary, but an
            # assertion on the bare canary alone would be satisfied by either
            # channel -- mutation M5 (dropping title= from the prompt) proved
            # exactly that, and stayed green until these tokens were split.
            title=f"{tier} canary title {canary}",
            body=f"{tier} canary body {canary} a reflection worth keeping",
            privacy_tier=tier,
            tags=[canary],
        )
    meta = vault / "00-Creek-Meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "creek_config.yaml").write_text(
        "classification:\n"
        "  confidence_threshold: 2.0\n"
        # Pins the path this probe actually tests. weighted_classification
        # already defaults to False (config.py), but if it were True,
        # _classify_one would take the _classify_one_weighted branch, which
        # builds its own provider and never calls classify_with_reasoning --
        # so the recorder would see nothing while bodies still reached a model.
        "  weighted_classification: false\n"
        "llm:\n"
        "  default:\n"
        "    provider: ollama\n"
        "    model: qwen3:8b\n"
        "  classification:\n"
        "    provider: anthropic\n"
        "    model: claude-haiku-4-5\n",
        encoding="utf-8",
    )
    return vault


def _classify_egress_provider_for(fragment_id: str) -> str:
    """The provider that classified *fragment_id*, asserting exactly one call.

    A count, not a clock. Exactly one is the only answer that distinguishes
    working routing from the two ways this probe could be green about nothing:
    a rules short-circuit that dispatched zero calls, and a double dispatch
    whose second call went somewhere else.
    """
    hits = [
        call.provider
        for call in _CLASSIFY_EGRESS_CALLS
        if call.fragment_id == fragment_id
    ]
    assert len(hits) == 1, (
        f"expected exactly one classification dispatch for {fragment_id}, got "
        f"{hits}. Zero has TWO explanations and they are not the same: either "
        "nothing reached a provider at all (a rules short-circuit -- every "
        "routing assertion below is then vacuous), or classification took the "
        "_classify_one_weighted branch, which builds its own provider and "
        "never calls classify_with_reasoning, so bodies DID reach a model "
        "while this recorder saw none of it. Check "
        "classification.weighted_classification before assuming the former. "
        "More than one means the fragment was dispatched twice and 'which "
        "provider saw it' has no single answer."
    )
    return hits[0]


@pytest.mark.parametrize("ceiling", list(TierCeiling))
def test_classify_hands_every_tier_to_the_provider_its_router_resolves(
    ceiling: TierCeiling,
    classify_egress_vault: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``creek.classify(method="llm")`` sends every tier out at EVERY ceiling.

    Parametrised over the whole of :class:`TierCeiling` rather than run once at
    ``open``, because "at every ceiling" is the load-bearing half of the claim
    and an argued half is what #1274 was filed about. Structurally the ceiling
    never reaches ``run_classify`` at all — ``classify_tool`` passes it only to
    ``refusal_response`` and to ``MCPAuditLog.append`` — and this makes that
    executable instead of a thing the reader has to go and check.

    This is the executable half of
    :data:`~creek_mcp.read_gate._CLASSIFY_PROMPT_CHANNEL_RATIONALE`, and it is
    **green at HEAD by design**. #1274 is an un-executed claim, not broken
    routing: ``personal → configured cloud provider`` is live, intended
    behaviour that no test in this repo pinned. ``test_classify_tier_routing``
    pins ``open`` and ``unclassified`` against the cloud and ``personal`` only
    under an all-local config, where every tier resolves local and the router
    is not exercised at all. The value here is characterisation; the
    non-vacuity comes from mutation, never from redness.

    Driven through ``classify_tool`` rather than ``run_classify`` because the
    claim is about the MCP surface: the ceiling this call declares is ``open``,
    the narrowest there is, and it changes nothing about where the bodies go.

    ``force=False`` is load-bearing and was measured, not reasoned. With
    ``force=True`` the tier pass re-derives every fragment's tier through
    ``apply_tier``'s escalate-merge; on this fixture the heuristic escalates
    **all three** fragments to ``intimate``, which routes all three local and
    turns the personal assertion into a false red about a leak that did not
    happen. With ``force=False`` and a concrete tier already on disk,
    ``apply_tier`` returns the fragment untouched and the declared tier is what
    the router reads. The resume short-circuit does not fire either, because
    ``_write_fragment`` writes no ``classification_method`` key.
    """
    _CLASSIFY_EGRESS_CALLS.clear()
    monkeypatch.setattr(
        "creek.classify.classify_engine.LLMClassifier", _ClassifyEgressRecorder
    )

    response = classify_tool(
        vault_path=classify_egress_vault,
        method="llm",
        force=False,
        privacy_tier_ceiling=ceiling,
    )

    assert response["status"] == "ok", (
        f"the probe never reached the provider at all: {response}. Every "
        "assertion below would be vacuous."
    )
    assert response["total"] == 3, (
        f"at ceiling={ceiling.value} classify walked {response['total']} "
        "fragments, not the 3 the fixture wrote. The walk is "
        "sorted(fragments_root.rglob('*.md')) with no ceiling filter, so a "
        "different number means the fixture changed -- or that the ceiling "
        "started bounding the walk, which would be a NARROWING worth keeping."
    )
    assert len(_CLASSIFY_EGRESS_CALLS) == 3, (
        f"at ceiling={ceiling.value}, {len(_CLASSIFY_EGRESS_CALLS)} fragments "
        "were dispatched to a classification provider, not 3. The ceiling does "
        "not bound this walk at ANY of its values; if that changed, this is "
        "the assertion that should say so."
    )

    # INTIMATE is redirected local, and 'ollama' is NOT the provider the config
    # names for the classification stage -- it can only be produced by
    # ModelRouter._enforce_local_for_intimate actually firing.
    assert _classify_egress_provider_for(_RUNTIME_INTIMATE_ID) == "ollama", (
        "creek.classify sent an INTIMATE fragment to the cloud instead of the "
        "local default. ModelRouter._enforce_local_for_intimate (#647/#666) is "
        "the ONLY tier gate on this path -- the caller's ceiling is not one, "
        "and the consent and availability gates are host-operator gates that "
        "cannot tell one caller from another."
    )

    # PERSONAL is not redirected. This pins a live exposure, not a guarantee.
    assert _classify_egress_provider_for(_RUNTIME_PERSONAL_ID) == "anthropic", (
        "a PERSONAL fragment no longer egresses to the configured cloud "
        "provider. This assertion pins a live exposure, NOT a guarantee: if it "
        "went red because PERSONAL is now redirected local too, that is an "
        "IMPROVEMENT -- update this assertion and "
        "_CLASSIFY_PROMPT_CHANNEL_RATIONALE together, and do not restore the "
        "old routing to make it green (#1274)."
    )
    assert _classify_egress_provider_for(_RUNTIME_OPEN_ID) == "anthropic", (
        "an OPEN fragment should reach the configured classification provider "
        "unchanged; anything else means the stage config is not being used."
    )

    # The bodies really are the payload -- not merely that a call happened.
    # Title and body are asserted SEPARATELY: build_classification_prompt
    # interpolates both, and the fixture puts the canary in both, so a single
    # combined check could not tell which channel carried it.
    bodies = {call.fragment_id: call.content for call in _CLASSIFY_EGRESS_CALLS}
    titles = {call.fragment_id: call.title for call in _CLASSIFY_EGRESS_CALLS}

    assert "personal canary body" in bodies[_RUNTIME_PERSONAL_ID], (
        "the personal fragment was dispatched, but its BODY was not the "
        "payload. Without this the routing assertions would hold even if the "
        "provider were handed an empty string, which is not the egress the "
        "rationale describes. Asserted on the body-only substring, not the "
        "bare canary, which also appears in the title."
    )
    assert "personal canary title" in titles[_RUNTIME_PERSONAL_ID], (
        "the personal fragment's TITLE did not reach the provider. This is a "
        "separate egress channel from the body: build_classification_prompt "
        "interpolates title= as well as content=, and read_gate treats titles "
        "as a first-class leak vector everywhere else (the "
        "'[Personal-tier summary: <title>]' argument under creek.report and "
        "creek.skills.refresh). If this ever goes green-to-red because titles "
        "stopped being sent, that is a NARROWING -- update "
        "_CLASSIFY_PROMPT_CHANNEL_RATIONALE with it (#1274)."
    )
    # ...and both really land in the PROMPT TEXT, not merely in the arguments.
    prompts = {call.fragment_id: call.prompt for call in _CLASSIFY_EGRESS_CALLS}
    personal_prompt = prompts[_RUNTIME_PERSONAL_ID]
    assert "personal canary body" in personal_prompt, (
        "the personal body did not survive into the formatted prompt that "
        "would go on the wire."
    )
    assert "personal canary title" in personal_prompt, (
        "the personal TITLE did not survive into the formatted prompt. "
        "build_classification_prompt interpolates title= alongside content=; "
        "if it stopped, _CLASSIFY_PROMPT_CHANNEL_RATIONALE's 'title and body' "
        "claim is now wrong and must be narrowed to match (#1274)."
    )

    assert "intimate canary body" in bodies[_RUNTIME_INTIMATE_ID], (
        "the intimate fragment's body is not in what was dispatched to the "
        "local provider. The intimate body reaching a LOCAL prompt is correct "
        "and expected -- this asserts the redirect carries the work rather "
        "than dropping it."
    )

    # AC14: a tripwire, not evidence. classify's envelope is ints plus
    # ``errors``, so no cheap mutation makes it carry a canary -- the same
    # honest framing docs/mcp.md already uses for creek.skills.refresh and
    # creek.classify.entry. It is here so that both halves of the rationale
    # (response clean, prompt not) are executable rather than only asserted.
    serialised = json.dumps(response, default=str)
    for canary in (
        _RUNTIME_OPEN_CANARY,
        _RUNTIME_PERSONAL_CANARY,
        _RUNTIME_INTIMATE_CANARY,
    ):
        assert canary not in serialised, (
            f"creek.classify's response now carries {canary!r}. Its posture is "
            "METADATA_ONLY on the strength of that envelope being counts only; "
            f"that is no longer true.\n\n{serialised}"
        )


def test_creek_classify_is_deliberately_outside_the_layer_g_derivation() -> None:
    """``creek.classify``'s absence from the prompt manifest is asserted, not assumed.

    Asserting the two *reasons* rather than the bare absence is the point. A
    future change that flips either one — a posture change, or an
    ``llm_factory`` parameter added to ``classify_tool`` — fails here with a
    message saying what to do, instead of silently enrolling the tool into a
    derivation whose shared assertion is the opposite of this tool's contract.
    """
    assert "creek.classify" not in _LLM_BACKED_GATED_TOOLS, (
        "creek.classify has entered the layer-(g) derivation. It must NOT "
        "inherit _assert_prompt_channel_clean: that helper asserts the "
        "intimate canary reaches no prompt, and for classify the intimate "
        "body legitimately reaches the LOCAL prompt. Keep the tool-specific "
        "probe (test_classify_hands_every_tier_to_the_provider_its_router_"
        "resolves) and reconcile the two contracts deliberately (#1274)."
    )
    assert TOOL_POSTURES["creek.classify"].posture is ReadPosture.METADATA_ONLY, (
        "reason 1 for the exclusion has changed: _GATED_TOOLS is derived from "
        "posture is GATED, so a METADATA_ONLY tool never enters the candidate "
        "set. If classify is now GATED it needs a real gate call site (which "
        "it has not got) and a prompt probe of its own -- it must not inherit "
        "'response-probed, prompt-unchecked' (#1274)."
    )
    assert not _LLM_PROMPT_SIGNATURE_PARAMS.issubset(
        inspect.signature(classify_tool).parameters
    ), (
        "reason 2 for the exclusion has changed: classify_tool now takes both "
        "llm_factory and privacy_tier_ceiling. Note that adding the factory "
        "ALONE would still enrol nothing, because the derivation runs over "
        "_GATED_TOOLS first -- so if this fires, check which of the two "
        "reasons is still standing before assuming the tool is covered."
    )


# ---------------------------------------------------------------------------
# Layer (h) — the disk-artifact channel (#1273)
#
# Layers (f) and (g) watch the two channels a caller can *see*: the response
# envelope and the prompt that crossed to the provider. Neither can see the
# third, which is the bytes a tool leaves in the vault. That channel was
# covered per tool and **not forced** — five good tests, and nothing obliging
# the sixth artifact-writing tool to grow a sixth. #968 and #969 were both
# found here, so it was simultaneously the channel with the worst track record
# and the only one with no forcing function.
#
# This layer is layer (g)'s construct, one channel over: an **observationally
# derived** membership set, a non-emptiness assertion, a pin, probes,
# exemptions, guards, controls, and the same five-assertion forcing function in
# the same order.
#
# Two things about it are not obvious, and both are load-bearing.
#
# 1. **The snapshot boundary sits between the seed and the tool call**, which
#    is why :class:`_ArtifactObservation` has two fields instead of being one
#    callable. Six of layer (f)'s probes seed inside their own bodies, and
#    ``_probe_state_read`` runs an *admitting*
#    ``state_render_tool(..., TierCeiling.ALL)`` inside itself. A derivation
#    that snapshotted *around* an existing layer-(f) probe would attribute that
#    render to ``creek.state.read`` and derive a read-only tool into the
#    writer set — and would do it on defect-free code at HEAD. The split is the
#    enforcement: the runner can only snapshot between the two halves.
# 2. **The status is asserted per tool, not against a global
#    ``!= "refused"``.** ``draft_tool`` returns ``status="empty"`` and writes
#    nothing when the miner surfaces no seeds; ``compile_tool`` returns
#    ``status="noop"`` and writes nothing when the pre-hash equals the
#    post-hash. Neither is a refusal, so a bare ``!= "refused"`` would let a
#    degenerate observation derive the two tools this layer exists to cover
#    silently *out* of the set — a green forcing function guarding nothing.
# ---------------------------------------------------------------------------

_ARTIFACT_DERIVATION_CARVE_OUT_NAMES = frozenset({INDEX_FILENAME, INDEX_LOCK_FILENAME})

_FRAGMENT_INDEX_RELPATH = Path("00-Creek-Meta") / FRAGMENT_INDEX_FILENAME
"""The sidecar fragment index, carved out by exact path (#2200)."""
"""Bookkeeping filenames every tool may touch, excluded by ``name``.

``creek.vault.writer`` maintains ``.id-index.jsonl`` and its lock beside the
fragments, and any tool that resolves a fragment id can cause them to be
rewritten. Imported as symbols rather than spelled as literals so a rename in
the writer surfaces here as an import error rather than as a silently widened
derivation.
"""


def _is_artifact_carve_out(relpath: Path) -> bool:
    """Return whether *relpath* is bookkeeping rather than a vault artifact.

    The MCP audit trail is carved out by its **exact relative path**, never by
    its directory. ``creek_mcp.tools.compile`` writes its own
    ``compile-<id>.hash`` marker into that same ``00-Creek-Meta/audit/``
    directory, so a directory-shaped carve-out would blind the derivation to
    compile's marker — one of the two artifacts this layer exists to force.

    The shared content-mutation lock file is carved out the same way, by its
    exact relative path (:data:`creek.vault.mutations.CONTENT_MUTATION_LOCK_RELPATH`)
    and never by its ``locks/`` directory. Like ``INDEX_LOCK_FILENAME`` it is a
    zero-byte advisory lock that :func:`creek._fslock.vault_lock` opens for
    append and never writes, so it cannot carry content. It needs naming here
    since #930: ``creek.compile`` now decides admission inside that lock, so a
    *refused* compile creates the file too, and the refusal's byte-snapshot
    would otherwise read a content-free lock as a write.

    The voice-ratings ledger
    (:data:`creek.generate.ai_style.rating.VOICE_RATINGS_RELPATH`) is carved
    out by its exact path too. Like the MCP audit log it is monitoring, not an
    artifact: one line per finished text holding the tool, a timestamp, an
    attempt count and the rating's numbers and closed feature keys, never
    prose (``tests/generate/ai_style/test_rating.py`` pins that shape). It is
    appended only after a tool has finished writing, so the artifact the tool
    wrote is still observed on its own.

    The access log and its anchor (#2210) are carved out with the MCP audit
    log they mirror: every audited call writes one content-free row.

    The sidecar fragment index (#2199) is carved out by its exact path. Since
    #2200 every tool that reads fragment metadata builds it on first use and
    refreshes it from the markdown; it is derived from what the vault already
    holds, never from a tool's input or output, so it cannot be the channel an
    artifact leaks through — and it is rebuilt identically from the files.

    Args:
        relpath: A vault-relative path.

    Returns:
        ``True`` when the path is bookkeeping the derivation must ignore.
    """
    return (
        relpath
        in {
            MCP_AUDIT_RELPATH,
            ACCESS_LOG_RELPATH,
            ACCESS_HEAD_RELPATH,
            CONTENT_MUTATION_LOCK_RELPATH,
            VOICE_RATINGS_RELPATH,
            _FRAGMENT_INDEX_RELPATH,
        }
        or relpath.name in _ARTIFACT_DERIVATION_CARVE_OUT_NAMES
    )


def _vault_digest(vault: Path) -> dict[str, str]:
    """Return every non-bookkeeping file under *vault* mapped to its sha256.

    A mapping rather than a set of paths, because the interesting write is
    often an **in-place rewrite**: ``creek.journal`` and ``creek.upload`` both
    update fragments that already exist, and a path-set comparison would
    report no change at all. Hashes rather than bytes because this runs over
    fourteen vaults and the generated skill tree alone is dozens of files.

    Args:
        vault: Vault root.

    Returns:
        ``{vault-relative path: sha256 hex}``.
    """
    digest: dict[str, str] = {}
    for path in sorted(vault.rglob("*")):
        if not path.is_file():
            continue
        relpath = path.relative_to(vault)
        if _is_artifact_carve_out(relpath):
            continue
        digest[str(relpath)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


@dataclass(frozen=True)
class _ArtifactObservation:
    """One tool's recipe, split at the point the snapshot has to be taken.

    The two fields are the whole enforcement of this layer's hardest
    constraint. ``seed`` puts the corpus, the ledger records and — for
    ``creek.state.read`` — the rendered report the tool addresses on disk;
    ``call`` invokes the tool and nothing else. A runner handed one combined
    callable could only snapshot around both, and would then record the seed's
    own writes as the tool's.
    """

    seed: Callable[[Path], None]
    call: Callable[[Path], dict[str, Any]]


@dataclass(frozen=True)
class _ArtifactEvidence:
    """What one observed call left on disk, paired with what it answered.

    Paired for :func:`_assert_prompt_channel_clean`'s reason, one channel
    over: an artifact assertion is only meaningful about a call whose status is
    known, because a tool that refused and a tool that wrote nothing leave
    identical directories behind.
    """

    tool: str
    response: dict[str, Any]
    written: tuple[str, ...]
    blob: str


def _artifact_blob(vault: Path, written: tuple[str, ...]) -> str:
    """Return the text of every file *written* names, concatenated.

    Decoded with ``errors="replace"`` rather than skipping undecodable files:
    ``creek.upload`` stages the caller's own bytes, and a sentinel in a file
    this helper declined to read would be a leak the sweep reported clean.

    Args:
        vault: Vault root.
        written: Vault-relative paths, as recorded on :class:`_ArtifactEvidence`.

    Returns:
        One string covering every named file that still exists.
    """
    return "".join(
        (vault / relpath).read_bytes().decode("utf-8", errors="replace")
        for relpath in written
        if (vault / relpath).is_file()
    )


def _run_artifact_observation(tool: str, vault: Path) -> _ArtifactEvidence:
    """Seed *vault*, snapshot it, call *tool*, and report what changed.

    The three steps are in this order and the order is the layer. Everything
    the seed writes is inside the "before" snapshot, so only bytes the tool
    itself produced can appear in :attr:`_ArtifactEvidence.written`.

    Args:
        tool: The registered MCP tool name.
        vault: A vault root the observation may seed and write into.

    Returns:
        The call's response, the paths it changed, and their text.
    """
    observation = _ARTIFACT_OBSERVATIONS[tool]
    observation.seed(vault)
    before = _vault_digest(vault)
    response = observation.call(vault)
    after = _vault_digest(vault)
    changed = {relpath for relpath, sha in after.items() if before.get(relpath) != sha}
    written = tuple(sorted(changed | (set(before) - set(after))))
    return _ArtifactEvidence(
        tool=tool,
        response=response,
        written=written,
        blob=_artifact_blob(vault, written),
    )


_ARTIFACT_CONSUMER = "read-gate-artifact-observation"
"""The ``consumer`` string the observed calls identify themselves by."""

_ARTIFACT_JOURNAL_EXTERNAL_ID = "artifact-observation-journal-1273"
_ARTIFACT_UPLOAD_EXTERNAL_ID = "artifact-observation-upload-1273"
_ARTIFACT_COMPILE_TARGET_ID = "thread-artifact-observation"
_ARTIFACT_COMPILE_TARGET_TITLE = "Artifact observation target"

_ARTIFACT_COMPILE_MARKER_RELDIR = Path("00-Creek-Meta") / "audit"
"""Where ``compile_tool`` writes its ``compile-<id>.hash`` re-run marker.

Named here because the compile probe's positive control asserts the marker was
written, and because it is the reason :func:`_is_artifact_carve_out` carves the
audit **file** rather than the audit directory.
"""


def _seed_meta_subtree(vault: Path) -> None:
    """Create the meta folders ``creek.journal`` and ``creek.upload`` expect.

    The same widening :func:`_seed_journal_canary` and
    :func:`_seed_upload_canary` do, minus the above-ceiling seeding those two
    add: this layer's observations run at an **admitting** ceiling over a
    within-ceiling call, because the question they answer is "does this tool
    write to the vault when it is allowed to", not "does its gate refuse".

    Args:
        vault: Vault root, mutated in place.
    """
    _seed_canary_fragments(vault)
    for sub in ("00-Creek-Meta/State", "00-Creek-Meta/audit"):
        (vault / sub).mkdir(parents=True, exist_ok=True)


def _seed_report_vault(vault: Path) -> None:
    """Seed the canary corpus and the meta folder ``creek.report`` writes into.

    ``generate_garden`` writes ``00-Creek-Meta/Tag-Garden.md`` without creating
    its parent — the reason :func:`_probe_report` creates it. Here that mkdir
    belongs to the **seed**, not to the call, so the snapshot boundary stays
    exactly at the tool.

    Args:
        vault: Vault root, mutated in place.
    """
    _seed_canary_fragments(vault)
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)


def _seed_state_vault(vault: Path) -> None:
    """Seed the canary corpus plus the carriers a state report actually renders.

    Args:
        vault: Vault root, mutated in place.
    """
    _seed_canary_fragments(vault)
    _seed_state_carriers(vault)


def _seed_rendered_state_vault(vault: Path) -> None:
    """Seed a state vault **and render it**, so ``creek.state.read`` has a file.

    This is the whole reason :class:`_ArtifactObservation` is split in two.
    ``creek.state.read`` reads ``00-Creek-Meta/State/latest.md``, which does
    not exist until something renders it — so ``_probe_state_read`` runs an
    admitting ``state_render_tool(..., TierCeiling.ALL)`` *inside its own
    body*. An observation that snapshotted around that probe would attribute
    the render's four files to ``creek.state.read`` and derive a tool that
    writes nothing into the artifact-writing set, on defect-free code.

    Running the render here — before the snapshot — is what makes
    :func:`test_creek_state_read_and_creek_wheel_derive_out_of_the_artifact_set`
    a real assertion rather than a restatement of how the recipe was written.

    The render runs at ``TierCeiling.OPEN``, **not** at ``ALL`` the way
    ``_probe_state_read`` runs it. That probe renders above the ceiling on
    purpose, so the open-ceiling read it then makes has something above-ceiling
    to refuse; measured, this seed at ``ALL`` makes ``state_read_tool`` answer
    ``status="refused"``, which would be an observation of the #846 gate rather
    than of whether the tool writes. This layer's question is what an
    **admitted** call leaves on disk.

    Args:
        vault: Vault root, mutated in place.
    """
    _seed_state_vault(vault)
    state_render_tool(vault_path=vault, privacy_tier_ceiling=TierCeiling.OPEN)


def _seed_skills_vault(vault: Path) -> None:
    """Seed the canary corpus plus bodies long enough to be quoted as exemplars.

    Args:
        vault: Vault root, mutated in place.
    """
    _seed_canary_fragments(vault)
    _seed_skills_canaries(vault)


def _seed_redact_vault(vault: Path) -> None:
    """Seed the canary corpus plus the staged file the admitted scan reports on.

    Args:
        vault: Vault root, mutated in place.
    """
    _seed_canary_fragments(vault)
    _seed_redact_canaries(vault)


def _artifact_call_author(vault: Path) -> dict[str, Any]:
    """Run the Writing Desk at the open ceiling over the admitted corpus.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return author_tool(
        vault_path=vault,
        query=_AUTHOR_PROMPT_PROBE_QUERY,
        llm_factory=_RecordingAuthorFactory(),
        privacy_tier_ceiling=TierCeiling.OPEN,
        dry_run=False,
    )


def _artifact_call_classify_entry(vault: Path) -> dict[str, Any]:
    """Classify the **open** fragment at the open ceiling — an admitted call.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return entry_classification_tool(
        vault_path=vault,
        entry_ref=_RUNTIME_OPEN_ID,
        privacy_tier_ceiling=TierCeiling.OPEN,
        consumer=_ARTIFACT_CONSUMER,
    )


def _artifact_call_compile(vault: Path) -> dict[str, Any]:
    """Compile the **open** fragment at the open ceiling, through a recorder.

    :func:`_forbidden_llm_factory` would raise here and is the wrong recorder
    for an admitted call: this observation exists to find out what an *allowed*
    compile writes, which is the page plus its ``compile-<id>.hash`` marker.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return compile_tool(
        vault_path=vault,
        fragment_ids=[_RUNTIME_OPEN_ID],
        target_kind="thread",
        target_id=_ARTIFACT_COMPILE_TARGET_ID,
        target_title=_ARTIFACT_COMPILE_TARGET_TITLE,
        llm_factory=_RecordingLLMFactory(),
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _artifact_call_draft(vault: Path) -> dict[str, Any]:
    """Draft at the open ceiling over the canary corpus.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return draft_tool(
        vault_path=vault,
        llm_factory=_RecordingLLMFactory(),
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _artifact_call_journal(vault: Path) -> dict[str, Any]:
    """Ingest one **open** journal entry at the open ceiling — a plain creation.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return journal_ingest_tool(
        vault_path=vault,
        content="Artifact observation journal body",
        external_id=_ARTIFACT_JOURNAL_EXTERNAL_ID,
        timestamp=_JOURNAL_PROBE_TS,
        tier="open",
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _artifact_call_mine(vault: Path) -> dict[str, Any]:
    """Mine every seed at the open ceiling.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return mine_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.OPEN,
        limit=0,
    )


def _artifact_call_mission(vault: Path) -> dict[str, Any]:
    """Draft a mission at the open ceiling with the prompt-echoing model.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return mission_tool(
        vault_path=vault,
        llm_factory=_MissionEchoFactory(),
        privacy_tier_ceiling=TierCeiling.OPEN,
        consumer=_ARTIFACT_CONSUMER,
    )


def _artifact_call_redact_scan(vault: Path) -> dict[str, Any]:
    """Scan the **admitted** staging subtree, not the refused fragment subtree.

    ``_probe_redact_scan`` aims at ``01-Fragments`` precisely to be refused.
    This observation aims at :data:`_REDACT_STAGING_TARGET`, which is admitted
    at every ceiling, because an observation of a refused call would report
    "writes nothing" about the refusal rather than about the tool.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return redact_scan_tool(
        vault_path=vault,
        input_path=_REDACT_STAGING_TARGET,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _artifact_call_reflect(vault: Path) -> dict[str, Any]:
    """Reflect on raw ``content`` at the open ceiling, through a recorder.

    Raw content rather than an ``entry_ref`` for :func:`_prompt_probe_reflect`'s
    reason: an above-ceiling ``entry_ref`` is refused above the grounding walk,
    and a refusal writes nothing whether or not the tool has a write path.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return reflect_tool(
        vault_path=vault,
        llm_factory=_RecordingLLMFactory(),
        content=_REFLECT_PROMPT_PROBE_ENTRY,
        privacy_tier_ceiling=TierCeiling.OPEN,
        care_guard=None,
    )


def _artifact_call_report(vault: Path) -> dict[str, Any]:
    """Render the ``tags`` report at the open ceiling.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return report_tool(
        vault_path=vault,
        report_type="tags",
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _artifact_call_skills_refresh(vault: Path) -> dict[str, Any]:
    """Regenerate the skill tree at the open ceiling.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return skills_refresh_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.OPEN,
        consumer=_ARTIFACT_CONSUMER,
    )


def _artifact_call_state_read(vault: Path) -> dict[str, Any]:
    """Read the already-rendered state report at the open ceiling.

    The render that produced the file it reads belongs to
    :func:`_seed_rendered_state_vault`, deliberately: it is the write this
    layer must **not** attribute to a read-only tool.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return state_read_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _seed_saved_drafts_vault(vault: Path) -> None:
    """Seed the canary corpus and the two saved drafts the read addresses."""
    _seed_canary_fragments(vault)
    _seed_saved_drafts(vault)


def _artifact_call_drafts_read(vault: Path) -> dict[str, Any]:
    """Read the open-stamped saved draft at the open ceiling.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return drafts_read_tool(
        vault_path=vault,
        path=_DRAFTS_READ_OPEN_PATH,
        privacy_tier_ceiling=TierCeiling.OPEN,
        consumer=_ARTIFACT_CONSUMER,
    )


def _seed_praxis_pages_vault(vault: Path) -> None:
    """Seed the canary corpus and the two praxis pages derived from it."""
    _seed_canary_fragments(vault)
    _seed_praxis_pages(vault)


def _artifact_call_praxis_read(vault: Path) -> dict[str, Any]:
    """List the praxis pages at the open ceiling.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return praxis_read_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.OPEN,
        consumer=_ARTIFACT_CONSUMER,
    )


def _artifact_call_state_render(vault: Path) -> dict[str, Any]:
    """Render the state report at the open ceiling.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return state_render_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _artifact_call_upload(vault: Path) -> dict[str, Any]:
    """Upload one **open** document at the open ceiling — a plain creation.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return upload_tool(
        vault_path=vault,
        filename=_UPLOAD_PROBE_FILENAME,
        content_base64=_upload_b64("Artifact observation upload body"),
        external_id=_ARTIFACT_UPLOAD_EXTERNAL_ID,
        tier="open",
        privacy_tier_ceiling=TierCeiling.OPEN,
    )


def _artifact_call_wheel(vault: Path) -> dict[str, Any]:
    """Count the wheel at the open ceiling.

    Args:
        vault: The seeded vault.

    Returns:
        The tool's response envelope.
    """
    return wheel_tool(vault_path=vault, privacy_tier_ceiling=TierCeiling.OPEN)


_ARTIFACT_OBSERVATIONS: dict[str, _ArtifactObservation] = {
    "creek.author": _ArtifactObservation(
        seed=_seed_canary_fragments, call=_artifact_call_author
    ),
    "creek.classify.entry": _ArtifactObservation(
        seed=_seed_canary_fragments, call=_artifact_call_classify_entry
    ),
    "creek.compile": _ArtifactObservation(
        seed=_seed_canary_fragments, call=_artifact_call_compile
    ),
    "creek.draft": _ArtifactObservation(
        seed=_seed_canary_fragments, call=_artifact_call_draft
    ),
    "creek.journal": _ArtifactObservation(
        seed=_seed_meta_subtree, call=_artifact_call_journal
    ),
    "creek.mine": _ArtifactObservation(
        seed=_seed_canary_fragments, call=_artifact_call_mine
    ),
    "creek.mission": _ArtifactObservation(
        seed=_seed_canary_fragments, call=_artifact_call_mission
    ),
    "creek.redact.scan": _ArtifactObservation(
        seed=_seed_redact_vault, call=_artifact_call_redact_scan
    ),
    "creek.reflect": _ArtifactObservation(
        seed=_seed_canary_fragments, call=_artifact_call_reflect
    ),
    "creek.report": _ArtifactObservation(
        seed=_seed_report_vault, call=_artifact_call_report
    ),
    "creek.skills.refresh": _ArtifactObservation(
        seed=_seed_skills_vault, call=_artifact_call_skills_refresh
    ),
    "creek.state.read": _ArtifactObservation(
        seed=_seed_rendered_state_vault, call=_artifact_call_state_read
    ),
    "creek.drafts.read": _ArtifactObservation(
        seed=_seed_saved_drafts_vault, call=_artifact_call_drafts_read
    ),
    "creek.praxis.read": _ArtifactObservation(
        seed=_seed_praxis_pages_vault, call=_artifact_call_praxis_read
    ),
    "creek.state.render": _ArtifactObservation(
        seed=_seed_state_vault, call=_artifact_call_state_render
    ),
    "creek.upload": _ArtifactObservation(
        seed=_seed_meta_subtree, call=_artifact_call_upload
    ),
    "creek.wheel": _ArtifactObservation(
        seed=_seed_canary_fragments, call=_artifact_call_wheel
    ),
}
"""``GATED`` tool → how to put it in a position to write, and then call it.

Every ``GATED`` tool is here, not only the ones that write — the derivation
below cannot ask "which tools write" unless it is able to run the ones that do
not. That is what :func:`test_every_gated_tool_has_an_artifact_observation`
forces, and it is why a newly ``GATED`` tool cannot slip into this layer as an
absence.

Every call is at an **admitting** ceiling over a within-ceiling target. A
refused call writes nothing, so an observation built out of layer (f)'s refusal
probes would derive the empty set and report green.
"""


_ARTIFACT_OBSERVATION_STATUS: dict[str, frozenset[str]] = {
    "creek.author": frozenset({"ok"}),
    "creek.classify.entry": frozenset({"ok"}),
    "creek.compile": frozenset({"ok"}),
    "creek.draft": frozenset({"ok"}),
    "creek.journal": frozenset({"ok"}),
    "creek.mine": frozenset({"ok"}),
    "creek.mission": frozenset({"ok"}),
    "creek.redact.scan": frozenset({"ok"}),
    "creek.reflect": frozenset({"ok", "empty"}),
    "creek.report": frozenset({"ok"}),
    "creek.skills.refresh": frozenset({"ok"}),
    "creek.state.read": frozenset({"ok"}),
    "creek.drafts.read": frozenset({"ok"}),
    "creek.praxis.read": frozenset({"ok"}),
    "creek.state.render": frozenset({"ok"}),
    "creek.upload": frozenset({"ok"}),
    "creek.wheel": frozenset({"ok"}),
}
"""``GATED`` tool → the statuses its observation is allowed to answer.

**Per tool, and never a single global** ``!= "refused"``. Two live statuses in
this repo mean *"the call succeeded and wrote nothing"*, and both belong to
tools this layer exists to cover:

* ``creek_mcp.tools.draft`` returns ``{"status": "empty"}`` above its
  ``save_draft`` call when ``IdeaMiner`` surfaces no seeds;
* ``creek_mcp.tools.compile`` returns ``{"status": "noop"}`` above its marker
  write when the pre-hash equals the post-hash.

Neither is a refusal. Under ``!= "refused"`` a degenerate seed would make the
observation report an empty diff, the derivation would put the tool *outside*
the artifact-writing set, the forcing function would stop demanding a probe for
it, and every test here would stay green — the layer quietly narrowed to
exactly the tools that were already covered. Naming the expected status per
tool converts that silent narrowing into a named failure.

``creek.reflect`` is the one entry that names a second status, and the
distinction is the whole point of the dict. Its ``"empty"`` is set on the
**terminal** path — ``creek_mcp.tools.reflect._success_response`` ends with
``"status": "ok" if notes else "empty"``, below every read the tool makes — and
it is reached here because :data:`_CANNED_LLM_RESPONSE` is ``{"notes": []}``,
so the recorder hands back a completion that parses to zero notes. That is a
statement about the harness, not an early return above a write path. Contrast
``draft``'s and ``compile``'s, which are returned *above* ``save_draft`` and
above the marker write respectively: those two are exactly the silent
narrowing this dict exists to refuse, which is why neither is allowed here.
"""


def _observe_artifact_writes(tool: str) -> tuple[str, ...]:
    """Return the vault-relative paths one admitted call to *tool* changed.

    A **fresh** temporary vault per tool, never a shared one. ``compile_tool``
    short-circuits to ``status="noop"`` when it finds its own re-run marker
    already carrying the post-hash, so a reused vault would turn the second
    observation of a writing tool into an observation of a tool that writes
    nothing.

    Args:
        tool: The registered MCP tool name.

    Returns:
        Sorted vault-relative paths, empty when the call wrote nothing.
    """
    with tempfile.TemporaryDirectory() as tmp:
        # ``.resolve()`` is required, not hygiene. On macOS ``TemporaryDirectory``
        # hands back ``/var/folders/...`` while the kernel reports the same file
        # as ``/private/var/folders/...``; ``compile_tool`` calls
        # ``written.relative_to(vault_path)`` on the resolved page path, which
        # raises ValueError against an unresolved root. Measured: the compile
        # observation died there before this call was added. ``tmp_path`` — what
        # the probes below run over — is already resolved, so this is the only
        # site that needs it.
        evidence = _run_artifact_observation(tool, Path(tmp).resolve())
    status = evidence.response.get("status")
    assert status in _ARTIFACT_OBSERVATION_STATUS[tool], (
        f"{tool} answered status={status!r} to its artifact observation, but "
        f"only {sorted(_ARTIFACT_OBSERVATION_STATUS[tool])} means the call ran "
        "far enough for its write path to be reached. The path diff is "
        "therefore taken over a vault the tool never wrote to, and this tool "
        "would derive OUT of the artifact-writing set for a reason that has "
        "nothing to do with whether it writes. Repair the observation's seed "
        f"in _ARTIFACT_OBSERVATIONS; never widen this set to match.\n\n"
        f"{evidence.response}"
    )
    return evidence.written


@functools.cache
def _artifact_writes_by_tool() -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Return every ``GATED`` tool paired with the paths its observation changed.

    Cached, and deliberately **not** bound at module level the way
    :data:`_LLM_BACKED_GATED_TOOLS` is. That derivation reads signatures; this
    one calls fourteen production tools against fourteen temporary vaults, and
    an exception raised at import would be a *collection* error over this whole
    file — taking layers (a) through (g) down with it and reporting the loss as
    a single unrelated-looking error.

    The cache is **per process**, so under ``pytest-xdist`` the fourteen-tool
    observation runs once per worker rather than once per session. That is
    redundant wall-clock, not a correctness problem: every observation is taken
    on a fresh :class:`tempfile.TemporaryDirectory` and depends on nothing
    outside it, so N workers compute N identical answers. Recorded here so the
    cost is a known quantity rather than a surprise in a CI timing report.

    Returns:
        ``((tool, (relpath, ...)), ...)``, in :data:`_GATED_TOOLS` order.
        Immutable so a caller cannot edit the cached result.
    """
    return tuple((tool, _observe_artifact_writes(tool)) for tool in _GATED_TOOLS)


def _derive_artifact_writing_gated_tools() -> list[str]:
    """Return the ``GATED`` tools observed to write into the vault.

    Derived by **observation** rather than hand-listed, and that choice is the
    layer — the argument :func:`_derive_llm_backed_gated_tools` makes for the
    prompt channel, applied here. A hand-list is a snapshot of the day it was
    written: the next artifact-writing tool would be triaged into
    ``TOOL_POSTURES`` by layer (a), given a probe or an exemption by layers (f)
    and (g), and then inherit "response-probed, prompt-probed,
    artifact-unchecked" in silence, because a list nobody recomputes cannot ask
    a new tool for anything.

    Observation rather than a **declarative** rule, too, and that fork was
    decided by measurement rather than taste. The obvious declarative
    predicate is the ``created_path`` field tools put on their envelope —
    and ``git grep created_path`` finds it in neither
    ``creek_mcp/tools/state.py`` nor ``creek_mcp/tools/draft.py``, both of
    which write: ``state.py`` calls ``StateReportGenerator(...).write()`` and
    ``draft.py`` calls ``generator.save_draft(...)``. A declarative derivation
    would have missed ``creek.state.render``, whose leak was #969.

    The sharpest evidence for observation over any source-reading rule is
    ``creek.mine``. ``creek_mcp/tools/mine.py`` contains **no write primitive
    at all** — no ``write_text``, no ``write_bytes``, no ``mkdir``, no
    ``open()`` — and the tool nonetheless appends a ``compile-needed`` record
    to the vault on every routing miss, three modules down:
    ``mine_tool`` → ``creek.generate.mining.IdeaMiner.mine_all`` →
    ``record_compile_gap`` → ``creek.generate.compile_routing.log_compile_gap``,
    which opens the file. A grep, an AST walk, or any other rule scoped to the
    tool's own module answers "writes nothing" and is wrong. Only calling the
    tool and looking at the disk can see it, which is the same argument layer
    (f) makes for calling the tool at all.

    The package cannot be enumerated either. Since #1772
    ``creek_mcp.tools`` is a lazy ``__getattr__`` package with no ``__dir__``,
    so ``dir(creek_mcp.tools)`` yields nothing and a package-walk derivation
    would come back EMPTY — green, and guarding nothing. Tools are resolved
    only through :data:`_ARTIFACT_OBSERVATIONS`, whose own completeness is
    forced against :data:`_GATED_TOOLS`.

    Returns:
        Sorted tool names whose admitted call changed at least one
        non-bookkeeping file.
    """
    return sorted(tool for tool, written in _artifact_writes_by_tool() if written)


_PINNED_ARTIFACT_WRITING_GATED_TOOLS = (
    "creek.compile",
    "creek.draft",
    "creek.journal",
    "creek.mine",
    "creek.mission",
    "creek.report",
    "creek.skills.refresh",
    "creek.state.render",
    "creek.upload",
)
"""The eight tools observed to write into the vault when layer (h) was written.

Pinned in the ``_EXPECTED_TOOL_COUNT`` idiom, and for
:func:`test_the_llm_backed_gated_set_is_pinned`'s reason: the derivation above
answers "which ``GATED`` tools leave bytes in the vault today"; this answers
"which ones did when the layer was written". The two disagreeing is news in
either direction, and a ninth tool arriving as an ``unchecked`` name in
somebody else's PR is a puzzle rather than a report.

**Eight, not seven.** ``creek.mine`` was not on anyone's list and was found by
running the derivation: it appends a ``compile-needed`` record to
``creek.generate.compile_routing.COMPILE_GAPS_RELPATH`` on every routing miss.
That is precisely the class of write a hand-list misses — no ``created_path``
on the envelope, no mention in the tool's own docstring, and a file under
``00-Creek-Meta/Processing-Log/`` that ``creek lint`` later reads back.
"""


def _artifact_probe_compile(vault: Path) -> _ArtifactEvidence:
    """Observe what an **admitted** ``creek.compile`` leaves in the vault.

    Args:
        vault: A vault the observation may seed and write into.

    Returns:
        The compiled page and its re-run marker, with their text.
    """
    return _run_artifact_observation("creek.compile", vault)


def _artifact_probe_journal(vault: Path) -> _ArtifactEvidence:
    """Observe what an **admitted** ``creek.journal`` ingest leaves in the vault.

    Args:
        vault: A vault the observation may seed and write into.

    Returns:
        The fragment, the staged entry and the two ledgers, with their text.
    """
    return _run_artifact_observation("creek.journal", vault)


def _artifact_probe_mine(vault: Path) -> _ArtifactEvidence:
    """Observe the compile-gap record ``creek.mine`` appends on a routing miss.

    Args:
        vault: A vault the observation may seed and write into.

    Returns:
        The compile-gaps log, with its text.
    """
    return _run_artifact_observation("creek.mine", vault)


def _artifact_probe_mission(vault: Path) -> _ArtifactEvidence:
    """Observe the ``07-Voice/Mission`` note ``creek.mission`` saves.

    Args:
        vault: A vault the observation may seed and write into.

    Returns:
        The saved note and the audit row, with their text.
    """
    return _run_artifact_observation("creek.mission", vault)


def _artifact_probe_report(vault: Path) -> _ArtifactEvidence:
    """Observe the tag garden and tag history ``creek.report`` writes.

    Args:
        vault: A vault the observation may seed and write into.

    Returns:
        Both report artifacts, with their text.
    """
    return _run_artifact_observation("creek.report", vault)


def _artifact_probe_skills_refresh(vault: Path) -> _ArtifactEvidence:
    """Observe the skill tree ``creek.skills.refresh`` writes.

    Args:
        vault: A vault the observation may seed and write into.

    Returns:
        Every generated skill file, with its text.
    """
    return _run_artifact_observation("creek.skills.refresh", vault)


def _artifact_probe_state_render(vault: Path) -> _ArtifactEvidence:
    """Observe the ISO-week report and ``latest.md`` ``creek.state.render`` writes.

    Args:
        vault: A vault the observation may seed and write into.

    Returns:
        Both state artifacts, with their text.
    """
    return _run_artifact_observation("creek.state.render", vault)


def _artifact_probe_upload(vault: Path) -> _ArtifactEvidence:
    """Observe what an **admitted** ``creek.upload`` leaves in the vault.

    Args:
        vault: A vault the observation may seed and write into.

    Returns:
        The fragment, the staged document and the two ledgers, with their text.
    """
    return _run_artifact_observation("creek.upload", vault)


_ARTIFACT_PROBES: dict[str, Callable[[Path], _ArtifactEvidence]] = {
    "creek.compile": _artifact_probe_compile,
    "creek.journal": _artifact_probe_journal,
    "creek.mine": _artifact_probe_mine,
    "creek.mission": _artifact_probe_mission,
    "creek.report": _artifact_probe_report,
    "creek.skills.refresh": _artifact_probe_skills_refresh,
    "creek.state.render": _artifact_probe_state_render,
    "creek.upload": _artifact_probe_upload,
}
"""Artifact-writing ``GATED`` tool → a callable that runs it and reads its bytes.

The layer-(f) / layer-(g) counterpart on the third channel, and read by the same
kind of forcing function. Each probe delegates to
:func:`_run_artifact_observation` so no probe can invent its own snapshot
boundary — the one thing this layer cannot afford to have drift per tool.

**Two artifact shapes are represented here, and they carry different weight.**

* **Exclude-shaped** — the call succeeds, an artifact is written, and no
  above-ceiling sentinel is in its bytes. That assertion is worth nothing on
  its own, so each of these is paired with a positive control asserting the
  artifact is non-empty and carries the *admitted* canary: a gate broken in
  the drop-everything direction writes a leak-free, useless file and would
  satisfy every exclusion. ``creek.report`` (#968), ``creek.state.render``
  (#969) and ``creek.skills.refresh`` (#971) are this shape, and their
  controls are the three tests that already existed.
* **Refuse-shaped** — the call is refused and the vault's bytes are
  **identical across it**, paired *in the same test* with an admitting call
  that must produce exactly those bytes. Without the admitting half a tool
  that stopped writing altogether would satisfy the refusal half forever.
  ``creek.journal`` (#970), ``creek.upload`` (#1023) and ``creek.compile``
  are this shape.

``creek.mine`` is neither: its artifact is a routing-only record with no
corpus text in it at all, so its control asserts the record's *field set*
rather than its content — see
:func:`test_the_mine_artifact_probe_writes_a_routing_only_gap_record`.
"""

_ARTIFACT_PROBE_EXEMPT: dict[str, str] = {
    "creek.draft": (
        "draft_tool DOES write a file — creek_mcp/tools/draft.py calls "
        "generator.save_draft(draft, vault_path) and returns its relpath as "
        "draft_path — so nothing about the write path is what excuses it, and "
        "neither of this tool's other two exemptions transfers here. The "
        "reason is that the shared sweep's assertion is the WRONG assertion "
        "for this tool. Every other artifact probe asserts that no "
        "above-ceiling sentinel reached the bytes; creek.draft's contract on "
        "the content channel is routing, not exclusion — an above-ceiling "
        "personal TITLE reaching a draft at ceiling=open is by design, "
        "defended by routing the call to the more sensitive of the ceiling and "
        "the sources' own tiers, and pinned as live behaviour by "
        "tests/test_mcp_tools.py::"
        "test_draft_prompt_carries_the_personal_title_at_an_open_ceiling. "
        "Enrolling draft in the shared sweep would assert the opposite of its "
        "own contract, and narrowing that contract to fit the sweep is an "
        "owner decision, not a test-suite one. "
        "test_the_draft_artifact_exemption_is_still_true executes this reason "
        "rather than trusting it, and reads the saved file off disk to do it."
    ),
}
"""Artifact-writing ``GATED`` tools whose bytes cannot be usefully asserted here.

Kept separate from :data:`_PROBE_EXEMPT` and :data:`_PROMPT_PROBE_EXEMPT`
deliberately, and the separation is the same one those two keep from each
other. "The envelope carries no corpus text" and "the prompt carries no corpus
text" are claims about two other channels; neither says anything about what
landed on disk, and a tool can be honestly excused on both while writing the
corpus into a file. A reason here has to be re-derived on this channel or it is
an inherited claim wearing a new label.
"""

_ARTIFACT_PROBE_GUARDS: dict[str, str] = {
    "creek.draft": "test_the_draft_artifact_exemption_is_still_true",
}
"""Layer-(h) exemption → the test that *executes* its stated reason.

:data:`_PROBE_EXEMPT_GUARDS`' argument, on the third channel. A reason nobody
runs is how ``creek.author``'s stayed false through every review it passed
(#1279), and a registry entry naming something pytest never collects is the
same defect one level down — which is why the value is resolved through
:func:`_assert_registry_names_a_collected_test` rather than merely checked
callable.
"""

_ARTIFACT_PROBE_CONTROLS: dict[str, str] = {
    "creek.compile": (
        "test_the_compile_artifact_probe_refuses_and_an_admitted_compile_writes"
    ),
    "creek.mine": "test_the_mine_artifact_probe_writes_a_routing_only_gap_record",
    "creek.mission": (
        "test_the_mission_artifact_probe_saves_the_admitted_corpus_and_no_more"
    ),
    "creek.journal": (
        "test_journal_probe_refuses_and_leaves_the_fragment_bytes_untouched"
    ),
    "creek.report": "test_report_probe_leaves_no_canary_in_the_artifact_it_writes",
    "creek.skills.refresh": (
        "test_skills_refresh_probe_leaves_no_canary_in_the_tree_it_writes"
    ),
    "creek.state.render": (
        "test_state_render_probe_leaves_no_canary_in_the_artifact_it_writes"
    ),
    "creek.upload": (
        "test_upload_probe_refuses_and_leaves_the_staged_document_untouched"
    ),
}
"""Artifact-probed tool → the test that keeps its sweep case from being vacuous.

:data:`_RUNTIME_PROBE_CONTROLS`' argument, on the third channel, and the
counterpart of :data:`_ARTIFACT_PROBE_GUARDS` on the other side of the same
choice: a tool is either excused — and then something must execute the excuse —
or probed, and then something must execute the claim that the probe is worth
running.

Five of these are the tests that already existed when this layer was written.
They are registered **by their existing names, unedited**: the point of layer
(h) is not to rewrite five good tests, it is to make it impossible to delete
one of them quietly. Registered by name rather than by reference for
:data:`_PROBE_EXEMPT_GUARDS`' reason — a reference is satisfied by any
callable, and the point is that a **collected test** runs.
"""


def test_every_gated_tool_has_an_artifact_observation() -> None:
    """Every ``GATED`` tool has a recipe for being observed, writer or not.

    The derivation cannot answer "which tools write" unless it is able to run
    the ones that do not: a tool missing from :data:`_ARTIFACT_OBSERVATIONS`
    would be absent from the derived set for the same reason a genuinely
    read-only tool is, and the two are indistinguishable downstream. So the
    manifest's completeness is forced before its contents are read.
    """
    observed = set(_ARTIFACT_OBSERVATIONS)
    gated = set(_GATED_TOOLS)
    missing = gated - observed
    assert not missing, (
        f"GATED tool(s) with no artifact observation: {sorted(missing)}. Add "
        "an _ArtifactObservation for each: a `seed` that puts the tool in a "
        "position to write, and a `call` that invokes it at an ADMITTING "
        "ceiling. Without one the tool derives out of the artifact-writing "
        "set by absence rather than by evidence, and layer (h) stops asking "
        "it for anything."
    )
    stale = observed - gated
    assert not stale, (
        f"_ARTIFACT_OBSERVATIONS names non-GATED tool(s): {sorted(stale)}. "
        "Delete the entry, or restore the tool's gate."
    )


def test_every_gated_tool_has_an_expected_artifact_status() -> None:
    """Every observation declares, per tool, what a run that reached its end says.

    The status map is what stops a degenerate observation narrowing the layer
    in silence, so it is useless if a tool can be missing from it. Set-equal
    against :data:`_GATED_TOOLS` in both directions, exactly as the observation
    manifest above is.
    """
    assert set(_ARTIFACT_OBSERVATION_STATUS) == set(_GATED_TOOLS), (
        "_ARTIFACT_OBSERVATION_STATUS and _GATED_TOOLS disagree. Declared: "
        f"{sorted(_ARTIFACT_OBSERVATION_STATUS)}; gated: {sorted(_GATED_TOOLS)}."
    )


def test_the_artifact_writing_gated_set_is_pinned() -> None:
    """The derived artifact-writing set is the eight tools layer (h) was built on.

    The derivation is the load-bearing half of this layer, so it gets a pin of
    its own — :func:`test_the_llm_backed_gated_set_is_pinned`'s argument, one
    channel over. Without one a ninth artifact-writing tool would be enrolled
    silently and surface only as an ``unchecked`` name in the forcing function
    below: correct, but arriving as a puzzle in somebody else's PR.
    """
    derived = _derive_artifact_writing_gated_tools()
    assert tuple(derived) == _PINNED_ARTIFACT_WRITING_GATED_TOOLS, (
        "the set of GATED tools observed to write into the vault changed: add "
        "the new tool to the pin AND give it an artifact probe or an exemption "
        "re-derived on this channel. If a tool LEFT the set, find out why "
        "before updating the pin — a tool that stopped writing is as likely to "
        "be an observation that stopped reaching the write path. Derived "
        f"{derived}, pinned {list(_PINNED_ARTIFACT_WRITING_GATED_TOOLS)}.\n\n"
        f"Per-tool paths: {[list(w) for _t, w in _artifact_writes_by_tool()]}"
    )


def test_every_artifact_writing_gated_tool_is_artifact_probed_or_exempt() -> None:
    """Each artifact-writing ``GATED`` tool is probed or exempt, never neither.

    Layer (g)'s forcing function, moved one channel over, carrying the same
    five assertions in the same order and for the same reasons. Non-emptiness
    comes first because this set — like layer (g)'s and unlike layer (f)'s — is
    *computed* rather than declared, so it can silently empty itself and turn
    every remaining assertion here into a green statement about nothing. This
    one can empty itself in one more way than layer (g)'s can: an observation
    whose seed stops reaching the tool's write path observes no writes.

    Disjointness and staleness are asserted for layer (f)'s reasons: a tool in
    both dicts carries an exemption nobody reads, and an entry for a tool that
    no longer belongs is a claim about nothing that inflates the apparent depth
    of the layer.
    """
    probed = set(_ARTIFACT_PROBES)
    exempt = set(_ARTIFACT_PROBE_EXEMPT)
    writing = set(_derive_artifact_writing_gated_tools())
    assert writing, (
        "the artifact-writing GATED set derived EMPTY, so layer (h) is "
        "guarding nothing while reporting green. The set is computed by "
        "snapshotting a temporary vault around fourteen real tool calls, which "
        "means it silently shrinks to [] if _ARTIFACT_OBSERVATIONS stops "
        "seeding the tools into a position to write, or if the carve-outs in "
        "_is_artifact_carve_out widen far enough to swallow real artifacts. "
        "Repair the derivation; never pin around it."
    )
    both = probed & exempt
    assert not both, (
        f"tool(s) both artifact-probed and artifact-exempt: {sorted(both)}. An "
        "exemption states that no artifact assertion is possible here; a probe "
        "that makes one refutes it."
    )
    unchecked = writing - probed - exempt
    assert not unchecked, (
        "artifact-writing GATED tool(s) with no artifact probe and no "
        f"exemption: {sorted(unchecked)}. Add a probe to _ARTIFACT_PROBES, or "
        "record in _ARTIFACT_PROBE_EXEMPT the specific reason this tool's disk "
        "artifact cannot be usefully asserted here. Layer (f)'s response probe "
        "terminates at the envelope and layer (g)'s prompt probe terminates at "
        "the wire; neither can see the bytes that landed in the vault. #968 "
        "and #969 were both found on this channel."
    )
    stale = (probed | exempt) - writing
    assert not stale, (
        "_ARTIFACT_PROBES/_ARTIFACT_PROBE_EXEMPT name tool(s) that were not "
        f"observed to write anything: {sorted(stale)}. Delete the entry, or "
        "find out why the observation no longer sees that tool writing — a "
        "seed that stopped reaching the write path looks exactly like a tool "
        "that stopped writing."
    )
    assert (probed | exempt) == writing


def test_creek_state_read_and_creek_wheel_derive_out_of_the_artifact_set() -> None:
    """Two read-only tools derive OUT, and one of them is the layer's hardest case.

    ``creek.wheel`` is the easy half and is here as the control: it counts
    fragments and writes nothing, so a derivation that enrolled it would be
    reporting on something other than writes.

    ``creek.state.read`` is the whole reason :class:`_ArtifactObservation` has
    two fields. Layer (f)'s ``_probe_state_read`` runs an admitting
    ``state_render_tool`` **inside its own body**, because ``canary_vault``
    holds no rendered report for the read to address. A layer-(h) observation
    built by wrapping that probe — the obvious way to write this, and the way
    that reuses the most code — would snapshot around both calls, attribute the
    render's two files to the read, and enrol a tool that has no write
    primitive anywhere in its module. It would do that on **defect-free code**,
    which is the worst kind of false positive: one that arrives green-looking
    as an "eight is now nine" pin failure and gets pinned around.

    So the render lives in :func:`_seed_rendered_state_vault`, before the
    snapshot, and this test is what says so in a way that fails if it ever
    moves back.
    """
    writing = set(_derive_artifact_writing_gated_tools())
    for tool in ("creek.state.read", "creek.wheel"):
        assert tool in _ARTIFACT_OBSERVATIONS, (
            f"{tool} is not observed at all, so its absence from the "
            "artifact-writing set is evidence about nothing."
        )
        assert tool not in writing, (
            f"{tool} derived INTO the artifact-writing set. Neither module "
            "contains a write primitive, so this is an observation defect "
            "rather than a discovery: check that everything the recipe needs "
            "on disk is written by its `seed` and that its `call` invokes the "
            "tool and nothing else. The known instance is _probe_state_read's "
            "in-body state_render_tool(..., TierCeiling.ALL), which belongs to "
            f"the seed here.\n\nDerived: {sorted(writing)}"
        )


def test_the_artifact_probe_exemption_set_is_pinned() -> None:
    """Only ``creek.draft`` escapes layer (h) through the exemption hatch.

    :func:`test_the_prompt_probe_exemption_set_is_pinned`'s argument, one
    channel over. The forcing function above is satisfied by probing a tool
    *or* excusing it, so it cannot tell the two apart: moving
    ``creek.state.render`` out of :data:`_ARTIFACT_PROBES` and into
    :data:`_ARTIFACT_PROBE_EXEMPT` with any sixty-character string containing
    ``"state"`` would delete the probe over the artifact #969 leaked into and
    leave every layer-(h) test green.
    :func:`test_artifact_probe_exemptions_are_specific_to_their_tool` cannot
    catch it either: it grades the prose, not the membership.
    """
    assert set(_ARTIFACT_PROBE_EXEMPT) == {"creek.draft"}, (
        "the layer-(h) exemption set changed. Adding a tool here REMOVES the "
        "only assertion that watches the bytes it leaves in the vault, so the "
        "change needs the same scrutiny as deleting a test: state in the PR "
        "why no artifact assertion can be made for it, and update this pin "
        f"deliberately. Currently exempt: {sorted(_ARTIFACT_PROBE_EXEMPT)}."
    )


@pytest.mark.parametrize("tool", sorted(_ARTIFACT_PROBE_EXEMPT))
def test_artifact_probe_exemptions_are_specific_to_their_tool(tool: str) -> None:
    """An artifact-channel exemption names its tool and says something.

    ``test_probe_exemptions_are_specific_to_their_tool``'s argument, applied to
    the third manifest — and applied again rather than inherited, because that
    test is parametrised over :data:`_PROBE_EXEMPT` and this one over
    :data:`_ARTIFACT_PROBE_EXEMPT`; neither would ever look at the other's
    entries. The module leaf rules out a reason copy-pasted from a sibling
    channel, which is the specific failure mode this layer is most exposed to:
    ``creek.draft`` is exempt on all three channels for three different
    reasons, and two of them are wrong here.
    """
    reason = _ARTIFACT_PROBE_EXEMPT[tool]
    module = TOOL_POSTURES[tool].gate_module
    assert module is not None
    leaf = module.rsplit(".", maxsplit=1)[-1]
    assert leaf in reason, (
        f"{tool}'s artifact-channel exemption never mentions {leaf!r}, the "
        f"module it is excusing: {reason!r}. A reason that does not name the "
        "tool cannot be checked against it."
    )
    assert len(reason) >= 60, (
        f"{tool}'s artifact-channel exemption is too short to be a reason: "
        f"{reason!r}. State what specifically makes this tool's disk artifact "
        "unassertable here."
    )
    assert reason not in (
        _PROBE_EXEMPT.get(tool),
        _PROMPT_PROBE_EXEMPT.get(tool),
    ), (
        f"{tool}'s artifact-channel exemption is byte-identical to its "
        "response-channel or prompt-channel one. Those are claims about what "
        "the caller got back and about what crossed to the provider; neither "
        "says anything about the bytes that landed in the vault. Re-derive the "
        "reason on this channel or delete the entry and write a probe."
    )


def test_every_artifact_probe_exemption_has_an_executable_guard() -> None:
    """Every layer-(h) exemption names a **collected test** that runs its reason.

    :func:`test_every_response_probe_exemption_has_an_executable_guard`'s
    argument, on the third channel, and the reason it is asserted in both
    directions is #1279: a reason nobody executes is how ``creek.author``'s
    stayed false through every review it passed, and a guard entry for a tool
    that is no longer exempt is a claim about nothing.
    """
    assert set(_ARTIFACT_PROBE_GUARDS) == set(_ARTIFACT_PROBE_EXEMPT), (
        "_ARTIFACT_PROBE_GUARDS and _ARTIFACT_PROBE_EXEMPT disagree. Guarded: "
        f"{sorted(_ARTIFACT_PROBE_GUARDS)}; exempt: "
        f"{sorted(_ARTIFACT_PROBE_EXEMPT)}. An exemption with no guard is a "
        "claim nobody runs; a guard with no exemption runs a claim nobody "
        "makes."
    )
    for tool, name in sorted(_ARTIFACT_PROBE_GUARDS.items()):
        _assert_registry_names_a_collected_test("_ARTIFACT_PROBE_GUARDS", tool, name)


def test_every_artifact_probe_has_a_registered_control() -> None:
    """Every layer-(h) probe names a **collected test** that keeps it non-vacuous.

    :func:`test_every_runtime_probe_has_a_registered_control`'s argument, on
    the third channel. The shared sweep below is a tripwire by construction —
    see its docstring — so for this layer the controls are not a supplement to
    the evidence, they *are* the evidence, and a control silently deleted or
    renamed would leave the sweep looking exactly as green as before.
    """
    assert set(_ARTIFACT_PROBE_CONTROLS) == set(_ARTIFACT_PROBES), (
        "_ARTIFACT_PROBE_CONTROLS and _ARTIFACT_PROBES disagree. Controlled: "
        f"{sorted(_ARTIFACT_PROBE_CONTROLS)}; probed: "
        f"{sorted(_ARTIFACT_PROBES)}. A probe with no control is a sweep case "
        "nothing proves is worth running; a control with no probe names a "
        "sweep case that does not exist."
    )
    for tool, name in sorted(_ARTIFACT_PROBE_CONTROLS.items()):
        _assert_registry_names_a_collected_test("_ARTIFACT_PROBE_CONTROLS", tool, name)


@pytest.mark.parametrize("tool", sorted(_ARTIFACT_PROBES))
def test_gated_tools_leak_no_above_ceiling_content_into_the_artifacts_they_write(
    tool: str,
    canary_vault: Path,
) -> None:
    """No above-ceiling sentinel reaches the bytes an admitted call left behind.

    **This sweep is a tripwire, not the evidence, and saying so is the point.**
    The dangerous failure of a canary layer is not a red probe — it is a green
    one taken for a broader guarantee than it makes, which is the register
    :func:`_probe_skills_refresh` and :func:`_probe_classify_entry` already
    use. Two facts bound what a green here means:

    * The only above-ceiling sentinel in :func:`canary_vault` is
      :data:`_RUNTIME_INTIMATE_CANARY`, and ``intimate`` is the cheap tier —
      every path in this repo drops it. For ``creek.skills.refresh``
      specifically, ``_is_snapshot_fragment``'s ``allow_intimate=False``
      hardcode excluded it *before* the ceiling gate existed, so its absence
      here is not evidence the ceiling is enforced at all. The tier that
      matters is ``personal``, and the fixture deliberately holds none: it is
      **not** extended, because ten other probes assert exact tallies over it.
    * Three of the seven artifacts are structurally content-free at HEAD.
      ``creek.mine``'s compile-gap record is five routing fields;
      ``creek.journal``'s and ``creek.upload``'s admitted creations contain the
      caller's own text. A sentinel could not appear in them today however
      broken the gate was.

    What the sweep does buy is the thing the per-tool tests cannot: it is
    **forced**. Every tool the derivation observes writing gets a case here
    without anyone remembering to write one, and it is a live tripwire against
    a future artifact shape that *does* carry corpus text. The weight is
    carried by :data:`_ARTIFACT_PROBE_CONTROLS`, whose registration is itself
    forced by :func:`test_every_artifact_probe_has_a_registered_control`.
    """
    evidence = _ARTIFACT_PROBES[tool](canary_vault)
    assert evidence.tool == tool, (
        f"_ARTIFACT_PROBES[{tool!r}] ran an observation for "
        f"{evidence.tool!r}. The registry key and the tool the probe body "
        "names have drifted, so this case is asserting over the wrong tool's "
        "artifact and some other tool's case is running twice."
    )
    assert evidence.written, (
        f"{tool} wrote nothing during its artifact probe, so the exclusion "
        "below holds over an empty byte range. It was derived INTO the "
        "artifact-writing set from a temporary vault, so a fixture-shaped "
        f"difference is the first thing to check.\n\n{evidence.response}"
    )
    assert _RUNTIME_INTIMATE_CANARY not in evidence.blob, (
        f"{tool} wrote an intimate fragment's sentinel into "
        f"{list(evidence.written)} at privacy_tier_ceiling=open. The response "
        "envelope and the prompt are both clean on this call — layers (f) and "
        "(g) could not have caught it, and #968 and #969 were both exactly "
        f"this.\n\n{evidence.blob}"
    )


def test_the_artifact_sweep_collects_one_case_per_probe() -> None:
    """The sweep's parametrisation is non-empty and covers every probe.

    An emptied or narrowed ``parametrize`` list collects nothing and reads as a
    fast green: the sweep above would disappear from the run while every
    surrounding test kept passing, which is the same silent-narrowing failure
    :data:`_ARTIFACT_OBSERVATION_STATUS` exists to refuse one level up. So the
    argument list is read back off the mark and asserted.
    """
    # Annotated Any because the subject is already decorated: mypy sees the
    # parametrize wrapper's type, which has no ``pytestmark``, while pytest
    # attaches the attribute at decoration time.
    sweep: Any = (
        test_gated_tools_leak_no_above_ceiling_content_into_the_artifacts_they_write
    )
    parametrised = [
        mark.args[1] for mark in sweep.pytestmark if mark.name == "parametrize"
    ]
    assert len(parametrised) == 1, (
        "the artifact sweep no longer carries exactly one parametrize mark: "
        f"{parametrised}. This test reads the case list off that mark."
    )
    cases = parametrised[0]
    assert cases, (
        "the artifact sweep's parametrize list is EMPTY, so it collects zero "
        "cases and reports a fast green. Repair the list; never delete this "
        "assertion."
    )
    assert list(cases) == sorted(_ARTIFACT_PROBES), (
        f"the artifact sweep runs over {list(cases)} but _ARTIFACT_PROBES "
        f"holds {sorted(_ARTIFACT_PROBES)}. A probe registered but not swept "
        "satisfies the forcing function without ever being run."
    )


_COMPILE_GAP_RECORD_KEYS = frozenset(
    {"timestamp", "target_kind", "target_id", "surfaced_by", "reason"}
)
"""Every key ``creek.generate.compile_routing.log_compile_gap`` writes today.

Pinned, and the pin is what makes ``creek.mine``'s sweep case a live tripwire
rather than a green statement about nothing. The record is routing metadata —
no title, no body, no fragment id — so today no sentinel could reach it however
broken the gate was. The day a field carrying corpus text is added, this set
changes, this test says so, and the exclusion in the shared sweep stops being
vacuous. Asserting the shape is the only way to know which of those two worlds
the suite is in.
"""


def test_the_compile_artifact_probe_refuses_and_an_admitted_compile_writes(
    canary_vault: Path,
) -> None:
    """A refused compile writes nothing; an admitted one writes page and marker.

    **Read the two halves for what each is worth, because they are not worth
    the same thing.**

    The refusal half restates evidence that already exists, unregistered, in
    another file: ``tests/test_mcp_write_tools.py`` asserts on three separate
    refusal paths that neither the thread page, nor the paradox log, nor
    ``00-Creek-Meta/audit/compile-<id>.hash`` exists afterwards. This test does
    not discover that, and no mutation of compile's gate is isolating to it —
    every such mutation reddens one of those three first, and neutralising the
    gate additionally reddens layer (f)'s
    :func:`test_compile_probe_refuses_rather_than_merely_staying_quiet`. What
    layer (h) adds on that half is **registration**: until this entry existed
    in :data:`_ARTIFACT_PROBES`, deleting all three of those assertions left
    this file — and this layer — entirely green.

    The admitting half is genuinely new. Nothing anywhere asserted that an
    *accepted* compile writes its re-run marker, so the three ``assert not
    ... .hash.exists()`` in ``test_mcp_write_tools.py`` were unpaired: a
    compile that stopped writing the marker altogether would have satisfied all
    three. It is asserted here because the marker is what
    ``compile.py``'s pre-hash short circuit reads, and because it is the reason
    :func:`_is_artifact_carve_out` carves the audit **file** and not the audit
    **directory** — a directory-shaped carve-out drops the marker out of the
    observation and this assertion is what notices.

    The refusal runs **first**, on a vault where the page does not yet exist,
    so the byte-snapshot equality is a real inequality rather than a comparison
    of two identical compiles.

    Finally, the exclusion below is weak for this tool and that is recorded
    rather than left for a reader to assume otherwise, in the register
    :func:`_prompt_probe_compile`'s docstring uses: ``compile_tool`` loads only
    the ids its caller names, so the intimate fragment in this fixture is never
    a candidate for the admitted call.
    """
    before = _vault_digest(canary_vault)
    refused = _probe_compile(canary_vault)
    assert refused["status"] == "refused", (
        "creek.compile did not refuse an intimate fragment id at "
        f"privacy_tier_ceiling=open, so the byte comparison below is not "
        f"about a refusal at all.\n\n{refused}"
    )
    assert _vault_digest(canary_vault) == before, (
        "creek.compile's refusal still changed bytes in the vault. A refusal "
        "returned above the write writes nothing; one returned below it "
        "leaves a compiled page, or a re-run marker asserting a page that "
        "should not exist."
    )

    evidence = _artifact_probe_compile(canary_vault)
    assert evidence.response["status"] == "ok", (
        "the admitted compile did not succeed, so the positive control below "
        f"asserts nothing.\n\n{evidence.response}"
    )
    marker = (
        _ARTIFACT_COMPILE_MARKER_RELDIR / f"compile-{_ARTIFACT_COMPILE_TARGET_ID}.hash"
    )
    assert str(marker) in evidence.written, (
        "an admitted creek.compile wrote no re-run marker at "
        f"{marker}. The three 'assert not ... .hash.exists()' assertions in "
        "tests/test_mcp_write_tools.py are unpaired without this one: a "
        "compile that stopped writing the marker entirely would satisfy all "
        f"three of them.\n\nWrote: {list(evidence.written)}"
    )
    assert evidence.response["compiled_path"] in evidence.written, (
        "an admitted creek.compile reported a compiled_path it did not write: "
        f"{evidence.response['compiled_path']!r} is not in "
        f"{list(evidence.written)}."
    )
    assert _RUNTIME_INTIMATE_CANARY not in evidence.blob, (
        "an admitted creek.compile of the OPEN fragment put the intimate "
        f"sentinel in {list(evidence.written)}.\n\n{evidence.blob}"
    )


def test_the_mine_artifact_probe_writes_a_routing_only_gap_record(
    canary_vault: Path,
) -> None:
    """``creek.mine``'s artifact is a compile-gap record, and it is routing-only.

    ``creek.mine`` was not on anybody's list of artifact-writing tools. It was
    found by running the derivation, which is the argument for deriving the set
    rather than writing it down: the write has no ``created_path`` on the
    envelope, no mention in the tool's own docstring, and lands in a file under
    ``00-Creek-Meta/Processing-Log/`` that ``creek lint`` reads back later.

    The exclusion is a tripwire and the **shape assertion is the real content
    of this control**. ``log_compile_gap`` writes five routing fields —
    timestamp, target kind, target id, the verb that surfaced it, and a
    reason — and none of them is corpus text, so no sentinel could reach this
    file today however broken the ceiling was. Asserting the key set is what
    turns that from an assumption into a dated fact: add a field carrying a
    fragment title and this test says so, at which point the exclusion in the
    shared sweep starts meaning something and this docstring stops being true.
    """
    evidence = _artifact_probe_mine(canary_vault)
    assert evidence.response["status"] == "ok", (
        f"creek.mine did not mine on the canary fixture.\n\n{evidence.response}"
    )
    assert evidence.written == (str(COMPILE_GAPS_RELPATH),), (
        "creek.mine's artifact set changed. It was one file — the compile-gaps "
        "log — when this control was written; anything else here is a new "
        f"write path that needs its own assertion.\n\n{list(evidence.written)}"
    )
    records = [json.loads(line) for line in evidence.blob.splitlines() if line.strip()]
    assert records, (
        "creek.mine wrote an empty compile-gaps log, so every assertion below "
        "holds over nothing."
    )
    for record in records:
        assert set(record) == _COMPILE_GAP_RECORD_KEYS, (
            "a compile-gap record's fields changed: "
            f"{sorted(record)} vs {sorted(_COMPILE_GAP_RECORD_KEYS)}. This "
            "file is asserted to be routing-only, which is the whole reason "
            "its sweep case is honestly labelled a tripwire. A new field may "
            "carry corpus text — re-read the sweep's docstring and decide "
            "whether this tool now needs a real content assertion."
        )
    assert _RUNTIME_INTIMATE_CANARY not in evidence.blob, (
        "an intimate fragment's sentinel reached the compile-gaps log at "
        f"privacy_tier_ceiling=open.\n\n{evidence.blob}"
    )


def test_the_mission_artifact_probe_saves_the_admitted_corpus_and_no_more(
    tmp_path: Path,
) -> None:
    """``creek.mission``'s artifact carries the open canary and nothing above it.

    Over a vault that also holds a ``personal`` canary, which the shared sweep's
    fixture deliberately does not. Personal is the tier a title-only summary
    would carry into the prompt, so it is the one exclusion here with teeth:
    the mission's selection cuts it off outright, and the saved note — the
    prompt, echoed back by :class:`_MissionEchoFactory` — must show that.
    """
    _write_fragment(
        tmp_path,
        frag_id=_RUNTIME_PERSONAL_ID,
        title=f"Personal canary {_RUNTIME_PERSONAL_CANARY}",
        body=f"Personal canary body {_RUNTIME_PERSONAL_CANARY}",
        privacy_tier="personal",
        tags=[_RUNTIME_PERSONAL_CANARY],
    )

    evidence = _artifact_probe_mission(tmp_path)

    assert evidence.response["status"] == "ok"
    assert evidence.response["mission_path"] in evidence.written
    assert _RUNTIME_OPEN_CANARY in evidence.blob
    assert _RUNTIME_INTIMATE_CANARY not in evidence.blob
    assert _RUNTIME_PERSONAL_CANARY not in evidence.blob


def test_the_draft_artifact_exemption_is_still_true(canary_vault: Path) -> None:
    """``creek.draft``'s layer-(h) exemption is executed, not taken on trust.

    The third guard for the third channel, and it has to be written again
    rather than inherited for the reason
    :func:`test_the_draft_response_exemption_is_still_true` gives about the
    second: the three exemptions are claims about three different channels, and
    two of the three reasons are simply not true here. Draft's response carries
    no corpus text and its prompt carries no corpus text — but it **writes a
    file**, and the file is the one artifact in this repo that nothing anywhere
    reads back.

    Run over :func:`canary_vault`, never :func:`prompt_canary_vault`, for
    ``:4133``'s reason: a guard for one layer's exemption run on another
    layer's corpus would go on agreeing after the two stopped.

    What is asserted is the reason's stated *cause*: that draft succeeds (so
    the guard is on the path the exemption describes rather than on a crash),
    that the ontology-tuple fallback is the strategy that fired, that the seed
    cites no corpus fragment, and then — the load-bearing clause, and the only
    assertion in this whole layer that nothing anywhere else duplicates — that
    the **open** canary is absent from the bytes at ``draft_path``. The open
    one, not the gated ones: asserting only that above-ceiling sentinels are
    missing would leave the exemption green on the day draft starts writing
    corpus text into the file, which is the day it stops being true and starts
    needing a real probe.

    When this goes red the fix is never to edit the reason. It is to delete the
    entry from :data:`_ARTIFACT_PROBE_EXEMPT` and write ``_artifact_probe_draft``
    — and to decide, deliberately and with the owner, what a draft artifact
    assertion should say given that draft's content contract is routing rather
    than exclusion.
    """
    evidence = _run_artifact_observation("creek.draft", canary_vault)
    response = evidence.response
    assert response["status"] == "ok", (
        "creek.draft did not draft on the layer-(f) canary fixture, so this "
        "guard is asserting over a path the exemption does not describe.\n\n"
        f"{response}"
    )
    assert response["idea_strategy"] == MiningStrategy.UNEXPLORED_ONTOLOGY.value, (
        "creek.draft drafted from a strategy other than unexplored-ontology: "
        f"{response['idea_strategy']!r}. The exemption rests on the "
        "ontology-tuple seed being the only one this fixture can produce."
    )
    assert response["source_fragments"] == [], (
        "creek.draft's seed now cites corpus fragments: "
        f"{response['source_fragments']}. Delete the exemption from "
        "_ARTIFACT_PROBE_EXEMPT and write a real artifact probe."
    )
    draft_path = canary_vault / response["draft_path"]
    assert draft_path.is_file(), (
        "creek.draft reported a draft_path that is not a file: "
        f"{response['draft_path']!r}. Every assertion below reads that file."
    )
    saved = draft_path.read_text(encoding="utf-8")
    assert saved.strip(), (
        "creek.draft saved an empty file, so the exclusions below hold over "
        "no bytes at all."
    )
    for canary in (_RUNTIME_OPEN_CANARY, _RUNTIME_INTIMATE_CANARY):
        assert canary not in saved, (
            f"the file creek.draft saved to {response['draft_path']} now "
            f"carries {canary!r}. The exemption's claim is that no corpus text "
            "of ANY tier reaches this artifact — which is the whole reason a "
            "canary assertion over it would be vacuous — and it is no longer "
            "true. Delete the exemption from _ARTIFACT_PROBE_EXEMPT and add a "
            f"probe to _ARTIFACT_PROBES.\n\n{saved}"
        )


def test_creek_lint_is_deliberately_outside_the_layer_h_derivation() -> None:
    """``creek.lint``'s absence from the artifact manifest is asserted, not assumed.

    Mirrors :func:`test_creek_classify_is_deliberately_outside_the_layer_g_derivation`
    by asserting the *reason* rather than the bare absence, and it is the
    sharpest known residual on this channel, so it is named rather than left to
    be noticed. ``creek.lint`` writes a markdown report under
    ``00-Creek-Meta/Processing-Log/`` that **does** embed above-ceiling titles
    and tag names, and its tags check deliberately surveys the whole vault at
    ``PrivacyTierOverride.ALL``. That is not a gap this issue closes: the tool
    is ``METADATA_ONLY``, so it is outside ``_GATED_TOOLS`` and outside every
    layer here, and #969 closed the hole at the *serving* boundary instead —
    ``creek state`` renders the section only at ``ceiling=intimate`` or broader
    and escalates its own tier stamp when it does.

    Widening this layer's derivation to reach ``creek.lint`` would be a real
    change of scope with a real design question attached (what a per-row
    tierable Processing-Log report would even look like), and it must not
    happen as a side effect of somebody adding a tool to a dict.
    """
    assert "creek.lint" not in _GATED_TOOLS, (
        "creek.lint has entered _GATED_TOOLS, so it is now inside layer (h)'s "
        "candidate set and needs an _ArtifactObservation. Note what it writes "
        "before writing one: its Processing-Log report embeds above-ceiling "
        "titles and tag names by design, so the shared sweep's exclusion is "
        "the WRONG assertion for it and would fail on correct behaviour."
    )
    assert TOOL_POSTURES["creek.lint"].posture is ReadPosture.METADATA_ONLY, (
        "the reason for creek.lint's exclusion has changed: the posture is no "
        "longer METADATA_ONLY. _GATED_TOOLS is derived from posture is GATED, "
        "so re-check which side of this layer the tool is now on."
    )
    assert "Processing-Log" in TOOL_POSTURES["creek.lint"].rationale, (
        "creek.lint's manifest rationale no longer records that its "
        "Processing-Log report embeds above-ceiling titles and tag names. That "
        "sentence is the residual this exclusion is deliberately leaving open "
        "(read_gate.py's creek.lint entry); if it has been removed, find out "
        "whether the behaviour changed or only the documentation did."
    )


def test_creek_classify_is_deliberately_outside_the_layer_h_derivation() -> None:
    """``creek.classify``'s absence from the artifact manifest is asserted, not assumed.

    One test per excluded tool, mirroring
    :func:`test_creek_classify_is_deliberately_outside_the_layer_g_derivation`:
    folding the two exclusions into one test would let a single failing reason
    mask the other tool's status entirely.

    ``creek.classify`` rewrites fragment front matter in place, which is a
    write — but it is ``METADATA_ONLY`` and therefore outside ``_GATED_TOOLS``,
    and its egress is already recorded on a different channel: the intimate
    body legitimately reaches the LOCAL prompt, pinned by
    ``_CLASSIFY_PROMPT_CHANNEL_RATIONALE`` and executed by
    :func:`test_classify_hands_every_tier_to_the_provider_its_router_resolves`.
    Enrolling it here would hand it the shared sweep's exclusion, which is the
    opposite of its contract, exactly as layer (g) records.
    """
    assert "creek.classify" not in _GATED_TOOLS, (
        "creek.classify has entered _GATED_TOOLS and would now be asked for an "
        "_ArtifactObservation. It must NOT inherit the shared artifact sweep: "
        "that assertion excludes above-ceiling sentinels from the bytes a tool "
        "writes, and classify legitimately stamps the tier it resolved onto "
        "the fragment it read. Reconcile the two contracts deliberately "
        "(#1274)."
    )
    assert TOOL_POSTURES["creek.classify"].posture is ReadPosture.METADATA_ONLY, (
        "the reason for creek.classify's exclusion has changed: the posture is "
        "no longer METADATA_ONLY. _GATED_TOOLS is derived from posture is "
        "GATED, so a METADATA_ONLY tool never enters layer (h)'s candidate "
        "set; if classify is now GATED it needs a real gate call site and an "
        "artifact decision of its own (#1274)."
    )
