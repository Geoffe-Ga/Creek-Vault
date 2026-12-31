"""Prompt construction for LLM-based fragment classification (FEAT-017).

Holds the canonical two-step classification prompt template, the
input-sanitisation helpers used to neutralise fragment-level injection
vectors, and the prompt-formatting entry point consumed by the
orchestrator.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from creek.classify import few_shot
from creek.generate.indexes import (
    CANONICAL_FREQUENCY_NAMES,
    FREQUENCY_COLORS,
    FREQUENCY_THEMES,
)
from creek.models import Color, Frequency

if TYPE_CHECKING:
    from creek.config import LLMConfig
    from creek.models import Fragment


def _build_frequency_block() -> str:
    """Render the frequency dimension lines for the classification prompt.

    Pairs each canonical APTITUDE name (per §6.1 of the ontology spec)
    with the matching Core Theme gloss. Sourcing the glosses from
    :data:`creek.generate.indexes.FREQUENCY_THEMES` and the names from
    :data:`creek.generate.indexes.CANONICAL_FREQUENCY_NAMES` keeps the
    prompt header in lockstep with the rest of the toolchain — see
    ONTOLOGY-001 / ONTOLOGY-002 and the
    ``docs/decisions/2026-05-23-frequency-naming.md`` record.

    Returns:
        A newline-joined list of indented ``- F<n>: Name — Gloss`` lines
        ready for substitution into :data:`CLASSIFICATION_PROMPT`.
    """
    lines = [
        (
            f"   - {freq.value}: {CANONICAL_FREQUENCY_NAMES[freq]}"
            f" — {FREQUENCY_THEMES[freq]}"
        )
        for freq in Frequency
        if freq is not Frequency.UNCLASSIFIED
    ]
    return "\n".join(lines)


_FREQUENCY_BLOCK: str = _build_frequency_block()
"""Pre-rendered frequency-dimension lines baked into the prompt template."""


def _build_color_block() -> str:
    """Render the Spiral Dynamics color vocabulary for the prompt.

    The wavelength's ``color`` field carries the Spiral Dynamics color
    associated with the primary frequency (§7.2 of the ontology spec).
    Listing the canonical values inline lets the LLM pick from the
    documented vocabulary rather than guessing free-form strings like
    ``"blueish"`` that the parser would silently drop to
    ``unclassified`` — closing the issue #319 gap that left every
    classified fragment with ``wavelength.color: unclassified``.

    Returns:
        A single comma-joined list of every non-unclassified
        :class:`Color` value, suitable for embedding mid-sentence in
        :data:`CLASSIFICATION_PROMPT`.
    """
    return ", ".join(color.value for color in Color if color is not Color.UNCLASSIFIED)


_COLOR_BLOCK: str = _build_color_block()
"""Pre-rendered Spiral Dynamics color vocabulary for the prompt."""


EMOTIONAL_TEXTURE_VOCABULARY: tuple[str, ...] = (
    "grief",
    "wonder",
    "frustration",
    "flow",
    "paradox",
    "joy",
    "longing",
    "anger",
    "fear",
    "shame",
    "tenderness",
    "resolve",
    "exhaustion",
    "relief",
    "curiosity",
    "restlessness",
)
"""Seed vocabulary for the ``emotional_texture`` axis (issue #878).

**This list is the highest-leverage decision in the #878 LLM half.** The
field is free-form by design — §5.1 of the ontology spec
(``docs/Ontology/creek_ontology_agent_prompt.md:309``) describes it as
"free-form tags" — but free-form output from a per-fragment call is
*per-fragment vocabulary*. The one consumer that pays for this axis,
the temporal linker (deleted in #2159), scored exact string
set-intersection (``+0.1`` for each tag two fragments literally share); the
wavelength report's texture cloud still counts exact spellings. Let the
model invent a fresh poetic phrase for each of 35,330 fragments and nothing
ever co-occurs: the field is populated, the bonus never fires, and the axis
is exactly as dead as the empty list #878 is fixing — only harder to notice.

Seeding a small shared vocabulary is what makes co-occurrence possible.
It is advertised as a *preference*, never as an enum: the prompt tells
the model free-form tags are allowed when none of these fit, and the
parser (:func:`creek.classify.llm.parsing._parse_emotional_texture`)
accepts any string. Constraining it to an enum would throw away the
liminal, uncategorisable content the ontology explicitly values.

The first four entries are the spec's own canonical examples (line 309);
``paradox`` is *mandated* by line 715 — "Do not resolve paradoxes or
contradictions — tag them with ``paradox`` in emotional_texture" — which
makes it the one entry that is a contract rather than a suggestion. The
remaining eleven span the affective range the corpus actually contains
so that the seed does not bias every fragment toward mourning.
"""


def _build_texture_block() -> str:
    """Render the emotional-texture seed vocabulary for the prompt.

    Sourced from :data:`EMOTIONAL_TEXTURE_VOCABULARY` rather than typed
    into the template so the prompt and the documented vocabulary cannot
    drift apart — the same discipline
    :func:`_build_color_block` applies to the Spiral Dynamics colors.

    Returns:
        A single comma-joined list of the seed tags, suitable for
        embedding mid-sentence in :data:`CLASSIFICATION_PROMPT`.
    """
    return ", ".join(EMOTIONAL_TEXTURE_VOCABULARY)


_TEXTURE_BLOCK: str = _build_texture_block()
"""Pre-rendered emotional-texture seed vocabulary for the prompt."""


def _build_frequency_color_block() -> str:
    """Render the Frequency-to-Color mapping for the prompt.

    Shows the model the canonical F1=beige / F2=purple / ... mapping
    so its ``wavelength.color`` pick is anchored to its
    ``frequency.primary`` pick instead of drifting independently. This
    is the explicit linkage the ontology spec (§7.2, §6.1) calls out
    but the original prompt left to the model's prior knowledge.

    Returns:
        A newline-joined list of ``- F<n>: <color>`` lines.
    """
    return "\n".join(
        f"   - {freq.value}: {FREQUENCY_COLORS[freq]}"
        for freq in Frequency
        if freq is not Frequency.UNCLASSIFIED
    )


_FREQUENCY_COLOR_BLOCK: str = _build_frequency_color_block()
"""Pre-rendered Frequency-to-Color mapping baked into the prompt template."""


CONFIDENCE_BLOCK: str = """\
musing, exploring, forming, settled, conviction
   — the AUTHOR'S STANCE TOWARD THEIR OWN CLAIM, as evidenced in the
   text: how firmly the writer holds what they are saying.
   - musing: wondering aloud ("maybe I'm just tired")
   - exploring: turning a question over, more than one answer in play
   - forming: a view taking shape, still hedged ("I'm starting to think")
   - settled: stated plainly, as something known, decided or done
   - conviction: held as true of oneself or the world ("this is who I am")
   Plain statements and instructions with no hedging are settled. This is
   NOT your certainty about the classification"""
"""What ``voice.confidence`` means, for both classification prompts (#2429).

The voice reports learn only from ``settled`` and ``conviction``
(:mod:`creek.generate.voice`). A model shown the five words with no meaning
beside a ``confidence_scores`` block answers the schema's own example, and
``07-Voice`` stays empty.
"""


_REGISTER_BLOCK: str = """\
which of these the writing sounds like:
   - confessional: owning up to something private about oneself
   - analytical: reasoning about causes, comparing, explaining why
   - playful: joking, teasing, enjoying the words
   - prophetic: declaring a truth about people or the world, often in images
   - instructional: telling a reader how to do something, step by step
   - raw: feeling as it comes, unshaped, in broken or heated sentences
   - conversational: everyday talk to someone, as in a message or a letter"""
"""What each voice register is (#2456).

Seven bare words left a small model to guess, and it guessed one of them for
nearly everything.
"""


_OWN_WORDS: str = """\
   First copy, under ``shown``, a few words from the text in which the writer
   tells how they themselves are now: their energy, mood or drive. Copy them
   exactly. Most how-tos, explanations, histories, reviews and arguments have
   none: then write ``none``, and phase and dosage are ``unclassified``.
   Writing well about a subject is not peaking.
"""
"""Asks for the evidence before the answer (``answer_schema.SHOWN_KEY``)."""

_NO_PHASE_TO_LIST: str = """\
   A text that teaches, reports or argues, and does not tell how the writer
   is, has no phase and no dosage to list. Writing well is not peaking.
"""
"""The same rule, for the prompts that ask for a list of what is there."""

_WAVELENGTH_WORDS: str = """\
2. **Wavelength Phase**: where the writer's energy is in the cycle as they
   write this, not how finished, confident or good the writing is:
   - rising: energy building: a start, a plan, ideas gathering, enthusiasm
   - peaking: full flow now: absorbed, prolific, glorying in it, belonging
   - withdrawal: first cracks: doubt, distraction, tension, turning inward
   - diminishing: going down: losing focus or interest, feeling apart, letting go
   - bottoming_out: the lowest point: despair, collapse, crisis, emptiness
   - restoration: coming back: recuperating, waking up, small new energy
__OWN_WORDS__

3. **Engagement Mode**: the stance the writer takes toward experience:
   - inhabit: being in the body, at home, in kinship
   - express: putting energy outward: leading, asserting, devotion, ambition
   - collaborate: working with others or reality: testing, analysing, empathy
   - integrate: weaving parts into a whole: systems, patterns
   - absorb: dissolving into one unified awareness

4. **Orientation**: ``do`` when that stance works through action or thought,
   ``feel`` when it works through emotion or connection, ``do_feel`` when both

5. **Dosage**: whether that stance is the right size for the writer:
   - medicine: right-sized: it steadies, connects, or gets something done
   - toxic: too much, or its shadow: overcommitment, burnout, grandiosity,
     control, shame, anxiety, self-loathing, isolation
   - ambiguous: it reads both ways, or both are there at once
   A calm or useful tone is not enough for medicine: look at what the stance does
"""
"""What each wavelength word means, from §7.1 to §7.3 of the ontology (#2581).

Every classification prompt shows it. Bare words left the model to guess, and it
guessed ``peaking`` for 41 of 60 published posts and ``medicine`` for 57.
"""


WAVELENGTH_BLOCK: str = _WAVELENGTH_WORDS.replace("__OWN_WORDS__\n", _OWN_WORDS)
"""What the prompt that asks for one of each shows."""

LISTED_WAVELENGTH_BLOCK: str = _WAVELENGTH_WORDS.replace(
    "__OWN_WORDS__\n", _NO_PHASE_TO_LIST
)
"""What the prompts that ask for a list show."""


CLASSIFICATION_PROMPT: str = (
    """\
You are a classification assistant for the Creek knowledge organization system.

Given a fragment of content, classify it along the following dimensions:

1. **Frequency** (APTITUDE F1-F10): Which frequency best describes the content?
__FREQUENCY_BLOCK__

__WAVELENGTH_BLOCK__
6. **Wavelength Color** (Spiral Dynamics color of the primary frequency): \
__COLOR_BLOCK__. The canonical mapping is:
__FREQUENCY_COLOR_BLOCK__

7. **Wavelength Descriptor**: a single short phrase from the Mode map that
   best names this fragment's stance (e.g. ``"Gnosis"``, ``"Power-With"``,
   ``"Social Anxiety"``, ``"Introspectivity"``). Leave as an empty string
   only when no descriptor fits — never invent one.

8. **Voice Register**: __REGISTER_BLOCK__

9. **Confidence**: __CONFIDENCE_BLOCK__ —
   that goes in ``confidence_scores`` below.

10. **Audience**: audience-facing, private, mixed — was this written *for
    readers*? Use ``audience-facing`` for writing meant to be read by others
    (an essay, a published post, a talk); ``private`` for writing meant for
    the author alone or one correspondent (a journal entry, a note to self, a
    direct message); ``mixed`` when it is both. Judge the writing itself, not
    where it was stored.

11. **Praxis**: could a reader take a practice from this fragment and do it
    again? First its **type**, what the fragment gives them: ``event`` for
    something that happened, ``feeling`` for how the author felt, ``idea``
    for something noticed, thought or worked out, ``habit`` for a practice
    repeated on a daily rhythm, ``commitment`` for a pledge held over a season
    or longer, ``insight`` for a realisation to act on when a situation calls
    for it. Most fragments are one of the first three. Judge what it is, not
    the words used to describe it ("I committed a fix this morning" is an
    event, not a pledge). Then its **potential**: ``none`` for an event, a
    feeling or an idea; ``explicit`` when the fragment itself states the
    practice, the pledge or the realisation; ``latent`` when one is implied
    but never stated outright. For an ``explicit`` one only, an
    **explanation**: one or two short, everyday sentences telling the author,
    as "you", what to do and when, from the fragment alone.

12. **Emotional Texture**: up to three short tags naming how this fragment
    *feels*, not what it is about. Prefer this seed vocabulary, so that tags
    recur across fragments: \
__TEXTURE_BLOCK__. Use a free-form tag only when none of these fit. Where the
    fragment holds an unresolved contradiction, do NOT resolve it — tag it
    ``paradox``. Emit an empty list rather than inventing a tag for a fragment
    with no clear texture.

A few labelled examples (not part of your answer):

{examples}

Two steps:

Step 1 — Reason briefly. Walk through which frequency this most resonates
with and why, then which phase, then which mode, orientation, and dosage,
which color and descriptor follow from those, then the voice register and
audience, then the praxis, and finally how it feels. Two to four short
sentences total.

Step 2 — Emit your classification as valid YAML inside a fenced
```yaml ... ``` block, with every key below, all seven under
``wavelength`` included, and no others. ``confidence_scores`` says how
certain you are, from 0.0 to 1.0:

```yaml
frequency:
  primary: <one of F1 to F10>
  secondary: [<others strongly present, or leave empty>]
wavelength:
  shown: <the writer's own words, or none>
  phase: <phase>
  mode: <mode>
  orientation: <orientation>
  dosage: <dosage>
  color: <color>
  descriptor: <short phrase>
voice:
  voice_register: <register>
  confidence: <the author's stance>
  audience: <audience>
confidence_scores:
  mode: <0.0 to 1.0>
  orientation: <0.0 to 1.0>
  dosage: <0.0 to 1.0>
praxis:
  type: <type>
  potential: <potential>
  explanation: >-
    <explanation, or nothing>
texture:
  emotional: [<up to three tags>]
```

Put your own answer in place of every <...>, without the angle brackets.
If you answer in JSON, use these same keys and write Step 1 first, under
``reasoning``.

If a dimension is genuinely unclear, set ``unclassified`` rather than
guessing (use an empty string ``""`` for descriptor when none fits).
For Mode / Orientation / Dosage we will treat any ``confidence_scores``
entry below {threshold:.2f} as ``unclassified``, so calibrate honestly.

Fragment title: {title}
Fragment content:
{content}
""".replace("__FREQUENCY_BLOCK__", _FREQUENCY_BLOCK)
    .replace("__WAVELENGTH_BLOCK__", WAVELENGTH_BLOCK)
    .replace(
        "__COLOR_BLOCK__",
        _COLOR_BLOCK,
    )
    .replace("__FREQUENCY_COLOR_BLOCK__", _FREQUENCY_COLOR_BLOCK)
    .replace("__CONFIDENCE_BLOCK__", CONFIDENCE_BLOCK)
    .replace("__REGISTER_BLOCK__", _REGISTER_BLOCK)
    .replace("__TEXTURE_BLOCK__", _TEXTURE_BLOCK)
)
"""Prompt template for two-step LLM-based fragment classification (FEAT-017).

Placeholders:

- ``{examples}``: rendered few-shot block from :mod:`creek.classify.few_shot`.
- ``{threshold}``: ``LLMConfig.unclassified_threshold`` (decimal, two
  decimals) shown to the model so honesty about uncertainty is
  rewarded rather than penalised.
- ``{title}``, ``{content}``: the fragment being classified, after
  :func:`_sanitise_for_prompt` neutralises injection vectors.

Issue #319: the ``wavelength`` schema example carries all six
sub-fields (phase, mode, orientation, dosage, color, descriptor)
because models follow the explicit YAML far more reliably than the
bullet-point list above it. Drop a field from the schema and the
classifier silently regresses to the pre-fix state where every
fragment had ``wavelength.color: unclassified``.

Issue #877: the ``praxis`` section is listed **last** in the schema, and
:data:`creek.classify.llm.parsing._YAML_HEAD_RE` is deliberately not
widened to recognise it — a key that can never lead a payload does not
belong in the unfenced-payload head pattern. Every literal ``{``/``}``
added to this template must be doubled: it is consumed by ``str.format``
in :func:`build_classification_prompt`.

Issue #878: the ``texture`` section now takes that last slot, on the same
terms — ``_YAML_HEAD_RE`` stays unwidened for it too. The section is
named ``texture`` rather than ``emotional_texture`` because
:data:`creek.classify.llm.parsing._ALLOWED_TOP_LEVEL_KEYS` is the SEC-004
injection boundary and is never widened to a
:class:`~creek.models.Fragment` field name. The doubled-brace rule above
applies to anything added here, section 12 and its schema block
included.

Issue #2158: ``audience`` (section 10) is a sub-key of the existing ``voice``
section, not a new top-level section, for the same SEC-004 reason: a
top-level key named after the :class:`~creek.models.Fragment` field would
widen the injection boundary to a field name. It and ``praxis`` are the only
producers of their axes; there is no keyword fallback for either.

Issue #2186: ``praxis.type`` (``habit`` | ``commitment`` | ``insight``) is the
only producer of the fragment's ``praxis_type``, which picks the
``04-Praxis`` folder (Daily, Seasonal, Situational). The keyword map that read
it off the body is gone.

``praxis.explanation`` is what a practice's page opens with. It is asked for in
this call, after the judgment, so a page costs no call of its own. It is a
folded block (``>-``) because a sentence with a colon in it would otherwise
make the whole answer unreadable YAML.
"""


_MAX_PROMPT_CONTENT_CHARS: int = 8192
"""Cap on fragment content length before injection into the prompt (~8 KiB)."""


_INJECTION_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("---", "[FENCE]"),
    ("<!--", "[CMT-OPEN]"),
    ("-->", "[CMT-CLOSE]"),
)
"""Substrings neutralised in fragment title/content before prompt formation.

The first entry replaces YAML document separators, which an attacker
could otherwise use to forge a second document the parser might
accept. The second/third entries replace HTML comment delimiters,
which can hide instructions from a casual reader while still being
visible to the LLM.
"""


def _sanitise_for_prompt(text: str) -> str:
    """Neutralise injection vectors in untrusted text before prompt formatting.

    Replaces YAML-document separators and HTML-comment delimiters with
    inert placeholders, then truncates the result to
    :data:`_MAX_PROMPT_CONTENT_CHARS` so an oversized fragment cannot
    push the model's response over its context window.

    Args:
        text: Raw, attacker-controlled fragment title or content.

    Returns:
        A sanitised, length-capped copy safe to ``str.format`` into the
        classification prompt template.
    """
    cleaned = text
    for needle, placeholder in _INJECTION_REPLACEMENTS:
        cleaned = cleaned.replace(needle, placeholder)
    if len(cleaned) > _MAX_PROMPT_CONTENT_CHARS:
        cleaned = cleaned[:_MAX_PROMPT_CONTENT_CHARS]
    return cleaned


def build_classification_prompt(
    config: LLMConfig,
    fragment: Fragment,
    content: str = "",
) -> str:
    """Build the FEAT-017 two-step classification prompt for a fragment.

    The fragment title and content are attacker-controlled (they
    originate from third-party messages, scraped material, etc.).
    Each is passed through :func:`_sanitise_for_prompt` to neutralise
    YAML-fence and HTML-comment injection and to cap the body length
    before substitution — see SEC-004.

    A deterministic-per-fragment few-shot block is rendered from
    :mod:`creek.classify.few_shot` and substituted into the
    ``{examples}`` placeholder so the model sees worked examples
    before classifying the new fragment. The threshold value is
    shown to the model so it has an incentive to report honest
    per-dimension confidence rather than pad numbers up.

    Args:
        config: LLM configuration carrying the unclassified threshold
            that is shown to the model so it can calibrate its own
            self-reported confidence honestly.
        fragment: The fragment to classify.
        content: Optional content text for the fragment.

    Returns:
        The formatted prompt string.
    """
    safe_title = _sanitise_for_prompt(fragment.title)
    body = content or "(no content provided)"
    safe_content = _sanitise_for_prompt(body)
    samples = few_shot.sample_examples(fragment.id)
    examples_block = few_shot.render_block(samples) or "(no examples bundled)"
    return CLASSIFICATION_PROMPT.format(
        examples=examples_block,
        threshold=config.unclassified_threshold,
        title=safe_title,
        content=safe_content,
    )
