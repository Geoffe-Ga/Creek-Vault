"""Invented pages for reading letters side by side (#2532).

Nobody wrote any of these. Each is a page, the margin note on it, where it
stands, what else its letter would be read beside, and why it is in the set.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Final

from creek.models import PrivacyTier
from creek.vault.past_notes import PastNote, Position, Relation
from creek_mcp.tools.letter_prompt import CourseNote, LetterBeside, LetterSource


@dataclass(frozen=True, slots=True)
class LetterCase:
    """One invented page and everything its letter is read beside.

    Attributes:
        name: The heading it is shown under.
        why: What a reader should learn from it.
        source: The page and its margin note.
        beside: Where it stands, its past notes and its course material.
    """

    name: str
    why: str
    source: LetterSource
    beside: LetterBeside = field(default_factory=LetterBeside)


def _page(
    content: str, anchor: str, note: str, *, careful: bool = False
) -> LetterSource:
    """Return one invented page with its margin note."""
    return LetterSource(
        content=content,
        note=note,
        anchor_text=anchor,
        kind="pattern",
        tier=PrivacyTier.OPEN,
        title=None,
        careful=careful,
    )


def _past(title: str, day: date, passage: str, relation: Relation) -> PastNote:
    """Return one invented past note."""
    return PastNote(
        fragment_id=f"frag-{title.lower().replace(' ', '-')}",
        title=title,
        written_on=day,
        passage=passage,
        tier=PrivacyTier.OPEN,
        relation=relation,
    )


_SENSES: Final[CourseNote] = CourseNote(
    "5-4-3-2-1 grounding",
    "Name five things you see, four you can touch, three you hear, two you smell "
    "and one you taste. It brings attention back from the plan to the room.",
)
_NO_FIRST: Final[CourseNote] = CourseNote(
    "The pause before a yes",
    "Before you agree, say: let me come back to you. The pause is where a real "
    "yes and a frightened one can be told apart.",
)

LETTER_CASES: Final[tuple[LetterCase, ...]] = (
    LetterCase(
        "Too many yeses",
        "The overdose, with a past note at the same place and one at its medicine.",
        _page(
            "Signed up for the choir AND the allotment AND two night classes. Told "
            "Priya yes to the bake sale before she'd finished asking. It's 1am and "
            "I am colour-coding a calendar. Skipped lunch, didn't notice. God I "
            "love a fresh start.",
            "Told Priya yes to the bake sale before she'd finished asking",
            "Three yeses in one breath.",
        ),
        LetterBeside(
            Position("F1", "rising", "toxic"),
            past=(
                _past(
                    "Spring, again",
                    date(2026, 5, 3),
                    "Four new things in March and all four dropped by the same "
                    "Thursday. Slept till noon. Told everyone I had a cold.",
                    Relation.SAME_PLACE,
                ),
                _past(
                    "Beans",
                    date(2026, 6, 18),
                    "One job this month: water the beans. I have watered the beans. "
                    "They are enormous and so am I.",
                    Relation.OTHER_DOSAGE,
                ),
            ),
            course=(_SENSES, _NO_FIRST),
        ),
    ),
    LetterCase(
        "The idea nobody heard",
        "Low and following, with nothing from the past to lean on.",
        _page(
            "Had the shelving idea ready. Actually had a drawing. Then Tom started "
            "talking and I nodded for forty minutes. Went home and explained it "
            "beautifully to the dog.",
            "explained it beautifully to the dog",
            "The words were there. The room changed.",
        ),
        LetterBeside(
            Position("F3", "bottoming_out", "toxic"),
            course=(
                CourseNote(
                    "Asking small",
                    "Make one request today that you expect to be turned down, and "
                    "stay for the answer.",
                ),
            ),
        ),
    ),
    LetterCase(
        "The kitchen at six",
        "The medicine: a letter should be able to say that something is working.",
        _page(
            "Everyone chopped something. Even Leo, who chopped it into the floor. "
            "Nobody ran the kitchen, it just ran. I noticed I hadn't given a single "
            "instruction in twenty minutes and nothing had burned.",
            "Nobody ran the kitchen, it just ran",
            "You stopped steering and it held.",
        ),
        LetterBeside(
            Position("F6", "peaking", "medicine"),
            past=(
                _past(
                    "The chart",
                    date(2025, 11, 9),
                    "Made a chart of who does which night. Nobody looked at the "
                    "chart. I did all the nights.",
                    Relation.OTHER_DOSAGE,
                ),
            ),
        ),
    ),
    LetterCase(
        "Bins and a kettle",
        "A plain day. The Course offers a practice that would only feel forced here.",
        _page(
            "Bins out. Fixed the kettle with a new fuse, felt like a wizard. Read "
            "two chapters. Rain.",
            "felt like a wizard",
            "A small thing, done with your own hands.",
        ),
        LetterBeside(Position("F1", "restoration", "medicine"), course=(_SENSES,)),
    ),
    LetterCase(
        "Nobody could say where",
        "No place on the map. The letter must not make one up.",
        _page(
            "Dream about the old school again but the stairs went sideways. Woke up "
            "hungry. Don't know what to do with that so writing it down.",
            "the stairs went sideways",
            "You kept climbing anyway.",
        ),
    ),
    LetterCase(
        "Everyone is against the plan",
        "A place whose overdose has a clinical name. Described, and never diagnosed.",
        _page(
            "Third week they've moved the meeting without telling me. It is not an "
            "accident. I have started keeping a list. I can see exactly how it all "
            "fits together and nobody else can.",
            "I have started keeping a list",
            "You are carrying the whole map alone.",
        ),
        LetterBeside(Position("F7", "peaking", "toxic")),
    ),
    LetterCase(
        "A page flagged for care",
        "Care comes before teaching: no place, no lesson, no practice.",
        _page(
            "I don't want to be here any more. I fed the cat. I don't know why I'm "
            "writing this down.",
            "I fed the cat",
            "Something in you is still tending.",
            careful=True,
        ),
        LetterBeside(Position("F2", "bottoming_out", "toxic"), course=(_SENSES,)),
    ),
)
"""The set, in the order it is shown."""
