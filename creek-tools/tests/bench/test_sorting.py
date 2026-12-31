"""``bench sorting``: models beside the writer's own phase and dosage."""

from __future__ import annotations

import json
import stat
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from creek.classify.llm.completion import Completion
from creek.classify.llm.prompts import build_classification_prompt
from creek.config import LLMConfig
from creek.models import Dosage, Phase
from creek_mcp.bench import sorting
from creek_mcp.bench.cli import EXIT_FAILED, EXIT_OK, EXIT_REFUSED, main
from creek_mcp.bench.sorting import (
    OPEN,
    Answer,
    ClaudeSorter,
    JevSorter,
    Labelled,
    LocalSorter,
    compare,
    jev_request,
    labelled_posts,
    load_labels,
    meanings,
    render,
)
from creek_mcp.tools.handshake import CREEK_MARKER

if TYPE_CHECKING:
    from pathlib import Path

    from creek_mcp.bench.sorting import Sorter

CLAUDE = "claude-sonnet-5-6"
SECRET = "The heron never left the pond that winter."

_NOTE = """---
type: fragment
id: frag-{number:08x}
title: "{title}"
privacy_tier: {tier}
source:
  platform: {platform}
  author: self
{extra}---

{body}
"""
_PUBLIC = "published: true\nsubstack_audience: everyone\n"


def _add(vault: Path, title: str, extra: str = _PUBLIC, **over: Any) -> None:
    """Write one note into *vault*."""
    folder = vault / "01-Fragments"
    number = len(list(folder.iterdir())) + 1
    fields = {"tier": "unclassified", "platform": "substack", "body": SECRET} | over
    text = _NOTE.format(number=number, title=title, extra=extra, **fields)
    (folder / f"{number}.md").write_text(text, encoding="utf-8")


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return an empty Creek vault."""
    vault = tmp_path / "vault"
    (vault / CREEK_MARKER).mkdir(parents=True)
    (vault / "01-Fragments").mkdir()
    return vault


def _labels(tmp_path: Path, *rows: tuple[str, str, str]) -> Path:
    """Write *rows* as the writer's own answers."""
    path = tmp_path / "labels.json"
    keys = ("title", "phase", "dosage")
    path.write_text(json.dumps([dict(zip(keys, row, strict=True)) for row in rows]))
    return path


def _post(phase: str = "rising", dosage: str = "medicine") -> Labelled:
    """Return one labelled post."""
    return Labelled("Pond days", SECRET, phase, dosage)


def _jev(reply: object, status: int = 200) -> tuple[JevSorter, list[httpx.Request]]:
    """Return a Jev that gives *reply*, and the requests it gets."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=reply)

    client = httpx.Client(transport=httpx.MockTransport(answer))
    return JevSorter("key-1", client), seen


def _reply(phase: str = "rising", dosage: str = "toxic") -> dict[str, object]:
    """Return an answer in TypeSafe's shape."""
    return {
        "model": sorting.JEV_MODEL,
        "answers": {
            "phase": {"type": "choice", "choice": phase, "confidence": 0.7},
            "dosage": {"type": "choice", "choice": dosage, "confidence": 0.6},
        },
        "usage": {"input_tokens": 1_000_000, "output_tokens": 0},
    }


class _Claude:
    """A stand-in for Anthropic's provider."""

    is_cloud = True
    model = CLAUDE
    available = True

    def __init__(self, text: str) -> None:
        """Answer every prompt with *text*."""
        self.text = text
        self.asked: list[tuple[str, int | None]] = []

    def complete(
        self, prompt: str, *, max_tokens: int | None = None, system: str | None = None
    ) -> Completion:
        """Record the call and answer it."""
        del system
        self.asked.append((prompt, max_tokens))
        completion = Completion(text=self.text, stop_reason="end_turn")
        object.__setattr__(completion, "usage", None)
        return completion


_YAML = """```yaml
wavelength:
  shown: The heron never left
  phase: rising
  mode: inhabit
  orientation: feel
  dosage: toxic
confidence_scores:
  mode: 0.9
  orientation: 0.9
  dosage: 0.9
```"""


# ---- The writer's answers ----


def test_labels_are_read_whatever_quotes_the_title_has(tmp_path: Path) -> None:
    """A title copied with curly quotes and odd spaces is the same title."""
    path = _labels(tmp_path, ("You\u2019re  Your Own Guide", "rising", "medicine"))

    assert load_labels(path) == {"you're your own guide": ("rising", "medicine")}


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        "{}",
        '["a title"]',
        '[{"title": "A", "phase": "rising"}]',
        '[{"title": 3, "phase": "rising", "dosage": "toxic"}]',
        '[{"title": "A", "phase": "soaring", "dosage": "toxic"}]',
        '[{"title": "A", "phase": "rising", "dosage": "lots"}]',
        '[{"title": "A", "phase": "rising", "dosage": "toxic"},'
        ' {"title": "a ", "phase": "rising", "dosage": "toxic"}]',
    ],
)
def test_labels_in_any_other_shape_are_refused(tmp_path: Path, text: str) -> None:
    """Nothing is guessed from a file that isn't the writer's answers."""
    path = tmp_path / "labels.json"
    path.write_text(text)

    with pytest.raises(ValueError, match="--labels must be"):
        load_labels(path)


# ---- Which posts may be sent ----


@pytest.mark.parametrize(
    ("extra", "over"),
    [
        ("", {}),
        ("published: false\nsubstack_audience: everyone\n", {}),
        ("published: true\nsubstack_audience: only_paid\n", {}),
        ("published: true\n", {}),
        (_PUBLIC, {"tier": "intimate"}),
        (_PUBLIC, {"tier": "a-word-creek-does-not-know"}),
        (_PUBLIC, {"platform": "markdown"}),
        (_PUBLIC + "parent_id: frag-00000009\n", {}),
    ],
)
def test_only_a_public_post_is_ever_taken(
    vault: Path, extra: str, over: dict[str, str]
) -> None:
    """A draft, a paid post, a private note and a part stay out, labelled or not."""
    _add(vault, "Pond days", extra, **over)

    with pytest.raises(ValueError, match="no label matches a published post"):
        labelled_posts(vault, {"pond days": ("rising", "medicine")})


def test_a_labelled_public_post_is_taken_whole(vault: Path) -> None:
    """The post comes with its words and the writer's answers, and no other does."""
    _add(vault, "Pond days")
    _add(vault, "Nobody labelled this")

    posts = labelled_posts(vault, {"pond days": ("peaking", "toxic")})

    assert posts == [Labelled("Pond days", SECRET, "peaking", "toxic")]


def test_two_posts_with_one_title_are_refused(vault: Path) -> None:
    """The writer's answer is for one of them, and nothing says which."""
    _add(vault, "Pond days")
    _add(vault, "Pond days", body="Another year.")

    with pytest.raises(ValueError, match="share a labelled title"):
        labelled_posts(vault, {"pond days": ("rising", "medicine")})


def test_a_folder_that_is_no_vault_is_refused(tmp_path: Path) -> None:
    """A wrong path is said, not read as an empty vault."""
    with pytest.raises(ValueError, match="--vault does not name"):
        labelled_posts(tmp_path, {"a": ("rising", "medicine")})


# ---- Each sorter ----


def test_jev_is_asked_with_creeks_own_words_for_every_answer() -> None:
    """Every phase and dosage has the meaning Creek's prompt gives it, and no other."""
    assert set(meanings("phase")) == set(Phase)
    assert set(meanings("dosage")) == set(Dosage)
    prompt = build_classification_prompt(
        LLMConfig(), sorting._fragment_for(sorting._entry(_post())), SECRET
    )
    flat = " ".join(prompt.split())
    for name in ("phase", "dosage"):
        said = {k: v for k, v in meanings(name).items() if k != OPEN}
        assert all(f"{word}: {meaning}" in flat for word, meaning in said.items())
    assert meanings("dosage")["toxic"].endswith("self-loathing, isolation")


def test_jev_reads_what_creeks_prompt_holds_and_no_more() -> None:
    """A long post is cut where Creek cuts it, so all sorters read the same words."""
    post = Labelled("Pond days", "word " * 5_000, "rising", "medicine")

    state = str(jev_request(post)["state"])

    assert state.startswith("Pond days\n\nword word")
    assert len(state) < 8_192 + 20


def test_jevs_answer_and_cost_are_read() -> None:
    """The two choices, and the price of the tokens it says it read."""
    jev, seen = _jev(_reply())

    assert jev.sort(_post()) == Answer("rising", "toxic")
    assert jev.cost() == pytest.approx(sorting.JEV_PRICE)
    assert seen[0].headers["authorization"] == "Bearer key-1"
    assert str(seen[0].url) == sorting.JEV_URL


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ({}, 200),
        ([], 200),
        (_reply(phase="soaring"), 200),
        (_reply(dosage="lots"), 200),
        (_reply(), 529),
        (_reply(), 429),
    ],
)
def test_an_answer_that_cannot_be_used_is_no_answer(reply: object, status: int) -> None:
    """It isn't counted as leaving the post open."""
    jev, _seen = _jev(reply, status)

    assert jev.sort(_post()) == Answer(answered=False)


def test_a_dropped_connection_is_no_answer() -> None:
    """One lost request doesn't end the run."""

    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("gone", request=request)

    jev = JevSorter("k", httpx.Client(transport=httpx.MockTransport(drop)))

    assert jev.sort(_post()) == Answer(answered=False)


@pytest.mark.parametrize("status", [400, 401, 402, 422])
def test_a_refusal_ends_the_run(status: int) -> None:
    """A bad key or an empty account would refuse every other post too."""
    jev, _seen = _jev({"detail": "no"}, status)

    with pytest.raises(httpx.HTTPStatusError):
        jev.sort(_post())


def test_claude_gets_creeks_prompt_and_room_to_think(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The prompt is the one Creek sends, and the answer isn't cut off at 1,024."""
    claude = _Claude(_YAML)
    sorter = ClaudeSorter(CLAUDE, lambda _config: claude)
    monkeypatch.setattr(sorter._spent, "read", 1_000_000)
    monkeypatch.setattr(sorter._spent, "written", 1_000_000)

    assert sorter.sort(_post()) == Answer("rising", "toxic")
    prompt, room = claude.asked[0]
    assert SECRET in prompt
    assert "Fragment title: Pond days" in prompt
    assert room == sorting.CLAUDE_MAX_TOKENS
    assert sorter.cost() == pytest.approx(12.0)


def test_claudes_tokens_are_counted() -> None:
    """The cost comes from what Anthropic reports."""

    class _Counted(_Claude):
        def complete(self, prompt: str, **kwargs: Any) -> Completion:
            completion = super().complete(prompt, **kwargs)
            usage = {"input_tokens": 500_000, "output_tokens": 100_000}
            object.__setattr__(completion, "usage", usage)
            return completion

    sorter = ClaudeSorter(CLAUDE, lambda _config: _Counted(_YAML))
    sorter.sort(_post())
    sorter.sort(_post())

    assert sorter.cost() == pytest.approx(2 * (0.5 * 2 + 0.1 * 10))


def test_an_unreadable_answer_from_claude_is_paid_for_once() -> None:
    """The most a run can cost counts one call for each post, so there is one."""
    claude = _Claude("I would rather not.")
    sorter = ClaudeSorter(CLAUDE, lambda _config: claude)

    assert not sorter.sort(_post()).answered
    assert len(claude.asked) == 1


def test_the_most_it_can_cost_covers_a_full_answer() -> None:
    """The bound is more than the prompt's price and a full answer's price."""
    posts = [_post(), _post()]
    written = 2 * sorting.CLAUDE_MAX_TOKENS * 10 / 1_000_000

    assert ClaudeSorter(CLAUDE).most_it_can_cost(posts) > written
    assert 0 < JevSorter().most_it_can_cost(posts) < 0.001
    assert LocalSorter("qwen3:8b").most_it_can_cost(posts) == 0


def test_the_local_model_sorts_as_creek_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """It goes through Creek's classifier, and costs nothing."""
    sorter = LocalSorter("qwen3:8b")
    monkeypatch.setattr(sorter._classifier, "_available", True)
    monkeypatch.setattr(sorter._classifier, "_invoke_llm", lambda *_a, **_k: _YAML)

    assert sorter.ready
    assert sorter.sort(_post()) == Answer("rising", "toxic")
    assert sorter.cost() == 0


# ---- The comparison ----


class _Says:
    """A sorter that gives the answers it was made with."""

    ready = True

    def __init__(self, name: str, *answers: Answer, abroad: bool = False) -> None:
        """Give *answers* in turn."""
        self.name = name
        self.leaves_device = abroad
        self.asked: list[Labelled] = []
        self._answers = answers

    def most_it_can_cost(self, posts: Any) -> float:
        """Return a price that is easy to find."""
        return 0.25 * len(list(posts))

    def cost(self) -> float:
        """Return a price that is easy to find."""
        return 0.125

    def sort(self, post: Labelled) -> Answer:
        """Give the next answer."""
        self.asked.append(post)
        return self._answers[len(self.asked) - 1]


def test_right_wrong_open_and_none_are_told_apart() -> None:
    """Five posts, one for each thing an answer can be."""
    posts = [
        _post("rising"),
        _post("rising"),
        _post("peaking"),
        _post("rising"),
        _post(OPEN),
    ]
    sorter = _Says(
        "one",
        Answer("rising", "medicine"),
        Answer("peaking", "toxic"),
        Answer(OPEN, OPEN),
        Answer("rising", "medicine", answered=False),
        Answer(OPEN, "medicine"),
    )

    table = render(posts, compare(posts, [sorter])).splitlines()

    rows = [line.split() for line in table]
    assert ["one", "2", "1", "1", "1"] in rows
    assert ["one", "answer", "for", "all", "3", "2"] in rows
    dosage = rows[rows.index(["dosage"]) :]
    assert ["one", "2", "1", "1", "1"] in dosage
    assert ["one", "answer", "for", "all", "5", "0"] in dosage
    assert any(line.startswith("  one: 0 s, $0.1250") for line in table)


# ---- The command ----


def _run(vault: Path, labels: Path, *flags: str) -> int:
    """Run the command as a person would."""
    out = vault.parent / "answers.json"
    base = ["sorting", "--vault", str(vault), "--labels", str(labels)]
    return main([*base, "--out", str(out), *flags])


@pytest.fixture(name="ready")
def _ready(vault: Path, tmp_path: Path) -> tuple[Path, Path]:
    """Return a vault with one public post, and the writer's answers."""
    _add(vault, "Pond days")
    rows = [("Pond days", "rising", "medicine"), ("A draft", "peaking", "toxic")]
    return vault, _labels(tmp_path, *rows)


def _use(monkeypatch: pytest.MonkeyPatch, *sorters: Sorter) -> None:
    """Have the command use *sorters*."""
    monkeypatch.setattr(sorting, "_sorters", lambda _args, _env: list(sorters))


def test_without_the_flag_nothing_is_sent(
    ready: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The plan says what would go where and for how much, and nobody is asked."""
    cloud, local = _Says("far", abroad=True), _Says("near")
    _use(monkeypatch, local, cloud)

    assert _run(*ready, "--local", "near", "--jev") == EXIT_OK

    said = capsys.readouterr().out
    assert "Nothing was sent" in said
    assert "1 published posts to far, for at most $0.25" in said
    assert "near" not in said
    assert "1 labelled titles match no published post" in said
    assert not cloud.asked
    assert not local.asked
    assert not (ready[0].parent / "answers.json").exists()


@pytest.mark.parametrize(
    ("consent", "typesafe", "anthropic", "missing"),
    [
        (None, "k", "k", "CREEK_CLOUD_CONSENT"),
        ("1", None, "k", "TYPESAFE_API_KEY"),
        ("1", "k", " ", "ANTHROPIC_API_KEY"),
    ],
)
def test_sending_needs_consent_and_both_keys(
    ready: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    consent: str | None,
    typesafe: str | None,
    anthropic: str,
    missing: str,
) -> None:
    """The flag alone sends nothing, and the refusal names what is missing."""
    cloud = _Says("far", Answer(), abroad=True)
    _use(monkeypatch, cloud)
    monkeypatch.delenv("CREEK_ANTHROPIC_CONSENT", raising=False)
    for name, value in (
        ("CREEK_CLOUD_CONSENT", consent),
        ("TYPESAFE_API_KEY", typesafe),
        ("ANTHROPIC_API_KEY", anthropic),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    flags = ("--jev", "--claude", CLAUDE, "--send-published-posts")
    assert _run(*ready, *flags) == EXIT_REFUSED

    assert missing in capsys.readouterr().err
    assert not cloud.asked


def test_a_run_prints_counts_and_keeps_titles_in_a_private_file(
    ready: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The table names no post, and neither place holds a post's words."""
    monkeypatch.setenv("CREEK_CLOUD_CONSENT", "1")
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    _use(monkeypatch, _Says("far", Answer("rising", "toxic"), abroad=True))

    assert _run(*ready, "--jev", "--send-published-posts") == EXIT_OK

    said = capsys.readouterr().out
    out = ready[0].parent / "answers.json"
    kept = out.read_text(encoding="utf-8")
    assert "Pond days" not in said
    assert SECRET not in said + kept
    assert json.loads(kept) == [
        {
            "title": "Pond days",
            "yours": {"phase": "rising", "dosage": "medicine"},
            "far": {"phase": "rising", "dosage": "toxic", "answered": True},
        }
    ]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_a_local_model_alone_needs_no_flag(
    ready: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing leaves the computer, so there is nothing to agree to."""
    near = _Says("near", Answer("rising", "toxic"))
    _use(monkeypatch, near)

    assert _run(*ready, "--local", "near") == EXIT_OK
    assert len(near.asked) == 1


def test_a_local_model_that_is_not_there_is_said(
    ready: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The run stops, and doesn't count every post as unanswered."""
    near = _Says("near")
    near.ready = False
    _use(monkeypatch, near)

    assert _run(*ready, "--local", "near") == EXIT_REFUSED
    assert "does not serve the --local model" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flags", "said"),
    [
        ((), "name at least one"),
        (("--local", "big-cloud"), "cloud"),
        (("--local", "big:cloud"), "cloud"),
        (("--claude", "claude-other"), "has a price for"),
    ],
)
def test_flags_that_make_no_run_are_refused(
    ready: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    said: str,
) -> None:
    """A model Ollama answers from its own servers doesn't pass for a local one."""
    assert _run(*ready, *flags) == EXIT_REFUSED
    assert said in capsys.readouterr().err


def test_earlier_answers_are_not_overwritten(
    ready: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Said before anything is paid for."""
    (ready[0].parent / "answers.json").write_text("mine")

    assert _run(*ready, "--jev") == EXIT_REFUSED
    assert "--out already exists" in capsys.readouterr().err


def test_the_real_sorters_are_built_without_a_call(
    ready: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """The plan works with no key, no account and no model at all."""
    assert _run(*ready, "--local", "q", "--jev", "--claude", CLAUDE) == EXIT_OK

    said = capsys.readouterr().out
    assert f"to {sorting.JEV_MODEL}, for at most $0.01" in said
    assert f"to {CLAUDE}, for at most $0.0" in said


def test_a_refused_account_is_a_failure_that_shows_no_answer(
    ready: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The vendor's own words may repeat the request, so only the kind is shown."""
    monkeypatch.setenv("CREEK_CLOUD_CONSENT", "1")
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    jev, _seen = _jev({"detail": SECRET}, 402)
    _use(monkeypatch, jev)

    assert _run(*ready, "--jev", "--send-published-posts") == EXIT_FAILED
    assert SECRET not in "".join(capsys.readouterr())
