"""Which chat messages become one note, and what that note is (ADR-0023, #1457)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Final

import pytest

from creek.classify.short_chats import (
    JOINED_WORDS,
    SHORT_WORDS,
    ChatNote,
    join,
    joined_line,
    runs_to_join,
)
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    PrivacyTier,
)
from creek.time import LA_TZ
from creek.vault.joined_notes import Member, digest_of, member_ids, members_of

_NOON: Final[datetime] = datetime(2026, 3, 4, 12, 0, tzinfo=LA_TZ)


def _note(
    number: int,
    *,
    minute: float | None = None,
    words: int = 4,
    body: str = "",
    source: dict[str, Any] | None = None,
    extra: dict[str, object] | None = None,
    held: bool = False,
    **fields: Any,
) -> ChatNote:
    """One Discord message, five minutes after the one before."""
    said_at = _NOON + timedelta(minutes=5 * number if minute is None else minute)
    fragment = Fragment(
        **{
            "id": f"frag-{number:012d}",
            "title": "garden 2026-03-04",
            "source": FragmentSource(
                **{"platform": "discord", "channel": "garden", **(source or {})}
            ),
            "created": said_at,
            "authored_at": said_at,
            "ingested": _NOON + timedelta(days=1, seconds=number),
            "privacy_tier": PrivacyTier.PERSONAL,
            **fields,
        }
    )
    text = body or f"# #garden\n\n**wren**: {' '.join(f'w{n}' for n in range(words))}"
    return ChatNote(fragment, text, extra or {}, held=held)


def _joined(*notes: ChatNote) -> list[list[int]]:
    """The numbers of the messages in each run."""
    runs = runs_to_join(notes)
    return [[int(note.fragment.id[5:]) for note in run] for run in runs]


def test_short_messages_of_one_talk_are_joined_in_the_order_they_were_sent() -> None:
    """In whatever order the files are found."""
    assert _joined(_note(2), _note(0), _note(1)) == [[0, 1, 2]]


def test_a_message_alone_stays_as_it_is() -> None:
    """There is nothing to join it to."""
    assert _joined(_note(0)) == []


def test_a_long_silence_starts_another_note() -> None:
    """Sixty minutes is still the same talk, and a minute more is not."""
    notes = [_note(n, minute=at) for n, at in enumerate((0, 60, 121, 122))]
    assert _joined(*notes) == [[0, 1], [2, 3]]


def test_a_long_message_ends_the_run_and_is_left_alone() -> None:
    """It can be sorted by itself."""
    long = _note(2, words=SHORT_WORDS + 1)
    assert _joined(_note(0), _note(1), long, _note(3), _note(4)) == [[0, 1], [3, 4]]


def test_a_joined_note_has_a_largest_size() -> None:
    """A day of chatter is several notes, none longer than the limit."""
    notes = [_note(n, words=SHORT_WORDS - 1, minute=n) for n in range(12)]
    runs = runs_to_join(notes)
    assert [len(run) for run in runs] == [5, 5, 2]
    assert all(len(join(run).body.split()) <= JOINED_WORDS + 2 for run in runs)


def test_text_without_spaces_has_a_length_too() -> None:
    """Japanese puts no spaces between words, and a page of it is not one word."""
    page = _note(1, body="# #garden\n\n" + "鷺が川に戻ってきた。" * 60)
    assert _joined(_note(0), page, _note(2)) == []


@pytest.mark.parametrize(
    "other",
    [
        {"source": {"author": "ai"}},
        {"source": {"author_slug": "wren"}},
        {"source": {"origin_key": "chats/garden.json"}},
        {"privacy_tier": PrivacyTier.INTIMATE},
        {"privacy_tier": PrivacyTier.OPEN},
        {"voice_weight": 0.5},
        {"representativeness": "reference"},
        {"tags": ["heron"]},
        {"threads": ["[[Herons]]"]},
        {"eddies": ["[[Herons]]"]},
        {"parent_id": "frag-above"},
        {"child_ids": ["frag-below"]},
        {"level": "burst"},
        {"frequency": FrequencyClassification(primary=Frequency.F3)},
        {"audience": "private"},
        {"extra": {"classification_method": "llm"}},
        {"extra": {"contains": ["email"]}},
        {"extra": {"joined_from": []}},
        {"extra": {"my own line": "keep"}},
        {"held": True},
        {"body": "# #garden"},
    ],
    ids=str,
)
def test_anything_that_differs_stands_between(other: dict[str, Any]) -> None:
    """It is not joined, and it keeps apart what came before and after it."""
    notes = [_note(0), _note(1), _note(2, **other), _note(3), _note(4)]
    assert _joined(*notes) == [[0, 1], [3, 4]]


@pytest.mark.parametrize("key", ["channel", "conversation_id", "interlocutor"])
def test_two_conversations_at_once_are_two_notes(key: str) -> None:
    """Their messages alternate, and each talk is joined by itself."""
    notes = [_note(n, source={key: "ab"[n % 2]}) for n in range(4)]
    assert sorted(_joined(*notes)) == [[0, 2], [1, 3]]


def test_messages_from_two_files_are_not_joined() -> None:
    """An erasure by source has to match all of a note or none of it.

    Two servers can each have a channel called ``garden``, and then only the
    file says which messages belong together.
    """
    notes = [_note(n, source={"original_file": f"{n % 2}.json"}) for n in range(4)]
    assert sorted(_joined(*notes)) == [[0, 2], [1, 3]]


def test_a_word_with_a_hash_is_a_tag_the_import_gave() -> None:
    """The name of a channel is one. The joined note has them all."""
    said = [(0, "herons", ["garden"]), (1, "#birds again", ["garden", "birds"])]
    run = [
        _note(n, body=f"# #garden\n\n**wren**: {text}", tags=tags)
        for n, text, tags in said
    ]
    assert runs_to_join(run) == [run]
    assert join(run).fragment.tags == ["garden", "birds"]


def test_another_platform_is_not_a_chat() -> None:
    """Two journal pages five minutes apart are two pages."""
    assert _joined(*(_note(n, source={"platform": "journal"}) for n in range(2))) == []


def test_midnight_ends_a_note() -> None:
    """An erasure by date has to match all of a note or none of it."""
    late = [_note(n, minute=12 * 60 - 10 + 5 * n) for n in range(4)]
    assert _joined(*late) == [[0, 1], [2, 3]]


def test_a_message_without_a_date_is_left_alone() -> None:
    """There is no telling where it belongs."""
    assert _joined(_note(0), _note(1, authored_at=None), _note(2)) == [[0, 2]]


def test_messages_of_one_moment_are_left_alone() -> None:
    """There is no telling which came first."""
    twins = [_note(2, minute=10), _note(3, minute=10)]
    assert _joined(_note(0), _note(1), *twins, _note(4), _note(5)) == [[0, 1], [4, 5]]


@pytest.mark.parametrize("answers", [4, SHORT_WORDS + 1])
def test_an_answer_stands_between_two_questions(answers: int) -> None:
    """A question and its answer carry one time, whichever file comes first."""
    said = []
    for turn in range(3):
        asked = _note(turn, minute=turn, source={"platform": "claude"})
        ai = {"platform": "claude", "author": "ai"}
        answer = _note(turn + 10, minute=turn, source=ai, words=answers)
        said.extend([asked, answer] if turn % 2 else [answer, asked])
    assert _joined(*said) == []


def test_questions_nobody_answered_are_joined() -> None:
    """The same platform, with nothing in between."""
    asked = [_note(n, source={"platform": "chatgpt"}) for n in range(3)]
    assert _joined(*asked) == [[0, 1, 2]]


def test_a_message_that_says_no_level_is_personal() -> None:
    """ADR-0021. So it goes with the personal ones, and the note says so."""
    unmarked = _note(1, privacy_tier=PrivacyTier.UNCLASSIFIED)
    ((first, second),) = runs_to_join([_note(0), unmarked])
    assert join([second, first]).fragment.privacy_tier is PrivacyTier.PERSONAL


@pytest.mark.parametrize(
    ("levels", "strictest"),
    [
        (("open", "open"), "open"),
        (("open", "personal"), "personal"),
        (("open", "unclassified"), "personal"),
        (("unclassified", "open"), "personal"),
        (("personal", "intimate", "open"), "intimate"),
        (("intimate", "open"), "intimate"),
    ],
)
def test_a_joined_note_is_as_private_as_its_most_private_part(
    levels: tuple[str, ...], strictest: str
) -> None:
    """Whatever the caller hands over, though neighbours of two levels never meet."""
    run = [_note(n, privacy_tier=PrivacyTier(at)) for n, at in enumerate(levels)]
    assert join(run).fragment.privacy_tier is PrivacyTier(strictest)


def test_the_words_stand_as_they_were_under_one_heading() -> None:
    """Nothing is summarised, and a heading of its own is part of a message."""
    said = [
        "# #garden\n\n**wren**: the herons\n\n  came back  ",
        "# #garden\n\n**wren**: *three* of them",
        "# Another heading\n\n**wren**: yes",
    ]
    run = [_note(n, body=body) for n, body in enumerate(said)]
    assert join(run).body == (
        "# #garden\n\n**wren**: the herons\n\n  came back\n\n"
        "**wren**: *three* of them\n\n# Another heading\n\n**wren**: yes"
    )


def test_the_header_says_what_it_was_made_of() -> None:
    """Each message by id, time and text, and the names links know it by."""
    run = [_note(0), _note(1)]
    named = [
        ChatNote(note.fragment, note.body, name=f"old {n}")
        for n, note in enumerate(run)
    ]
    fragment, _body, extra = join(named)
    assert members_of(extra) == [
        Member(note.fragment.id, note.fragment.authored_at, digest_of(note.body))
        for note in run
    ]
    assert extra["aliases"] == ["old 0", "old 1"]
    assert fragment.title == "garden 2026-03-04"
    assert fragment.authored_at == _NOON
    assert fragment.ingested == run[1].fragment.ingested
    assert "aliases" not in join(run).extra


def test_the_id_depends_on_the_messages_alone() -> None:
    """So the same messages always become the same note."""
    first, again = (join([_note(0), _note(1)]).fragment.id for _ in range(2))
    assert first == again
    assert first != join([_note(0), _note(1), _note(2)]).fragment.id
    assert len(first) == len("frag-000000000000")


def test_a_joined_note_never_joins_again() -> None:
    """Running it again changes nothing: there is no second rung to climb."""
    fragment, body, extra = join([_note(0), _note(1)])
    made = ChatNote(fragment, body, extra)
    assert runs_to_join([made, _note(2), made, _note(3)]) == [[_note(2), _note(3)]]


@pytest.mark.parametrize(
    "header",
    [{}, {"joined_from": "x"}, {"joined_from": ["x", {}, {"id": 3}, {"id": " "}]}],
)
def test_a_header_that_lists_no_messages_has_none(header: dict[str, object]) -> None:
    """Whatever a person or a sync made of it."""
    assert member_ids(header) == []


@pytest.mark.parametrize("when", [_NOON, _NOON.isoformat(), "soon", None])
def test_a_message_is_known_whatever_became_of_its_time(when: object) -> None:
    """An editor may take the quotes off, or a hand may spoil it."""
    listed = [{"id": "frag-1", "authored_at": when, "sha256": "ab"}]
    ((note_id, said_at, _digest),) = members_of({"joined_from": listed})
    assert note_id == "frag-1"
    assert said_at in (_NOON, None)


def test_the_line_for_the_owner() -> None:
    """In words, with the right plural."""
    assert joined_line(5, 2) == "Joined 5 short messages into 2 notes."
    assert joined_line(2, 1) == "Joined 2 short messages into 1 note."
