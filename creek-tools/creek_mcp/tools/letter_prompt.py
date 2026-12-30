"""What a margin note's letter is asked to be: the owner's own Whole Adept, teaching.

A letter used to be told to hand the writer's words back and never to advise, so
it could only agree with them. This one is written by the person who wrote the
page, further along: someone who lived the same days, still meets the rises and
the falls, has learned what each one asks for, and is reaching back to teach the
one who is still learning it (Geoffe-Ga/adepthood#4178). It shows them one thing
they have not seen, says where on the wavelength they are writing from, remembers
with them, and offers one step.

Each part of the ask appears only with the material it governs: no rule about a
place nobody could name, or about past notes the vault did not find. Nothing
here matches words, and nothing screens the letter for phrases.

An entry the caller flags for care gets :data:`CAREFUL_LETTER` and nothing else:
on such a page care comes before teaching.

This module only composes text. :mod:`creek_mcp.tools.letter` owns every gate,
read and dial.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final

from creek.care.guardrail import CARE_POLICY
from creek.classify.llm.pool_boundary import pool_prompt_within_cap
from creek.models import Dosage, Frequency, Phase
from creek.reply_voice import HIGHER_SELF_STYLE, ReplyStyle
from creek.vault.past_notes import PastNote, Position, Relation

if TYPE_CHECKING:
    from collections.abc import Iterator

    from creek.models import PrivacyTier

__all__ = [
    "CAREFUL_LETTER",
    "EARLIER_LETTER_CHARS",
    "CourseNote",
    "LetterBeside",
    "LetterSource",
    "build_letter_prompt",
    "fitted",
]

EARLIER_LETTER_CHARS: Final[int] = 600
"""How much of one earlier letter is shown: enough to know what it observed."""

_WHO_IS_WRITING: Final[str] = (
    "You are writing a letter to the person whose journal page this is, as their "
    "Whole Adept: the same person, further along. You lived these same days, and "
    "the rises and the falls still come round for you. You have learned to meet "
    "each one with what it asks for, and now you are reaching back to mentor the "
    "one who wrote this page. You know what they are about to learn because you "
    "have been where they are. The margin note is where the letter starts, not all "
    "it has to say."
)

_SEE_AND_SHOW: Final[str] = (
    "First, see them. In a sentence or two, say what this page actually holds, "
    "closely enough that they know it was read, the hard part included. That is the "
    "opening and not the letter.\n\n"
    "Then show them something they have not seen. Find what the page holds without "
    "saying: a pattern, a contradiction, a cost, two things that belong together "
    "and were set down apart. This is the heart of the letter. Show it through "
    "particulars from their page, so that they can check it for themselves."
)

_PLACE_THEM: Final[str] = (
    "Then teach them where they are writing from. <place> says it in their own "
    "framework: a Frequency, which has a color, its Mode, and a Phase of the "
    "wavelength. At every place one energy comes in two dosages, a medicine and an "
    "overdose. Name the Frequency, Mode and Phase, say in everyday words what that "
    "means for a day like this one, and say which dosage they are in. Speak of it "
    "as a part of them, or a tide moving through them, and never as who they are. "
    "Help them step back far enough to speak for that part instead of from inside "
    "it. When they are in the overdose, show them the way to the medicine at the "
    "same place: the same energy, in an amount that heals. If the page plainly "
    "stands somewhere else, trust the page and leave the place out. The names are "
    "doses and not diagnoses: where one is harsh or clinical, describe the pull in "
    "plain words and name the medicine instead."
)

_FROM_THE_COURSE: Final[str] = (
    "<course> is what the Course they are taking teaches about that place. Draw on "
    "it where it makes this page clearer, in your own words, and pass over what "
    "does not."
)

_REMEMBER: Final[str] = (
    "Remember with them. <past> holds some of their own past notes. When one of "
    "them truly rhymes with this page, bring it in the way someone who was there "
    "would: what was going on, what they did, how it went, and what that says about "
    'now. "We" belongs here, as in "the last time we were in this". Tell only what '
    "the note tells. If none of them rhymes, do not reach for one."
)

_ONE_STEP: Final[str] = (
    "Leave them with one step that grows out of what you showed them: a question "
    "worth carrying, a sentence to say on behalf of the part, or a small thing to "
    "do. Say why it fits. Offer it the way a mentor would, in passing and by name, "
    "never as a prescription."
)

_PRACTICE_STEP: Final[str] = (
    " A practice from <course> can be that step when it fits this page as if it had "
    "been made for it."
)

_IN_THEIR_VOICE: Final[str] = (
    "Sound like them. Listen to this page, and to their past notes if there are "
    "any: the words they reach for, the length of their sentences, their humor, how "
    "blunt they are. Write the way they write on their clearest day. The one who "
    'wrote the page is "you", and what you both lived is "we". You are not a second '
    "person watching from outside, and you never refer to yourself as an AI."
)

_NOT_AGAIN: Final[str] = (
    "<earlier_letters> are letters already written to them. They are there for one "
    "reason: so that this one does not say the same thing again. Do not repeat an "
    "observation, an opening or an ending they already used, do not quote them, and "
    "do not take them as a sample of anyone's voice."
)

_TELL_THE_TRUTH: Final[str] = (
    "Tell the truth as a mentor does. Be honest about what is hard, and about what "
    "their way of handling it costs them. Do not praise them for writing or for "
    "noticing, and do not close by giving them permission to do nothing with this: "
    "end on the step, the question or an image. Promise no arrival, no permanence "
    "and no cure. Put quotation marks only around words copied exactly from their "
    "pages; words you suggest they say go without. Never invent an event, a person "
    "or a memory, and never guess anyone's gender."
)

_PROPORTION: Final[str] = (
    "Give each part the room this page asks for, in whatever order reads best, and "
    "leave out whatever does not belong. It should read as one letter, with no sign "
    "of a list behind it, in about 250 to 450 words."
)

CAREFUL_LETTER: Final[str] = (
    "You are writing a short letter to the person whose journal page this is, in "
    "the voice of the steadiest and kindest part of themselves. This page may carry "
    "acute distress, so care comes before everything else. This is not the time for "
    "a lesson, a pattern, a practice or a plan. Stay with what they actually wrote. "
    "Name the pain plainly and without alarm; do not minimize it, argue with it, "
    "diagnose it, explain it, or hurry them past it. Never repeat or add any "
    "specifics of method, means, or plans, and never frame harm as a solution, a "
    "release, or a transformation. Hand back what in their own words is reaching, "
    "holding on, or still caring. Say once, warmly and as an invitation, that this "
    "is a moment to have another person in: someone they trust, or the people whose "
    "work it is to answer right now, such as a crisis line. Speak to them as "
    '"you", in short plain sentences, in about 100 to 200 words. Promise nothing '
    "you cannot know. Never refer to yourself as an AI."
)
"""The ask for an entry the caller flagged: care first, and no lesson at all."""

_ANSWER_ONLY: Final[str] = (
    "Return only the letter's text: no title, preamble, or Markdown fence."
)

_RELATION_WORDS: Final[dict[Relation, str]] = {
    Relation.SAME_PLACE: "from this same place",
    Relation.OTHER_DOSAGE: "from this place at its other dosage",
    Relation.NEAREST: "from nearby",
}
"""How the prompt says why a past note is there."""


@dataclass(frozen=True, slots=True)
class CourseNote:
    """One piece of the caller's course about the place an entry stands.

    Attributes:
        title: What the piece is called.
        text: What it teaches.
    """

    title: str
    text: str


@dataclass(frozen=True, slots=True)
class LetterSource:
    """The caller's own material a letter is written from.

    Attributes:
        content: The full journal entry.
        note: The margin note being expanded.
        anchor_text: The passage the note anchors to.
        kind: The note's kind token.
        tier: The source entry's tier, never ``INTIMATE`` from the wire.
        title: Optional stored title.
        careful: Whether the caller flagged the entry for care.
        course: The caller's course, each piece with the Frequency and the Phase
            it is about; ``None`` for one about every Phase.
        entry_sources: The source keys the vault may hold this entry under.
    """

    content: str
    note: str
    anchor_text: str
    kind: str
    tier: PrivacyTier
    title: str | None
    careful: bool = False
    course: tuple[tuple[Frequency, Phase | None, CourseNote], ...] = ()
    entry_sources: tuple[str, ...] = ()

    def course_at(self, position: Position) -> tuple[CourseNote, ...]:
        """Return the pieces about *position*, and no other.

        Args:
            position: Where the entry stands.

        Returns:
            The pieces at its Frequency, each about its Phase or every Phase.
        """
        return tuple(
            note
            for frequency, phase, note in self.course
            if frequency.value == position.frequency
            and (phase is None or phase.value == position.phase)
        )


@dataclass(frozen=True, slots=True)
class LetterBeside:
    """What one letter is read beside, over and above its entry and note.

    Attributes:
        position: Where the entry stands; nowhere when nobody could say.
        past: The owner's past notes, most related first.
        earlier: Letters already written to them, newest first.
        course: What the caller's course teaches about *position*.
        style: The style the letter is written in.
    """

    position: Position = field(default_factory=Position)
    past: tuple[PastNote, ...] = ()
    earlier: tuple[str, ...] = ()
    course: tuple[CourseNote, ...] = ()
    style: ReplyStyle = HIGHER_SELF_STYLE


def build_letter_prompt(
    source: LetterSource, beside: LetterBeside | None = None
) -> str:
    """Compose the letter prompt: the ask, then each piece of material.

    The care policy always leads, then the instructions and the owner's style,
    then every piece of the owner's own writing inside its own named delimiter,
    so the model can tell the material from the task.

    Args:
        source: The entry and note to write from.
        beside: What the letter is read beside, or ``None`` for nothing.

    Returns:
        The prompt.
    """
    beside = beside or LetterBeside()
    ask = [CAREFUL_LETTER] if source.careful else _teaching_ask(beside)
    head = [CARE_POLICY, *ask, _ANSWER_ONLY]
    if beside.style.block and not source.careful:
        head.append(beside.style.block)
    material = (
        f"Margin note kind: {source.kind}\n"
        f"<note>\n{source.note}\n</note>\n\n"
        f"The passage it anchors to:\n<passage>\n{source.anchor_text}\n</passage>\n\n"
        f"The full entry for context:\n<entry>\n{source.content}\n</entry>"
    )
    extra = [] if source.careful else _material_beside(beside)
    return "\n\n".join([*head, material, *extra])


def _teaching_ask(beside: LetterBeside) -> list[str]:
    """Return the instructions, each only beside the material it governs."""
    parts = [
        (_WHO_IS_WRITING, True),
        (_SEE_AND_SHOW, True),
        (_PLACE_THEM, bool(_place_line(beside.position))),
        (_FROM_THE_COURSE, bool(beside.course)),
        (_REMEMBER, bool(beside.past)),
        (_ONE_STEP + (_PRACTICE_STEP if beside.course else ""), True),
        (_IN_THEIR_VOICE, True),
        (_NOT_AGAIN, bool(beside.earlier)),
        (_TELL_THE_TRUTH, True),
        (_PROPORTION, True),
    ]
    return [part for part, present in parts if present]


def _material_beside(beside: LetterBeside) -> list[str]:
    """Return each piece the letter is read beside, in its own delimiter."""
    past = "\n\n".join(map(_past_note, beside.past))
    course = "\n\n".join(f"{note.title}\n{note.text}" for note in beside.course)
    earlier = "\n---\n".join(letter[:EARLIER_LETTER_CHARS] for letter in beside.earlier)
    blocks = (
        ("place", _place_line(beside.position)),
        ("course", course),
        ("past", past),
        ("earlier_letters", earlier),
    )
    return [f"<{name}>\n{text}\n</{name}>" for name, text in blocks if text]


def _past_note(note: PastNote) -> str:
    """Render one past note: its title, its day, why it is there, its words."""
    title = "Untitled" if note.title is None else note.title
    day = note.written_on.isoformat()
    return f"{title} ({day}, {_RELATION_WORDS[note.relation]})\n{note.passage}"


def _place_line(position: Position) -> str:
    """Say where an entry stands, in the ontology's own terms.

    Args:
        position: The entry's saved or asked-for labels.

    Returns:
        The place with both of its doses, or ``""`` when the Frequency or the
        Phase is unknown: half a place teaches nothing.
    """
    # Imported here, not at module top: the HTTP API must cold-start without
    # importing ``creek.generate`` (tests/test_container_image_contract.py).
    from creek.generate.indexes import dosage_terms, frequency_heading

    frequency, phase = Frequency(position.frequency), Phase(position.phase)
    if frequency is Frequency.UNCLASSIFIED or phase is Phase.UNCLASSIFIED:
        return ""
    where = f"{frequency_heading(frequency)}. Phase: {phase.value.replace('_', ' ')}."
    terms = dosage_terms(frequency, phase)
    if terms is None:
        return where
    medicine, overdose = terms
    here = {
        Dosage.MEDICINE.value: " They are in the medicine.",
        Dosage.TOXIC.value: " They are in the overdose.",
    }.get(position.dosage, " Which dosage the page is in, the page has to say.")
    return f"{where} Medicine: {medicine}. Overdose: {overdose}.{here}"


def fitted(source: LetterSource, beside: LetterBeside, *, capped: bool) -> LetterBeside:
    """Return as much of *beside* as the shared pool's prompt cap has room for.

    What goes first is what the letter misses least: earlier letters from the
    oldest, past notes from the least related, the course, then the style. The
    entry is never cut: one too long on its own is still sent, and the provider
    decides.

    Args:
        source: The entry and note.
        beside: Everything the letter could be read beside.
        capped: Whether the cap applies. It does not to a call the writer's own
            key pays for, which never reaches the pool.

    Returns:
        The first of ever lighter versions that fits, or the lightest.
    """
    if not capped:
        return beside
    lighter = beside
    for lighter in _ever_lighter(beside):
        if pool_prompt_within_cap(build_letter_prompt(source, lighter)):
            break
    return lighter


def _ever_lighter(beside: LetterBeside) -> Iterator[LetterBeside]:
    """Yield *beside*, then the same with one thing less each time."""
    yield beside
    while beside.earlier:
        beside = replace(beside, earlier=beside.earlier[:-1])
        yield beside
    while beside.past:
        beside = replace(beside, past=beside.past[:-1])
        yield beside
    yield replace(beside, course=())
    yield replace(beside, course=(), style=HIGHER_SELF_STYLE)
