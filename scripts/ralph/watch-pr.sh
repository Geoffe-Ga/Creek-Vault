#!/usr/bin/env bash
# scripts/ralph/watch-pr.sh
#
# Per-lane hot watch for LOCAL orchestrator sessions (ralph-tick.md Step 5).
# A remote/mobile session gets woken by `subscribe_pr_activity` webhooks the
# moment a lane's verdict or CI failure lands; a local terminal session has no
# webhook MCP at all, so before this script it slept the full ScheduleWakeup
# fallback (~20–30 min) past every one of those events. On BOTH platforms a
# background Bash task's exit re-invokes the session — so a process that exits
# exactly when a lane leaves its in-flight state IS a per-lane wake, and this
# script is that process: the orchestrator launches one per in-flight PR as a
# background task, ends the turn, and the first lane to settle wakes it.
#
# It polls `scripts/ralph/pr-ready.sh <PR>` (the single authoritative
# classifier — never a rollup grep) every INTERVAL seconds and exits the moment
# the token leaves the IN-FLIGHT set {pending, awaiting-review, main-not-green,
# review-quota-exhausted, ci-unreadable}; every other token (ready,
# ready-comments, ready-unreviewed, behind, ci-failed, review-failed, changes-requested, optout)
# is a state the orchestrator acts on, so it is worth a wake. Output is exactly
# one line:
#
#   WATCH <PR> already-watching     another live watcher owns this PR (pidfile)
#   WATCH <PR> <token>              the lane settled; <token> is pr-ready.sh's
#   WATCH <PR> gone                 the PR merged or closed while watching
#   WATCH <PR> timeout <last-token> TIMEOUT elapsed with the lane still in flight
#
# EVERY wait outcome exits 0 — like pr-ready.sh, a non-zero exit means a
# usage/tooling error at startup, never a verdict about the PR. In particular a
# transient pr-ready.sh failure (rate limit, 5xx, expired token — it exits 2
# with nothing on stdout) must NOT kill the watcher: dying there would convert
# GitHub weather into a spurious wake plus a lane nobody is watching, so the
# loop tolerates it, keeps the last good token, and polls again.
#
# IDEMPOTENT BY PIDFILE: the orchestrator (re)launches watchers for every
# in-flight PR on every wake without bookkeeping. A live pidfile at
# $RALPH_WATCH_PIDDIR/ralph-watch-<reposlug>-<PR>.pid (default /tmp) makes the
# duplicate exit 0 immediately with `already-watching` — a no-op wake — while a
# stale pidfile (dead pid, e.g. after a reboot) is simply taken over.
#
# Usage:  watch-pr.sh <PR_NUMBER> [INTERVAL=30] [TIMEOUT=1800]
set -euo pipefail

readonly DEFAULT_INTERVAL=30
readonly DEFAULT_TIMEOUT=1800

# pr-ready.sh's in-flight tokens — the ONLY five on which the lane is genuinely
# "wait for GitHub". Everything else it prints calls for orchestrator action.
#
# `main-not-green` (issue #1159) is the third: the lane is held because `main`'s
# own CI is red / still running / unreadable, and there is nothing the
# orchestrator can do about that — not merge (the backstop is dead), not sync
# (that imports the breakage). It is a wait, and `main` CI takes ~14 minutes per
# round. Leaving it OUT of this set would be worse than the bug #1159 fixes and
# much harder to see: the watcher would exit on its very first poll, the
# orchestrator would relaunch it (the pidfile is gone, so the idempotence guard
# does not catch it), it would exit immediately again, and the whole fleet would
# busy-wake at wake speed for as long as `main` stayed red — burning the API
# budget precisely when nobody can merge anything.
#
# `review-quota-exhausted` (issue #1160) is the fourth, and it is the same wait
# for the same reason: the lane holds a fresh LGTM and needs a sync, but the
# `claude-review` quota is exhausted, so the sync would destroy that verdict with
# no way to earn it back. The orchestrator can do nothing about it either — the
# remedy arrives on its own when the rate-limit window resets, and the lane then
# reads `behind`. Leaving it out reproduces #1159's busy-wake storm exactly
# (first-poll exit, relaunch, exit, …) EXCEPT that it would last DAYS rather than
# the ~20 minutes a `main` CI round takes: the observed window on PR #1158 was
# seven days with three still to run. The fleet would spin at wake speed burning
# the API budget for days, precisely when nobody can merge anything and that
# budget is the scarce thing.
#
# `review-failed` (issue #1200) IS DELIBERATELY *NOT* IN THIS SET. It is the exact
# INVERSE of the two arguments above: those tokens are in this set because
# nothing the orchestrator can do will change them, whereas `review-failed` means
# a `claude-review` run broke (rate limit, timeout, `cancel-in-progress`, or one
# of code-review.yml's deliberate `exit 1` paths; the one that follows a posted
# `CHANGES_REQUESTED` reads `changes-requested`, #2117) and the remedy — re-run that
# run — is an action, available now, that only the orchestrator can take. Adding
# it here would sleep the lane for the FULL ~30-minute TIMEOUT on a state
# genuinely nothing will ever change on its own, and then wake with
# `timeout review-failed` having achieved nothing: the mirror image of #1159's
# busy-wake, wasting wall-clock instead of API budget. Note that this is
# precisely why pr-ready.sh emits `pending` rather than `review-failed` when a
# non-review check is still RUNNING beside the failed review (its D2 note): that
# case genuinely IS a wait, and it routes to the in-flight token that says so.
#
# `ci-unreadable` (issue #1408) IS THE FIFTH, and it is the exact INVERSE of the
# `review-failed` paragraph above: that token is excluded because an action IS
# available and only the orchestrator can take it, whereas here NO action exists
# because nothing is known to be wrong. pr-ready.sh prints it when it could not
# READ the check rollup — the probe errored, or answered a shape it cannot
# reconcile with `gh pr checks` having exited non-zero — which is a statement
# about the probe and not about the tree. The remedy is simply the next poll, and
# nothing the orchestrator can do makes GitHub answerable any sooner.
# Leaving it out would fail in BOTH directions at once: #1159's busy-wake storm
# (exit on the first poll, get relaunched, exit again, for as long as GitHub
# stays unanswerable), AND — this is the whole of #1408 — a terminal unreadable
# token is indistinguishable to the orchestrator from a terminal `ci-failed`, so
# the wake dispatches a `ci-debugging` fix worker at a GREEN tree. On PR #1420 it
# did exactly that at a head carrying three concluded green runs, which three
# immediate re-probes all read as `ready`. Nothing hides behind the wait: a
# durable red is readable, so the very next poll prints `ci-failed` and the
# watcher exits on it. And the wait is BOUNDED — a rollup unreadable for the full
# window exits `WATCH <PR> timeout ci-unreadable`, a distinct greppable string
# that `.claude/commands/ralph-tick.md` carries the escalation policy for, so a
# persistently unreadable lane escalates rather than being re-watched forever.
readonly -a IN_FLIGHT_TOKENS=(pending awaiting-review main-not-green review-quota-exhausted ci-unreadable)

# The subset of IN_FLIGHT_TOKENS whose wait is measured in hours or days rather
# than minutes, and which nothing the orchestrator does can shorten.
# `review-quota-exhausted` (#1160) held a lane for SEVEN DAYS on PR #1158;
# `main-not-green` (#1159) for ~20 minutes and occasionally far longer.
#
# `pending` and `awaiting-review` are deliberately NOT here: they resolve in
# ~14 and ~3 minutes, and polling them briskly is what makes a lane merge
# promptly. `ci-unreadable` is also excluded — it is transient GitHub weather
# that usually clears on the very next poll, so backing off would turn a
# one-poll blip into a multi-minute stall.
readonly -a LONG_HOLD_TOKENS=(main-not-green review-quota-exhausted)

# How much less often to ask when the answer cannot change soon. A MULTIPLIER
# of the caller's interval, not an absolute floor in seconds: the offline test
# suite drives this script at fractional intervals, and an absolute floor would
# hang it. At the 30s default this is a 5-minute poll — the "back off to
# minutes" #1197 asked for — while a caller who already chose a slow interval
# keeps its proportions.
#
# Each pr-ready.sh poll costs ~8-10 gh calls, so one lane held at 30s is
# ~1,000 calls/hour against a 5,000/hour REST budget. Four held lanes exceeded
# it outright, and did so precisely when nothing could merge anyway.
readonly LONG_HOLD_FACTOR=10

# `gh pr view --json state` values that mean the PR no longer exists to watch.
readonly MERGED_STATE="MERGED"
readonly CLOSED_STATE="CLOSED"

die() { echo "watch-pr: $1" >&2; exit 2; }

pr="${1-}"
interval="${2:-$DEFAULT_INTERVAL}"
timeout="${3:-$DEFAULT_TIMEOUT}"
[[ "$pr" =~ ^[0-9]+$ ]] ||
  die "usage: watch-pr.sh <PR_NUMBER> [INTERVAL=$DEFAULT_INTERVAL] [TIMEOUT=$DEFAULT_TIMEOUT]"
# Fractional INTERVALs are legal (GNU sleep accepts them; the tests use them),
# but TIMEOUT stays an integer because the deadline math is whole epoch seconds.
[[ "$interval" =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "INTERVAL must be a number, got '$interval'"
[[ "$timeout" =~ ^[0-9]+$ ]] || die "TIMEOUT must be an integer number of seconds, got '$timeout'"

READY="$(cd "$(dirname "$0")" && pwd)/pr-ready.sh"
[[ -x "$READY" ]] || die "cannot find pr-ready.sh next to this script ($READY)"

# One watcher per repo per PR. The slug comes from the origin URL so two clones
# of DIFFERENT repos never share a pidfile; a clone with no origin falls back to
# its directory name. Sanitized to [A-Za-z0-9_-] so the slug can never smuggle
# path separators into the pidfile path.
repo_slug() {
  local url slug
  url="$(git config --get remote.origin.url 2>/dev/null || true)"
  if [[ -n "$url" ]]; then
    slug="${url%/}"; slug="${slug%.git}"
    slug="$(basename "$slug")"
  else
    slug="$(basename "$(git rev-parse --show-toplevel 2>/dev/null || pwd)")"
  fi
  printf '%s\n' "$slug" | tr -c 'A-Za-z0-9_-' '-' | tr -s '-' | sed 's/-$//'
}

pidfile="${RALPH_WATCH_PIDDIR:-/tmp}/ralph-watch-$(repo_slug)-${pr}.pid"

if [[ -f "$pidfile" ]]; then
  old_pid="$(cat "$pidfile" 2>/dev/null || true)"
  if [[ "$old_pid" =~ ^[0-9]+$ ]] && kill -0 "$old_pid" 2>/dev/null; then
    echo "WATCH $pr already-watching"
    exit 0
  fi
  # Dead pid → stale file (a rebooted machine, a killed session). Take over.
fi
echo "$$" > "$pidfile"

# Scratch file for ONE poll's worth of pr-ready.sh stderr (#1270). The two
# diagnostics that script emits — the skipped-author block (#1199) and the
# provenance guard (#1181) — are stderr-only because neither is expressible in
# the single token it prints, and this watcher used to send them to /dev/null.
# Both refusals print `awaiting-review`, which is in IN_FLIGHT_TOKENS and is
# deliberately not in LONG_HOLD_TOKENS, so the lane sleeps for the full window:
# 60 polls, 60 discarded explanations, and one line of output saying only that
# nothing happened. Rotate the PAT to an account the allowlist does not name and
# that is every lane in the fleet at once, silently.
#
# `> "$diag"` truncates per poll, so nothing leaks between polls, and the file
# is folded into the SAME trap as the pidfile so a killed watcher leaves neither
# behind.
diag="$(mktemp "${TMPDIR:-/tmp}/ralph-watch-diag-XXXXXX")"
trap 'rm -f "$pidfile" "$diag"' EXIT

long_hold() { # long_hold <token> — is this a wait measured in hours or days?
  local t
  for t in "${LONG_HOLD_TOKENS[@]}"; do
    [[ "$1" == "$t" ]] && return 0
  done
  return 1
}

# poll_pause <token> — seconds to wait before asking again. awk, not bash
# arithmetic, because INTERVAL may be fractional and bash has no float math.
poll_pause() {
  if long_hold "$1"; then
    awk -v i="$interval" -v f="$LONG_HOLD_FACTOR" 'BEGIN { print i * f }'
  else
    printf '%s' "$interval"
  fi
}

in_flight() { # in_flight <token> — is this a keep-waiting token?
  local t
  for t in "${IN_FLIGHT_TOKENS[@]}"; do
    [[ "$1" == "$t" ]] && return 0
  done
  return 1
}

start="$(date +%s)"
last_token="unknown"
# The previous poll's DIAGNOSTIC key — the token, or `unclassified` when
# pr-ready.sh produced none. Separate from `last_token` on purpose; see the
# emission block below. `unknown` to start, so the very first poll is itself a
# transition and its reason prints.
last_diag_key="unknown"
# First line of the reason the lane is being held, carried so the timeout
# summary can say WHY the window elapsed rather than only that it did. Empty
# whenever the last classification came with no diagnostic, which is every poll
# of a healthy lane.
last_reason=""

while :; do
  # A merged/closed PR would sit in the poll forever (pr-ready.sh classifies
  # open work, not absence), so the terminal states are checked explicitly.
  # The lookup failing is the same transient weather as a pr-ready failure —
  # keep looping, never die.
  state="$(gh pr view "$pr" --json state --jq '.state' 2>/dev/null || true)"
  if [[ "$state" == "$MERGED_STATE" || "$state" == "$CLOSED_STATE" ]]; then
    echo "WATCH $pr gone"
    exit 0
  fi

  # `|| true` twice over: pr-ready.sh exits 2 on a tooling error (with nothing
  # on stdout), and under `set -e` an unguarded call would kill the watcher —
  # exactly the die-on-transient-failure this script exists to avoid.
  #
  # Stderr is CAPTURED, not discarded (#1270). See the $diag comment above.
  token="$(bash "$READY" "$pr" 2>"$diag" || true)"

  # THE EMISSION IS OUTSIDE THE `-n "$token"` TEST, and that placement is the
  # half of #1270 that a token-gated version cannot cover. pr-ready.sh exits 2
  # with EMPTY STDOUT on a tooling error — a rate-limit blip, a 5xx, an expired
  # token — and its reason goes to stderr, which is precisely the poll whose
  # explanation is worth having. Gate the emission on a token and that poll is
  # the one that prints nothing at all: the window ends
  # `WATCH <PR> timeout unknown` on stdout with an EMPTY stderr, which is the
  # exact silence this fix exists to close, reached by the one path most likely
  # to produce it.
  #
  # A SEPARATE TRANSITION KEY, not `last_token`. `last_token` is a stdout
  # contract — `WATCH <PR> timeout <last_token>` is byte-asserted in sixty
  # places and routed on by ralph-tick.md — and it deliberately KEEPS the last
  # good classification across a failed poll so `poll_pause` does not lose the
  # brisk interval a lane earned. `diag_key` answers a different question ("is
  # this poll's state the same as the previous poll's?") and so must have a value
  # for the unclassifiable poll, which `last_token` must not.
  diag_key="${token:-unclassified}"
  if [[ "$diag_key" != "$last_diag_key" ]]; then
    # ONE EMISSION PER TOKEN TRANSITION, and the de-duplication is the point of
    # the fix rather than a nicety: pr-ready.sh reprints its whole refusal block
    # on EVERY poll (five printf lines for the #1181 provenance guard, four for
    # #1199), so an unconditional passthrough is ~300 lines per wedged lane per
    # window, on every lane at once — which is how a message stops being read.
    # A monitor should emit on state CHANGE.
    #
    # `last_diag_key` starts at `unknown`, so the first classification is itself
    # a transition and the reason prints on the very first poll; and because the
    # key is the transition rather than a fire-once latch, a lane that flaps
    # away from a held state and back re-reports the second hold.
    #
    # `if [[ -s … ]]; then … fi`, NEVER `[[ -s "$diag" ]] && cat "$diag" >&2`,
    # and the reason is stated precisely because the loose version of it is
    # wrong. MEASURED under bash 5.3 with `set -euo pipefail`:
    #
    #   f=/dev/null; [[ -s "$f" ]] && cat "$f"; echo ALIVE   -> ALIVE, rc 0
    #   g() { [[ -s "$f" ]] && cat "$f"; }; g; echo ALIVE     -> dies, rc 1
    #
    # A failing AND-list MID-SCRIPT does not trip errexit (bash exempts every
    # command in a `&&` list except the last, and the list's own status is not
    # itself a trigger there). It becomes fatal the moment the same two lines are
    # the LAST command of a function or a `{ }` group — which is exactly the
    # refactor this file invites, since every other predicate here is already a
    # helper. An empty `$diag` is every poll of every healthy lane, so that
    # refactor would kill the watcher on its first poll and turn a diagnostics
    # improvement into total loss of the wake signal. The `if` form cannot do
    # that in any position, so it is used unconditionally rather than because the
    # AND form provably dies where it stands today.
    last_reason=""
    if [[ -s "$diag" ]]; then
      cat "$diag" >&2
      last_reason="$(head -n 1 "$diag")"
    fi
  fi
  last_diag_key="$diag_key"

  if [[ -n "$token" ]]; then
    last_token="$token"
    if ! in_flight "$token"; then
      echo "WATCH $pr $token"
      exit 0
    fi
  fi

  now="$(date +%s)"
  if (( now - start >= timeout )); then
    # STDOUT IS A PARSED CONTRACT and this line is byte-frozen: test_watch_pr.sh
    # asserts equality on it in sixty places and ralph-tick.md routes on it. The
    # reason goes to STDERR, one line only, so a lane that burned its whole
    # window has the explanation next to the summary without either stream
    # growing a field the other parses.
    echo "WATCH $pr timeout $last_token"
    if [[ -n "$last_reason" ]]; then
      # shellcheck disable=SC2016  # literal backticks/$ on purpose: message text and regex, not expansions
      printf 'watch-pr: PR %s held on `%s` for the whole window; last reason: %s\n' \
        "$pr" "$last_token" "$last_reason" >&2
    fi
    exit 0
  fi
  # Keyed on last_token, so a lane that has not yet been classified (or whose
  # poll just failed) keeps the brisk interval rather than inheriting a
  # back-off it never earned.
  sleep "$(poll_pause "$last_token")"
done
