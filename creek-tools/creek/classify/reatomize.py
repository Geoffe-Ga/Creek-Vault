"""Verdict-driven re-atomization orchestrator (FEAT-023).

Drives the FEAT-021 zoom-in splitter: when the model returns no verdict for
a unit, or a verdict leaving a required dimension ``unclassified``, this
orchestrator decides whether carving the unit finer can help, splits it,
classifies the new units, and recurses. Recursion stops when a unit is
accepted, hits a terminal level (``sentence`` or
``session``), reaches the per-config max-depth ceiling, or lands on a
fragment the splitter is the wrong tool for.

That last case is what the zoom-out twin left behind. Chat messages at
message/exchange grain were once meant to be stitched into coarser
parents by FEAT-022; issue #1342 retired that operator (ADR-0011)
because no production path ever invoked it, so those fragments now stop
with ``no_operator`` — see :data:`StopReason`. Short messages are joined
before any of this, by :mod:`creek.classify.join_pass` (ADR-0023).

Every unit is classified by the model or left unclassified (#2157). The
keyword classifier's confidence score that used to decide acceptance, and the
``confidence_threshold`` it was compared to, are deleted (epic #2155: "I'd
rather fail than pass on keywords and rules").

A leaf that still won't classify is honestly recorded as
``unclassified`` — exactly the philosophy the rest of the pipeline
already honours, expressed structurally instead of as a single failed
verdict on a too-large or too-small unit.

Pure transform: the orchestrator returns a :class:`ClassificationTree`
and never touches disk. Callers (the CLI, batch scripts) walk the tree
to persist its nodes; that separation keeps the unit tests fast and
the persistence concern reusable.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from itertools import islice
from typing import TYPE_CHECKING, Literal

from creek.atomize.split import (
    SentenceTokenizer,
    cut,
    default_sentence_tokenizer,
    split,
)
from creek.classify.tags_pass import apply_tags, extract
from creek.classify.turns import CutUnansweredError, agreed
from creek.ingest.base import IngestedFragment
from creek.models import (
    Dosage,
    Fragment,
    FragmentLevel,
    Frequency,
    Phase,
    PraxisPotential,
    SourcePlatform,
)

if TYPE_CHECKING:
    from creek.config import ClassificationConfig

__all__ = [
    "ClassificationTree",
    "Classifier",
    "Direction",
    "ReatomizeConfig",
    "StopReason",
    "bubble_up_weighted",
    "choose_direction",
    "choose_intelligent_unit",
    "classify_reatomize",
    "without_own_phase",
]

Direction = Literal["split", "none"]
DirectionOverride = Literal["auto", "split"]

StopReason = Literal[
    "accepted",
    "terminal",
    "max_depth",
    "disabled",
    "no_decomposition",
    "no_operator",
    "split",
    "turned",
]
"""Why the orchestrator stopped recursing on a given subtree.

Every token here must have a producer a production run can actually
reach. That is a standing requirement, not an observation: downstream
dashboards and export queues gate on this string, so a token nothing
emits is a promise the pipeline cannot keep. Three tokens named
zoom-out outcomes whose only emitters were themselves uncalled; issue
#1342 removed them along with the operator.

Leaf reasons (``children`` is empty):

``accepted``: the model returned a verdict that names a frequency.
``terminal``: at a level the splitter refuses to decompose
(sentence / session).
``max_depth``: hit :attr:`ReatomizeConfig.max_depth`.
``disabled``: the run was opt-out; no recursion attempted.
``no_decomposition``: the splitter ran and returned no children.
``no_operator``: :func:`choose_direction` answered ``"none"`` — the
fragment's source and level call for zoom-out, and Creek has no
zoom-out operator (retired, issue #1342). An honest leaf, not a
failure: nothing was attempted, because nothing could be. This is the
only producer of the reason, and ``"none"`` is its only cause, so the
two names move together or not at all.

Internal reasons (``children`` is non-empty):

``split``: parent was decomposed by the FEAT-021 zoom-in splitter.
``turned``: the parent was cut where its writer's phase changes (#2588).
"""

Classifier = Callable[[IngestedFragment], tuple[IngestedFragment, bool]]
"""Callable contract for FEAT-023 classification.

Takes an :class:`IngestedFragment` (fragment metadata + body) and returns
the fragment paired with whether the model gave it a verdict: the model's
classification and ``True``, or the fragment unchanged and ``False`` when the
call produced nothing. The shape stays simple so tests can mock it with a
closure and production code adapts the
:class:`~creek.classify.llm.LLMClassifier` through a thin wrapper.
"""

FindTurns = Callable[[IngestedFragment], list[IngestedFragment]]
"""Returns a note's parts, cut where its writer's phase changes (#2588).

Each part carries the phase that its turn showed. An empty list says that the
phase never changes.
"""

_CHAT_PLATFORMS: frozenset[SourcePlatform] = frozenset(
    {
        SourcePlatform.DISCORD,
        SourcePlatform.CLAUDE,
        SourcePlatform.CHATGPT,
    },
)
"""Source platforms whose ``document``-level units are chat messages.

Slack is named in the FEAT-023 spec but is not yet enumerated in
:class:`SourcePlatform`; it will join this set once added.
"""

_TERMINAL_LEVELS: frozenset[FragmentLevel] = frozenset({"sentence", "session"})
"""Levels that resist further re-atomization in either direction."""


@dataclass(frozen=True)
class ClassificationTree:
    """Recursive output of :func:`classify_reatomize`.

    Each node carries the classified fragment, whether the model gave it a
    verdict, the reason recursion stopped (or ``"split"`` when the node
    has children), and the sub-trees produced.
    ``frozen=True`` so callers can hash or set-membership-test nodes
    without surprise.

    Attributes:
        fragment: Classified fragment (frontmatter + body).
        verdict: Whether the model returned a verdict for this fragment.
        stop_reason: Why recursion ended at this node, or how it
            continued (``split``) when ``children`` is non-empty.
        children: Sub-trees produced by re-atomization.
        depth: Distance from the root the caller invoked the
            orchestrator at (root is 0). Recorded so a downstream
            renderer or test can assert depth-bounded recursion
            without re-walking the tree.
    """

    fragment: IngestedFragment
    verdict: bool
    stop_reason: StopReason
    children: tuple[ClassificationTree, ...] = ()
    depth: int = 0


@dataclass
class ReatomizeConfig:
    """Runtime knobs for :func:`classify_reatomize`.

    Mirrors the four ``classification.reatomize_*`` YAML fields but
    keeps runtime-only fields (operator hooks, tokenizer) out of the
    user-facing config schema.

    Attributes:
        enabled: Master switch. ``False`` short-circuits to a single
            classify pass per fragment (mirrors the legacy engine).
            Default ``False`` per FEAT-023's "opt-in for v1" framing.
        max_depth: Recursion ceiling counted from the root (depth 0).
        direction: ``"auto"`` (heuristic) or ``"split"`` — overrides
            :func:`choose_direction`.
        sentence_tokenizer: Forwarded into the FEAT-021 splitter for
            paragraph→sentence transitions.
    """

    enabled: bool = False
    # Deliberately not validated with ge=1 (unlike
    # ``ClassificationConfig.reatomize_max_depth``): the runtime knob
    # accepts 0 so tests can short-circuit recursion at the root, and
    # the CLI path projects from ``ClassificationConfig`` which already
    # enforces the user-facing floor.
    max_depth: int = 4
    direction: DirectionOverride = "auto"
    sentence_tokenizer: SentenceTokenizer = field(
        default=default_sentence_tokenizer,
    )

    @classmethod
    def from_classification_config(
        cls,
        config: ClassificationConfig,
    ) -> ReatomizeConfig:
        """Project the FEAT-023 knobs out of a :class:`ClassificationConfig`.

        Args:
            config: Loaded vault classification config.

        Returns:
            A ready-to-use :class:`ReatomizeConfig`.
        """
        return cls(
            enabled=config.reatomize,
            max_depth=config.reatomize_max_depth,
            direction=config.reatomize_direction,
        )


def classify_reatomize(
    fragment: IngestedFragment,
    classifier: Classifier,
    *,
    config: ReatomizeConfig,
    find_turns: FindTurns | None = None,
    judged: bool | None = None,
    _depth: int = 0,
) -> ClassificationTree:
    """Classify ``fragment`` and recursively re-atomize when uncertain.

    Implements the FEAT-023 algorithm:

    1. Classify the fragment.
    2. If accepted (the model gave a verdict that names a frequency), cut it
       where its writer's phase changes (#2588), or return a leaf when it
       doesn't. An open phase says that nothing in the text shows how its
       writer is. That is an answer, and splitting would only ask it again of
       every sentence (#2587).
    3. Otherwise ask :func:`choose_direction` whether the splitter
       applies (``split``) or no operator does (``none``); on ``split``,
       decompose and recurse on the children.
    4. Stop on terminal levels, ``max_depth``, empty decomposition, or
       a fragment no surviving operator fits (``no_operator``).

    Idempotency: re-running on byte-identical input yields a tree of
    identical shape because the splitter is deterministic and the
    classifier-driven branches collapse to the same shape when the
    fragments are unchanged.

    Args:
        fragment: Root fragment to classify.
        classifier: Callable returning ``(classified, verdict)``.
        config: Per-run knobs.
        find_turns: Asks the model where the note's phase changes. ``None``
            accepts a note as one piece.
        judged: Whether the model gave ``fragment`` a verdict, when it was
            already asked. ``None`` asks it.
        _depth: Internal recursion counter; callers should not pass.

    Returns:
        A :class:`ClassificationTree` rooted at ``fragment``.
    """
    if judged is None:
        classified, verdict = classifier(fragment)
    else:
        classified, verdict = fragment, judged

    if not config.enabled:
        return _leaf(classified, "disabled", _depth, verdict=verdict)
    if _is_accepted(classified.fragment, verdict=verdict):
        turned = _cut_at_turns(classified, classifier, config, find_turns)
        return turned or _leaf(classified, "accepted", _depth, verdict=verdict)
    if classified.fragment.level in _TERMINAL_LEVELS:
        return _leaf(classified, "terminal", _depth, verdict=verdict)
    if _depth >= config.max_depth:
        return _leaf(classified, "max_depth", _depth, verdict=verdict)

    direction = choose_direction(classified.fragment, config.direction)
    if direction == "none":
        return _leaf(classified, "no_operator", _depth, verdict=verdict)
    return _zoom_in(classified, classifier, config, _depth, verdict=verdict)


def choose_direction(
    fragment: Fragment,
    override: DirectionOverride = "auto",
) -> Direction:
    """Pick a re-atomization direction for ``fragment``.

    Honours an explicit ``override`` first, then routes by
    ``source.platform`` and structural ``level`` per the FEAT-023
    heuristic: chat sources (``discord`` / ``claude`` / ``chatgpt``) at
    a chat-level (``document`` = message, ``exchange``) get ``"none"``;
    every other combination — document sources at top levels, finer
    carved levels at any source, the unknown-platform fallback — zooms
    **in** with ``"split"``.

    Why ``"none"`` rather than falling through to ``"split"``: the
    chat-level branch was the zoom-out branch, and the FEAT-022
    zoom-out operator was retired by issue #1342 (ADR-0011) for having
    no production caller. Creek now has no operator for that case, and
    saying so is the behaviour-preserving answer. Splitting instead
    would change what the pipeline does on real vaults in two ways: a
    chat one-liner carves into nothing, which is merely a differently
    named leaf; but a long chat turn carves into paragraphs, and every
    one of those children is a new file the vault did not have before.
    Where the retired branch persisted nothing, ``"split"`` would start
    minting fragments. ``"none"`` keeps the fragment exactly as it is
    and lets the caller record an honest ``no_operator`` leaf.

    Args:
        fragment: Fragment whose source + level drive the heuristic.
        override: ``"auto"`` (use heuristic) or ``"split"`` to bypass
            it. There is no override for ``"none"``: it is a statement
            about which operators exist, not a strategy to select.

    Returns:
        ``"split"`` or ``"none"``.
    """
    if override != "auto":
        return override

    # FragmentSource uses ``use_enum_values=True``, so ``platform`` is the
    # enum's string value at this point — feed it back through the enum
    # to compare set-membership without leaning on string literals.
    platform = SourcePlatform(fragment.source.platform)
    level = fragment.level

    if platform in _CHAT_PLATFORMS and level in {"document", "exchange"}:
        return "none"
    # Document-source top levels, paragraph/subsection at any source, and
    # the unknown-platform fallback all default to ``split``: carving
    # material that really is carvable can at worst return no children
    # and become an honest leaf.
    return "split"


# ---- Internals --------------------------------------------------------------


def _leaf(
    fragment: IngestedFragment,
    stop_reason: StopReason,
    depth: int,
    *,
    verdict: bool,
) -> ClassificationTree:
    """Build a leaf node — exists to keep the ``classify_reatomize`` body terse."""
    return ClassificationTree(
        fragment=fragment,
        verdict=verdict,
        stop_reason=stop_reason,
        depth=depth,
    )


def _is_accepted(fragment: Fragment, *, verdict: bool) -> bool:
    """Return ``True`` when ``fragment`` clears the FEAT-023 accept bar.

    A fragment is accepted iff the model gave it a verdict that names its
    primary frequency, which every text has. A phase is left open on purpose
    when the text shows nothing of its writer (#2582), so an open one is no
    doubt to resolve (#2587). The other dimensions
    (mode, orientation, dosage) may remain ``unclassified``; they are governed
    by the LLM's own per-dimension floor (see
    :attr:`creek.config.LLMConfig.unclassified_threshold`), and forcing them
    through re-atomization would over-fire.

    The keyword classifier's confidence score was the other half of this bar
    until #2157 deleted it. The verdict replaces it: a unit the model could
    not classify at all is not accepted on dimensions it merely inherited.

    **An inherited dimension still counts when the model did answer (issue
    #1422).** A split child is a ``parent.model_copy`` overriding only
    identity and structure (``creek/atomize/split.py``), so its frequency
    may arrive already populated, from the parent. The model's
    verdict for the child merges over them; a dimension it is silent about
    keeps the parent's value, which describes the register the passage was
    written in. Requiring a derived value would keep splitting until the
    splitter ran out of material, for no information
    (``tests/test_reatomize.py::TestInheritedDimensionsBoundRecursion``).

    Args:
        fragment: The classified fragment.
        verdict: Whether the model returned a verdict for it.

    Returns:
        Whether recursion stops here as ``accepted``.
    """
    return verdict and fragment.frequency.primary != Frequency.UNCLASSIFIED.value


def _unmarked(part: IngestedFragment, note: IngestedFragment) -> IngestedFragment:
    """Return *part* without what the model or a hashtag said of all of *note*.

    A part starts as a copy of its note. The phase, the feelings, the practice
    and the hashtags are each somewhere in the note, and not in every part of
    it (#2621). A tag that isn't in the note's text was put there by the owner
    or the source, and stays.
    """
    own = _of_its_own(part, note)
    return _with_open_phase(own)


def _of_its_own(part: IngestedFragment, note: IngestedFragment) -> IngestedFragment:
    """Return *part* without the feelings, practice and hashtags of *note*."""
    theirs = extract(note.body)
    fragment = part.fragment.model_copy(
        update={
            "emotional_texture": [],
            "praxis_potential": PraxisPotential.NONE.value,
            "praxis_explanation": None,
            "tags": [tag for tag in part.fragment.tags if tag not in theirs],
        }
    )
    return IngestedFragment(fragment=fragment, body=part.body)


def _with_own_tags(part: IngestedFragment) -> IngestedFragment:
    """Return *part* with the hashtags in its own words."""
    return IngestedFragment(
        fragment=apply_tags(part.fragment, part.body), body=part.body
    )


def _all_below(trees: Iterable[ClassificationTree]) -> Iterator[IngestedFragment]:
    """Yield the parts at the top of *trees* and every part below them."""
    for tree in trees:
        yield tree.fragment
        yield from _all_below(tree.children)


def _practised_below(
    note: IngestedFragment, parts: Iterable[IngestedFragment]
) -> IngestedFragment:
    """Return *note* without a practice that one of its *parts* holds.

    It is filed from the part. Filed from the note as well, it would be there
    twice (#2621).
    """
    explicit = PraxisPotential.EXPLICIT.value
    if all(part.fragment.praxis_potential != explicit for part in parts):
        return note
    none = {"praxis_potential": PraxisPotential.NONE.value}
    fragment = note.fragment.model_copy(update=none)
    return IngestedFragment(fragment=fragment, body=note.body)


def _with_open_phase(note: IngestedFragment) -> IngestedFragment:
    """Return *note* with no phase or dosage of its own."""
    return IngestedFragment(fragment=without_own_phase(note.fragment), body=note.body)


def without_own_phase(fragment: Fragment) -> Fragment:
    """Return *fragment* with its phase and dosage open.

    A note that was cut has none of its own: its parts carry them (#2588).
    """
    wavelength = fragment.wavelength.model_copy(
        update={
            "phase": Phase.UNCLASSIFIED.value,
            "dosage": Dosage.UNCLASSIFIED.value,
        }
    )
    return fragment.model_copy(update={"wavelength": wavelength})


def _joined(
    note: IngestedFragment,
    turned: list[IngestedFragment],
    classifier: Classifier,
) -> list[IngestedFragment]:
    """Sort the parts of *note*, and join those that turn out to be one.

    :func:`~creek.classify.turns.agreed` says which neighbours are one part.

    A joined part takes the verdict of its longest member in that phase. It is
    not sorted once more: both looks at its members agreed on the phase, and a
    third one, at the longer text, now and then undid the cut (#2594).

    Args:
        note: The note that is cut.
        turned: Its parts, each in the phase that its turn showed.
        classifier: Sorts one part.

    Returns:
        The parts that are left.

    """
    judged = _sorted_parts(note, turned, classifier)
    found = agreed(
        [_phase_of(part) for part in turned],
        [_phase_of(part) for part in judged],
    )
    places = iter(judged)
    held = [(phase, list(islice(places, size))) for phase, size in found]
    texts = ["\n\n".join(part.body for part in some) for _, some in held]
    result: list[IngestedFragment] = []
    for piece, (phase, some) in zip(cut(note, texts), held, strict=True):
        part = _best_named(some, phase)
        named = {"id": piece.fragment.id, "title": piece.fragment.title}
        fragment = apply_tags(part.fragment.model_copy(update=named), piece.body)
        result.append(IngestedFragment(fragment=fragment, body=piece.body))
    return result


def _sorted_parts(
    note: IngestedFragment, turned: list[IngestedFragment], classifier: Classifier
) -> list[IngestedFragment]:
    """Return the parts of *note*, each sorted by itself.

    Raises:
        CutUnansweredError: When the model gave one of them no verdict.
    """
    asked = [classifier(_unmarked(part, note)) for part in turned]
    if not all(verdict for _part, verdict in asked):
        msg = "the model did not sort every part of a note"
        raise CutUnansweredError(msg)
    return [part for part, _verdict in asked]


def _best_named(judged: list[IngestedFragment], phase: Phase) -> IngestedFragment:
    """Return the longest of *judged* that is in *phase*, or the longest of all."""
    showing = [part for part in judged if _phase_of(part) == phase]
    return max(showing or judged, key=lambda part: len(part.body))


def _phase_of(note: IngestedFragment) -> Phase:
    """Return the phase *note* is in."""
    return Phase(note.fragment.wavelength.phase)


def _cut_at_turns(
    note: IngestedFragment,
    classifier: Classifier,
    config: ReatomizeConfig,
    find_turns: FindTurns | None,
) -> ClassificationTree | None:
    """Return *note* cut where its phase changes, or ``None`` to leave it whole.

    Two looks have to agree. The model first says how the writer is in each
    passage, and then each part is sorted by itself (:func:`_joined`). When
    fewer than two different phases are left, nothing is cut.

    A cut note keeps its frequency and has no phase or dosage of its own: its
    parts carry them. A note that is itself a part, or was cut before, is left
    as it is, and so is one that :func:`choose_direction` would not split.
    """
    fragment = note.fragment
    if (
        find_turns is None
        or fragment.parent_id is not None
        or fragment.child_ids
        or choose_direction(fragment, config.direction) == "none"
    ):
        return None
    sorted_parts = _joined(note, find_turns(note), classifier)
    phases = {_phase_of(part) for part in sorted_parts}
    if len(phases - {Phase.UNCLASSIFIED}) < 2:
        return None
    return ClassificationTree(
        fragment=_practised_below(_with_open_phase(note), sorted_parts),
        verdict=True,
        stop_reason="turned",
        children=tuple(
            _leaf(part, "accepted", 1, verdict=True) for part in sorted_parts
        ),
    )


def _zoom_in(
    classified: IngestedFragment,
    classifier: Classifier,
    config: ReatomizeConfig,
    depth: int,
    *,
    verdict: bool,
) -> ClassificationTree:
    """Run the FEAT-021 splitter and recurse on every child."""
    children = split(classified, sentence_tokenizer=config.sentence_tokenizer)
    if not children:
        return _leaf(classified, "no_decomposition", depth, verdict=verdict)
    sub_trees = tuple(
        classify_reatomize(
            _with_own_tags(_of_its_own(child, classified)),
            classifier,
            config=config,
            _depth=depth + 1,
        )
        for child in children
    )
    return ClassificationTree(
        fragment=_practised_below(classified, _all_below(sub_trees)),
        verdict=verdict,
        stop_reason="split",
        children=sub_trees,
        depth=depth,
    )


# ---- Weighted bubble-up ----------------------------------------------------


def bubble_up_weighted(tree: ClassificationTree) -> ClassificationTree:
    """Recursively roll up children's weighted classifications onto parents.

    Walks the tree depth-first, combining each non-leaf node's
    children via :func:`creek.classify.holonic.combine` (which
    enforces the conviction x confidence contract — length is never
    the default mass) and stamping the combined
    :class:`~creek.classify.weighted.WeightedFragmentClassification`
    onto the parent fragment's :attr:`weighted` field. Leaves flow
    through unchanged.

    Children whose :attr:`Fragment.weighted` is ``None`` are excluded
    from the combine; they do not pollute the parent's profile. When
    every child's weighted is ``None``, the parent's weighted stays
    ``None`` too (honest "no signal" rather than fabricating one).

    Args:
        tree: The classification tree produced by
            :func:`classify_reatomize`. Each leaf is expected to
            already carry a :attr:`Fragment.weighted` populated by
            the LLM classifier; missing ``weighted`` is treated as
            "no signal" and skipped.

    Returns:
        A new tree with every internal node's
        :attr:`Fragment.weighted` derived from its children's
        weighted profiles. Leaves are returned unchanged.
    """
    # Local import dodges the cycle that would otherwise form via
    # creek.models -> creek.classify.weighted -> creek.classify.holonic
    # at module load; reatomize itself is loaded after models so this is fine.
    from creek.classify.holonic import combine

    if not tree.children:
        return tree

    bubbled_children = tuple(bubble_up_weighted(child) for child in tree.children)

    weighted_inputs = [
        child.fragment.fragment.weighted
        for child in bubbled_children
        if child.fragment.fragment.weighted is not None
    ]
    if not weighted_inputs:
        # No contributing children — leave the parent's ``weighted``
        # untouched (honest "no signal").
        return ClassificationTree(
            fragment=tree.fragment,
            verdict=tree.verdict,
            stop_reason=tree.stop_reason,
            children=bubbled_children,
            depth=tree.depth,
        )

    combined = combine(weighted_inputs)
    new_parent_fragment = tree.fragment.fragment.model_copy(
        update={"weighted": combined},
    )
    new_parent_ingested = IngestedFragment(
        fragment=new_parent_fragment,
        body=tree.fragment.body,
    )
    return ClassificationTree(
        fragment=new_parent_ingested,
        verdict=tree.verdict,
        stop_reason=tree.stop_reason,
        children=bubbled_children,
        depth=tree.depth,
    )


def choose_intelligent_unit(
    tree: ClassificationTree,
    *,
    threshold: float = 0.6,
    material_delta: float = 0.05,
) -> ClassificationTree:
    """Pick the holarchy level whose weighted profile is the right grain.

    Walks the (bubbled) tree and surfaces the deepest descendant
    whose ``Fragment.weighted.overall_confidence`` reaches
    ``threshold`` and whose immediate ancestor does not improve
    confidence by more than ``material_delta``. Falls back to the
    root when no descendant clears the bar — the operator still gets
    a usable answer, just at coarser grain.

    Args:
        tree: A bubbled :class:`ClassificationTree`. Should be the
            output of :func:`bubble_up_weighted`; raw orchestrator
            output without bubbling will return the root since no
            parent has a ``weighted`` set.
        threshold: Confidence floor — a node must reach this to be
            considered a candidate.
        material_delta: A child's confidence improves on its parent
            "materially" when the parent's confidence is at most
            ``material_delta`` higher. When the parent fails this
            test, the child is preferred as a finer-grain unit.

    Returns:
        The chosen :class:`ClassificationTree` node. The caller can
        compare ``chosen.depth`` against ``tree.depth`` to learn the
        recommended grain.
    """
    return _choose_intelligent_unit_recursive(
        tree,
        threshold=threshold,
        material_delta=material_delta,
    )


def _choose_intelligent_unit_recursive(
    node: ClassificationTree,
    *,
    threshold: float,
    material_delta: float,
) -> ClassificationTree:
    """Recursion body for :func:`choose_intelligent_unit`.

    Considers ``node`` plus the result of recursing into each child.
    When a child's confidence reaches the threshold and the parent
    does not materially improve on the child, the child wins. Ties
    (no child clears) fall back to ``node`` itself.
    """
    node_confidence = _node_confidence_or_zero(node)

    best_descendant: ClassificationTree | None = None
    for child in node.children:
        descendant = _choose_intelligent_unit_recursive(
            child,
            threshold=threshold,
            material_delta=material_delta,
        )
        desc_confidence = _node_confidence_or_zero(descendant)
        if desc_confidence < threshold:
            continue
        if node_confidence - desc_confidence > material_delta:
            # Parent materially outperforms — prefer the parent
            # (this iteration), so do not promote the descendant.
            continue
        if best_descendant is None or desc_confidence > _node_confidence_or_zero(
            best_descendant
        ):
            best_descendant = descendant

    if best_descendant is not None:
        return best_descendant
    return node


def _node_confidence_or_zero(node: ClassificationTree) -> float:
    """Return ``node``'s weighted overall_confidence, defaulting to 0.0."""
    weighted = node.fragment.fragment.weighted
    if weighted is None:
        return 0.0
    return weighted.overall_confidence
