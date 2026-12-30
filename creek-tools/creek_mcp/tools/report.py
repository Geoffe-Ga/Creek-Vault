"""``creek.report`` MCP tool — produce a vault-state report (FEAT-011).

Wraps the CLI's report dispatcher. The accepted types come from
:data:`creek.surface_modes.REPORT_TYPES`, the same declaration ``creek report``
reads, so a type added to one surface reaches the other without anybody
remembering to copy it across. Until #1253 this module carried its own retyped
tuple listing six of the eleven types; ``unnamed``, ``fingerprint``,
``paradox``, ``synchronicity`` and ``wavelength`` were not refused, they were
*absent* — an MCP caller was told they were not report types at all.

Being reachable is not the same as being served unconditionally. One gate sits
above the generators: **``wavelength``** needs a period, exactly as ``creek
report --type wavelength --period`` does, so the tool takes one; an
unparseable or missing period is refused rather than guessed at.

Until #2241 a second gate refused four *tier-blind* types — ``unnamed``,
``fingerprint``, ``paradox`` and ``synchronicity`` — below ``ceiling=all``,
because their generators took no
:class:`~creek.classify.privacy_filter.PrivacyTierOverride`. No remote caller
may declare ``all``, so a managed vault, reached only through ``/v1`` and MCP,
never filled ``10-Liminal/Paradoxes``, ``10-Liminal/Synchronicities`` or
``10-Liminal/Unnamed/Digests``. Each of the four now takes the override and
admits a note through the same :func:`~creek.classify.privacy_filter.within_ceiling`
hard cutoff as the rest, so all eleven types are served at the caller's own
ceiling.

Tier ceiling (#968, closed). ``privacy_tier_ceiling`` is converted here by
:func:`creek_mcp.tier_ceiling.to_privacy_override` and threaded into every
generator, each of which admits a note only when
:func:`creek.classify.privacy_filter.within_ceiling` says its *raw*
frontmatter clears :func:`~creek.classify.privacy_filter.tier_within_override`'s
hard rank cutoff. A fragment with no ``privacy_tier`` key reads as
``personal``, because the owner brought it in and has not marked it; any other
page with none fails closed to ``intimate``, because it was written from
fragments and may quote an intimate one (ADR-0021).

What #968 closed was **write-side, not read-side**, and that framing is why
the gap survived two earlier sweeps. This tool returned only
``report_paths`` — never a tag, a title, or a body — so its response envelope
was canary-free at ``ceiling=open`` for the whole life of the bug and no
response-level test could ever have caught it. (Since #1511 a ``decisions``
answer adds a count and its fixed notice; see :func:`_withheld_fields`.) The
evidence lives only in the bytes of the artifacts a call writes; the
reproduction was an ``intimate`` fragment's tag appearing verbatim in
``00-Creek-Meta/Tag-Garden.md`` *and* in the append-only
``00-Creek-Meta/Processing-Log/tag-history.json``. That is also why
``tag-history.json`` entries now record the ``tier_ceiling`` they were taken
under: counts from two different ceilings survey two different corpora and are
not comparable.

One consequence must be printed on the tin: ``TagGardenGenerator`` scans five
directories, and the four beyond ``01-Fragments`` (``02-Threads``,
``03-Eddies``, ``04-Praxis``, ``08-Decisions``) hold note types with no
``privacy_tier`` field at all, so the fail-closed read ranks them
``intimate``. **A ceiling-filtered tag garden is fragment-derived only.**
Those notes are derived from fragments and untierable by construction — a
Decision note's ``title:`` is a source fragment's title verbatim — so reading
them at ``ceiling=open`` would hand back what a ``ceiling=all`` run distilled
there.

Neither canonical read-gate primitive fits, and both were considered:
``refuse_above_ceiling`` *refuses*, which would make the reports unreachable
rather than tier-correct, and ``iter_admitted_fragments`` summarises
``personal`` bodies rather than dropping them (a summary stub written into
``### Sample Passages`` is a leak with extra steps) while reading the tier
through the validated model, which fails open on a missing key.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, Final

from creek.classify.llm.providers import (
    REQUEST_KEY_REJECTED_REASON,
    RequestKeyRejectedError,
)
from creek.classify.privacy_filter import recorded_override
from creek.config import CONFIG_LOAD_FAILURES, CreekConfig, load_vault_config
from creek.generate.ai_style.fingerprint import build_fingerprint, save_fingerprint
from creek.generate.decisions import generate_decisions, withheld_notice
from creek.generate.lexicon import generate_lexicon
from creek.generate.liminal_judge import (
    LiminalJudge,
    LiminalJudgmentRefusedError,
    liminal_judge_from_config,
)
from creek.generate.paradox import (
    PARADOX_EMBEDDINGS_UNAVAILABLE_REASON,
    ParadoxEmbeddingsUnavailableError,
    generate_paradoxes,
)
from creek.generate.synchronicity import (
    SYNCHRONICITY_EMBEDDINGS_UNAVAILABLE_REASON,
    SynchronicityEmbeddingsUnavailableError,
    generate_synchronicities,
)
from creek.generate.tags import TagGardenGenerator
from creek.generate.unnamed import UnnamedDigestGenerator
from creek.generate.voice import VoiceProfileGenerator
from creek.generate.voice_judge import VoiceJudgmentRefusedError
from creek.generate.wavelength import (
    PERIOD_HELP,
    ModeProfileGenerator,
    generate_phase_map,
    resolve_period,
)
from creek.link.embeddings import (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    EmbeddingLinker,
    EmbeddingModelUnavailableError,
)
from creek.surface_modes import REPORT_TYPES, nothing_written
from creek_mcp.audit import MCPAuditLog
from creek_mcp.config_refusal import config_unavailable_refusal
from creek_mcp.grounding_route import link_embedder
from creek_mcp.tier_ceiling import TierCeiling, refusal_response, to_privacy_override
from creek_mcp.tools.link import admitted_by_pin
from creek_mcp.tools.voice_profiles import voice_judge_for

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.classify.llm.request_key import RequestKey
    from creek.classify.privacy_filter import PrivacyTierOverride
    from creek.link.embeddings import TextEmbedder

TOOL_NAME = "creek.report"

logger = logging.getLogger(__name__)

_CONFIG_UNAVAILABLE_PREFIX: Final[str] = "report unavailable: "
"""How a refusal for an unloadable vault config opens; a type name follows (#2096)."""


_FIXED_REFUSALS: Final[dict[type[Exception], str]] = {
    ParadoxEmbeddingsUnavailableError: PARADOX_EMBEDDINGS_UNAVAILABLE_REASON,
    SynchronicityEmbeddingsUnavailableError: (
        SYNCHRONICITY_EMBEDDINGS_UNAVAILABLE_REASON
    ),
    RequestKeyRejectedError: REQUEST_KEY_REJECTED_REASON,
}
"""Failures a report answers with one fixed reason, and that reason."""


class _ConfigUnavailableError(Exception):
    """The served vault's config failed to load inside a report generator.

    Raised only by :func:`_vault_config`, so :func:`report_tool`'s catch for it
    covers the config read alone and never a generator's own ``OSError`` or
    ``ValueError``, which still escape as the bugs they are.

    Attributes:
        cause: What :func:`~creek.config.load_vault_config` raised.
    """

    def __init__(self, cause: Exception) -> None:
        """Carry *cause*, whose type name is all the refusal may say.

        Args:
            cause: The config-load failure.
        """
        super().__init__(type(cause).__name__)
        self.cause = cause


@dataclass(frozen=True)
class _ReportRequest:
    """Everything a report generator may need, in one shape.

    A uniform argument keeps :data:`_MCP_REPORTS` a plain ``{name: callable}``
    dict even though ``wavelength`` needs a period and the other ten do not.
    The alternative — a second dispatch path for the one type with an extra
    parameter — is the shape that let ``wavelength`` fall out of the surface
    inventory in the first place (#1027, #1253).

    Attributes:
        vault_path: Vault root.
        override: The caller's ceiling, already converted.
        period: The raw ``period`` argument; meaningful only to ``wavelength``.
        request_key: The writer's request-scoped key, or ``None``. It only
            picks the embedding route (:func:`_vector_route`).
    """

    vault_path: Path
    override: PrivacyTierOverride
    period: str | None
    request_key: RequestKey | None = None


@dataclass(frozen=True)
class _DecisionsWritten:
    """What the ``decisions`` report answers beyond its paths (#1511).

    The one report with something to say besides the files it wrote, so the one
    whose generator does not return a bare ``list[Path]``.

    Attributes:
        paths: One path per written Decision note, then one per archived one.
        withheld: How many fragments the unconditional intimate screen refused.
    """

    paths: list[Path]
    withheld: int


def _vault_config(request: _ReportRequest) -> CreekConfig:
    """Load *request*'s vault config — or ``CREEK_CONFIG``, if that is set.

    The name is a slight overstatement and the precedence is worth knowing:
    :func:`~creek.config.load_vault_config` consults ``CREEK_CONFIG`` *before*
    the vault's own file, so a server process that inherited that variable will
    rank one vault's exemplars under another vault's weighting. That is the
    established repo-wide behaviour — every caller of the shared resolver
    behaves identically — and #1313 deliberately did not change it.

    This wrapper survives the convergence in #1409 rather than being inlined,
    because it adapts the shared resolver to the :class:`_ReportRequest` shape
    the generator table is keyed on, and because the laziness below is a
    contract of this module rather than of the resolver.

    Resolution is lazy, per generator, rather than eager in ``report_tool``.
    That construction serves all eleven report types, eight of which read no
    config at all today; resolving there would turn a stale-but-harmless vault
    config into an unhandled ``ValidationError`` (``CreekConfig`` forbids
    extras) and a dangling ``CREEK_CONFIG`` into a ``FileNotFoundError`` on
    ``report_type="tags"``.

    ``warn_on_missing=False`` keeps the MCP surface quiet: a config-less vault
    is an ordinary case here, and the tool's contract is a structured
    response, not log noise.

    Args:
        request: The resolved report request.

    Returns:
        The vault's fully-validated :class:`~creek.config.CreekConfig`.

    Raises:
        _ConfigUnavailableError: When the config cannot load (#2096), so
            :func:`report_tool` refuses by type name without catching any
            generator's own failures.
    """
    try:
        return load_vault_config(request.vault_path)
    except CONFIG_LOAD_FAILURES as exc:
        raise _ConfigUnavailableError(exc) from exc


def _vector_route(request: _ReportRequest, config: CreekConfig) -> TextEmbedder | None:
    """Return the route the vault's saved vectors were written on (#2633).

    The bulk link pass's, as for ``creek.author`` and ``creek.mission``
    (:func:`~creek_mcp.grounding_route.link_embedder`). A hosted vault has no
    local model, so on the local route ``unnamed`` could embed nothing and
    ``paradox`` and ``synchronicity`` passed over every vector it had saved.

    Args:
        request: The resolved report request.
        config: The vault's configuration.

    Returns:
        The pool's or the writer-keyed embedder, or ``None`` for local.
    """
    return link_embedder(config.model_router, request.request_key)


def _liminal_judge(request: _ReportRequest) -> LiminalJudge:
    """Return the model that judges decisions and paradoxes on this surface.

    The vault's own ``classification`` routes under the model pin (#2160).

    Args:
        request: The resolved report request.

    Returns:
        The judge; its routes, possibly none, are resolved on first use.
    """
    return liminal_judge_from_config(_vault_config(request), admit=admitted_by_pin)


def _generate_tags(request: _ReportRequest) -> list[Path]:
    """Render the Tag Garden.

    Args:
        request: The resolved report request.

    Returns:
        The written garden path.
    """
    return [
        TagGardenGenerator(
            vault_path=request.vault_path,
            override=request.override,
        ).generate_garden(),
    ]


def _refuse_unjudged(unjudged: dict[str, VoiceJudgmentRefusedError]) -> None:
    """Raise the refusal of a register left unjudged, if any (#2161).

    Args:
        unjudged: Register to refusal, as the generator reported them.

    Raises:
        VoiceJudgmentRefusedError: The unavailable refusal before a failed
            call's, since no retry fixes the first.
    """
    refusals = sorted(unjudged.values(), key=lambda refusal: not refusal.unavailable)
    if refusals:
        raise refusals[0]


def _generate_voice(request: _ReportRequest) -> list[Path]:
    """Render the per-register voice profiles, and leave the samples alone.

    ``creek report --type voice`` also saves the samples under
    ``07-Voice/Register-Samples``, and removes the ones it no longer picks. An
    assistant may see fewer notes than the owner does, so doing the same here
    would remove samples the owner's own run had saved. That stays the owner's
    to do (#1204).

    Every profile is written with its measurements; a register no model
    judged then refuses the call (#2161).

    Args:
        request: The resolved report request.

    Returns:
        One path per rendered profile.
    """
    config = _vault_config(request)
    unjudged: dict[str, VoiceJudgmentRefusedError] = {}
    written = VoiceProfileGenerator(
        override=request.override,
        audience_weighting=config.voice_audience_weighting,
        judge=voice_judge_for(config, None),
        on_unjudged=unjudged.__setitem__,
    ).generate_all_profiles(request.vault_path)
    _refuse_unjudged(unjudged)
    return written


def _generate_lexicon(request: _ReportRequest) -> list[Path]:
    """Render the voice glossary and metaphor index (#580).

    Args:
        request: The resolved report request.

    Returns:
        One path per rendered lexicon page.
    """
    _lexicon, written_paths = generate_lexicon(
        request.vault_path,
        override=request.override,
        judge=voice_judge_for(_vault_config(request), None),
    )
    return written_paths


def _generate_decisions(request: _ReportRequest) -> _DecisionsWritten:
    """Draft Decision notes from decision-signalling fragments (#581).

    ``DecisionsReport.withheld`` — the count ``creek report --type decisions``
    prints on stdout since #1487 — travels with the paths, so an agent can tell
    "no candidates" from "candidates were refused" (#1511).
    ``_admitted_decision_fragments`` evaluates the tier ceiling *before* the
    intimate screen, so a fragment the ceiling already refused is never
    counted: the field is structurally zero at every ceiling below
    ``intimate``. It can be nonzero at ``ceiling=intimate`` as well as
    ``ceiling=all`` — ``tier_within_override`` admits a tier when its rank is
    ``<=`` the ceiling's, and ``intimate`` ranks equal to itself, so an
    intimate (or fail-closed keyless) fragment clears the ceiling and then
    meets the unconditional screen. So the count never tells a caller about a
    tier its own ceiling refuses.

    The notes the run archived (#2137) are announced beside the ones it
    wrote: each is a path this call changed, under the same ceiling, since
    the pass archives only notes whose source fragment the ceiling admitted.

    Args:
        request: The resolved report request.

    Returns:
        The written and archived paths, and the withheld count.
    """
    report = generate_decisions(
        request.vault_path,
        override=request.override,
        judge=_liminal_judge(request),
    )
    return _DecisionsWritten(
        paths=[*report.notes, *report.archived], withheld=report.withheld
    )


def _generate_rhetorical_patterns(request: _ReportRequest) -> list[Path]:
    """Render the per-register rhetorical-move notes (#582).

    The moves are the model's (#2161); a register no model judged gets no
    note and refuses the call.

    Args:
        request: The resolved report request.

    Returns:
        One path per rendered note.
    """
    config = _vault_config(request)
    unjudged: dict[str, VoiceJudgmentRefusedError] = {}
    written = VoiceProfileGenerator(
        override=request.override,
        audience_weighting=config.voice_audience_weighting,
        judge=voice_judge_for(config, None),
        on_unjudged=unjudged.__setitem__,
    ).generate_rhetorical_patterns(request.vault_path)
    _refuse_unjudged(unjudged)
    return written


def _generate_mode_profiles(request: _ReportRequest) -> list[Path]:
    """Render the per-mode engagement profiles (#583).

    Args:
        request: The resolved report request.

    Returns:
        One path per rendered profile.
    """
    return ModeProfileGenerator().generate_mode_profiles(
        request.vault_path,
        override=request.override,
    )


def _generate_wavelength(request: _ReportRequest) -> list[Path]:
    """Write the descriptive wavelength phase-map for the requested period.

    Shares :func:`creek.generate.wavelength.generate_phase_map` with ``creek
    report --type wavelength`` so the two surfaces cannot disagree about the
    corpus, the emptiness check, or the weekly/monthly choice.

    Args:
        request: The resolved report request.

    Returns:
        The written phase-map path, or an empty list when no admitted fragment
        carries a classified wavelength phase — a genuine "nothing to report",
        not a failure. Also empty when the period does not parse, which
        :func:`report_tool` refuses before reaching here; the branch is
        defensive so a future caller cannot get a silent misdated map.
    """
    resolved = resolve_period(request.period)
    if resolved is None:
        return []
    mode, anchor = resolved
    written = generate_phase_map(
        request.vault_path,
        mode=mode,
        anchor=anchor,
        override=request.override,
    )
    return [] if written is None else [written]


def _generate_unnamed(request: _ReportRequest) -> list[Path]:
    """Write this week's Unnamed digest.

    Args:
        request: The resolved report request.

    Returns:
        The written digest path.
    """
    config = _vault_config(request)
    generator = UnnamedDigestGenerator(
        embedding_linker=EmbeddingLinker(
            config.embeddings, embedder=_vector_route(request, config)
        ),
        override=request.override,
    )
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    return [generator.generate_weekly_digest(request.vault_path, week_start)]


def _generate_fingerprint(request: _ReportRequest) -> list[Path]:
    """Build and persist the voice fingerprint (FEAT-040.2).

    Args:
        request: The resolved report request.

    Returns:
        The written fingerprint path, or an empty list when the vault holds no
        self-authored fragment to build one from.
    """
    config = _vault_config(request)
    fingerprint = build_fingerprint(
        request.vault_path,
        config.ai_style,
        audience_weighting=config.voice_audience_weighting,
        override=request.override,
    )
    if fingerprint.fragment_count == 0:
        return []
    return [save_fingerprint(fingerprint, request.vault_path, config.ai_style)]


def _generate_paradox(request: _ReportRequest) -> list[Path]:
    """Write Paradox notes for contradictory fragment pairs (#711).

    Args:
        request: The resolved report request.

    Returns:
        One path per written note; empty when no contradictory pair is found.
    """
    config = _vault_config(request)
    return generate_paradoxes(
        request.vault_path,
        config.embeddings,
        judge=liminal_judge_from_config(config, admit=admitted_by_pin),
        cross_level=config.lint.paradox_cross_level,
        override=request.override,
        embedder=_vector_route(request, config),
    )


def _generate_synchronicity(request: _ReportRequest) -> list[Path]:
    """Write Synchronicity notes for pairs a model calls coincidences (#2238).

    The model is the vault's ``classification`` route under the model pin,
    as for the paradox report; a refusal surfaces as the tool's refusal.

    Args:
        request: The resolved report request.

    Returns:
        One path per written note; empty when no pair qualifies.
    """
    config = _vault_config(request)
    return generate_synchronicities(
        request.vault_path,
        config.embeddings,
        judge=liminal_judge_from_config(config, admit=admitted_by_pin),
        override=request.override,
        embedder=_vector_route(request, config),
    )


_MCP_REPORTS: Final[
    dict[str, Callable[[_ReportRequest], list[Path] | _DecisionsWritten]]
] = {
    "tags": _generate_tags,
    "unnamed": _generate_unnamed,
    "voice": _generate_voice,
    "fingerprint": _generate_fingerprint,
    "decisions": _generate_decisions,
    "lexicon": _generate_lexicon,
    "rhetorical-patterns": _generate_rhetorical_patterns,
    "mode-profiles": _generate_mode_profiles,
    "paradox": _generate_paradox,
    "synchronicity": _generate_synchronicity,
    "wavelength": _generate_wavelength,
}
"""One entry per :data:`creek.surface_modes.REPORT_TYPES` name.

``tests/test_mcp_write_tools.py`` asserts the two sets are equal, which is what
turns a CLI report type added without an MCP branch into a failing build rather
than a type an agent is told does not exist.
"""


def _withheld_fields(withheld: int) -> dict[str, Any]:
    """Return what a ``decisions`` answer says about withheld fragments (#1511).

    A count and the one fixed wording built from it
    (:func:`~creek.generate.decisions.withheld_notice`, shared with the CLI and
    the log) — never a fragment id, title or path.

    Args:
        withheld: How many fragments the intimate screen refused.

    Returns:
        ``withheld``, always, and ``notice`` when it is not zero.
    """
    notice = withheld_notice(withheld)
    fields: dict[str, Any] = {"withheld": withheld}
    if notice is not None:
        fields["notice"] = notice
    return fields


def _written(
    outcome: list[Path] | _DecisionsWritten,
) -> tuple[list[Path], dict[str, Any]]:
    """Split a generator's answer into its paths and its extra response keys.

    Args:
        outcome: What an :data:`_MCP_REPORTS` entry returned.

    Returns:
        The written paths, and the keys only this report type carries.
    """
    if isinstance(outcome, _DecisionsWritten):
        return outcome.paths, _withheld_fields(outcome.withheld)
    return outcome, {}


def report_tool(
    *,
    vault_path: Path,
    report_type: str = "tags",
    period: str | None = None,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
    request_key: RequestKey | None = None,
) -> dict[str, Any]:
    """Generate the requested report and return its written path(s).

    Reports iterate vault content internally rather than operating on a
    caller-supplied fragment list, so ``affected_fragment_ids`` is the
    empty list and ``created_path`` carries the rendered file location.
    The two refusals — unknown type, unparseable period — both come before
    the ceiling is converted and before the vault is touched, so a refused
    call writes nothing at all, not even an audit entry.

    A third comes after the vault is read and before anything is written:
    ``unnamed`` embeds the week's titles before it writes its digest or
    history record, on the vault's own route (:func:`_vector_route`), so a
    local model that cannot load, or a hosted route that did not answer for
    every note it may see, answers the fixed
    :data:`~creek.link.embeddings.EMBEDDING_MODEL_UNAVAILABLE_REASON` rather
    than letting the exception's message — model name, cache directory, the
    loader's own error — reach the client through FastMCP (#2065). It, too,
    writes no audit entry. A writer's key its vendor refused answers
    :data:`~creek.classify.llm.providers.REQUEST_KEY_REJECTED_REASON` there.
    ``paradox`` and ``synchronicity`` read only the parquet cache, in the same
    route's vector space, and embed nothing, so they cannot reach either.

    A fourth sits in the same place: the eight types that read the vault config
    (``voice``, ``lexicon``, ``rhetorical-patterns``, ``decisions``,
    ``unnamed``, ``fingerprint``, ``paradox``, ``synchronicity``) refuse a
    config that cannot load as ``report unavailable: <TypeName>`` (#2096),
    again before any write and with no audit entry. The other three read no
    config and are unaffected. ``lexicon`` joined them in #2161 and
    ``decisions`` in #2160: their model routes are the vault's.

    A sixth is the decisions and paradox judgment (#2160): both are judged by
    a model (the same routes), ``decisions`` now reads the vault config, and a
    run with candidates and no model refuses with the judge's fixed reason;
    ``paradox`` with no cached embeddings refuses with
    :data:`~creek.generate.paradox.PARADOX_EMBEDDINGS_UNAVAILABLE_REASON`.
    Neither writes anything first. ``synchronicity`` refuses the same two ways
    (#2238, #2633).

    A fifth is the voice judgment (#2161): ``voice``, ``lexicon`` and
    ``rhetorical-patterns`` are judged by a model (the vault's
    ``classification`` routes under the model pin), and a register no model
    judged refuses the call with the judge's fixed reason. ``voice`` writes
    every profile's measurements first; the other two write nothing.

    The audit entry those refusals leave out is ``audit/mcp.jsonl``'s. A call
    above ``open`` that got as far as the notes adds one entry to
    ``audit/privacy.jsonl``, refused or not, with an empty id list (#2616).

    Args:
        vault_path: Vault root.
        report_type: One of :data:`creek.surface_modes.REPORT_TYPES`.
        period: Required by ``wavelength`` and ignored by every other type —
            ``"weekly"``, ``"monthly"``, an ISO week (``YYYY-Www``) or a month
            (``YYYY-MM``).
        privacy_tier_ceiling: The caller's ceiling (#968).
        consumer: Audit-trail attribution.
        request_key: The writer's request-scoped key, or ``None``. It only
            picks the embedding route, as it does for ``creek.mission``. The
            server hands a key to neither tool today
            (:data:`~creek_mcp.httpapi.mcp_request_key.REQUEST_KEY_TOOLS`).

    Returns:
        The ``"ok"`` envelope with ``report_paths``, or a structured refusal.
        A ``decisions`` answer also carries ``withheld``, how many fragments
        the unconditional intimate screen refused, and a ``notice`` explaining
        it when that is not zero (#1511). Every other type omits both.
    """
    if report_type not in REPORT_TYPES:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=(
                f"unsupported report_type {report_type!r}; "
                f"valid types: {', '.join(REPORT_TYPES)}"
            ),
        )
    if report_type == "wavelength" and resolve_period(period) is None:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=(
                f"report_type 'wavelength' needs a period — {PERIOD_HELP}; "
                f"got {period!r}"
            ),
        )
    override = to_privacy_override(privacy_tier_ceiling)
    try:
        # No ids: a report surveys the whole vault, so its entry records the
        # run and names the type, exactly as ``creek report``'s does (#1281).
        with recorded_override(
            vault_path=vault_path,
            command=f"{TOOL_NAME}.{report_type}",
            operator=consumer,
            override=override,
            before_reading=(_ConfigUnavailableError,),
        ):
            written_paths, extra_fields = _written(
                _MCP_REPORTS[report_type](
                    _ReportRequest(
                        vault_path=vault_path,
                        override=override,
                        period=period,
                        request_key=request_key,
                    ),
                )
            )
    except EmbeddingModelUnavailableError as exc:
        # Type name in the message, the engine's detail on the traceback only.
        logger.exception(
            "report %s refused as unavailable: %s", report_type, type(exc).__name__
        )
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=EMBEDDING_MODEL_UNAVAILABLE_REASON,
        )
    except (VoiceJudgmentRefusedError, LiminalJudgmentRefusedError) as exc:
        # Fixed text only (#2161). ``voice`` wrote its measurements first and
        # is not audited, like every other refusal of this tool.
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=exc.reason,
        )
    except tuple(_FIXED_REFUSALS) as exc:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=_FIXED_REFUSALS[type(exc)],
        )
    except _ConfigUnavailableError as exc:
        # Every config-reading generator reads before it writes, so a refusal
        # here leaves no file and, like the others, no audit entry (#2096).
        return config_unavailable_refusal(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            prefix=_CONFIG_UNAVAILABLE_PREFIX,
            exc=exc.cause,
        )
    if not written_paths:
        withheld = extra_fields.get("withheld", 0)
        reason = nothing_written(report_type, withheld=withheld)
        extra_fields["nothing_written"] = reason
    relative_paths = [str(p.relative_to(vault_path)) for p in written_paths]
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={"report_type": report_type},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
        created_path=relative_paths[0] if relative_paths else None,
        created_tier=None,
        affected_fragment_ids=[],
    )
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "report_type": report_type,
        "report_paths": relative_paths,
    } | extra_fields
