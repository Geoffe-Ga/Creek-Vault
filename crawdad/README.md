# CrawDad

CrawDad is the Discord side of your Creek vault: a bot you talk to in
your own server that answers in your own voice, drawing on what you've
already written.

CrawDad does the following for you:

- Answers your Discord messages in your own voice, drawing on what's
  already in your vault. When Creek's paradox check or report has found a
  paradox, it files that under `10-Liminal/Paradoxes/` so it isn't lost.
- Runs the `/crawdad` commands: `reflect`, `checkin`, `surface`,
  `draft`, `ask`, `save`, `register`, `workflow`. Each one asks your
  vault a question for you and answers in your voice.
- Takes files you drop into a channel, holds them at the door, and asks
  before anything goes into your vault.
- Speaks in the voice you've set up under `<vault>/creek-skills/`, and
  lets you switch registers mid-conversation.
- Only answers people and channels you've allowed — everyone else gets
  silence, and nothing of theirs is kept (see
  [Bot capture](#bot-capture) below).
- Tells you plainly when it can't reach your vault instead of going
  quiet.

Ticket numbers, model tiers, and the `max_loop_rounds` bound live under
[Architecture](#architecture) and
[Configuration keys](#configuration-keys).

## Quick start

```bash
cd crawdad
uv sync --all-extras          # installs the pinned uv.lock (#1501)

# Required env vars
export DISCORD_BOT_TOKEN="…"
export ANTHROPIC_API_KEY="…"          # the key for the selected provider (default: anthropic)

# Optional: pick a different backend (see "LLM provider selection" below)
# export CRAWDAD_PROVIDER=openai      # then set OPENAI_API_KEY instead
# export CRAWDAD_PROVIDER=gemini      # then set GOOGLE_API_KEY instead

# Edit crawdad.yaml — see the example below
uv run crawdad run --config ./crawdad.yaml
```

## `crawdad.yaml` example

```yaml
vault_path: /absolute/path/to/your/vault
mcp_server_command:
  - creek-tools-mcp
allowed_user_ids:
  - 123456789012345678   # the developer's Discord user id
allowed_channel_ids:
  - 234567890123456789   # the channel the bot will respond in
# Optional FEAT-036 knob: raise the agent-loop round cap when a single
# user turn legitimately needs more router/dispatcher passes (multi-
# source ingest, large re-classification asks, long workflow chains).
# Default 5; bounded [1, 50] — the upper bound prevents pathological
# runaway loops. Omit the key to keep the v1 default.
# max_loop_rounds: 12
```

### Configuration keys

| Key | Required | Default | Notes |
|---|---|---|---|
| `vault_path` | yes | — | Absolute path to the Obsidian vault root. |
| `mcp_server_command` | no | `[creek-tools-mcp]` | argv for the MCP subprocess. Add `--allow-intimate` after it if `attachments.channel_privacy_tiers` declares any channel `intimate` or `all`: without it `creek-tools-mcp` refuses to scan or ingest files from that channel. |
| `allowed_user_ids` | yes | — | Discord user ids permitted to message the bot. |
| `allowed_channel_ids` | yes | — | Channels the bot will respond in. |
| `attachments` | no | see source | Per-attachment limits, allow/deny lists, channel privacy tiers (FEAT-027/035). `staging_subpath` must stay under `00-Creek-Meta/Inbound/`: `creek.redact.scan` is scoped to that subtree (#972), so anywhere else is ranked as intimate content and the safety pass never runs. A non-conforming value is refused at config-parse time (#1088). |
| `consent` | no | see source | Conversational consent tokens + TTL (FEAT-034). |
| `max_loop_rounds` | no | `5` | FEAT-036 agent-loop round cap, bounded `[1, 50]`. Raise when a single user turn legitimately needs more router/dispatcher passes (multi-source ingest, large re-classification asks, long workflow chains); the upper bound prevents pathological runaway loops. |
| `capture_enabled` | no | `False` | Bot-capture toggle (#687) — see [Bot capture](#bot-capture) below. |
| `capture_subpath` | no | `discord-capture` | Vault-relative dir bot-capture writes into. Must stay inside the vault. |

Secrets are **never** in `crawdad.yaml` — they come only from the environment.

### Bot capture

Bot-capture logs the channels CrawDad is in to `<vault>/<capture_subpath>/`
for later ingest — it is off by default (`capture_enabled: false`). When on,
the bot captures **only messages it would also respond to**: the same
user + channel allowlists as the command path, never another bot or
webhook, and never its own replies.

Each captured message carries the privacy tier you declared for its channel in
`attachments.channel_privacy_tiers`, and the note made from it is filed at that
tier: a channel declared `intimate` gives `intimate` notes, one declared `open`
gives `open` notes, and one you never listed gives `personal` notes. Changing
the declaration affects messages captured from then on. A note already in your
vault keeps the tier it has.
Update creek-tools together with the bot: an older creek-tools ignores the tier
and files every captured message as `personal`.

It **never** captures a channel declared `all`. That word says how much a reader
may see, not how private the channel's messages are, so there is no tier to file
them at. Declare the channel `intimate` to have it captured. Until then it still
gets normal `/crawdad` and free-text replies.

A **thread inherits its parent channel's declared tier** (#1265):
declaring channel `555` as `intimate` covers every thread inside it,
even threads you never listed. A thread may declare itself *stricter*
than its parent, never looser.

#### Upgrading from a pre-#1052 build — audit your capture tree

The #1052 fix stopped future bad writes; it did nothing about what an older build
already wrote. If you ever ran with `capture_enabled: true` before that fix,
`<vault>/discord-capture/` may hold records from non-allowlisted users, other
bots, or a channel you declared `intimate` — the old capture path bypassed all
three gates, and those records are **still ingestible**, landing as
`personal`. Run the audit before your next
`creek sync`:

```bash
crawdad capture audit                       # read-only; changes nothing
```

It reports, for every channel directory under the capture root: the verdict the
*current* gate would give it, the declared privacy tier, the record count, the
date range, and the distinct author names. Then:

```bash
crawdad capture purge                       # DRY RUN — shows what would go
crawdad capture purge --apply               # actually delete (irreversible)
```

Both read the same `crawdad.yaml` the bot does, so they judge the tree against
your live allowlist and tier table.

**What purge deletes, and what it deliberately does not.**

| Verdict | Meaning | Purged? |
|---|---|---|
| `admitted` | An allowlisted channel at an admitted tier — the gate would write it today. | **Never**, even if you name it. Delete it by hand if you want it gone. |
| `refused` | A numeric-labelled dir whose id is not in `allowed_channel_ids`, or is declared `all`, or is declared `intimate` while none of its records says so. | Yes, by default. |
| `unresolved` | The dir is named after the channel (`general`), not its id, so it cannot be matched against `allowed_channel_ids`. | Only when you name it: `crawdad capture purge --channel general --apply`. |

Most directories will be `unresolved`: CrawDad names each capture directory
after the channel's *name*, and a name cannot be mapped back to a channel id
offline. Guessing is the one way this tool could destroy legitimate data, so it
does not — it shows you the contents and waits for you to name the directory.

A directory is only read as a channel **id** when its name could plausibly be
one: all digits, no leading zero, and at least 15 of them (Discord ids are
`(ms since the 2015 epoch) << 22`, so real ones run 15-19 digits). This matters
because channel *names* made only of digits are ordinary — `2024`, `420`, `911`.
Without the length floor, `2024` would be read as channel id 2024, miss your
allowlist, and be auto-purged even though the channel itself is allowlisted. If
you have a genuinely id-labelled directory from very early 2015 it will show as
`unresolved` instead; that costs you one `--channel` flag, not your data.

Anything under the capture root that is not a real channel directory — a loose
file, or a symlink — is skipped and listed at the end of the audit, so the
report never quietly under-states what is on disk. Purge never follows a
symlink.

**Purge removes whole channel directories, never individual records.** A record
written by an older build stores the author's display name but no user id and no
channel id, so `allowed_user_ids` is not re-evaluated. An `admitted` directory may
therefore still contain messages from users who were never allowlisted; the
audit's authors column is how you spot them, and removing them means removing
the whole directory. Filtering on a display name instead would match on a
spoofable, mutable key — it would either destroy legitimate messages or leave
the leak while reporting it fixed.

### LLM provider selection

CrawDad's backend is chosen by the `CRAWDAD_PROVIDER` environment variable (default `anthropic`). The selected provider's API key must be present in the environment; each SDK reads its own key — CrawDad **never** stores a key on its config object or in `crawdad.yaml`.

| `CRAWDAD_PROVIDER` | Required env key |
|---|---|
| `anthropic` (default) | `ANTHROPIC_API_KEY` |
| `openai` | `OPENAI_API_KEY` |
| `gemini` | `GOOGLE_API_KEY` |

Starting the bot with the selected provider's key unset fails fast with a message naming the missing variable. Per-provider router/composer model tiers live in `crawdad/config.py`; override globally with `CRAWDAD_ROUTER_MODEL` / `CRAWDAD_COMPOSER_MODEL`.

CrawDad's provider abstraction is intentionally **decoupled** from creek-tools' (sibling packages, no shared module) — see [ADR-0003](../creek-tools/docs/architecture/ADR/0003-decoupled-provider-abstractions.md).

**Live smoke test (model onboarding).** Unit tests mock every vendor SDK, so a model tier is only proven by a real call. With the provider's key in the env, one command makes a single tiny live request and asserts the normalized round-trip:

```bash
./scripts/test.sh -m integration -k openai                                       # smoke the composer's default tier
CRAWDAD_COMPOSER_MODEL=some-new-model ./scripts/test.sh -m integration -k gemini # smoke a candidate model id
```

(`test.sh` injects `--no-cov` for integration runs so the project-wide coverage gate doesn't bury the smoke output.)

Each smoke skips cleanly when its key is absent; the default `./scripts/test.sh` run deselects the `integration` marker, so CI never makes (or bills) a live call.

## Slash commands (FEAT-016)

The `/crawdad` family registers automatically with Discord on startup.
Each one asks your vault a question for you and answers in your voice.

| Command | Purpose |
|---|---|
| `/crawdad reflect` | Just talk — open-ended reflection, no agenda. Same as plain `/crawdad`. |
| `/crawdad checkin` | Where you are on the wavelength right now — phase and dosage, read from your latest `creek state`. |
| `/crawdad surface` | Bring up paradoxes, liminal items, or themes that are emerging in your vault. |
| `/crawdad draft <topic>` | Draft an essay on your topic, in your voice. |
| `/crawdad ask <question>` | Ask a question; get an answer in your voice, with sources from your vault. |
| `/crawdad save <content>` | Save what you write here into your vault. |
| `/crawdad register <name>` | Switch which voice CrawDad is speaking in. |
| `/crawdad workflow [list\|run <name>]` | List your workflows, or run one by name. See [Workflow files](#workflow-files). |

Full grammar reference (including the developer-side `/creek` surface
for Claude Code) is in
[`creek-tools/docs/slash-commands.md`](../creek-tools/docs/slash-commands.md).

### Workflow files

`/crawdad workflow run <name>` executes a `*.workflow.yaml` file: a
deterministic, router-free walk over an ordered list of MCP tool
calls (DSL reference — interpolation syntax, per-step error handling —
is the module docstring in `crawdad/crawdad/workflows.py`). Files are
discovered from two sources, in order, a user `name` beating a
built-in of the same name: `crawdad/crawdad/builtin_workflows/`
(shipped, version-controlled) and `<vault>/00-Creek-Meta/Workflows/`
(your own, outside version control — see
`crawdad/docs/adr/2026-05-24_workflow-file-location.md`).

| Key | Required | Default | Notes |
|---|---|---|---|
| `name` | yes | — | Unique id; the argument to `workflow run <name>`. |
| `description` | yes | — | One line on what the workflow is for. CrawDad reads it when it writes the reply to a run; `/crawdad workflow list` shows names only. |
| `trigger` | no | — | Documentation only; not read by the walker. |
| `phase_aware` | no | `false` | If `true`, refuses to run with no session phase. |
| `allowed_phases` | no | any | Non-empty list narrows `phase_aware` to specific phases. |
| `privacy_tier_ceiling` | no | `open` | See below. |
| `inputs` | no | — | Names the caller must supply, or the run is refused. |
| `steps` | yes | — | Ordered `{id, tool, args}` list; one MCP tool call each. |

**The ceiling, ordered least-to-most permissive:** `open` <
`personal` < `intimate` < `all` — despite its name, `open` is the
*most restrictive* tier, not "no restriction"; that inversion is what
the old key name got backwards. Only `open`/`personal` may be
declared: a workflow requesting `intimate` or `all` still parses and
still shows up in `/crawdad workflow list`, but `run` refuses it in
Discord at run time, because every tool result is relayed to a cloud
LLM composer and posted straight into a Discord message.

**Renamed from `privacy_tier_floor`**, which was inverted (raising the
"floor" widened access). The old key still works, value-preserving,
with a `WARNING` naming the workflow; both keys in one file is a
parse error. For an existing file:
`open`/`personal` values run unchanged —
rename at your leisure; `intimate`/`all` values now get refused at
`run` (intended — that value was granting intimate reads, never
requiring intimate protection); both keys present fails to parse and
the workflow drops out of the listing.

**The same cap covers the router**, not just authored workflows. The
router also emits a `privacy_tier_ceiling` per intent, and its
prompt contains raw tool-result bodies (vault fragments `creek ingest`
built from third-party exports), so that value is untrusted input. The
dispatcher therefore clamps every intent to the same `{open, personal}`
set — one shared constant, `crawdad.intents.COMPOSER_ADMITTED_CEILINGS`
— before any MCP call is made. Nothing else would: CrawDad speaks MCP
over stdio, so the server sees a *local* caller and applies no remote
cap.

Note the difference in behaviour. A workflow declaring `intimate`/`all`
is **refused** (the operator authored the file and can fix it, and a
refusal is a visible Discord reply). A router intent above the cap is
**clamped down to `personal` and logged at `WARNING`** — the call still
goes out, just narrowed. Refusing there would let one poisoned vault
fragment silence the bot for good, since the agent loop does not catch
that error class; clamping gives the same confidentiality plus an
operator-visible warning. Neither path can ever *widen* a ceiling: an
`open` request stays `open`.

**No per-step ceilings** — a step's `args:` may not set its own
`privacy_tier_ceiling` (or the deprecated `privacy_tier_floor`); the
workflow-level value applies to every step, and a step that tries is
refused at run time, naming the step.

## Development

```bash
./scripts/check-all.sh      # every quality gate
./scripts/test.sh           # unit tests
./scripts/lint.sh --fix     # auto-fix
./scripts/typecheck.sh
./scripts/lint-vulture.sh   # dead-code gate (shared policy, see below)
```

The quality bar mirrors `creek-tools/` (see `creek-tools/CLAUDE.md`);
`./scripts/check-all.sh` runs every gate, and its thresholds are
configured in `pyproject.toml` and the scripts it calls.

`./scripts/lint-vulture.sh` is a thin wrapper: the policy it runs lives
in `creek-tools/scripts/lint_vulture.py` and is *shared*, not copied
(#1472). Both subprojects' scan surfaces are declared there as `Scope`
values, so a threshold or carve-out change cannot land in one and not
the other. There is deliberately no allowlist — the only remedy for a
finding is to delete the code.

## Architecture

```text
Discord message  /  /crawdad slash command
  ▼
CrawDadClient.{on_message, /crawdad <cmd>}  (crawdad/bot.py + slash_commands.py)
  ▼
handle_message  /  loop_runner closure
  ▼
loop.run_one_turn   (FEAT-015 agent loop, capped at max_loop_rounds; default 5)
  ▼  ┌──────────────────────────────────────────────────────────┐
     │ Router (FEAT-014)         →   JSON intents               │
     │ MCP dispatcher            →   creek.state / lint / ...   │
     │ Paradox auto-save         →   creek.save → 10-Liminal/   │
     │ Composer (FEAT-015)       →   voice-faithful reply       │
     └──────────────────────────────────────────────────────────┘
  ▼
Discord reply
```

The voice-skill stack (`<vault>/creek-skills/voice-core/`, plus phase-
and register-specific files) is loaded once at session start. See
`crawdad/CLAUDE.md` §5.1 for the trust boundary on `crawdad.yaml`.

## See also

- `creek-tools/CLAUDE.md` — quality standards we mirror.
- `creek-tools/docs/mcp.md` — the MCP surface CrawDad consumes.
- `creek-tools/docs/slash-commands.md` — full `/creek` + `/crawdad` grammar.
