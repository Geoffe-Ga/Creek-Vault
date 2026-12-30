# Claude Code Project Context: crawdad

CrawDad is a Discord bot that consumes the creek-tools MCP surface.
It is a sibling of `creek-tools/`, not nested under it (FEAT-013
§Pre-decided choices).

## 1. Critical principles

These mirror `creek-tools/CLAUDE.md` at a smaller scale:

1. **Use project scripts, not direct tools.** Always invoke
   `./scripts/*.sh` rather than calling `ruff`, `mypy`, or `pytest`
   directly. Scripts ensure CI parity.
2. **No shortcuts.** Never add `# type: ignore`, `# noqa`, or
   `--no-verify` without an issue reference. Fix root causes.
3. **Stay green.** Never push, request review, or merge with red checks.
   See [4. Stay Green Workflow](#4-stay-green-workflow).
4. **Quality bar is non-negotiable.**
   - Branch coverage ≥ 90%
   - Docstring coverage ≥ 95% (`interrogate`)
   - Cyclomatic complexity ≤ 10 per function (Xenon `--max-absolute B`)
   - MyPy strict mode, zero violations
   - Ruff lint + format, zero violations
   - Vulture, zero dead-code findings (shared policy, no allowlist)
   - Bandit, zero medium-or-above findings
   - pip-audit, zero known vulnerabilities across both the installed
     environment and the exported `uv.lock` — no suppression without
     a tracked issue

## 2. Project overview

CrawDad is the Discord-side interface to a Creek vault. v1.0 is
complete and ships:

- Connection to `creek-tools-mcp` (FEAT-010/011/012) over stdio.
- The two-LLM agent loop: Haiku router (FEAT-014) → MCP dispatcher →
  Sonnet composer (FEAT-015), capped at `MAX_LOOP_ROUNDS` (default 5;
  operator-configurable via `crawdad.yaml::max_loop_rounds`, bounded
  `[1, 50]` — FEAT-036) with paradox auto-routing to
  `10-Liminal/Paradoxes/`.
- Voice-skill activation per session from `<vault>/creek-skills/`
  (voice-core + phase + register).
- Seven `/crawdad` Discord slash commands (FEAT-016 + FEAT-029 +
  ADAPT-003): `reflect`, `checkin`, `surface`, `draft`, `save`,
  `register`, `workflow`. `workflow` supports `list` (enumerate) and
  `run <name>` (deterministic walk over a YAML file) — see
  `crawdad/crawdad/workflows.py` and
  `docs/adr/2026-05-24_workflow-file-location.md`.
- A user + channel allowlist; non-allowlisted users get *no* response
  (silent ignore, per FEAT-013's personal-use scoping).
- Session-state load from `<vault>/00-Creek-Meta/State/latest.md` at
  startup.

## 3. Layout

```
crawdad/
├── crawdad/                # Source package
│   ├── __init__.py
│   ├── bot.py              # discord.Client subclass + pure-logic handler
│   ├── cli.py              # `crawdad run` entry point + agent components
│   ├── composer.py         # Sonnet composer (FEAT-015)
│   ├── config.py           # Pydantic config (env secrets + YAML file)
│   ├── dispatcher.py       # Intent → MCP tool dispatcher (FEAT-014)
│   ├── history.py          # Conversation history with bounded truncation
│   ├── intents.py          # Pydantic intent schema + builder
│   ├── loop.py             # 5-round agent loop (FEAT-015)
│   ├── mcp_client.py       # async MCP stdio wrapper
│   ├── router.py           # Haiku intent router (FEAT-014)
│   ├── skill_loader.py     # Voice-skill stack loader (FEAT-015)
│   ├── slash_commands.py   # /crawdad Discord slash commands (FEAT-016)
│   ├── state.py            # load_session_state — latest.md parser
│   ├── workflows.py        # Authored workflow DSL (ADAPT-003)
│   └── builtin_workflows/  # Reference workflows shipped with the package
├── tests/                  # One test file per source module
├── scripts/                # check-all, lint, test, etc.
├── docs/
├── CLAUDE.md
├── README.md
└── pyproject.toml
```

## 4. Stay Green workflow

Four gates, each must pass before the next:

1. **TDD.** Write the failing test first. Tests pin acceptance criteria.
2. **Local checks.** `./scripts/check-all.sh` exits 0.
3. **CI.** All jobs green on the PR.
4. **Review.** LGTM with no reservations.

## 5. Configuration

- Secrets ONLY via env: `DISCORD_BOT_TOKEN` plus the selected provider's API
  key. The backend is chosen by `CRAWDAD_PROVIDER` (default `anthropic`;
  also `openai`, `gemini` — #610); the matching key
  (`ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GOOGLE_API_KEY`) must be set and
  is validated at load time but **never stored** on `CrawDadConfig` — each SDK
  reads it from env. A missing provider key fails fast naming the variable.
  Per-provider router/composer model tiers live in `config.py`, overridable via
  `CRAWDAD_ROUTER_MODEL` / `CRAWDAD_COMPOSER_MODEL`. See the
  [README provider-selection table](README.md#llm-provider-selection) and
  [ADR-0003](../creek-tools/docs/architecture/ADR/0003-decoupled-provider-abstractions.md).
- Everything else in `crawdad.yaml`:
  - `vault_path` — Obsidian vault root.
  - `mcp_server_command` — argv for the MCP subprocess (default
    `[creek-tools-mcp]`).
  - `allowed_user_ids` — Discord user ids that may message the bot.
  - `allowed_channel_ids` — channels the bot will respond in.
  - `max_loop_rounds` — optional FEAT-036 override for the agent-loop
    round cap (default `MAX_LOOP_ROUNDS = 5`, bounded `[1, 50]`).
  - `capture_enabled` — bot-capture toggle (#687), default `False`.
    Opt-in per deployment; see [§5.2](#52-bot-capture-boundary).
  - `capture_subpath` — vault-relative dir the capture writer appends
    to, default `discord-capture`. Must stay inside the vault — the same
    absolute/`..` validation `attachments.staging_subpath` gets, but not
    its canonical-root arm (#1088): nothing scans the capture dir.
  - `attachments.staging_subpath` — vault-relative attachment staging
    dir, default `00-Creek-Meta/Inbound`, and it must stay under that
    root: it is the only subtree `creek.redact.scan` admits at a
    channel's ceiling, so anywhere else the safety pass never runs
    (#1088). See [§5.3](#53-redaction-scan-gate-feat-027-1054).
  - `attachments.channel_privacy_tiers` — per-channel declared ceiling
    (`open` / `personal` / `intimate` / `all`), validated at
    config-parse time. A **thread** inherits its parent channel's entry:
    `_channel_tier` resolves the most restrictive of the thread's own
    entry and its `parent_id`'s, so declaring the parent is enough
    (#1265). See [§5.2](#52-bot-capture-boundary) for how bot-capture
    reads it.

Both allowlists must be non-empty — an empty list is a configuration
error, not "open to everyone".

### 5.1 Trust boundary

`crawdad.yaml` is **trusted input**. `mcp_server_command` is executed
verbatim as a subprocess argv, so anyone with write access to
`crawdad.yaml` can run arbitrary code as the bot user. For the
single-user / personal-tool deployment target this is acceptable, but
it means:

- The YAML file lives wherever the operator runs the bot — keep it out
  of any directory writable by less-trusted processes.
- Do *not* feed user-controlled content into `crawdad.yaml`.
- Multi-user / shared deployments are out of scope for v1.0; revisit
  this assumption before broadening access.

See also [§5.2 Bot-capture boundary](#52-bot-capture-boundary) for the
narrower trust boundary bot-capture applies on top of this one.

### 5.2 Bot-capture boundary

Bot-capture (#687) writes messages to `<vault>/<capture_subpath>/` for
later Tier-A ingest. A message is captured only when **both** hold:

1. It passes `_passes_allowlist` — the same gate the command path
   uses: not the bot's own message, not `author.bot`, and both
   `allowed_user_ids` and `allowed_channel_ids` admit it. **The
   capture boundary is the command boundary** (#1052) — before this
   fix, capture ran ahead of the allowlist gate and logged strangers,
   other bots, and channels the operator never allowlisted.
2. The channel's declared privacy tier (`_channel_tier`, reading
   `attachments.channel_privacy_tiers`) is in `CAPTURE_ADMITTED_TIERS`
   = `{"open", "personal", "intimate"}`:

   | Declared tier | Captured? |
   |---|---|
   | `open` | yes, filed as `open` |
   | `personal` | yes, filed as `personal` |
   | `intimate` | yes, filed as `intimate` (#1262) |
   | unset (no `channel_privacy_tiers` entry, and no parent with one) | yes — `_channel_tier` falls back to `personal` |
   | `all` | **no** — a reader's ceiling, not a tier a note can have |

   "Declared tier" is the **resolved** tier, not the raw entry for
   `message.channel.id`. Inside a thread, `message.channel.id` is the
   *thread's* id, so `_channel_tier` also looks up
   `discord.Thread.parent_id` and takes the most restrictive of the two
   by `crawdad.intents.CEILING_RANK` — the one tier-ordering table
   (#1265). A thread in an `intimate` parent is therefore captured as
   `intimate` even when the thread itself is unlisted, and a thread may
   declare itself stricter than an `open` parent. A parent that cannot be determined
   contributes nothing, so the fail-closed `personal` default stands.

   The record carries that resolved tier as `privacy_tier` (#1262), and
   `creek/ingest/discord.py` files the note at it. That is the only
   reason `intimate` is admitted, so `MessageCapture` takes the tier as a
   required argument: a record written without it would be filed as
   `personal`, a silent privacy de-escalation. On the creek side:

   - a note takes the strictest tier of its messages and of any message
     a reply in it quotes;
   - a record with no tier (an older build's) takes the strictest tier
     its channel's other records name, and never less than `personal`;
   - a tier creek cannot read, `all` included, is filed as `intimate`;
   - a note already in the vault keeps the tier it has, because the tier
     there is the owner's (creek-tools ADR-0021).

The tier gate is **capture-scoped only**. `channel_privacy_tiers` has
never gated whether the bot *replies* in a channel and still does not
— an `all` channel still gets `/crawdad` and free-text replies; it is
just never written to the capture log.

The gate (`_capture_allowed`) is evaluated *inside*
`CrawDadClient._capture_message`'s `try`, so a gate that raises (a
malformed message, an attribute that errors) fails closed to "not
captured" while the command path keeps running unaffected — capture
is best-effort and must never take a command turn down with it.

**Standing constraint for future work:** `MessageCapture.backfill` has
no production caller today. If it is ever wired in (#1057), it MUST
evaluate `_capture_allowed` **per message inside the history loop**,
not once per channel — a channel's history contains messages from
non-allowlisted users and other bots that a channel-level check would
wave through.

`CAPTURE_ADMITTED_TIERS` may only hold tiers creek-tools can file a note
at. Widen it again only together with the creek side, and with a test
that reads the note that was written, not just the JSONL.

**Remediating a pre-#1052 tree (#1264).** The gate above is
write-time-only; it never re-examines what an older build already
wrote, and the creek-tools read side
(`stage_capture_as_data_package`) applies no allowlist or tier filter
of its own. `crawdad/crawdad/capture_audit.py` plus
`crawdad capture audit|purge` is the offline remediation helper —
audit read-only by default, purge dry-run unless `--apply`. It
re-derives the gate's verdict from `crawdad.yaml`, so it must never
grow a second copy of the gate's rules: `_verdict_for` reads
`allowed_channel_ids` and `CAPTURE_ADMITTED_TIERS` directly, in the
same order `_capture_allowed` does. It adds one check of the records
themselves: an `intimate` channel's directory in which no record says
`intimate` was not written by today's gate and would be filed as
`personal`, so it stays `REFUSED` (#1262).

Two limits hold for what an older build wrote. **Only channel-level
conditions are re-derivable**: records from before #1262 have no user id
and no channel id, so `allowed_user_ids` cannot be re-evaluated from disk
and purge therefore operates on whole channel directories, never on
individual records. (Newer records carry `author.id`, `author.isBot` and
`channelId`; purge does not use them yet.) **Only id-labelled directories get a verdict**:
`_channel_label` prefers the channel *name*, and a name cannot be
mapped back to an id offline, so name-labelled dirs are reported
`UNRESOLVED` and left alone until the operator names one with
`--channel`. Note the trap `_resolve_channel_id` exists to avoid:
digit-only channel *names* are ordinary (`2024`, `420`, `911`), so
"all digits" alone must never mean "is an id" — a short numeric name
read as an id misses the allowlist, becomes `REFUSED`, and is deleted
by a default `--apply` with no confirmation. Hence the
`_MIN_SNOWFLAKE_DIGITS` floor. Do not relax it; the failure it
prevents is silent, irreversible data loss, while its cost when it
over-triggers is one `--channel` flag. A gate-`ADMITTED` directory is refused even when named
explicitly — that refusal is what makes "never deletes what the gate
would admit" a property of the tool rather than of how carefully it
was invoked. Both limits are stated in the tool's own output; do not
remove them from the report to tidy it up.

### 5.3 Redaction-scan gate (FEAT-027, #1054)

**Policy: record the batch, refuse at dispatch.** An attachment turn
whose `creek.redact.scan` could not run still stages the files and
still records a `PendingBatch` — so the user can see what landed and
`cancel` it — but that batch can never be dispatched to `creek.ingest`.

Rejected alternatives: *withholding the consent prompt* (relies on the
user never typing `ingest` unprompted — prompt suppression is not
enforcement), and *a distinct opt-in token* (a documented override is
a fail-open path, and this is the one gate standing between unscanned
content and the vault).

**Mechanism.** `PendingBatch.scanned` is a **required field with no
default**, placed ahead of the defaulted fields. There is deliberately
no permissive default and no `ConsentConfig` knob: either would let a
construction site — or an operator — silently reopen the hole.
`_run_safety_scan` returns a `_ScanOutcome(scanned, text)` rather than
a bare string, so the caller reads a status instead of string-matching
the reply text against `_MCP_UNAVAILABLE_REPLY` (shared with the ingest
and state paths). All four failure modes — no MCP client, the tool
unadvertised, `MCPUnavailableError`, and any other exception — yield
`scanned=False`.

Enforcement is **one branch in `_dispatch_ingest_for_batch`**, the sole
convergence point of the consent flow. Both `_apply_consent_reply` and
`_apply_disambiguation_reply` reach ingest through it, so one guard
closes the `ingest` route, the `ingest` → type-question → type-word
route, and any future caller. Do not add a second guard at a caller: two
gates drift, one cannot. `with_resolved_types` / `with_state` /
`with_ingested` are all `dataclasses.replace` copies, so `scanned`
survives every transition and cannot be laundered.

**Explicit non-goal.** The gate enforces *"the scan could not run"* —
**not** *"the scan found nothing"*. `creek_mcp/tools/redact.py` computes
`status = "empty" if not scanned.matches else "ok"`, so there is no
failing status to read: a scan that runs and reports secrets still
clears the gate. User-facing copy must claim only what is enforced —
`_SCAN_BLOCKED_REPLY` says "I couldn't run the safety check", never
"these files are clean". Substituting a new false claim for the old one
would miss the point of the fix.

Related, explicitly **not** covered here: #1087 (`scan_batch` follows
symlinks out of the scan root — a scan that *runs* but under-reports,
and this gate marks such a batch `scanned=True`).

#1088 (`attachments.staging_subpath` outside the scan's canonical
scope) was the fifth way the scan fails to run, and it has now landed
in two layers. **Config gate:** `AttachmentConfig` refuses at
config-parse time any `staging_subpath` outside
`CANONICAL_STAGING_ROOT` (`00-Creek-Meta/Inbound`, mirrored from
`creek_mcp/tools/redact.py`), with `validate_default=True` on the model
so a drifted *default* is caught too. That check is lexical — the real
confinement boundary is still creek-tools' `resolve_within_vault` plus
its resolved `is_relative_to`. **Runtime arm:** `_run_safety_scan`
gained the fifth `_ScanOutcome(scanned=False, …)` arm, for a response
body that is a JSON object whose `status` is exactly `"refused"` —
creek-tools' `refusal_response()` envelope. Every other body keeps
`scanned=True`, deliberately: fail-open on unparseable, non-object, or
status-less responses means the change can only ever *remove*
admissions.

This does **not** disturb the non-goal above. `ok` and `empty` both
still clear the gate, so a scan that runs and reports secrets still
ingests. Only `refused` — a scan that was *declined*, never a scan that
found something — flips `scanned`, and the user-facing copy
(`_SCAN_REFUSED_REPLY`) claims only that no scan ran.

That copy is pinned by test, not just by review: `status="refused"`
covers every refusal reason creek-tools has (out-of-scope root, but
also `input_path not found`), so the fixed text hedges about the cause
and `_scan_refusal_text` echoes creek-tools' own `reason` verbatim.
`_assert_claims_no_cleanliness` asserts no delivered refusal message
contains a cleanliness claim — if a future edit reintroduces one, a
test goes red rather than a reviewer having to notice.

**Revisit predicate:** when `creek.redact.scan` gains a failing status
for non-empty findings, revisit whether `scanned` should become a
three-state outcome and whether findings should block ingest.

## 6. MCP subprocess resilience

The bot does **not** exit on MCP subprocess failure. The pattern is:

1. `MCPClient(config.mcp_server_command).connect()` is an async
   context manager. SDK failures surface as `MCPUnavailableError`.
2. The handler catches `MCPUnavailableError` and replies with the
   documented soft error (`I can't reach your vault right now — give it a
   moment and try again.`).
3. FEAT-014's dispatcher will add the exponential-backoff restart loop
   (capped at 3 retries / 30s) on top of this skeleton.

## 7. Quality thresholds (mirrors creek-tools)

| Gate | Threshold | Tool |
|---|---|---|
| Branch coverage | ≥ 90% | `pytest --cov-fail-under=90` |
| Docstring coverage | ≥ 95% | `interrogate --fail-under=95` |
| Cyclomatic complexity | ≤ 10 / function | `xenon --max-absolute B` |
| Type checking | strict, zero | `mypy --strict` |
| Lint + format | zero | `ruff check` + `ruff format` |
| Security | zero medium+ | `bandit -r crawdad/ -ll` |
| Dead code | zero findings | `./scripts/lint-vulture.sh` (creek-tools' shared policy, `--scope crawdad`) |
| Dependency vulnerabilities | zero known | `pip-audit` (installed env + exported `uv.lock` — `./scripts/security.sh`) |

`scripts/security.sh` runs `pip-audit` twice because crawdad has two
distinct dependency surfaces and each answers a different question.
Since #1501, CI provisions the installed environment FROM the exported
lock (`uv export --locked --all-extras --no-emit-project --no-hashes`
piped into `uv pip install --system -r ...`, then `uv pip install
--system --no-deps -e .`), so the first `pip-audit` call no longer
audits a live PyPI resolve. It still audits a genuinely different
artifact than the lock export below: the editable install layers the
local `crawdad` package itself on top, and whatever the interpreter's
own ensurepip seeded, or a PEP 517 build backend left behind, is
present in the environment and invisible to a plain lock export. This
pass also doubles as the regression detector for #1501 itself — pip
honours neither `uv.lock` nor `[tool.uv].constraint-dependencies`, so
if a future edit ever reintroduces a live resolve (reverting to `pip
install -e ".[dev]"`, say), the lock pass below would stay clean while
this pass alone would report the drift. The second run exports
`uv.lock` (`uv export --quiet --locked --all-extras --no-emit-project`)
and audits that instead, since `uv.lock` is the reproducibility
contract `uv sync` users install and is where all eight advisories of
#979 lived; an environment-only audit would have reported clean while
the lock carried eight. `--locked` doubles as a lock-freshness gate —
if `pyproject.toml` and `uv.lock` have drifted, the export fails with
"The lockfile at `uv.lock` needs to be updated" and the fix is `uv
lock`, never dropping `--locked`. Do not add `--strict` to either
`pip-audit` call: the local `crawdad` package isn't published to PyPI,
so pip-audit always reports it as a benign SKIP, and `--strict` would
turn that permanent skip into a permanent false failure.

Both calls run as `python -m pip_audit`, never as a bare `pip-audit`
(#1671). A bare executable name is resolved by `PATH`, and when this
project's environment carries no pip-audit of its own `PATH` does not
fail — it supplies another copy, which then audits *that* interpreter.
The observed symptom was an audit of `/opt/homebrew/opt/python@3.13`
reporting CVEs belonging to Homebrew's Python while `crawdad/.venv` went
uninspected. `scripts/_lib.sh::crawdad_require_python_module` probes for
the module first so an under-provisioned environment fails with `uv sync
--all-extras` named, rather than silently checking the wrong one; the
same guard fronts the vulture step, whose shared policy imports vulture
rather than shelling out to it. `tests/test_gate_tool_resolution.py`
pins both the invocation form and the guard's behaviour — note that
`tests/test_dependency_pins.py` cannot: its assertions are about which
*surfaces* are audited and stay green when the invocation reverts.
