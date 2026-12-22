"""The auto-merge rules an agent reads must match the gate that enforces them.

Issue #2118. ``.claude/skills/address-feedback/SKILL.md`` Step 6 tells an agent
when to hand a merge to GitHub, which ``pr-ready.sh`` answers to accept, and
when to take auto-merge off again. Nothing executes that prose, so a deleted
row or a renamed token would leave the agent merging on a rule nobody wrote.

Issue #2117 adds the second half. The ``claude-review`` job fails on purpose
after posting ``CHANGES_REQUESTED``, so a red review means "changes requested"
and not only "the reviewer broke". Four documents and one workflow trigger act
on that check, and each has to know both meanings.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

from tests.shell_command_support import (
    RALPH_SCRIPTS_DIR,
    REPO_ROOT,
    WORKFLOWS_DIR,
    load_yaml,
    non_comment_lines,
)

if TYPE_CHECKING:
    from pathlib import Path

_CLAUDE_DIR = REPO_ROOT / ".claude"
_SKILLS = _CLAUDE_DIR / "skills"
ADDRESS_FEEDBACK = _SKILLS / "address-feedback" / "SKILL.md"
AWAIT_REVIEW = _SKILLS / "await-claude-review" / "SKILL.md"
RALPH_TICK = _CLAUDE_DIR / "commands" / "ralph-tick.md"
FLEET = RALPH_SCRIPTS_DIR / "FLEET.md"
PR_READY = RALPH_SCRIPTS_DIR / "pr-ready.sh"
ITERATION_TRIGGER = WORKFLOWS_DIR / "iteration-trigger.yml"

#: The answers that let the skill go on to merge or to turn auto-merge on.
_ACCEPTED_TOKENS = frozenset({"ready", "ready-comments", "pending"})

_BACKTICKED = re.compile(r"`([a-z][a-z-]*)`")

#: How ``pr-ready.sh`` spells a token it prints: directly, or through one of
#: the two variables a later ``echo`` reads.
_EMITTED = re.compile(
    r'(?:\becho\s+|\bready_token=|\bREVIEW_FAILED_TOKEN=)"([a-z][a-z-]*)"'
)


def _skill_text() -> str:
    """Return the address-feedback skill's full text."""
    return ADDRESS_FEEDBACK.read_text(encoding="utf-8")


def _line_starting(text: str, opening: str) -> str:
    """Return the one line of ``text`` that begins with ``opening``.

    Args:
        text: The document to search.
        opening: The exact text the line starts with.

    Returns:
        The matching line, which for these documents is a whole paragraph.
    """
    matching = [line for line in text.splitlines() if line.startswith(opening)]
    assert len(matching) == 1, (
        f"expected exactly one line starting {opening!r}, found {len(matching)}"
    )
    return matching[0]


def _merge_state_actions() -> dict[str, str]:
    """Return the skill's ``mergeable_state`` table as ``{state: action}``."""
    _, header, table = _skill_text().partition("| `mergeable_state` | Action |\n")
    assert header, "the skill lost its `mergeable_state` routing table"
    actions: dict[str, str] = {}
    for line in table.splitlines():
        if not line.startswith("|"):
            break
        _, states, action, _ = line.split("|")
        for state in _BACKTICKED.findall(states):
            actions[state] = action.lower()
    return actions


def _emitted_tokens() -> set[str]:
    """Return every token literal ``pr-ready.sh`` can print."""
    return set(_EMITTED.findall("\n".join(non_comment_lines(PR_READY))))


def test_blocked_is_the_only_state_that_turns_auto_merge_on() -> None:
    """GitHub refuses auto-merge on a clean PR and ignores a red optional check."""
    actions = _merge_state_actions()
    assert set(actions) == {"blocked", "clean", "behind", "unstable"}

    assert "**turn on auto-merge**" in actions["blocked"]
    assert "if any check has failed, do not" in actions["blocked"]
    for state in ("clean", "behind"):
        assert "squash-merge directly" in actions[state]
        assert "turn on auto-merge" not in actions[state]
    assert "don't use auto-merge" in actions["unstable"]
    assert "wait for it to finish" in actions["unstable"]
    assert "squash-merge directly" in actions["unstable"]


def test_the_skill_accepts_only_tokens_the_gate_prints() -> None:
    """A renamed token would make the skill's cross-check unsatisfiable.

    The refusals are compared as well. They are only examples, since any other
    token stops the merge, but a stale one tells the reader to look for an
    answer the gate no longer gives.
    """
    rule = _line_starting(_skill_text(), "- `scripts/ralph/pr-ready.sh <N>` agrees:")
    accepted_text, split, refused_text = rule.partition("Any other token")
    assert split, "the skill no longer says that any other token stops the merge"
    assert "means stop" in refused_text

    accepted = set(_BACKTICKED.findall(accepted_text.partition("it prints")[2]))
    refused = set(_BACKTICKED.findall(refused_text.partition(")")[0]))
    emitted = _emitted_tokens()
    assert accepted == _ACCEPTED_TOKENS
    assert accepted <= emitted, f"never printed: {sorted(accepted - emitted)}"
    assert refused, "the skill names no refusing token"
    assert refused <= emitted, f"never printed: {sorted(refused - emitted)}"
    assert not refused & accepted


@pytest.mark.parametrize(
    "trigger",
    [
        "**before** any further push to the PR",
        "when a `CHANGES_REQUESTED` verdict arrives",
        "when the `do-not-auto-merge` label appears",
    ],
)
def test_auto_merge_comes_off_when_its_gates_no_longer_hold(trigger: str) -> None:
    """GitHub keeps auto-merge on through pushes and never reads labels."""
    rule = _line_starting(_skill_text(), "**Auto-merge must not outlive the gates")
    _, instruction, triggers = rule.partition("So turn it off")
    assert instruction, "the skill no longer says to turn auto-merge off"
    assert trigger in triggers


def test_the_steps_that_act_on_a_refusal_turn_auto_merge_off() -> None:
    """The rule lives in Step 6, but the agent is in Steps 1 and 5 when it applies."""
    text = _skill_text()
    push = _line_starting(text, "If the PR has auto-merge on, turn it off before you")
    refusal = _line_starting(text, "- Verdict `CHANGES_REQUESTED` →")
    routing = _line_starting(text.replace("   - ", "- "), "- `CHANGES_REQUESTED` →")
    assert "Then push the branch" in push
    assert "turn off auto-merge" in refusal
    assert "turn it off first" in routing


@pytest.mark.parametrize(
    ("document", "opening"),
    [
        (ADDRESS_FEEDBACK, "- CI failure event for the current HEAD"),
        (AWAIT_REVIEW, "2. If the failed run is the **review action**"),
        (FLEET, "| `changes-requested` |"),
    ],
    ids=["address-feedback", "await-claude-review", "FLEET"],
)
def test_a_red_review_is_read_before_it_is_rerun(document: Path, opening: str) -> None:
    """Re-running a review that asked for changes buys the same answer (#2117)."""
    rule = _line_starting(document.read_text(encoding="utf-8"), opening)
    assert "CHANGES_REQUESTED" in rule
    assert re.search(r"re-?run", rule), f"no word on re-running in: {rule!r}"


def test_the_orchestrator_does_not_rerun_a_review_that_refused() -> None:
    """``ralph-tick.md`` is the loop's own routing table for the same check."""
    text = RALPH_TICK.read_text(encoding="utf-8")
    _, opening, rest = text.partition("- **`changes-requested`**")
    assert opening
    route = " ".join(rest.partition("\n- **")[0].split())
    assert "red in `claude-review` alone" in route
    assert "do **not** re-run it" in route


def test_a_failed_review_run_still_wakes_a_session() -> None:
    """The verdict that needs work must not be the one that wakes nobody.

    Only the review workflow is admitted on failure. ``verdict-wake.sh`` tells
    a refusal from a broken review by the conclusion it is handed, so the
    condition and that variable have to travel together.
    """
    document = load_yaml(ITERATION_TRIGGER)
    (job,) = document["jobs"].values()
    run = "github.event.workflow_run"
    assert "".join(str(job["if"]).split()) == (
        f"{run}.event=='pull_request'&&({run}.conclusion=='success'||"
        f"({run}.conclusion=='failure'&&{run}.name=='ClaudeCodeReview'))"
    )
    review = load_yaml(WORKFLOWS_DIR / "code-review.yml")
    assert review["name"] == "Claude Code Review"

    (wake,) = (s for s in job["steps"] if "verdict-wake.sh" in str(s.get("run", "")))
    expected = "${{ " + run + ".conclusion }}"
    assert wake["env"]["RUN_CONCLUSION"] == expected
