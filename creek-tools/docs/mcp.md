# `creek-tools-mcp` registration guide (FEAT-010)

The `creek-tools-mcp` server exposes the read-only `creek` CLI surface
as MCP tools. Both the developer's Claude Code and the CrawDad Discord
bot (FEAT-013+) consume the same surface, so privacy-tier enforcement
and audit-log writes happen at one boundary.

> **MCP is the *agent* adapter.** For the Adepthood-facing HTTP/JSON
> *application* adapter — `creek-tools-api`, serving `/v1` — see
> [`api.md`](api.md). Both adapters call the same `creek_mcp.tools.*`
> functions and share one bearer-token registry, one tier-ceiling cap
> (`creek_mcp.policy`) and one transport-confidentiality posture
> (`creek_mcp.transport_posture`); they differ only in wire vocabulary.

## Installation

Install Creek as [getting started](getting-started.md#1-install) describes; the
server comes with it. To check that an assistant can start it and reach your
vault:

```bash
creek doctor --vault ~/Obsidian/Creek-Vault
```

The entry point is registered by `pyproject.toml` as
`creek-tools-mcp`. The server speaks JSON-RPC over stdio; running it
interactively will appear to hang, which is correct.

## Tools

### Handshake (epic #748)

| Tool              | Purpose                                                                   |
|-------------------|---------------------------------------------------------------------------|
| `creek.handshake` | Negotiate vault presence, contract/ontology versions, tier model, and the live capability list. |

A connecting client (the Adepthood app) calls `creek.handshake` first. It is
read-only and needs no LLM provider, so the negotiation succeeds on any host and
even on a fresh/absent vault. It returns at least `available`,
`contract_version`, `ontology_version`, `tiers` (`open`/`personal`/`intimate`),
and `capabilities` (the names of the tools actually registered), plus the
`tier_model`, `transport` and `auth` — `oauth` when the vault is an OAuth
resource server (#1963), `bearer` for static consumer tokens only, `none` on
stdio — and `request_key_providers`, the vendors whose writer-supplied key the
vault would spend on `creek.draft`, `creek.author` and `creek.reflect`
(`["anthropic", "openai"]` on a managed vault over the network, `[]` otherwise;
see [A writer's own model key on `/mcp`](#a-writers-own-model-key-on-mcp-1967)).
Versions come from `creek_mcp/contract.py`; the
cross-repo contract is
[`docs/decisions/2026-06-30-adepthood-creek-mcp-contract.md`](../../docs/decisions/2026-06-30-adepthood-creek-mcp-contract.md).

### Read tools (FEAT-010)

| Tool                  | Purpose                                                    |
|-----------------------|------------------------------------------------------------|
| `creek.state.read`    | Return the latest `00-Creek-Meta/State/latest.md` content, **refusing** when the artefact's own `privacy_tier` stamp exceeds `ceiling` (#969). |
| `creek.state.render`  | Re-render the audit report (expensive), **excluding** above-ceiling content section by section and stamping what it admitted (#969). |
| `creek.lint`          | Run the unified hygiene lint pass (FEAT-008).              |
| `creek.mine`          | Surface essay seeds from the compiled vault layer.         |
| `creek.wheel`         | Return a per-frequency balance read of the corpus for the Map: an ordered `F1..F10` map of `{name, count, share}`, where `share` is the fraction of *classified* fragments at that frequency. A corpus walk (the same shape as `state.render` and `report`), so it **excludes** above-ceiling fragments from the tally rather than refusing (#969). |
| `creek.draft`         | Draft an essay from a mined idea (requires an LLM). The output ceiling is the vault's `draft.max_tokens`, else 4,096 tokens — the same as `creek draft` — and a body cut off there is saved `truncated: true`. Streams progress, and past the server deadline answers with a job handle — see [Long calls](#long-calls-progress-a-deadline-and-job-handles-1966). A provider failure is a structured refusal with a fixed reason: `LLM provider unavailable for draft` when the provider cannot be built, `LLM provider call failed for draft` when the call itself fails (a vendor 4xx, an empty body, an Ollama transport or HTTP error), and `the writer's request-scoped provider key was refused by its vendor` for a rejected request key. The vendor's message and any provider URL stay on the server's `creek_mcp.tools.draft` log record and are never returned; an Ollama `httpx` error used to escape as FastMCP `isError` text naming the URL ([#2073](https://github.com/Geoffe-Ga/Creek-Vault/issues/2073)). The router's intimate-routing refusal keeps its own message, the residual documented in `creek_mcp/tools/draft.py`. |
| `creek.redact.scan`   | Regex-scan a path for secrets/PII (FEAT-027); scoped to `00-Creek-Meta/Inbound/` at every ceiling, `intimate`/`all` elsewhere in the vault (#972). |
| `creek.classify.entry` | Report the ontology classification one named fragment **already carries on disk** (#874). Takes `entry_ref` plus `ceiling`; computes nothing. |

#### `creek.classify.entry` reads a classification; it never makes one (#874)

`creek.classify.entry(entry_ref, privacy_tier_ceiling)` is a **read**. It
is a sibling of the `creek.classify` corpus pass, not part of it: the pass is
whole-vault, idempotent and takes no fragment selector, while this addresses one
fragment by id and writes no vault content — no rule classifier on demand, no
LLM, no persisted verdict. The only bytes a call may leave are its MCP audit
line and, since #2068, the zero-byte
`00-Creek-Meta/locks/content-mutations.lock` (it holds no vault content).

Since #2068 the tier the gate compares and the classification it reports come
from **one** exhaustive walk of `01-Fragments`, taken inside the vault
content-mutation lock that `creek classify` writes under. Before, the gate and
the answer read two separate walks with no lock across either, so a re-tier
landing between them could be served as the *old* tier beside the *new*
classification. The cost, accepted as #930 accepted it for `creek.compile`: a
call can wait up to the lock's 10-second bound behind a whole-vault classify,
link, compile, journal or upload, and past it answers the content-free
`vault content mutation busy` refusal — retry later.

A successful call returns **exactly eight keys**:

| Key | Value |
|-----|-------|
| `status` | `"ok"` |
| `tool` | `"creek.classify.entry"` |
| `tier_ceiling` | The ceiling you declared, echoed — never a derived tier. |
| `entry_ref` | Your own input, echoed. |
| `frequency` | An `F1`..`F10` value, or the literal `"unclassified"`. |
| `phase` | A wavelength phase, or the literal `"unclassified"`. |
| `privacy_tier` | The fragment's current **persisted** tier: `open`, `personal`, `intimate` or `unclassified`. Within your ceiling by construction, because the gate already ran against it. |
| `classification_method` | `llm`, `manual`, `none`, or the legacy `rules` a vault classified before [#2157](https://github.com/Geoffe-Ga/Creek-Vault/issues/2157) may still carry. |

Every value is a non-null string. `frequency`, `phase` and `privacy_tier` read
the literal `"unclassified"` when unset — never `null`, never omitted.

**Ingest does not classify.** Neither `creek.ingest` nor `creek.journal` runs
the frequency/phase classifier, so a freshly written entry reads
`frequency: "unclassified"`, `phase: "unclassified"`,
`classification_method: "none"` until a pass runs. That is an honest answer
rather than a failure, and the remedy is one call: run `creek.classify` (or
`POST /v1/classifications`), then read again.

`classification_method` is what makes that legible without out-of-band
knowledge. The provenance stamp is written *unconditionally* by any classify
write, even when the verdict is `unclassified`, so:

- `llm` with `frequency: "unclassified"` means **a pass ran and genuinely
  could not classify this fragment**;
- `none` means **no pass has run yet**.

The sentinel is `none` and deliberately not `unclassified`: that word is
already a frequency, a phase *and* a privacy tier, and reusing it here would
collapse the exact distinction the field exists to draw. The value is also
**clamped** to the three published methods rather than echoed from frontmatter,
which is arbitrary user-controlled bytes.

There are **four refusal reasons and no others**, each carrying the canonical
four keys (`status`, `tool`, `tier_ceiling`, `reason`) and nothing else:

| Reason | When | Audited? |
|--------|------|----------|
| `entry_ref must not be blank` | A blank or whitespace-only `entry_ref`. Refused before any vault read. | **No** — a malformed call, matching the `creek.journal` / `creek.save` / `creek.ingest` convention. |
| `entry_ref not found` | The id resolves to no readable fragment. Reachable only at `ceiling=intimate` or `all`, because the fail-closed rule below already refused it everywhere lower. | Yes |
| `resolved content exceeds the declared tier ceiling` | The fragment's persisted tier is above your ceiling. Names neither the fragment nor its tier. | Yes |
| `vault content mutation busy` | Another writer held the vault content-mutation lock past its bound (#2068). Decided before the fragment is read, so it says nothing about it. Retry. | Yes — the attempt is audited above the lock, as on every other path past the blank check. |

The gate compares the fragment's **current persisted** tier, read from that one
locked walk with the shared per-file tier rule — never a tier you supplied, and never one staged on
the entry, both of which are stale the moment `creek classify` escalates the
fragment. An id that resolves to **nothing** ranks `intimate`, so every locator
divergence is refused rather than answered. An id carried by several files gates
on the most sensitive of them. A fragment whose `privacy_tier` key is **missing
entirely** reads as `personal`
([ADR-0021](architecture/ADR/0021-the-owner-sets-the-privacy-level.md)), and an
explicit `unclassified` ranks with `personal` (#961): both are admitted at
`ceiling=personal` and refused at `ceiling=open`.

#### The two `creek.state.*` tools gate in different shapes (#969)

`render` **excludes**; `read` **refuses**. The asymmetry is deliberate and is
the same rule `compile` and `reflect` follow, read one level up. `render` names
no target — it is a corpus walk like `report` / `wheel` / `mine` — so refusing
it would make the audit report unreachable, which is #968's explicit anti-goal.
`read` addresses one atomic cached artefact, and there is nothing to partially
admit: you cannot exclude half a rendered markdown document without
re-rendering it, and re-rendering is what `render` is.

`render`'s gap was **write-side**, which is why it survived earlier
response-level sweeps: its envelope happens to echo `content`, but the durable
evidence is the bytes under `00-Creek-Meta/State`, and three leaks were
reproduced there — an `intimate` fragment's slugified title inside an
**absolute** orphan path, a `10-Liminal/Unnamed` note's file stem, and an eddy
title derived from an above-ceiling member fragment.

What `render` excludes at each ceiling is tabulated in
[`generation.md`](generation.md#what-each-section-does-at-a-tier-ceiling-969).
The four exclusions worth knowing before you call it:

* `10-Liminal/Paradoxes` notes have two producers, and both write an explicit
  `privacy_tier` that gates the note like any other. A **detector-written** one
  (`creek/generate/paradox.py::create_paradox_note`, behind
  `creek report --type paradox`) carries the more sensitive of its two
  fragments' tiers, and at `intimate` its excerpts and tension go to
  `10-Liminal/Compost/intimate-stubs/` instead of the note (#1506). A
  **save-written** one (`creek save --target paradox`, and the `creek.save` MCP
  tool) carries the caller's tier (#1491). A note missing the key, hand-written
  or older than #1506, fails closed and vanishes from the Liminal Watch below
  `ceiling=intimate`.
* The **lint summary** is a verbatim copy of a Processing-Log artefact and is
  untierable row by row, so it is rendered only at `ceiling=intimate` or
  broader. This closes the caveat `creek_mcp/read_gate.py` recorded under
  `creek.lint` — `creek state` is the surface that serves that artefact back.
* **Suggested questions** are dropped entirely below `ceiling=personal`,
  because the shared tier filter *summarises* a personal fragment as
  `[Personal-tier summary: <title>]` rather than dropping it, so a personal
  title could otherwise ride out inside a mined prompt.
* An **eddy or thread no fragment names** has no tier evidence and is admitted
  only at `ceiling=intimate` or broader.

One axis is **accounted for on the stamp rather than narrowed**, and it is worth
knowing which. The mining corpus behind the suggested questions walks all of
`10-Liminal` except `Synchronicities` — including `Compost`, which the Liminal
Watch never reads — so `render` has no admitted list to narrow it against.
Those notes' tiers are folded into the artefact's stamp instead, which means an
untiered one pushes the stamp to `personal`
and the report is refused at `ceiling=open` — the one ceiling at which the
section does not render anyway. Nothing identifying escapes regardless: the only
liminal field a prompt renders is the fragment's opaque generated id. Both
sections read a note's tier the same way (#1079): an `Unnamed` fragment with no
`privacy_tier` key counts as `personal`, so it needs `ceiling=personal` to
appear in the Liminal Watch and for its id to reach a prompt.

`read` compares the artefact's stamped `privacy_tier` — the highest tier the
render admitted — never the `tier_ceiling` the render ran under. Comparing the
latter would refuse an `all`-ceiling render over an all-`open` vault for no
reason. The refusal is the canonical four-key payload with
`GENERIC_ABOVE_CEILING_REASON`: no `content` key at all, and no echo of the
stamped tier. A **missing** report stays `status: "empty"` rather than refused
— there is no content for a ceiling to be above, and refusing there would be a
vault-emptiness oracle in the other direction, as well as making a first run of
CrawDad or `/creek` look like a permissions failure.

#### Upgrading a `latest.md` written before #969

A pre-#969 `latest.md` carries no stamp, and an absent or unreadable
`privacy_tier` fails closed to `intimate`. That is accurate rather than
cautious: every such report was rendered completely unfiltered, i.e. at the
equivalent of `--include-tier all`. So the next `creek.state.read` at the
default `ceiling=open` — CrawDad, `/creek`, `/creek phase`, `/creek wavelength`
— returns `status: "refused"` with the generic reason, which is byte-identical
to an above-ceiling refusal. That identity is the point: a distinguishable
"this report predates the stamp" reason would itself be an oracle for whether
the vault holds above-ceiling content.

Recovery is one command and loses nothing: call `creek.state.render` (which
re-renders and re-stamps at the caller's ceiling), or run `creek state
--include-tier open` from the CLI. The ISO-week archive files are untouched,
and `ceiling=all`, on a local server started with `--allow-intimate`, admits
every stamp — including the unstamped legacy one — so no report is ever
permanently unreachable.

**Cache thrash, stated on the tin.** `latest.md` is a single slot shared across
ceilings, kept single deliberately: per-ceiling filenames would multiply
artefacts in the operator's vault and break `latest.md` as the documented
session-start context. `creek.state.render`'s default ceiling is `open`, so a
**bare MCP render narrows `latest.md` for everyone**, including subsequent CLI
reads. A caller that wants the richer report re-renders at the broader ceiling.

#### `creek.redact.scan` is scoped, not tier-filtered (#972)

The scan is a regex pass over bytes: it opens no front matter and reads no
`privacy_tier` from anything it walks, so it has nothing to rank a fragment
*with*. Its gate (`_refuse_outside_scan_scope`) therefore decides *where*
the tool may look, in two parts. `00-Creek-Meta/Inbound/` — the FEAT-027
staging subtree, where CrawDad stages Discord attachments before
`creek.ingest` runs — is admitted at **every** ceiling, because that is the
one call CrawDad makes, and it runs the safety pass there at the channel's
own configured ceiling (`personal` by default, `open` only where an operator
explicitly mapped that channel — `crawdad/crawdad/bot.py::_channel_tier`),
so admission has to hold at the lowest of them. Every other in-vault target
— `09-Reference/` as much as `01-Fragments/` — is ranked as if it held
`intimate` content, because for all the scan knows it does; only
`ceiling=intimate` or `all` admits it.

That escape hatch doubles as the recovery path. A local stdio caller at
`ceiling=intimate`/`all`, on a server started with `--allow-intimate`, can scan any vault path, and a bad path there gets
the precise "resolves outside the vault root" diagnostic rather than the
generic out-of-scope refusal. A **remote** consumer token is capped at
`ceiling=personal` (see "INTIMATE is never reachable remotely" below), so it
can never reach that escape — the whole-vault scan is a local-operator
capability only.

One residual is accepted rather than closed by this fix: **existence
probing within `Inbound/` still works** — a caller can still ask whether a
given staged filename is there — and that is the tool's job, not a leak.
The other residual this fix used to leave open — `RedactionScanner.scan_batch`
following a symlinked child out of the scan root and disclosing its target's
PII types, line numbers, and existence — is closed. `scan_batch`'s one
filesystem walk (`_scannable_candidates`) now resolves the scan root once
and declines any symlinked child whose resolved target lands outside it,
using the same predicate as the shipped SEC-003 write guard; a declined
child is counted on `ScanSummary.files_skipped_symlink`, rendered into
`report_markdown` when non-zero, and — since contract `0.12.0` (#1292) —
published as the typed `files_skipped_symlink` key on this tool's
`statistics` object. `rglob` does not descend into symlinked
*directories*, so a link to `01-Fragments/` staged as a directory was never
reachable either way.

One deployment knob rode on top of the fix itself: CrawDad's staging root is
a configurable `staging_subpath` (`AttachmentConfig`, default
`00-Creek-Meta/Inbound`), not a hardcoded constant, so an operator who
pointed it elsewhere got a subtree this scan's hardcoded scope does not
recognise as admitted-at-every-ceiling. #1088 closed that gap from the
CrawDad side: a `staging_subpath` outside `00-Creek-Meta/Inbound/` is now
refused at config-parse time, and a `status="refused"` response is treated
as *un-scanned*, so the batch can never be dispatched to `creek.ingest`.
That CrawDad-side check is lexical — it resolves nothing — so this tool's
`resolve_within_vault` plus its resolved `is_relative_to` remains the
confinement boundary.

### Author tools (FEAT-041)

| Tool           | Inputs                                                                  | Purpose                                                                       |
|----------------|------------------------------------------------------------------------|-------------------------------------------------------------------------------|
| `creek.author` | `query`, `medium?` (default `research`), `max_rounds?`, `dry_run?`      | Author a draft for a query via the Creek Writing Desk. Streams progress and falls back to a job handle like `creek.draft` (the dry run excepted). A failure answers `status: error` with a fixed `reason` (`LLM provider call failed for author` / `writing desk failed for author`), never the exception's text ([#2082](https://github.com/Geoffe-Ga/Creek-Vault/issues/2082)). The voice call asks for 4,096 output tokens; a body that still reaches the ceiling answers `truncated: true` (on the response, the job result and the saved draft) rather than passing as whole. A draft filed past the deadline is titled by its own first `# heading` (else `Writing Desk <medium>`), never by `query`, and its `source_fragments` are the fragments its claims cite. |
| `creek.revoice` | `text`, `register?`, `phase?` | Rewrite supplied text in the owner's voice, preserving meaning and claims without saving. Requires `vault:desk`. |
| `creek.mission` | `limit?` (default 12, at most 40) | Draft the owner's mission and values as a Reconcile personal document, save it to `07-Voice/Mission/`, and return its `title` and `markdown`. Answers synchronously, with no job handle. Requires `vault:desk`. |
| `creek.drafts.read` | `path?` | With no `path`, list the saved drafts and mission notes the ceiling admits (`{path, kind, title}`, newest first). With a `path` from that list, return `{path, kind, title, markdown}`: the body only, never the frontmatter. Requires `vault:desk`. |
| `creek.praxis.read` | `path?` | With no `path`, list the `04-Praxis` pages the ceiling admits (`{path, cadence, praxis_type, status, title, excerpt, sources, derivation}`, by cadence then title, at most 100) plus `keyword_derived`. With a `path` from that list, return `page: {<those fields>, markdown}`. Requires `vault:read`. See [Read the vault's practices](#read-the-vaults-practices). |
| `creek.jobs.read` | `job_id`                                                            | Resolve a `creek.draft` / `creek.author` / `creek.revoice` job handle to `{status, job_id, state, result?}`. |

### Mission and values

`creek.mission(limit?, privacy_tier_ceiling?)` drafts the owner's personal
mission statement and values for Reconcile's Personal page; [generation](./generation.md#mission-and-values-for-reconcile)
describes the document. It reads only the owner's own fragments, and admits
them with `tier_within_override`'s hard cutoff, so a fragment above the
ceiling contributes nothing to the prompt, not even a title. That is why the
response may carry the document itself: `{status: "ok", mission_path, title,
markdown, source_fragments, source_count, value_count}`, plus
`inference_source` when the route was recorded. The routing tier is the more
sensitive of the ceiling and the sources' own tiers, and it is never echoed.
With nothing to draw on the answer is `empty` and no provider is built. The
admitted fragments are ranked by the embeddings the link pass saved, against one
fixed sentence, on that pass's embedding route. Every refusal is a fixed
reason: `limit must be between 1 and 40`, `mission unavailable: <TypeName>` for
a config that cannot load, `none of these notes has an up-to-date embedding,
…` when none of them can be ranked (run `creek.link` with method `embeddings`),
`embedding model unavailable` when the sentence cannot be embedded, `LLM provider
unavailable for mission`, `LLM provider call failed for mission`, the writer's
refused request key, or `the model's answer could not be read as a mission;
nothing was saved`. It is one bounded model turn (2,048 output tokens), so it
answers synchronously, like `creek.reflect`.

### Read back a saved draft or mission note

`creek.drafts.read(path?, privacy_tier_ceiling?)` hands back what the desk
saved, so an agent can attach it to its own conversation: a `creek.author` or
`creek.draft` job answers with a `draft_path` only, and `creek.mission`'s note
lives in `07-Voice/Mission/`.

- **Scope.** It reads only `.md` files directly under `07-Voice/Drafts/` and
  `07-Voice/Mission/`. Any other path, `..`, a nested folder, a backslash or a
  path over 512 characters is refused with one fixed reason before the
  filesystem is touched. A symlinked file or folder is treated as absent.
- **Gate.** A document is admitted by its **own** `privacy_tier` stamp, the
  `creek.state.read` rule. A document with no stamp, or one the tier model
  does not recognise, counts as intimate, so a draft written by `creek draft`
  on the command line, or saved before drafts were stamped, is refused below
  `ceiling=all`. The refusal is the generic one and never names the tier, and
  the listing simply leaves out what the ceiling does not admit.
- **Stamping.** `creek.author` and `creek.draft` stamp what they save with the
  tier it was written under: the caller's ceiling (`all` counts as intimate)
  for `creek.author`, and the more sensitive of the ceiling and the sources'
  own tiers for `creek.draft`. `creek.mission` already stamps its note.
- **What comes back.** The body only. The frontmatter stays in the vault: a
  `creek draft` file carries its whole prompt there, and provenance ids are
  not the caller's to collect. A body over 200,000 characters is refused with
  `document too large to return`. A well-formed path naming no file gets the
  generic above-ceiling refusal, so guessing a file name (they are slugs of
  titles) cannot confirm that an above-ceiling draft exists.
- **Audit.** Each call is logged with whether a path was given, never which.

### Read the vault's practices

`creek.praxis.read(path?, privacy_tier_ceiling?)` lists the practices the
vault has surfaced in `04-Praxis/` and where each came from, or reads one
([#2183](https://github.com/Geoffe-Ga/Creek-Vault/issues/2183)). Its
admission lives in `creek_mcp/praxis_pages.py`, which `GET /v1/praxis` and
`GET /v1/praxis/{praxis_id}` (contract `0.49`, [api.md](api.md)) adapt too.

- **Scope.** Only `.md` files directly under `04-Praxis/Daily/`,
  `04-Praxis/Seasonal/` and `04-Praxis/Situational/`. Any other path, `..`, a
  nested folder, a backslash, a leading-dot name or a path over 512
  characters is refused with one fixed reason before the filesystem is
  touched. A symlinked file or folder, a page over 200,000 bytes and one whose
  front matter does not parse are treated as absent.
- **Gate.** A page is admitted only when its own `privacy_tier` stamp
  (missing or unknown counts as intimate) **and** every fragment in its
  `derived_from` resolve and sit within the ceiling: provenance authorizes,
  as for `related_praxis`. A page with no `id`, no or a malformed
  `derived_from`, or a `praxis_type`/`status` off the vocabulary is opaque
  and withheld. The listing leaves out whatever is not admitted; a read of a
  missing, symlinked, opaque or above-ceiling page gets the same generic
  refusal, so a guessed path confirms nothing.
- **Entry.** `{path, cadence, praxis_type, status, title, excerpt, sources:
  [{id, title}], derivation: {potential, cadence}}`. `cadence` is the folder;
  `status` is the page's lifecycle status (`proposed`, `active`,
  `integrated`, `released`). A read nests the entry under `page`, with the
  body (`markdown`, no front matter) beside it, because the envelope has its
  own `status`. No source body, no tier, no provenance beyond the admitted
  source ids and titles comes back.
- **Derivation.** `potential` is `model` only on the writer's exact
  `derived_by: model` stamp, which every page written since #2183 carries:
  since #2158 and #2186 the model is the only producer of a page's verdict
  and type. An unstamped page (written before the stamp, or by hand) and any
  other value report `keyword`; such pages are never rewritten, and the
  #2163 reset clears them. `cadence` is `model` on top of that stamp only
  while the page still sits in the folder the model's type files it under; a
  page the owner moved reports `keyword`. The listing's `keyword_derived`
  counts the listed pages with either judgment not the model's.
- **Audit.** Each call is logged with whether a path was given, never which.

### Revoice supplied text

`creek.revoice(text, register?, phase?, privacy_tier_ceiling?)` transforms the
caller's draft rather than composing from vault evidence. Its cached system
prefix holds the care policy and the voice-core, phase and register skills.
A requested register or phase is always applied: from its file, or as its
canonical signature when the file is missing or withheld, never silently
dropped. The dynamic prompt carries the owner grounding and the passage. It
marks the text as untrusted, and requires every claim, qualification,
attribution, biographical fact, heading, citation, footnote reference and link
to stay unchanged. No draft is written.

The MCP input schema publishes the canonical register enum so clients can
choose a valid value without an out-of-band ontology lookup: `confessional`,
`analytical`, `playful`, `prophetic`, `instructional`, `raw`, or
`conversational`. Unknown values remain invalid at the adapter boundary.

Native generated skills can contain private source exemplars from an earlier
refresh. Revoice reconstructs their abstract signature in memory, retaining
style instructions and anti-patterns while excluding every cached source title,
id and passage at every ceiling. Malformed native metadata is withheld rather
than sent raw. Source-free owner-authored style files are the trusted
customization surface: reserve native `category`, `variant` and `generated_date`
metadata for generated files, and keep source passages out of custom styles.
A recognized exemplar heading in a custom file ends its usable style; later
headings never resume it. Local Ollama calls receive the care/voice prefix
alongside the dynamic passage, while supported cloud providers retain caching.

Input is limited to 16,000 characters. Empty text and unknown canonical slugs
return `status: "error"` before a model is built. The tier-keyed factory routes
from the declared ceiling, so `intimate`/`all` is local-only or refused; remote
callers retain their existing cap below intimate. Incomplete, empty or
oversized model output is an error. Only input/output character counts enter
this tool's audit entry.

#### Owner grounding and the end-state voice rating (contracts 0.30, 0.38)

Canonical signatures are the same text for every vault: they describe a
register, not a person. Revoice therefore needs owner-specific grounding from
at least one of:

- an **owner-authored style skill** (a custom voice-core, phase or register
  file, as above); or
- the owner's **register samples** in `07-Voice/Register-Samples/`, written by
  `creek report --type voice`. Each sample is re-screened on its own
  frontmatter: it must be self-authored, have `voice_weight > 0` (AI drafts are stamped `0.0`), have
  qualifying confidence and a canonical register, and have a tier admitted at
  the declared ceiling. Symlinks and `_Summary.md` are skipped. With at least
  three samples (150 words), Creek measures a numeric style profile:
  sentence length and spread, short-sentence and question share, and
  first-person, contraction, em-dash and parenthetical rates. The profile is
  sent as numbers, never owner words.

With neither, the call returns `status: "refused"`, `reason:
"no_owner_voice"` before any model is built. The remedy is the owner's: classify
the notes, then run `creek report --type voice` in a terminal. An assistant's own
`voice` report saves no samples, on purpose (#1204), and the tool's description
tells the assistant so (#2485).

**Every rewrite is judged on its end state (contract 0.38).** How many words
changed is not measured: a light touch on a passage that already reads as the
owner is a success, and a sweeping rewrite into fluent generic prose is not.
Two deterministic checks run on the finished text:

| Check | On failure | Diagnostic |
|---|---|---|
| The rewrite's **voice rating** against the vault's fingerprint (`creek report --type fingerprint`): `voice_distance` at or under `ai_style.voice_distance_upper` | **returned** with the rating; never retried or refused (#2162) | `off_voice` |
| Every heading and every citation, footnote reference and link target (a wikilink's included) survives | retried once, then refused as `fidelity_violation` | `headings_changed`, `citations_dropped` |

A first attempt that lost headings or citations gets **exactly one** retry.
The retry adds up to three owner excerpts (admitted samples only) and fixed
instructions naming the failed fidelity checks, so there are never more than
two model calls; the first attempt that kept its apparatus is returned. Since
#2162 the AI-style tells are report-only measurements: an off-voice rating
neither earns the retry nor picks between attempts, and the fingerprint's
voice divergences are no longer sent to the model.

**A local model rewrites the prose and nothing else (#2487).** Ollama can be held
to the shape of its answer, so Creek cuts the passage into paragraphs and list
items, asks for one text for each, and names the links and citations each must
keep. Headings, quotations, footnote texts, tables, code and images stay with
Creek, which puts the passage together again. A link whose words came back
without its address gets it back. An answer that lacks a part is an error, not a
rewrite. The prompt is shorter too: of a canonical signature only the
description goes in, and the retry sends no owner excerpts, because a small model
copies both into the text. A cloud model gets the passage whole.

**Off-voice is reported and logged, never refused or retried.** Refusing would discard a
rewrite the owner asked for, often when the point was resonance with the
source. Every rating is appended to the vault's
`00-Creek-Meta/voice-ratings.jsonl`, one content-free JSON line per finished
text (`timestamp`, `tool`, `rated`, `attempts`, and the rating fields below),
and an off-voice result also logs a `WARNING` from
`creek.generate.ai_style.rating`. Monitor and alert on those. A vault with no
usable fingerprint (none built, thinner than `min_fingerprint_fragments`, or
`ai_style.enabled: false`) is checked for fidelity only and its ratings are
`null`.

Responses:

- `ok`: `{status, tool, tier_ceiling, text, voice_skills, voice_check, usage}`
  plus an optional `inference_source`. In voice or not.
- Refusal: `{status: "refused", tool, tier_ceiling, reason, voice_skills,
  voice_check, usage}` with `reason` `no_owner_voice` or
  `fidelity_violation`. **No `text`.**

`voice_check` is content-free: `voice_applied` (the rating's `in_voice`, or
`null` when unrated), `diagnostics`, `voice_rating` (`in_voice`,
`voice_distance`, `voice_distance_upper`, `diverging` and `signature_gaps` as
closed feature keys, or `null`), `owner_samples`, `owner_profile`,
`owner_style_skills`, and `attempts`. `usage` sums both attempts.

A detached job whose call ends in a refusal finishes `succeeded`. Its durable
record holds only `{status: "refused", tool, reason}`, and `creek.jobs.read`
adds the `voice_check` from bounded process memory, exactly as it does for an
`ok` body. Routing refusals and errors still end `failed`.

**Long documents.** The 16,000-character limit is unchanged. Split a longer
document at headings and revoice each part; each part is rated on its own.

To judge a local pair the same way, run
`python -m creek.author.revoice_check SOURCE OUTPUT --vault VAULT`. It prints
the verdict and exits `1` only when the rewrite lost apparatus; off-voice is
in the printed verdict and exits `0` (#2162).

### The end-state voice rating on every writing tool (contracts 0.38, 0.39)

Every tool that writes in the owner's voice is judged the same way: the
finished text's `voice_distance` against the vault's voice fingerprint
(`creek report --type fingerprint`), held against
`ai_style.voice_distance_upper`. The rating is
`voice_rating: {in_voice, voice_distance, voice_distance_upper, diverging,
signature_gaps}`, numbers and closed feature keys only, or `null` when the
vault has no usable fingerprint (none built, thinner than
`min_fingerprint_fragments`, or `ai_style.enabled: false`).

| Tool | Where the rating appears |
|---|---|
| `creek.revoice` | `voice_check.voice_rating`, and `voice_check.voice_applied` |
| `creek.draft` | `voice_rating` on the response, its job result, and the saved draft's frontmatter |
| `creek.author` | `voice_rating` on the response, its job result, and a detached run's saved draft |
| `creek.mission` | `voice_rating` on the response |
| Letters (`PUT /v1/voice-drafts/{id}`) | the ledger only, and only for a letter written in the owner's own style |

**Off-voice is never refused.** It is reported, and every rating is appended
to `00-Creek-Meta/voice-ratings.jsonl` (one JSON line: `timestamp`, `tool`,
`rated`, `attempts`, the rating fields, and a vault-relative `artifact` path
when something was saved), with a `WARNING` from
`creek.generate.ai_style.rating` when the text is off-voice. Monitor and alert
on the ledger. Since #2162 the AI-style tells behind the rating are
report-only measurements, so no tool acts on it: revoice retries only for lost
apparatus, the draft guard measures and never rewrites (`voice_guard_status:
measured`; before 0.39 `creek.draft` never received the fingerprint and always
read `skipped:disabled`), and the desk's reflection rounds no longer include a
voice check.

### Author from vault evidence

Mirrors the `creek author` CLI args and returns an `AuthoredDraft` shape:
`medium`, `query`, `body`, `provenance` (a list of provenance entries),
`claims` (each with its `source_fragments`), `verdict` (one of `PASS` /
`REVISE` / `ESCALATE`), and `rounds`. The response was a typed stub in the
#456 skeleton; #460 wired it to the real desk, so it is a live draft today.
All six mediums in `creek.author.SUPPORTED_MEDIUMS` (`research`,
`research-piece`, `essay`, `chat`, `how-to`, `book-report`) are wired — any
other `medium` returns `status: error` naming the wired set.

**The desk embeds where the vault does
([#2626](https://github.com/Geoffe-Ga/Creek-Vault/issues/2626)).** It compares
the query with your notes on the link pass's route: the shared pool or the
writer's own key on a hosted vault, the local model anywhere else. Each note's
own tier is checked before its text is sent, so an intimate note never goes to
an off-device route. The query is sent at the tier the ceiling maps to. At
`intimate` or `all` an off-device route is not shown it, so a hosted vault finds
no notes there. When nothing can embed the query, the draft cites no notes and
carries a warning.

**A failed run answers a fixed reason, never the exception's text
([#2082](https://github.com/Geoffe-Ga/Creek-Vault/issues/2082)).** Any other
desk failure — on the draft and the `dry_run` alike — answers `status: error`
with one of two fixed `reason`s:

- `LLM provider call failed for author` (`AUTHOR_PROVIDER_FAILED_REASON`) when
  the voice provider's call failed: a vendor 4xx, an empty body, a dropped
  connection, an unreachable Ollama endpoint (anything in
  `creek.classify.llm.providers.PROVIDER_CALL_FAILURES`);
- `writing desk failed for author` (`AUTHOR_DESK_FAILED_REASON`) for anything
  else — a stale `CREEK_CONFIG`, a config pydantic rejects, unparseable YAML.

Until #2082 the reason was `str(exc)`, so a vendor's own error message, an
Ollama URL and a server config path all reached the client. The detail now
rides only the traceback of one `ERROR` record on the `creek_mcp.tools.author`
logger, whose message names the exception's type. Three residuals are
deliberate, as on `creek.draft`: the unsupported-medium error above still
names the wired set; the router's `IntimateRoutingError` keeps its own
creek-written message (the configured provider and the remedy); and a writer's
key its vendor refused answers the shared `REQUEST_KEY_REJECTED_REASON`
(`the writer's request-scoped provider key was refused by its vendor`).

**A condemned draft is refused, not returned ([#1353](https://github.com/Geoffe-Ga/Creek-Vault/issues/1353)).**
When the Writing Desk's HARD privacy check raises a `privacy_compliance`
finding — the drafted prose reproduces a cited fragment's protected text
verbatim, above the **effective reproduction ceiling**
([#1354](https://github.com/Geoffe-Ga/Creek-Vault/issues/1354)) — the verb
answers `status: "refused"` and **omits `body`, `claims` and `provenance`
entirely**. That effective ceiling has two sources and is the more
restrictive of them: the operator's `author.max_reproduced_tier` in
`creek_config.yaml` (default `open`, the strictest rank) and the medium
contract's `default_privacy_tier`; a contract can only ever narrow the
ceiling, never widen it. The refused response still carries `medium`,
`query`, `verdict`, `rounds`, a fixed `reason`, and `privacy_findings`: the
offending findings' `dimension`, `severity` and `message`, where each message
now names the fragment id, the fragment's own tier, the effective ceiling it
exceeded, and which of the two sources set that ceiling
(`author.max_reproduced_tier`, the medium contract, or no medium contract at
all) — and no corpus text, e.g.:

`Cited fragment 'frag-int' is 'intimate' (above the effective 'open' ceiling, set by author.max_reproduced_tier) yet its protected text appears in the draft.`

The keys are *absent*, never `""` or `null` — a falsy-but-present `body` is
exactly the shape that lets a caller print nothing and believe it published a
draft, whereas a missing key raises at the moment of the refusal. Until #1353
this envelope answered `status: ok` with the verdict, the finding **and** the
protected text still in `body`. The CLI half of the same leak was
[#1310](https://github.com/Geoffe-Ga/Creek-Vault/issues/1310), closed
separately by #1352, so `creek author` and `creek.author` now withhold a
condemned draft on the same trigger.

Three details that are easy to misread:

- **Only the `privacy_compliance` findings are echoed**, which is why the key
  is `privacy_findings` and not `findings`. Two sibling checks interpolate
  corpus text into their own messages — `biographical_grounding` embeds a
  sentence lifted from the drafted body, `attribution_correctness` embeds a
  fragment title — so echoing the whole finding list would undo the scrub.
- **The trigger is the finding dimension, never `verdict == "ESCALATE"`.**
  Escalation is routine on this surface (an empty vault escalates, and any
  unresolved soft finding escalates once the round budget runs out), so
  refusing on the verdict would withhold ordinary drafts.
- **`tier_ceiling_enforced` stays `true`.** It is a claim about the #660
  retrieval filter, which ran and did its job; the breach is against a
  *different* gate — the effective reproduction ceiling described above, the
  more restrictive of `author.max_reproduced_tier` (`open` by default) and the
  medium contract's `default_privacy_tier` (`open` in all six shipped
  templates). This is a different axis from the `privacy_tier_ceiling`
  parameter (documented below, under "Every tool requires a
  `privacy_tier_ceiling` parameter"): `privacy_tier_ceiling` governs what a
  caller is *admitted* to retrieve as evidence, while the effective
  reproduction ceiling governs what the finished draft may *reproduce*
  verbatim. At `ceiling=all` the caller *is* admitted to *read* intimate
  content — that says nothing about whether the drafted prose may reproduce
  it — which is precisely why this leak survived every `ceiling=open` probe.

Returning the text under a second key (`withheld_body` and similar) was
considered and **rejected**: the whole envelope is serialized to the client —
CrawDad feeds it verbatim into an LLM composer — so renaming the key changes
no bytes on the wire and only makes the leak harder to see. A caller that
legitimately needs the text in order to revise should re-run at a ceiling that
excludes the offending fragment, or re-tier the fragment.

### Long calls: progress, a deadline and job handles (#1966)

A draft on the vault's pinned local model can take minutes, and MCP clients
own their own request timeouts (OpenClaw's documented example is 20 s; the Fly
edge drops an idle connection long before a cold model finishes). So
`creek.draft`, `creek.author` and `creek.revoice` run through `creek_mcp/composition_jobs.py`:

- **Progress.** A client that sends a `progressToken` receives one
  `notifications/progress` per stage boundary the pipeline crosses. The
  message is the stage *name* and nothing else — never a title, fragment id or
  line of prose:

  | Tool | Notifications, in order |
  |------|-------------------------|
  | `creek.draft` | `1/6 seed`, `2/6 skills`, `3/6 sources`, `4/6 composed`, `5/6 voice_guarded`, `6/6 saved` |
  | `creek.author` | `1/3 sources`, `2/3 composed`, `3/3 voice_guarded` (once each, however many revision rounds run) |

- **A server deadline.** `CREEK_MCP_SYNC_DEADLINE_SECONDS` (default `90`, read
  when the server is built; anything but a positive, finite number refuses to
  start) bounds the synchronous path. A call that beats it answers exactly as
  before. One that does not answers
  `{status: "accepted", tool, tier_ceiling, job_id, state: "running"}` and the
  same worker keeps composing. A detached `creek.draft` writes its draft to
  `07-Voice/Drafts/` as always; a detached `creek.author` — whose synchronous
  answer carries the body instead of saving it — files the body there too, as
  `YYYY-MM-DD-writing-desk-<medium>.md`, so it is not lost.
- **`creek.jobs.read(job_id)`** returns
  `{status: "ok", tool, tier_ceiling, job_id, state}` with `state` one of
  `queued` / `running` / `succeeded` / `failed`, plus `result` once the job
  has succeeded. `result` is the composing tool's success envelope with every
  content-bearing key dropped — for `creek.draft`: `status`, `tool`,
  `tier_ceiling`, `draft_path`, `idea_strategy`, `source_count`,
  `voice_guard_status`, `voice_rating`; for `creek.author`: `status`, `tool`,
  `tier_ceiling`, `medium`, `verdict`, `rounds`, `draft_path`, `claim_count`,
  `source_count`, `warnings`, `voice_rating`. Never the body, title, query, claims or fragment ids. A refused
  or failed composition is `state: "failed"` with no `result`, as on `/v1`.
  The synchronous `creek.draft` envelope gained `source_count` and
  `voice_guard_status` alongside its existing keys.

Jobs reuse the `/v1` durable job store (`creek_mcp/httpapi/jobs.py`, kinds
`draft` and `author` beside `classification` and `link`) and its rules:

- **One active long call per consumer** (#1605). A second `creek.draft` or
  `creek.author` while one runs is refused with the static
  `unavailable` refusal (`status: "refused"`, `code: "unavailable"`). The slot
  lives on `creek_mcp/httpapi/job_runtime.py::JobRuntime`. The server mounted
  at `/mcp` inside the `/v1` process is built with the `/v1` app's runtime
  (`build_server(job_runtime=...)`), so a consumer holds one slot across both
  surfaces: a running `/v1` LLM classification refuses its `creek.draft`, and
  the other way round.
- **Bound to the caller.** The record carries the consumer the call was
  audited under, so a JWT agent and the `adepthood` service bearer never see
  each other's jobs. Another consumer's id, an unknown id, a malformed id and
  a `/v1` pipeline id all get the same `unavailable` refusal.
- **A restart fails in-flight work.** A queued or running job this server
  process is not executing reads back as `failed`, exactly as
  `GET /v1/jobs/{job_id}` does.
- **Two audit entries.** A detached call appends `"outcome": "accepted"` when
  it hands off and `"outcome": "completed"` (with the terminal `state`) when
  the worker finishes, both carrying the same `job_id`, always in that order.
  The tool's own ordinary entry precedes both.

### Write tools (FEAT-011)

| Tool                    | Inputs                                                      | Write-side tier rule                                              |
|-------------------------|-------------------------------------------------------------|-------------------------------------------------------------------|
| `creek.save`            | `target`, `body`, `title?`, `tier`, `provenance?`           | `tier` is **required** on every call and is never inferred from `provenance` or the source fragments; an omitted `tier` is refused outright (`status: refused`), not defaulted. Caller's `ceiling` must admit the supplied `tier` — intimate via open refused. |
| `creek.ingest`          | `source_type`, `input_path`                                 | Default ingest tier is `personal`; `ceiling=open` is refused. After the tier, `source_type`, confinement and existence gates, the whole ingest runs inside the vault content-mutation lock ([#2079](https://github.com/Geoffe-Ga/Creek-Vault/issues/2079)); when another writer holds it past its 10-second bound (`DEFAULT_LOCK_TIMEOUT_SECONDS`) the call answers the content-free `vault content mutation busy` refusal (retry later), writes nothing, and leaves only the attempt row in the audit trail. A lock timeout raised *under* the hold (the writer's `.id-index.lock`) propagates rather than being reported as busy. **Never served to a gated remote agent** (#2006): refused before dispatch with `this tool is not served to a remote agent` — see [Opting an agent into journal and pipeline](#opting-an-agent-into-journal-and-pipeline-r3-5-2006). |
| `creek.classify`        | `method` (`llm`, the default and only method since [#2157](https://github.com/Geoffe-Ga/Creek-Vault/issues/2157); `rules` is refused, contract 0.48), `force`, `retier` | **Any ceiling may start a pass; the ceiling limits what an off-device model is shown** ([#1748](https://github.com/Geoffe-Ga/Creek-Vault/issues/1748)). The pass walks every fragment under `01-Fragments` and puts its **title and body** in the prompt (`build_classification_prompt`, each capped at 8192 chars by `_sanitise_for_prompt`). A fragment whose *recorded* tier is above `ceiling` is not sent to a cloud provider or the shared pool. It is skipped, not judged by a rule, and not marked as classified, so a later pass at a higher ceiling still picks it up; the result counts the skipped ones in `withheld_above_ceiling` and names none. So a call at the default `open` ceiling on a cloud-classified vault leaves every `personal` fragment for a `ceiling=personal` call. A **local** classifier is shown every tier at every ceiling, because nothing leaves the device. A fragment with **no** recorded tier is sent whatever the ceiling, although it reads as `personal`: skipping it would only keep it unclassified. `intimate` goes to a local provider at every ceiling (`ModelRouter._enforce_local_for_intimate`, #647/#666). Two **host-operator** gates also apply (`has_cloud_consent`, `_assert_classifiers_available`): they answer "may this machine reach a cloud", not "may this caller". The answer is counts only at every ceiling, and over the network one pass runs at a time: see [One whole-vault pass at a time](#one-whole-vault-pass-at-a-time-1606), the Model-prompt row below and `read_gate._CLASSIFY_PROMPT_CHANNEL_RATIONALE`. `retier` is accepted for older callers and changes nothing: a recorded privacy tier is the owner's, and no pass moves it ([ADR-0021](architecture/ADR/0021-the-owner-sets-the-privacy-level.md)). When the `llm` pass cannot reach its provider the call is refused with the fixed `LLM provider unavailable for classification`; the engine's message — provider name and remediation — stays on the server's `creek_mcp.tools.classify` log record and the CLI's output, never in the response ([#2073](https://github.com/Geoffe-Ga/Creek-Vault/issues/2073)). `split_route` in the result is `true` when the pass sent any fragment to a route other than the one `inference_source` names, which is how `intimate` fragments are handled on a pool or cloud stage (contract 0.61, [#1921](https://github.com/Geoffe-Ga/Creek-Vault/issues/1921)). |
| `creek.link`            | `method` (`embeddings`\|`eddies`\|`threads`), `rebuild` | Links existing artefacts in place — any ceiling permitted. **The ceiling is written to the audit log and echoed in the result; it does not limit the pass** ([#1606](https://github.com/Geoffe-Ga/Creek-Vault/issues/1606)). A caller at `open` links the whole vault, `personal` and `intimate` fragments included. What keeps that private is the answer, which is counts only, and each fragment's own tier, which is checked before its title goes to a naming model or an off-device embedding route. Over the network only one whole-vault pass runs at a time: see [One whole-vault pass at a time](#one-whole-vault-pass-at-a-time-1606). The method list is `creek.surface_modes.LINK_METHODS`, the same declaration `creek link` reads; until [#1252](https://github.com/Geoffe-Ga/Creek-Vault/issues/1252) this tool carried a retyped copy that had lost `threads`, putting the whole thread half of #880 out of an MCP caller's reach. The response also carries `largest_cluster_fragments`, `clusters_split` and `oversized_discarded` — the cluster-health counts `creek link` has always printed to its console (`creek.cli._format_cluster_stats`), while the MCP caller was told only `link_count` and so read a `status: ok` degenerate pass as a clean one ([#1372](https://github.com/Geoffe-Ga/Creek-Vault/issues/1372)). `oversized_discarded` in particular is data loss — those fragments carry no wiki-link at all. `skipped_materialisation` counts the eddies or threads it detected whose page never reached disk (a vault missing the writer's directories, or a write that raised `OSError`); a non-zero value records the pass `partial` in the stage log behind `GET /v1/pipeline/status` ([#2125](https://github.com/Geoffe-Ga/Creek-Vault/issues/2125)). All three are plain ints on `LinkSummary`, a frozen dataclass of counts; none can ever name a fragment, so unlike the ingest advisories below they need no ceiling gate. Two structured refusals come after the vault is read and before anything is written or audited: `vault content mutation busy` when another writer holds the vault content lock past its bound (retry later), and `embedding model unavailable` when the `embeddings`, `eddies` or `threads` stage cannot load its local model or a non-local route refuses a text, or a `threads` pass has no vector at all. The latter is fixed and content-free: the engine's message — model name, cache directory, the loader's own error — stays on the server's `creek_mcp.tools.link` log record and is never returned, where it used to reach the client as FastMCP `isError` text ([#2065](https://github.com/Geoffe-Ga/Creek-Vault/issues/2065)). `temporal` was deleted ([#2159](https://github.com/Geoffe-Ga/Creek-Vault/issues/2159)): it wrote nothing. Eddy and thread pages are named by the vault's `classification` model under the model pin, each member's tier checked first; `names_pending` counts the pages no model could name, written under a placeholder tagged `needs-name`, and a non-zero count records the pass `partial` (contract 0.47). |
| `creek.report`          | `report_type` (all eleven of `creek.surface_modes.REPORT_TYPES`), `period` (`wavelength` only) | The accepted types are the CLI's, derived not retyped ([#1253](https://github.com/Geoffe-Ga/Creek-Vault/issues/1253)); this tool used to advertise six of eleven, so `unnamed`, `fingerprint`, `paradox`, `synchronicity` and `wavelength` read to a caller as though they were not report types at all. Every type is served at the caller's own ceiling: `unnamed`, `fingerprint`, `paradox` and `synchronicity` were served only at `ceiling=all`, which no remote caller may declare, until their generators took a `PrivacyTierOverride` ([#2241](https://github.com/Geoffe-Ga/Creek-Vault/issues/2241)); a managed vault now fills `10-Liminal/Paradoxes`, `10-Liminal/Synchronicities` and `10-Liminal/Unnamed/Digests` through this tool. `wavelength` takes a `period` (`weekly`\|`monthly`\|`YYYY-Www`\|`YYYY-MM`) and shares `creek.generate.wavelength.generate_phase_map` with the CLI. Ceiling is enforced on the *inputs* of every filterable generator (#968): a note enters the artifact only if its raw front matter is within `ceiling`. A fragment with no `privacy_tier` reads as `personal`, and any other page with none fails closed to `intimate` ([ADR-0021](architecture/ADR/0021-the-owner-sets-the-privacy-level.md)). Consequence for `tags`: the Tag Garden scans five directories, and the four beyond `01-Fragments` hold note types with no `privacy_tier` field at all, so **a ceiling-filtered tag garden is fragment-derived only**. `tag-history.json` entries record the `tier_ceiling` they were taken under, and growth is only ever compared between entries at the same ceiling. `unnamed`, `paradox` and `synchronicity` use the link pass's route: the shared pool on a hosted vault that has one, the local model anywhere else ([#2633](https://github.com/Geoffe-Ga/Creek-Vault/issues/2633)). This tool is not handed a writer's own key, so on a hosted vault whose vectors that key saved, all three refuse. `unnamed` embeds the week's titles before it writes, each at its note's own tier, so an intimate title is never sent to a hosted route and the digest says how many notes it left out. When the local model cannot load, or the hosted route does not answer for every title, it answers the fixed `embedding model unavailable` refusal — no digest, no history record, no audit entry, and none of the engine's model or cache detail ([#2065](https://github.com/Geoffe-Ga/Creek-Vault/issues/2065)). `paradox` and `synchronicity` are **cache-only**: they score the vectors that route saved and embed nothing, so they cannot reach that refusal. With two or more notes and no saved vector they refuse with `no embeddings cached`. A `decisions` answer also carries `withheld`, how many fragments the unconditional intimate screen refused, and, when that is not zero, `notice`, the sentence `creek report --type decisions` prints ([#1511](https://github.com/Geoffe-Ga/Creek-Vault/issues/1511), contract 0.60): counts only, and always zero below `ceiling=intimate`. An answer whose `report_paths` is empty carries `nothing_written`, the sentence `creek report` prints for that type ([#2430](https://github.com/Geoffe-Ga/Creek-Vault/issues/2430), contract 0.65). |
| `creek.skills.refresh`  | none beyond `ceiling`                                       | Voice-skill tree regen. The ceiling is converted with `to_privacy_override` and threaded into `SkillTreeGenerator` as a **hard rank cutoff** (#971): an above-ceiling fragment is **omitted** from exemplar harvesting, never summarised, because a `[Personal-tier summary: <title>]` stub written into `## Exemplar Passages` would be a fabricated voice exemplar carrying the very title it claims to protect. **Thread and eddy skills are gated too, on a derived tier** ([#1284](https://github.com/Geoffe-Ga/Creek-Vault/issues/1284)): `Thread` and `Eddy` carry no `privacy_tier` field, but their titles, descriptions and member lists are computed from their member fragments, so each is ranked at the maximum tier of every fragment whose `threads`/`eddies` wikilinks name its title — equivalently, a thread or eddy skill is written only when **every fragment naming it** clears the ceiling. The reduction runs over the *unfiltered* corpus (an eddy with one `open` and one `intimate` member is `intimate`), empty evidence reduces to `intimate` (so an orphaned thread left behind by a partial `creek link` needs `ceiling=intimate`), `skill_count` no longer moves with above-ceiling thread/eddy cardinality, and an admitted eddy's rendered "Member threads" line lists only threads that were themselves admitted. That last detail matters on the response, not just on disk: a thread's slugified title *is* its filename, so those `skill_paths` entries were the one place this tool's envelope carried content. For the four fragment-derived categories it returns only a count and fixed skill names, so their evidence is the bytes under the untiered `<vault>/creek-skills`. `unclassified` ranks with `personal` (#876), so a vault that has never been through `creek classify` yields a complete tree whose `## Exemplar Passages` sections all carry the "no qualifying exemplars" placeholder at `ceiling=open`; a broader ceiling recovers them. `intimate` needs more than a ceiling: it additionally requires the Python-API `allow_intimate` consent opt-in, which this tool never passes, so intimate exemplars are unreachable over MCP at **every** ceiling, `all` included. A refresh above `open` also appends one entry to `00-Creek-Meta/audit/privacy.jsonl` with the ids of the fragments it quoted, even when it fails part way (#2377). |
| `creek.compile`         | `fragment_ids`, `target_kind`, `target_id`, `target_title`  | Gates the *source* fragments' tier, not the compiled page's tier — a source above `ceiling` refuses the whole call (#848). Idempotent per FEAT-003; no-op re-runs do not log a duplicate. Refusal reasons, each fixed or creek-written ([#2074](https://github.com/Geoffe-Ga/Creek-Vault/issues/2074)): `source fragments exceed tier ceiling` (the only **audited** one); `vault content mutation busy` (unaudited, accepted under [#2071](https://github.com/Geoffe-Ga/Creek-Vault/issues/2071)); `LLM provider call failed for compile` for any provider failure, an Ollama `httpx` error included; `compile failed` for any other engine failure, such as an `OSError` writing the page; the engine's own not-found, target-escape and malformed-LLM-payload text, which echoes only ids the caller sent; and the router's `IntimateRoutingError` text, the documented residual `creek.draft` and `creek.author` keep too. Provider and engine text stays on the traceback of the `creek_mcp.tools.compile` operator log record, whose message names the exception type only. |
| `creek.journal`         | `content`, `external_id`, `timestamp?`, `tier`              | Stages an Adepthood entry then ledger-ingests it (#754); `external_id` is the idempotency key. `tier` is **required** on every call; an omitted `tier` is refused outright (`status: refused`), not defaulted ([#1494](https://github.com/Geoffe-Ga/Creek-Vault/issues/1494)). Two gates, in this order. (1) The *incoming* entry's tier is honored — a ceiling that would not admit it is refused, never downgraded. (2) An `external_id` that already maps to a fragment is an **update-in-place**, so the tier of the fragment it would destroy is ranked too: **you may only overwrite what you could have read** (#970). That second gate reads the fragment's *current* vault tier (not the caller's declared tier, not the staged copy's stamp) and refuses through the shared `read_gate.refuse_above_ceiling`, so the refusal names neither the fragment nor its tier. It sits **above** staging, so a refusal leaves the staged entry under `00-Creek-Meta/adepthood/journal/` untouched as well. Fail-closed rules: an `external_id` with no ledger record at all is a plain **creation** and still works at every ceiling; an `external_id` whose ledger record points at a fragment that no longer resolves ranks as `intimate` and is refused below `ceiling=intimate` — recovery is one re-send at a broader ceiling from a **local stdio** caller on a server started with `--allow-intimate` only (remote consumers cannot; see "INTIMATE is never reachable remotely" and the consequence spelled out under "Read-side posture" below), not a ledger hand-edit. The success response also carries `warnings` — the ingest run's content-free advisory channel ([#1372](https://github.com/Geoffe-Ga/Creek-Vault/issues/1372)). An advisory that crosses this boundary is content-free **by construction at the producer**: `run_ingest`'s internal `warn` closure requires every advisory it records to state a `ceiling_safe` rendering or `None`, and this tool's response is built only from `IngestRunResult.ceiling_safe_warnings` — the operator-facing `warnings`, which may name real vault fragment ids, is never echoed over MCP. `warnings` is an empty list, never omitted, when the run produced no advisory. |
| `creek.upload`          | `filename`, `content_base64`, `external_id`, `timestamp?`, `tier` | Stages one Adepthood **document**'s base64 bytes then ledger-ingests them (#1023) — the `creek.journal` shape for things that are not text. The bytes are written verbatim, **flat**, under `00-Creek-Meta/adepthood/uploads/` at `safe_stem(external_id)` plus the sanitised suffix of `filename`; only that suffix is trusted, and only to pick an ingestor via `route_to_ingestor` — there is deliberately **no** `source_type` override, because the directory-only ingestors would discover nothing from a single file and report it as a silent success. `tier` is **required** on every call; an omitted `tier` is refused outright (`status: refused`), not defaulted ([#1494](https://github.com/Geoffe-Ga/Creek-Vault/issues/1494)). Four gates, in this order. (1) The *incoming* `tier` is checked by `write_tier_allowed` **before a single byte is decoded**, so an `intimate` upload at `ceiling=open` never materialises in memory. (2) A `MAX_UPLOAD_BYTES` (10 MiB) cap — encoded length first, then decoded length — before anything is written. (3) The same **you may only overwrite what you could have read** gate `creek.journal` uses (#970), on the *current vault tier* of the fragment the `external_id` already resolves to, refused through `read_gate.refuse_above_ceiling` so the refusal names neither fragment nor tier. (4) The unsupported-format gate ([#1526](https://github.com/Geoffe-Ga/Creek-Vault/issues/1526)): an extension `route_to_ingestor` refuses — a `.json` conversation export, a `.tar`/`.gz`/`.7z` archive, a legacy binary `.doc`/`.xls`/`.ppt` — is turned away with a remedy naming `creek ingest --type <chatgpt|claude|discord|substack> --input <export-dir>`, instead of routing to `generic` and filing the whole export as one undifferentiated blob. A `.zip` is the documented exception: the archive fork (#1525) claims it *above* this gate and unpacks it, so on this surface it is expanded rather than turned away, even though `route_to_ingestor` alone would refuse it. So is a loose `.json` whose **contents** are a ChatGPT, Claude or Discord export ([#2148](https://github.com/Geoffe-Ga/Creek-Vault/issues/2148)): it is laid out the way that export's ingestor expects and takes the archive path, never staged, answering with the archive's keys; a `.json` matching no export still reaches this gate and is turned away unchanged. All four sit **above** staging, so a refusal leaves previously staged bytes untouched — and the refused export's bytes never reach the staging directory at all. Since [#2069](https://github.com/Geoffe-Ga/Creek-Vault/issues/2069) everything from gate (3) through the ingest — the #970 tier read, the extension-conflict check, the archive fork, gate (4), staging, the ingest, the discard of bytes that produced nothing, and the success audit — runs inside **one** hold of the vault content-mutation lock, the lock `creek classify` escalates tiers under, so a concurrent escalation cannot land between the #970 admission and the overwrite it admitted. When another writer holds that lock past its 10-second bound the call answers `vault content mutation busy` (retry later): **not audited**, and nothing is staged or ingested. Only a timeout *acquiring* that lock is reported that way; a timeout raised under the hold, after staging, propagates as it always did rather than claiming nothing was written. The declared tier reaches a *binary* fragment only through `run_ingest(privacy_tier=...)` — no ingestor emits `privacy_tier` and a `.docx` has no frontmatter to carry one — and that channel is escalate-only and effectively **create-branch-only**: an update preserves the on-disk frontmatter, so a re-upload at a higher tier does not rewrite the persisted one. Ingest runs against the upload's own `00-Creek-Meta/State/ingest/upload.jsonl` ledger, which is what stamps `source.origin_key` on the fragment — and that key is what puts the staged bytes inside the RTBF purge sweep (see [Cleaning and purge](./cleaning-and-purge.md)); without it the sweep would silently no-op. An identical re-send is a true no-op (the staged bytes are compared and left alone, preserving mtime, which the fragment id is derived from). `generic` remains the right ingestor for genuinely plain-text-ish content under an extension nothing else claims (`.yaml`, `.log`, an extensionless `README`) — #1526 refuses *unrecognised structured* formats, it does not retire the fallback. A file that yields no fragment anyway — an unmapped binary extension — is an honest **refusal**, never `status: ok` with `written: 0`. **Staged upload bytes are NOT redacted before ingest**: the ingest pipeline offers no redaction hook and `creek redact --apply` would corrupt a `.docx`/`.xlsx` ZIP container, so the plaintext sits under the staging dir until purged — tracked in [#1228](https://github.com/Geoffe-Ga/Creek-Vault/issues/1228). The success response also carries `warnings` — the ingest run's content-free advisory channel, sourced from `IngestRunResult.ceiling_safe_warnings` and never from the operator-facing `warnings`, which may name real vault fragment ids and is never echoed over MCP ([#1372](https://github.com/Geoffe-Ga/Creek-Vault/issues/1372)). This is the surface that most needs it: the pre-#1305 collapsed-unit advisory reports actual data loss — a fragment written before #1305, when every sheet of a multi-sheet workbook shared one id and only the first reached disk — and it fires precisely on the multi-sheet-workbook path, which is this tool's path. **A Substack export sent as loose files** ([#2123](https://github.com/Geoffe-Ga/Creek-Vault/issues/2123), contract `0.33.0`) is recognised file by file, below the archive fork: a `posts.csv` whose header carries `post_id`, `post_date` and `is_published` returns `status: "manifest"` (`source_type: "substack"`, `manifest_posts`), is never staged and writes no fragment — its rows are kept in `00-Creek-Meta/adepthood/substack-manifest.json` at the declared tier; a `<post_id>.<slug>.html` upload carrying Substack's editor markup, or listed in a stored manifest row its own tier admits, is staged and ledgered like any document but read by the Substack ingestor, landing in `01-Fragments/Writing/Substack` titled and dated from that row (else from its slug and its own `datePublished`). A post-shaped name with neither kind of evidence stays a `document`. A manifest row is joined only into a post declared at the manifest's tier or a more sensitive one. **A busy vault is waited for, never queued** ([#2325](https://github.com/Geoffe-Ga/Creek-Vault/issues/2325)). `POST /v1/uploads` answers `202 staged` with a job to poll when a classify or link pass holds the vault (contract `0.59.0`); this tool does not. It waits up to 10 seconds (`DEFAULT_LOCK_TIMEOUT_SECONDS`) for the content lock and then refuses with `vault content mutation busy`, with nothing written: send the same call again. It answers the same refusal while an earlier copy of the same `external_id`, sent over `/v1`, is still waiting to be ingested, because the older copy would otherwise land on top of the newer one. An MCP call ends with its answer, and no tool here reads a `/v1` upload job, so a staged reply would leave the agent unable to learn whether its document landed. |

### Purge tools (FEAT-012, elevated authorization required)

| Tool                            | Inputs                                              | Authorization                                              |
|---------------------------------|-----------------------------------------------------|------------------------------------------------------------|
| `creek.purge.fragment`          | `fragment_id`, `auth_token`, `dry_run?`             | `auth_token` must match `CREEK_MCP_ELEVATED_TOKEN`         |
| `creek.purge.source`            | `source_type`, `auth_token`, `dry_run?`             | `auth_token` must match `CREEK_MCP_ELEVATED_TOKEN`         |
| `creek.purge.classifications`   | `auth_token`, `dry_run?`                            | `auth_token` must match `CREEK_MCP_ELEVATED_TOKEN`         |
| `creek.purge.daterange`         | `start`, `end` (ISO dates), `auth_token`, `dry_run?`| `auth_token` must match `CREEK_MCP_ELEVATED_TOKEN`         |
| `creek.purge.vault`             | `confirm_vault_path`, `auth_token`, `dry_run?`      | BOTH the token AND `confirm_vault_path` matching the vault |

Purge tools deliberately do not accept a `privacy_tier_ceiling`
parameter: they do not return vault content, so the ceiling
invariant from FEAT-010 does not apply. Authorization is the only
gate, and refusals are themselves audited so a hostile client
cannot probe the gate silently.

When a `PurgeEngine` call raises, the tool still writes its one audit row and
answers the fixed `purge engine failed` reason
([#2084](https://github.com/Geoffe-Ga/Creek-Vault/issues/2084)); before #2084
the reason was `purge engine failed: <exception text>`, so an `OSError` served
the vault path it failed on. The exception's text now rides only the traceback
of the `creek_mcp.tools.purge` operator log record, whose message names the
tool and the exception type. An invalid `creek.purge.daterange` date still
names the value the caller sent, which is the caller's own input.

Contract `0.6.0` (#1453) added two integer counters to every
`creek.purge.*` result. `ledger_rows_removed` is the number of ingest-ledger
rows a scoped purge physically erased — rows, not files, because one source
unit accumulates an appended row per ingest and one erased fragment routinely
takes several with it. Since #2131 it also counts the rows erased from each
folder's `.id-index.jsonl` and from `Processing-Log/provenance.jsonl`, or from
the `provenance.json` array an older vault still holds.
`meta_artifacts_removed` is the number of files a
whole-vault purge destroyed under `00-Creek-Meta/`, which it now sweeps
deny-by-default; see [Cleaning and purge](./cleaning-and-purge.md) for the
exhaustive keep list. Each counter is zero for the operation the other one
describes, and neither can carry vault content. `_result_payload` forwards
every field of `PurgeResult`, so both appear on the wire automatically —
which is why the contract minor moved. `SUPPORTED_CONTRACT_MINORS` keeps
serving `0.5`, `0.4`, `0.3` and `0.2`.

Contract `0.8.0` (#1524) is the first bump that moves the **HTTP** surface by
addition rather than the MCP one: `creek.upload` — MCP-only since `0.3.0`, so
no HTTP client could seed a vault with a document — is now also published as
`POST /v1/uploads`. The tool itself is unchanged; the route delegates to it and
reimplements nothing. See [`docs/api.md`](./api.md) for the wire shape and for
how a client pinned below `0.8` is neither told about the capability nor served
it. `SUPPORTED_CONTRACT_MINORS` widens again rather than shifting, so every
minor back to `0.2` is still served.

Contract `0.12.0` (#1292) moves the MCP surface again, by one key.
`creek.redact.scan`'s `statistics` object now publishes
`files_skipped_symlink`: the number of symlinked children the scan declined
unopened because their target resolves outside the scanned root. #1087 has
counted that decline on `ScanSummary` and rendered it into `report_markdown`
since it closed the walk; it simply never reached the typed response, so a
consumer could see how many files were skipped as binary and by extension and
not how many were declined for pointing out of the subtree. **The wire key is
unconditional — it renders at zero — while the markdown row stays omitted at
zero**, which is deliberate rather than an inconsistency: a report line that
fires on every scan is noise for a human, while a typed field whose presence
varies is a second contract for a machine. The counter is a bare integer
carrying no path, filename or target name, the same count already reached the
same audience through `report_markdown`, and a refusal still carries the
canonical four keys with no `statistics` block at all. No `/v1` shape moved,
and `SUPPORTED_CONTRACT_MINORS` widens to keep `0.11` and everything below it
served.

Every tool requires a `privacy_tier_ceiling` parameter
(`open` | `personal` | `intimate` | `all`); default is `open`. Note
that `open` is the *most restrictive* setting — it restricts the
caller to open-tier (publishable) content only, not "open access".
The ladder goes `open` (publishable) → `personal` (summarised
personal allowed, and untiered content — see below) → `intimate`
(everything self-authored) → `all` (every tier). Content above the
ceiling is omitted or returned as a title-only stub — the ceiling
cannot be bypassed by the caller. `intimate` and `all` are refused unless the
vault's owner started a local server with
[`--allow-intimate`](#an-assistant-on-your-computer-cannot-read-your-intimate-notes),
and always refused over the network.

Across the whole MCP surface, an `unclassified` (untiered) fragment
ranks with `personal`, not with `open` (#876, extended to the MCP
ceiling by #961): it is content nobody has vouched for, so it needs
an explicit `personal` ceiling to be admitted. Run `creek classify`
(or `creek process`) so every fragment carries a deliberate tier and
the distinction stops mattering. Since 2026-12-23 an import files every
unmarked fragment as `personal`, so only an older fragment can still be
`unclassified` ([ADR-0021](architecture/ADR/0021-the-owner-sets-the-privacy-level.md)).

### Write-side tier-ceiling rule (FEAT-011)

A write tool that would *create* content at tier `T` requires the
caller's `privacy_tier_ceiling` to admit `T`. So `creek.save` with
`ceiling=open` and `tier=intimate` is refused with `status="refused"`
rather than silently downgraded — the body never lands in the vault
and the audit entry records the refusal without the body. The same
gate applies to `creek.ingest` because the default ingestor tier is
`personal`.

`creek.compile` (#848) gates on the opposite side: the tier that
matters is the classified tier of the *source* fragments being rolled
up, not the tier of the compiled page being created. If any requested
source fragment's tier exceeds `ceiling`, the whole call is refused
before the compile LLM is invoked or the page is written — so an
intimate fragment can never be laundered into an open-tier compiled
page. The refusal is audited but names no fragment ids and no tiers.

Since #930 that admission is decided inside the content-mutation lock,
from the same single `01-Fragments` load that is then compiled: the
engine evaluates the source-tier gate (ancestry included, #931) on the
records it walked, before it resolves ids or builds an LLM client. The
decision is therefore serialised against `creek classify` and the
`creek.classify` MCP tool, which take the same lock, and an admitted
compile parses the corpus once rather than twice. Hand edits in a text
editor are not coordinated by the lock, but they can no longer split
admission from content — a write after the load is simply not part of
that compile. Under lock contention the call returns the content-free
`vault content mutation busy` refusal instead, which is deliberately not
audited (accepted,
[#2071](https://github.com/Geoffe-Ga/Creek-Vault/issues/2071)): unaudited busy
is the convention `creek.classify`, `creek.link` and `creek.upload` already
follow, and the reason is fixed and independent of every tier, raised before
the walk, so it answers nothing about the corpus. The cost, stated rather than
assumed away: a ceiling probe sent while the vault is busy leaves no audit
row. It also never reaches admission, so it learns nothing either, and auditing
busy on compile alone would make it the one surface that does. A refused call
now leaves the zero-byte
`00-Creek-Meta/locks/content-mutations.lock` behind (it holds no vault
content).

The same rule now holds for the two other tools that gated on a tier and
acted outside the lock. `creek.classify.entry` takes its one gate-and-answer
snapshot inside it ([#2068](https://github.com/Geoffe-Ga/Creek-Vault/issues/2068)),
and `creek.upload` holds it from the #970 overwrite gate through the ingest
([#2069](https://github.com/Geoffe-Ga/Creek-Vault/issues/2069)). Both answer
`vault content mutation busy` under contention; `upload`'s is unaudited and
stages nothing, while `classify.entry`'s follows its audit-every-attempt rule.

Ingest joined the boundary in
[#2079](https://github.com/Geoffe-Ga/Creek-Vault/issues/2079): `creek ingest`,
the `creek sync` Tier-A ingest, the `creek.ingest` tool and the ingest phase of
a Drive sync each hold the lock across their whole `run_ingest` call, so
`creek classify` and `creek link` never load a `01-Fragments` snapshot an
ingest is still writing. The lock is taken at those surfaces and never inside
`run_ingest`, because `creek.upload` and `creek.journal` already call it while
holding the lock and it is not reentrant. Each waits at most 10 seconds
(`DEFAULT_LOCK_TIMEOUT_SECONDS`) before answering `vault content mutation busy`;
`creek.ingest`'s refusal comes after every gate and audits only the attempt
row. A Drive sync takes the lock *inside* its own `gdrive.lock` and only around
the ingest, never around the network download — the order is always connector
first, content second. A long ingest holds the lock for its whole run, so remote
journal, upload, classify and link calls answer `vault content mutation busy`
(503 over `/v1`) during that window.

The classify, link and compile engines take the lock through the same
`hold_content_mutation` since
[#2087](https://github.com/Geoffe-Ga/Creek-Vault/issues/2087), so losing the
acquisition race raises `ContentMutationBusyError` rather than a bare
`VaultLockTimeoutError`. `creek.classify`, `creek.link` and `creek.compile`
catch both types and answer the same fixed `vault content mutation busy`
refusal, so their responses, the durable-job `busy` failure code and the 503
over `/v1` are unchanged. Keeping the bare-timeout arm is deliberate: a lock
timeout raised *under* an engine's hold still reads busy on these three tools,
as it always has, rather than escaping as a FastMCP error.

The five `creek.purge.*` tools joined in
[#2086](https://github.com/Geoffe-Ga/Creek-Vault/issues/2086): each runs its
`PurgeEngine` call — and only that call — inside `hold_content_mutation`, so a
purge cannot delete a fragment between a `creek.classify` pass's load and its
write. Losing the acquisition race is the fixed
`vault content mutation busy` refusal and, unlike `creek.upload`'s, it **is
audited**: these tools promise an audit row for every call. Only the
acquisition timeout reads busy here — a `VaultLockTimeoutError` raised under
the hold keeps the fixed `purge engine failed` reason (#2084), because by
then the purge may already have deleted files. `PurgeEngine` itself stays lock-free, since
the `/v1` journal withdraw calls it while already holding the lock. The same
release also put the CLI-only `01-Fragments` writers inside the boundary —
`creek purge`, `creek process` stages 2-4, the `creek ingest` vault
migrations and every Discord ingest path; see
[Concurrent writers](ingestion.md#concurrent-writers).

### Read-side posture (#932)

Every registered tool's relationship to the caller's ceiling is now a
machine-checked audit record: `creek_mcp/read_gate.py`'s `TOOL_POSTURES`
names one of six postures per tool, verified against the live server
surface and, for `GATED` entries, against a real call site in the
named module. Those claims are then checked by *running* the tools —
not with one canary probe, but with **one probe set per egress
channel**, because a tool has more than one way to put content in front
of you and closing one channel says nothing about the others:

| Egress channel | What is checked | Which tools | Forced? |
|----------------|-----------------|-------------|---------|
| **JSON response** | The tool is called at `ceiling=open` against a vault holding an `intimate` fragment whose title, body and tags each carry a unique sentinel; that sentinel must appear nowhere in the serialised response. | Thirteen of the fourteen `GATED` tools. Only `creek.draft` carries a recorded exemption, and its stated reason is executed rather than trusted, exactly as its prompt-channel one is: on a fixture this small the idea miner falls back to an ontology-tuple seed, so a successful draft comes back citing no fragment and carrying no corpus text of any tier — a canary assertion over that envelope could neither fail nor pass for a reason. (`creek.author` carried the second exemption until [#1279](https://github.com/Geoffe-Ga/Creek-Vault/issues/1279); every load-bearing clause of its reason was false — the desk answers `status: ok` with cited corpus content on a bare, offline fixture — and it is probed here now.) For `creek.skills.refresh` and `creek.classify.entry` the envelope sweep is a tripwire rather than evidence, and both say so at their probe: neither response can carry a sentinel even with its gate deleted, so each carries a stronger per-tool test alongside — the bytes of the tree `skills.refresh` writes, and the admitted/refused *verdict* for `classify.entry` under one fixed ceiling. | Yes, and twice over. A newly `GATED` tool must grow a probe or record a justified exemption; it cannot inherit silence. The exemption set is *pinned*, so a tool cannot move into it unnoticed, and every exemption must name a test that runs its reason — the two holes that let `creek.author`'s false reason stand. |
| **Model prompt** | The tool is driven all the way *to* the provider with a recording client. A tool its ceiling bounds may put neither the `intimate` sentinel nor the above-ceiling **`personal`** one in any prompt it sent, nor in the response of that same call ([#1036](https://github.com/Geoffe-Ga/Creek-Vault/issues/1036)). A tool its ceiling does not bound may show the `intimate` sentinel to a local provider only, never to a cloud one. | Bounded by the ceiling: `creek.reflect`, `creek.compile`, `creek.mission`, `creek.author` and `creek.report`. `creek.draft` is exempt, and its stated reason is executed rather than trusted. Bounded by the route: `creek.classify` and `creek.link`, which read the whole corpus, and `creek.revoice`, which reads none and sends the caller's own text. `creek.classify` holds off-device prompts to the ceiling as well ([#1748](https://github.com/Geoffe-Ga/Creek-Vault/issues/1748)), and has a probe of its own for where each tier's body goes ([#1274](https://github.com/Geoffe-Ga/Creek-Vault/issues/1274)). | Yes, over every tool in `TOOL_POSTURES`. The set is *derived* by walking the calls each registered handler can make to the functions that build a provider ([#1749](https://github.com/Geoffe-Ga/Creek-Vault/issues/1749)), so a tool of any posture that starts talking to a model fails until it has a check, and the failure prints the path it takes. |
| **Disk artifacts** | The bytes the call writes into the vault carry no sentinel, and a refused call leaves the bytes it would have overwritten untouched. | `creek.report`, `creek.state.render`, `creek.journal`, `creek.upload`. | **No.** Four per-tool tests and no forcing function: nothing obliges the fifth artifact-writing tool to grow a fifth test. Tracked in [#1273](https://github.com/Geoffe-Ga/Creek-Vault/issues/1273). |

The `warnings` field #1372 added to `creek.journal` and `creek.upload` needs no JSON-response probe of its own: it carries only `IngestRunResult.ceiling_safe_warnings`, proven content-free at the producer rather than filtered at this response boundary — see the per-tool doctrine under "Write tools" above.

The prompt channel is the one you cannot check from the outside. A
response you can inspect; a prompt has already crossed to the provider
by the time the response exists, so a tool could hand you a perfectly
clean envelope having shipped an above-ceiling fragment to a cloud
endpoint on the way to building it. Note which of that row's two
sentinels does the work, too: the `personal` one. Every path in this
codebase drops `intimate`, but the privacy filter *summarises* a
personal fragment to
`[Personal-tier summary: <title>]` — so on that path an above-ceiling
**title** reaches the model by design, and it is exactly what a weaker
"no intimate content in the prompt" check would never see.

Most of what the sweep found is **write-side**: a tool *acts on* content
above the caller's ceiling (#970) rather than handing it
back. That is a shape the ceiling language elsewhere on this page does
not describe — it is written entirely in read-back terms ("omitted",
"returned as a title-only stub"), which is why those gaps survived.

`creek.report` was the third of those and is now closed (#968): the ceiling
is converted with `to_privacy_override` and threaded into all six
generators, which filter their *inputs* through
`creek.classify.privacy_filter.within_ceiling`. Keep the write-side framing
in mind when reading that fix — `report_tool` returned only `report_paths`,
so its response envelope was clean at `ceiling=open` for the whole life of
the bug and no response-level test could have caught it. The evidence was
always the bytes of the artifact the call wrote.

`creek.state.render` was the fourth, and it is the same shape (#969) — its
envelope *does* echo `content` today, but that is a response shape rather than
a guarantee, so the evidence for it is likewise the bytes under
`00-Creek-Meta/State`. `creek.state.read` is the counterpart on the read side
and the **first production adopter** of `read_gate.refuse_above_ceiling`; both
are documented above under "Read tools".

`creek.journal` was the sharpest of the write-side gaps, the last to close
(#970), and the **second adopter** of `refuse_above_ceiling` — the first that
is a *write* gate. It did not merely act on above-ceiling content: its
idempotent update-in-place *destroyed* it, replacing the body of the fragment
an `external_id` already mapped to without ever ranking that fragment's tier.
No read-back wording covered that, and its response envelope was clean either
way, which is why the gap survived a response-level sweep. The rule it now
enforces is **you may only overwrite what you could have read**, which is a
read question — hence the read primitive, and hence `tier_allowed` rather than
`write_tier_allowed` (that one still gates the incoming entry's own tier,
above it). Because remote consumers are capped at `personal` (see "INTIMATE is
never reachable remotely" below), the crisp consequence is this: **a remote
consumer token can no longer destroy an `intimate` journal fragment.** Before
the fix it could — `creek.journal` is a write tool a consumer token reaches,
and overwriting an entry required only the caller's own, lower ceiling, while
the equivalent destruction through `creek.purge.*` demands
`CREEK_MCP_ELEVATED_TOKEN`.

**Consequence to know: that same cap means a remote consumer can never touch
an `intimate` journal `external_id` again, period** — not to edit it, and not
even to re-send it unchanged. No pass makes an entry `intimate`, but once its
owner marks it so, the overwrite gate refuses every call below `ceiling=intimate`, and the gate sits above the
`record.content_hash != new_hash` comparison in `write_fragment_idempotent`,
so an unchanged idempotent re-sync is refused identically to a genuine edit.
Adepthood, the primary journal producer, is itself a remote consumer, so this
is the single operational consequence of #970 most likely to bite in
production — the earlier "recovery is one re-send" language elsewhere on this
page holds only for a **local stdio** caller on a server started with
`--allow-intimate`. #1082 tracks a possible
content-hash carve-out that would let an unchanged re-send through below
`ceiling=intimate`; that is a design decision for a later architecture pass,
not implemented here.

**Recovering an already-clobbered vault.** The fix is *preventive only*. A
body overwritten by the pre-#970 behaviour survives nowhere in the vault:
provenance records hashes and paths, not content. In order of preference:

1. **Re-send at `ceiling=intimate`/`all`, from a local stdio caller on a
   server started with `--allow-intimate`.**
   Adepthood is the system of record for the original content, but it cannot
   perform this step itself — it is a remote consumer, and remote requests
   are capped at `ceiling=personal` (see "INTIMATE is never reachable
   remotely" below), so it can never request `ceiling=intimate`/`all`. An
   operator with that local server re-sends the original entry with the
   same `external_id` at that ceiling. The body is restored, and the
   fragment's persisted `intimate` tier is kept, because an update never
   changes a tier.
2. **Vault-level backup** — Obsidian's file recovery, `git`, or Time Machine
   on the vault directory.
3. **Scope the damage** from `00-Creek-Meta/audit/mcp.jsonl`: look for
   `creek.journal` entries whose `args_summary.external_id` matches and whose
   `tier_ceiling` is below the affected fragment's tier. The refusal audit
   records only the caller's own arguments, so the trail shows attempts and
   ceilings, never which fragment was behind an id.

There is deliberately **no pre-image backup** taken before an update. It would
mint a second plaintext copy of intimate content — a new leak surface — to
guard against a write this gate now refuses.

One read-side leak was found, and it is worth stating how: the sweep
first concluded there were none, having probed the tools that walk the
corpus themselves. `creek.redact.scan` was set aside as "the caller
named the path" — true, and not sufficient. Its path confinement was to
the whole vault rather than to the FEAT-027 staging subtree, and it
returned matching *filenames*, which are slugified fragment titles — the
filename was the content — plus which PII types and line numbers each one
carried (#972). A posture whose name is accurate can still license a wrong
conclusion; that is what the machine-checked manifest is for.

The fix taught a second lesson on top of the first: narrowing *where* a
tool may look only closes the caller-visible half of a leak like this one.
`00-Creek-Meta/Inbound/` is now admitted at every ceiling and every other
vault path is ranked as intimate, because the scan reads no per-file tier
— but scoping alone would not have stopped a symlink staged under
`Inbound/` from disclosing its target's slugified title from *inside* the
admitted subtree. Closing that took a separate look at *how* paths are
rendered: every finding and the markdown summary CrawDad posts to Discord
now go through one renderer that names a path **as scanned**, never as
resolved — because `RedactionScanner.scan_batch` yields symlinked children
unresolved, and a renderer that resolved first reported such a symlink
under its target's name, out of a scan the scope fix alone would still
have admitted. See "`creek.redact.scan` is scoped, not tier-filtered" under
Read tools above for the full shape of the fix, including the one residual
it still accepts and the one #1087 has since closed.

### Elevated-authorization model (FEAT-012)

The `creek.purge.*` family is gated by a separate token from the
tier-ceiling system. The server reads `CREEK_MCP_ELEVATED_TOKEN`
from its environment at startup; callers present a matching string
via the `auth_token` parameter on each purge tool. Comparison runs
through `hmac.compare_digest` (constant-time), not `==`, so a hostile
client cannot probe the token byte-by-byte through timing.

Operational rules:

- **CrawDad does not get the token.** The Discord bot's MCP client
  (FEAT-013+) is launched without `CREEK_MCP_ELEVATED_TOKEN`, and its
  MCP requests omit `auth_token`. Every purge call from CrawDad
  therefore returns `status="refused"` — there is no Discord command
  surface that could accidentally destroy vault content. CrawDad is
  also the canonical transport-authorised, elevated-denied consumer,
  which makes it exactly the party the attempt-rate bound below
  (#914) is aimed at: its refusals spend from the same process-global
  budget as everyone else's.
- **The developer's Claude Code can be configured with the token.**
  Generate one with high entropy — this is the same recipe the startup
  check prints if the configured token is too weak:
  ```bash
  python -c "import secrets; print(secrets.token_urlsafe(32))"
  ```
  Add `"CREEK_MCP_ELEVATED_TOKEN": "<generated-token>"` to the `env`
  block of `.mcp.json` (alongside `CREEK_MCP_CONSUMER`). Treat the
  token like any other vault secret — keep it out of public dotfiles
  and shared shells.
- **The token must be at least 32 characters (#907).** A configured
  value below the floor aborts server startup on *both* transports with
  the rotation recipe on stderr (the token value itself is never
  printed), and — for embedders that bypass `main` — is denied silently
  by the gate itself. Leaving `CREEK_MCP_ELEVATED_TOKEN` unset remains
  fully supported: that is the "purge disabled" posture, not an error.
- **Breaking change for operators upgrading (#907).** This floor is
  new: a server that starts fine today with a `CREEK_MCP_ELEVATED_TOKEN`
  under 32 characters will refuse to start the next time it is launched
  — on both transports — with no grace period, warning-only mode, or
  opt-out. If you rely on `creek.purge.*`, rotate the token with the
  recipe above *before* upgrading.
- **`creek.purge.vault` requires both the token AND
  `confirm_vault_path`.** The confirmation must match the resolved
  absolute path of the target vault, mirroring the CLI's interactive
  "type the vault path to proceed" prompt. Either guard alone
  refuses the call.
- **Refusals are audited.** A refused purge attempt still appends an
  entry to `mcp.jsonl`, so a token-less probe leaves a trail. The
  `auth_token` value never enters the audit log — only the
  refusal-or-success outcome and the structured args summary.
- **Failed attempts are rate-bounded (#914).** Constant-time
  comparison stops an attacker learning the token byte-by-byte; it
  does nothing to stop them guessing it whole, at machine speed.
  After 5 consecutive denials (`MAX_FAILED_ATTEMPTS`) the gate stops
  evaluating tokens at all for 60 seconds (`LOCKOUT_SECONDS`) —
  during the window even a correct token is refused, and the
  comparison is never performed. Every denial mode counts toward the
  5, identically: unset token, empty token, a sub-32-char server
  token (the #907 floor above), a missing client token, and a wrong
  client token. Counting only mismatches would make "purge
  disabled/misconfigured" behave differently from "wrong token" and
  hand back the configuration oracle #907/#913 closed. The refusal
  itself is deliberately indistinguishable whether or not it was
  throttled — same `status`, same `tool`, same `reason`; there is no
  `throttled` flag, no `retry_after`, no `attempts_remaining` — so
  detect a lockout by the *rate* of refusals in `mcp.jsonl` (see
  above), not by any field on one. The budget is process-global, not
  per-consumer or per-tool: a per-identity budget would multiply an
  attacker's guesses by the number of identities they hold, and a
  per-tool budget would turn the five purge tools into a 25-guess
  gate. Attempts made inside the window do not extend it, so an
  individual lockout always ends 60 seconds after it was armed, and a
  single successful call resets the counter to zero. The lockout
  self-heals — the full allowance returns after 60 seconds with no
  restart, env var, or file to touch, and there is deliberately no
  way to clear a live lockout in production. Three residuals, stated
  honestly. (1) The counter lives in the process, so restarting the
  server also restores the allowance — this *bounds* the brute force
  rather than closing it, and an attacker able to cycle the process
  already has more than guessing power. (2) Five wrong tokens —
  fat-fingered, or sent by one hostile transport-authorised consumer
  such as CrawDad above — lock `creek.purge.*` process-wide for 60
  seconds. (3) **A *sustained* attacker keeps re-arming the lockout,
  and that is the honest cost of a process-global budget.** One guess
  per second for an hour yields the attacker 285 evaluated guesses
  (4.75/min, against a previously unbounded rate) but leaves the gate
  shut to *everyone* for roughly 92% of that hour: each time the
  window expires the attacker spends the fresh allowance in about
  four seconds and arms the next one. So MCP purge is not merely
  delayed for 60 seconds while an attack is running — it is largely
  unavailable for the duration. That is accepted deliberately: the
  alternative, keying the budget per consumer, multiplies the
  attacker's guess rate by the number of identities they hold, and
  rate-limiting the *secret* is the point. The operator's recovery
  path is not to wait it out but to use `creek purge` on the CLI,
  which calls `PurgeEngine` directly and never reaches this gate.
- **`status` has three values, not two (#1246, contract `0.4`).**
  `refused` means the gate said no and nothing was touched. `ok` means
  the erasure is complete. `partial` means the operation ran to the end
  and something it promised to erase is **still on disk** — read
  `voice_body_undecodable` for the fragment ids, and re-run
  `creek report --type voice` to regenerate `07-Voice/`. Treat anything
  that is not `ok` as work still owed; a client that only knows
  `ok`/`refused` will fall through its branches rather than read an
  incomplete erasure as a clean one.
- **The payload carries every `PurgeResult` field.** It is derived from
  the model rather than hand-picked, so a counter added to the engine
  reaches you without a second change here. That includes the ones a
  hand-maintained list had dropped: `embeddings_removed`,
  `provenance_scrubbed`, `intimate_stubs_removed`,
  `journal_staged_removed`, `voice_artifacts_removed` and
  `voice_body_undecodable`. Since contract 0.32 it also carries
  `praxis_pages_removed` (#2122): `04-Praxis/` pages deleted because the
  purged fragment was their only source. Since contract 0.64 it also carries
  `pair_notes_erased` (#2366): paradox and synchronicity notes erased because
  the purged fragment was one of the two they were written from. Since contract
  0.69 it also carries `report_mentions` (#2631): the state, lint and review
  reports that still name an erased note, each as its `path` and `lines`
  (`14,32,40-52`), never the words, and `reports_unread`, those it could not
  read in full. No MCP tool changes a kept report. The owner redacts a line
  with `creek purge redact-report`.

Example `.mcp.json` for a Claude Code instance configured for
destructive ops (replace the token with a freshly generated one — the
sample shown here is high-entropy from `secrets.token_urlsafe(32)` and
must not be reused):

```json
{
  "mcpServers": {
    "creek-tools": {
      "command": "creek-tools-mcp",
      "args": ["--vault", "/Users/you/Obsidian/Creek-Vault"],
      "env": {
        "CREEK_MCP_CONSUMER": "claude-code",
        "CREEK_MCP_ELEVATED_TOKEN": "REPLACE_WITH_secrets.token_urlsafe(32)"
      }
    }
  }
}
```

> Do **not** copy this `env` block into the CrawDad host config. The
> token is deliberately withheld from CrawDad so a Discord-side
> intent can never escalate into a vault deletion. If you need to
> rotate the token, rotate it on the developer's Claude Code only.

## Claude Code

Add an entry to your project's `.mcp.json` (or to user-level
`~/.claude/mcp.json`):

```json
{
  "mcpServers": {
    "creek-tools": {
      "command": "creek-tools-mcp",
      "args": ["--vault", "/Users/you/Obsidian/Creek-Vault"],
      "env": {"CREEK_MCP_CONSUMER": "claude-code"}
    }
  }
}
```

Write the vault's whole path; `~` is not expanded for every client. Without
`--vault` the server uses the config's `vault_path`, which `creek init` writes
as "the directory the server was started from", so an assistant that starts it
from anywhere else finds no vault.

`CREEK_MCP_CONSUMER` is recorded on every audit-log entry so we can
tell apart calls from Claude Code, CrawDad, or operator-driven runs.

This is the local stdio registration, for a vault on the same computer. To
connect Claude Code to a vault over the network, see
[Agents](#agents-connecting-openclaw-claude-code-or-chatgpt-to-a-vault-1961).

### An assistant on your computer cannot read your Intimate notes

An assistant sends what it reads to the company that runs its model. So a local
server is held to `personal`, the same cap a network caller has: a call at
`intimate` or `all` is refused before any note is read, and the refusal is
recorded in the audit log. `creek.handshake` offers `open` and `personal` only.
Your own `creek` commands in a terminal are not affected.

If you want a program on your computer to reach your Intimate notes, start the
server for it with `--allow-intimate`:

```json
{
  "mcpServers": {
    "creek-tools": {
      "command": "creek-tools-mcp",
      "args": ["--vault", "/Users/you/Obsidian/Creek-Vault", "--allow-intimate"],
      "env": {"CREEK_MCP_CONSUMER": "my-local-program"}
    }
  }
}
```

Anything that program reads goes wherever the program sends it. Use the flag for
a program that stays on your computer, or for one job, and take it out
afterwards. It cannot be combined with `--transport network`.

The flag is a setting in your config file, not a lock. An assistant you have
allowed to edit files or run commands on your computer could change that file,
or open the notes directly, so keep your vault out of the folders such an
assistant may use.

## Claude Desktop

On a Mac, [install Creek](getting-started.md#1-install) and make a vault, then:

1. Download
   [`creek.mcpb`](https://github.com/Geoffe-Ga/Creek-Vault/releases/latest/download/creek.mcpb)
   and open it. Claude Desktop shows what it does and asks before installing it.
2. Choose your vault's folder when it asks.
3. In a new chat, ask Claude to check its connection to Creek.

The extension holds no copy of Creek. It starts the one you installed, so
running the installer again updates both. Claude reads your open and personal
notes, and the
[Intimate notes limit](#an-assistant-on-your-computer-cannot-read-your-intimate-notes)
applies. If nothing happens, run `creek doctor --vault <your vault>`.

## Cursor / Zed, or Claude Desktop by hand

All three read the same `mcp.json` schema; the registration entry
above works verbatim. Drop it in the host's MCP config location. The same
[Intimate notes limit](#an-assistant-on-your-computer-cannot-read-your-intimate-notes)
applies. For a remote
vault, see the client-support matrix under
[Agents](#agents-connecting-openclaw-claude-code-or-chatgpt-to-a-vault-1961).

## CrawDad

CrawDad (FEAT-013+) treats this server's tool registry as its
`intents` schema (FEAT-014). The Discord bot spawns the server as a
stdio child process. Set `CREEK_MCP_CONSUMER=crawdad` in the bot's
environment so the audit trail distinguishes Discord-driven calls.

CrawDad's own requests stop at `personal`, with one exception: files dropped in
a channel you declared `intimate` or `all` are scanned and ingested at that
level. If you have such a channel, add `--allow-intimate` to
`mcp_server_command`; without it, files from that channel are refused and stay
where they were saved.

## Agents: connecting OpenClaw, Claude Code or ChatGPT to a vault (#1961)

This section is for the person whose vault it is. It covers what to paste into
an agent you already run so that it can query your vault over the network: mine
seeds, draft in your voice, reflect, and file a draft back. The sections after it
(from [Network transport](#network-transport-authenticated-epic-757--759--837)
on) are the operator's reference for the same surface; the recipes below link
into them rather than repeating them.

An agent reaches your vault in one of two ways:

- **Signed in through Adepthood (OAuth).** The agent sends you to Adepthood, you
  sign in and approve what it may do, and it receives short-lived tokens that
  only your vault accepts. Nothing is pasted except the vault's address.
- **A static token (self-hosted vaults).** You generate a secret, give it a grant
  suffix, and paste it into the agent as an `Authorization` header.

### What an agent can reach

What a credential reaches is its **grants**, enforced by the vault before a tool
runs (`creek_mcp/policy.py::TOOL_GRANTS`; the full table is under
[Network transport](#network-transport-authenticated-epic-757--759--837)). The
default for a new agent is `vault:read vault:desk`
(`creek_mcp/policy.py::DEFAULT_GRANTS`), which is also the `scope` a vault's `401`
challenge asks for:

- **It can** read and search your Open and Personal writing (`creek.handshake`,
  `creek.state.read`, `creek.wheel`, `creek.mine`, `creek.classify.entry`,
  `creek.lint`, `creek.praxis.read`), and draft, author, reflect, save and check on a draft in
  progress (`creek.draft`, `creek.author`, `creek.reflect`, `creek.save`,
  `creek.jobs.read`). A draft from `creek.draft` lands in `07-Voice/Drafts/`,
  and `creek.drafts.read` hands a saved draft or mission note back.
- **It cannot** add journal entries or uploads unless it also holds
  `vault:journal`, and cannot run the pipeline passes (`creek.ingest`,
  `creek.classify`, `creek.link`, `creek.compile`, `creek.report`,
  `creek.skills.refresh`, `creek.redact.scan`, `creek.state.render`) unless it
  also holds `vault:pipeline`. Such a call is refused before it runs and is
  recorded as refused. Both grants are yours to give: see
  [Opting an agent into journal and pipeline](#opting-an-agent-into-journal-and-pipeline-r3-5-2006).
- **Never, whatever it holds:** your Intimate writing (every remote caller is
  capped at `personal`; a request for `intimate` or `all` is refused before
  dispatch — see "INTIMATE is never reachable remotely" under Network transport),
  and the `creek.purge.*` tools, which are in no grant at all.

What a person reads on Adepthood's consent page and Settings list for each grant
is Adepthood's copy, owned there: see
[Agent grants in plain words, and the Settings list](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/creek-vault-mcp-contract.md#agent-grants-in-plain-words-and-the-settings-list-adepthood-owned)
in Adepthood's contract document. This page does not restate it.

### Opting an agent into journal and pipeline (R3-5, #2006)

The default grants are where an agent starts, not the ceiling of what you may
let it do. `vault:journal` and `vault:pipeline` are advertised by every vault
(`scopes_supported`) and offered, unchecked, on Adepthood's consent page as "Add
journal entries" and "Re-sort your vault". This is owner decision **R3-5**
(adepthood `prompts/claude-comms/2026-10-27-release-decisions.md`): keep both
advertised, and make them grantable rather than remove them.

To opt an agent in, ask for the extra grants in the client's pinned scope and
sign in again, then tick them on the consent page. Approving the same agent
again replaces its grants. With every grant, the pinned scope is:

```text
vault:read vault:desk vault:journal vault:pipeline
```

- **OpenClaw:** set `"oauth":{"scope":"vault:read vault:desk vault:journal vault:pipeline offline_access"}`
  in the [OpenClaw recipe](#openclaw-recipe), then `openclaw mcp login creek`.
- **Claude Code:** set `"oauth":{"scopes":"vault:read vault:desk vault:journal vault:pipeline"}`
  in the [Claude Code recipe](#claude-code-recipe), then `claude mcp login creek`.
- **ChatGPT and the hosted Claude apps:** neither recipe below has a scope
  setting. The hosted Claude apps ask for the scope the vault's `401`
  challenge names, which is the default pair, so this page has no tested way
  to opt them in yet.
- **A static token:** add the grants to its suffix, for example
  `openclaw=<token>@vault:read+vault:desk+vault:journal+vault:pipeline`.

Ask only for the one you want: `vault:read vault:desk vault:journal` lets an
agent file journal entries without re-sorting the vault. A granted agent's
`tools/list` then includes that profile. The cap is unchanged by any grant:
every remote caller still stops at `personal`, and a request for `intimate` or
`all` is refused before the tool runs.

What a granted agent gets from each tool, as pinned by
`tests/test_mcp_oauth_grant_profiles.py` on a managed-vault-shaped runtime:

| Tool | Grant | For a remote agent |
|---|---|---|
| `creek.journal` | `vault:journal` | Served. Files an entry at the `tier` it names, which may not exceed `personal`. |
| `creek.upload` | `vault:journal` | Served. Stages a document and ingests it. This is how a remote agent puts a source into the vault. On a busy vault it waits up to 10 seconds, then answers `vault content mutation busy` with nothing written; send it again. |
| `creek.classify` | `vault:pipeline` | Served, [one whole-vault pass at a time](#one-whole-vault-pass-at-a-time-1606). `method="llm"` (the default and only method; `rules` was deleted in [#2157](https://github.com/Geoffe-Ga/Creek-Vault/issues/2157), contract 0.48) uses the vault's model; a managed vault never reaches a cloud vendor, and the call is refused with the fixed `LLM provider unavailable for classification` when no local model is available — the detail stays in the server log ([#2073](https://github.com/Geoffe-Ga/Creek-Vault/issues/2073)), the pass that fills in a missing privacy tier still runs, and the `/v1` job fails `inference_unavailable` ([#2152](https://github.com/Geoffe-Ga/Creek-Vault/issues/2152)). No rules pass stands in for the model, and a failed model call writes no verdict ([#2156](https://github.com/Geoffe-Ga/Creek-Vault/issues/2156)). Praxis potential and the audience axis are the model's answer or unset: no keyword table marks a fragment `explicit` after the model, so `praxis_marked` counts the model's raises only (contract 0.43, [#2158](https://github.com/Geoffe-Ga/Creek-Vault/issues/2158)). The `04-Praxis` folder a page lands in is the model's `praxis.type`; an `explicit` fragment with no type gets no page and one entry in `errors` (contract 0.44, [#2186](https://github.com/Geoffe-Ga/Creek-Vault/issues/2186)). |
| `creek.link` | `vault:pipeline` | Served, [one whole-vault pass at a time](#one-whole-vault-pass-at-a-time-1606). `embeddings` (the default) uses the vault's own embedding backend; `temporal` is gone (contract 0.47, [#2159](https://github.com/Geoffe-Ga/Creek-Vault/issues/2159)), and eddy and thread pages are named by the vault's own model or counted in `names_pending`. The result carries `intimate_skipped`, the fragments an off-device embedding route refused by tier (contract 0.46, [#2154](https://github.com/Geoffe-Ga/Creek-Vault/issues/2154)); the writer's relayed key is a `/v1` route only. |
| `creek.compile` | `vault:pipeline` | Served. Its own source-tier gate refuses an id above the agent's ceiling, so an intimate fragment never reaches the summary. |
| `creek.report` | `vault:pipeline` | Served, at the agent's ceiling. `report_type="voice"` writes the profiles alone, on purpose ([#1204](https://github.com/Geoffe-Ga/Creek-Vault/issues/1204)): saving register samples removes the ones that run didn't choose, and an assistant may see fewer notes than you do, so its run could remove yours. The register samples are written by `creek report --type voice` and by the `/v1` voice-profiles job, which run both halves through one body (contract 0.45, [#2153](https://github.com/Geoffe-Ga/Creek-Vault/issues/2153)). `voice`, `lexicon` and `rhetorical-patterns` are judged by a model, the vault's `classification` routes under the model pin, and refuse with `no model available to judge the voice` (or `the voice judgment failed`) rather than guess; `voice` writes its measurements first ([#2161](https://github.com/Geoffe-Ga/Creek-Vault/issues/2161)). `decisions` and `paradox` are judged by the same routes and refuse with `no model available to judge the report` (or `the report's judgment failed`); `paradox` with no cached vectors refuses `no embeddings cached; run \`creek link --method embeddings\` first` ([#2160](https://github.com/Geoffe-Ga/Creek-Vault/issues/2160)). |
| `creek.skills.refresh` | `vault:pipeline` | Served, at the agent's ceiling. |
| `creek.redact.scan` | `vault:pipeline` | Served for `00-Creek-Meta/Inbound/`; any other vault path needs `intimate`, which a remote agent cannot ask for. |
| `creek.state.render` | `vault:pipeline` | Served, at the agent's ceiling. |
| `creek.ingest` | `vault:pipeline` | **Listed, never served.** Refused before it reads anything. |

**Why `creek.ingest` is refused.** Its `input_path` names a path inside the
vault. Over the network, its `input path not found` answer would tell an agent
which fragment filenames exist (they are slugified titles), and a successful run
would re-ingest writing the agent's ceiling never admitted. A remote agent has
no source of its own to ingest except through `creek.upload`, which already
ingests what it stages. So the tool stays in `vault:pipeline` (moving it would
change the grant table, which is the owner's call) and every call from a gated
remote agent gets the same answer, whatever path it named:
`this tool is not served to a remote agent`. The refusal is recorded in the
audit log as refused. Rule:
`creek_mcp/policy.py::served_remotely` (`REMOTE_UNSERVED_TOOLS`); posture:
`creek_mcp/read_gate.py::TOOL_POSTURES["creek.ingest"]`. A local `stdio`
caller and an ungated static consumer still run it as before.

### One whole-vault pass at a time (#1606)

`creek.classify` and `creek.link` read and rewrite the whole vault, have no
deadline over MCP, and run at any ceiling. A remote agent may start one. The
owner's rule is that only one runs at a time: while a pass is running, a second
call to either tool is refused before it reads anything, whichever agent asks:

`a whole-vault pass is already running; try again when it has finished`

The refusal is recorded in the audit log as refused. A `/v1` classify, link or
voice job running in the same process counts as the running pass. The slot is
freed when the pass ends, also when it fails; a call the client cancels keeps it
until the pass has stopped. The rule holds on the network transport only: a
local `stdio` caller is not limited, and `/v1` keeps its own limit of one job
per consumer. So an agent's running pass does not stop a new `/v1` job; the
vault's content lock keeps the two from writing at once.

Either pass reads the whole vault at any ceiling, so the answer has to be safe at
any ceiling. It is counts, a method name and fixed text: never a fragment's id,
title, path or body. `errors` in a `creek.classify` result therefore holds one
fixed sentence per file the pass could not process. Run `creek classify` on the
vault to see which files they were. Rule:
`creek_mcp/policy.py::WHOLE_VAULT_PASS_TOOLS`; slot:
`creek_mcp/httpapi/job_runtime.py::JobRuntime.only_vault_pass`; tests:
`tests/test_mcp_whole_vault_pass.py`.

### The address to paste

An agent is configured with one URL: the vault's base URL plus `/mcp`
(`creek_mcp/mcp_path.py::MCP_PATH`), with no trailing slash — `/mcp/` answers as
an unrouted path. For OAuth it must be spelled exactly as the vault's
`CREEK_MCP_RESOURCE_URL`, because that string is the token audience the vault
compares exactly.

| Vault | Address shape | Where to read it |
|---|---|---|
| Self-hosted, `creek-tools-api` | `https://<your-vault-host>:8823/mcp` (8823 is `creek_mcp.httpapi.cli.DEFAULT_API_PORT`) | Adepthood Settings, "Where your writing lives", once the vault is connected: the connection's `mcp_address` is this exact string |
| Self-hosted, `creek-tools-mcp --transport network` | `https://<your-vault-host>:<port>/mcp` (`--port` defaults to `8000`) | Whatever `--host`/`--port` and TLS front you chose. Static tokens only in practice: Adepthood issues tokens for the connected `/v1` address plus `/mcp`, and this server serves no `/v1` |
| Managed | `https://<pilot-app>.fly.dev/mcp`: one edge address shared by every managed vault, which routes your agent's token to your vault by its subject | Not shown yet: Adepthood reports no `mcp_address` for a managed vault. See [Known gaps](#known-gaps-on-2026-10-24) |

Plain `http` is accepted for the vault's address only on loopback (`127.0.0.1`,
`::1`, `localhost`), for a vault and agent on the same computer; the issuer is
always `https`. Hosted agents (claude.ai, ChatGPT) connect
from their vendor's cloud, so they need a vault — and an Adepthood — reachable
over public HTTPS.

### Signing in, from the person's side

1. Add the vault's address to the agent (the recipes below), then start its
   sign-in.
2. The agent opens Adepthood. Sign in with your Adepthood email and password.
   (An account that signs in only with Google or Apple cannot sign in on that
   page yet.)
3. Read the list of what the agent is asking for and the address it will send you
   back to, then **Approve** or **Decline**. With the default grants the list
   has two items, plus "Stay connected without asking you again" when the agent
   asked for a refresh token. Intimate entries are never included, and the page
   says so.
4. Done: the agent receives an access token for your vault alone. It lasts
   600 seconds and the agent refreshes it on its own, which is when Adepthood
   records the agent as last used.

**Check the list before you approve.** A client that is not told which grants to
ask for may ask for every grant the vault advertises (`scopes_supported` in the
vault's metadata lists all four). On 2026-10-24 both OpenClaw's
`openclaw mcp login` and Claude Code's `claude mcp login` did exactly that when
left unpinned, so the consent page also listed "Add journal entries" and
"Re-sort your vault". The page approves or declines the whole request, so pin the
grants in the client (each recipe shows how) and sign in again rather than
approving more than you meant to. Approving the same agent again replaces its
grants.

### Stopping an agent

Under Adepthood Settings, "Where your writing lives", "Agents that may read your
vault", choose **Stop** beside the agent. Adepthood revokes its refresh tokens at
once. Where the vault checks revocation (owner decision R3-2, #2005 — see
[Revocation on every call](#revocation-on-every-call-2005-r3-2)), the access
token it already holds is refused within 30 seconds: the vault asks Adepthood
whether the agent's grant still stands on every call, reusing a "still
allowed" answer for at most 30 s. A vault with no revocation check configured
verifies tokens offline only, so there the token runs out within its 600
seconds instead. Either way no vault restart is needed. To stop a
static-token agent instead, drop its token from the consumer registry (see
[Rotating a consumer's secret](#rotating-a-consumers-secret-no-downtime)): within
5 s on a mounted secret file, at the next restart for an environment variable.

### A self-hosted vault: the two settings, or a static token

For OAuth, the vault operator sets `CREEK_MCP_RESOURCE_URL` (the address above)
and `CREEK_MCP_AUTHORIZATION_SERVER` (Adepthood's issuer URL, exactly as
Adepthood's `/.well-known/oauth-authorization-server` spells `issuer`); see
[Signing in through Adepthood: OAuth on `/mcp`](#signing-in-through-adepthood-oauth-on-mcp-1963)
for the full contract. The person then connects that vault in Adepthood Settings
so Adepthood will issue tokens for it: Adepthood names only the account's own
connected vault as an audience.

Without them — or beside them — give each agent its own static consumer token,
gated with the default grants by a suffix (`@` ends the token, `+` separates
grants):

```bash
# Generate the agent's token once:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
export CREEK_MCP_CONSUMER_TOKENS="openclaw=<token>@vault:read+vault:desk;adepthood=<token>"
creek-tools-api --host 0.0.0.0 --port 8823 \
  --tls-cert /path/to/cert.pem --tls-key /path/to/key.pem
```

The agent then sends `Authorization: Bearer <token>` (the recipes show where).
The vault audits its calls under the consumer name `openclaw` and gates every one
to `vault:read vault:desk`; `adepthood=<token>` is the Adepthood app's own
credential, the one entered when the vault was connected in Settings. A token with no suffix is
*ungated* and write-capable: see "An ungated consumer token still grants remote
_write_ access" under Network transport.

### Recipes

The OpenClaw and Claude Code recipes were each run once against a real vault on
2026-10-24, with the client version named. The **OAuth** runs used a self-hosted vault (`creek-tools-api` at
`main`, OAuth settings on) and Adepthood's authorization server at `main`, both
on one computer behind a local HTTPS origin; the **static-token** runs used
`creek-tools-mcp --transport network` on `127.0.0.1`. ChatGPT and the hosted
Claude apps connect from their vendors' clouds, which a vault on one computer
cannot be reached from, so those two recipes follow the vendors' documentation
and were **not** run.

#### OpenClaw recipe

Tested with OpenClaw 2026.10.7. OpenClaw's server entries live under
`mcp.servers` in its config; `transport: "streamable-http"` must be set, because
an entry without it is treated as SSE. Set `requestTimeoutMs` above the vault's
deadline (see [Slow tools](#slow-tools-set-the-client-timeout-above-the-deadline)).

OAuth, signing in through Adepthood:

```bash
openclaw mcp set creek '{"url":"https://<your-vault-host>:8823/mcp","transport":"streamable-http","auth":"oauth","oauth":{"scope":"vault:read vault:desk offline_access"},"requestTimeoutMs":120000}'
openclaw mcp login creek      # prints the Adepthood sign-in URL and waits for the redirect
openclaw mcp probe creek      # lists the tools your grants admit
```

`oauth.scope` pins the request to the default grants; `offline_access` lets
OpenClaw refresh without a new sign-in. With `auth: "oauth"` OpenClaw ignores a
static `Authorization` header. If the browser cannot reach OpenClaw's loopback
listener, `openclaw mcp login creek --code <code>` finishes the sign-in by hand.

Static token, on a self-hosted vault:

```json
{
  "mcp": {
    "servers": {
      "creek": {
        "url": "https://<your-vault-host>:8823/mcp",
        "transport": "streamable-http",
        "requestTimeoutMs": 120000,
        "headers": { "Authorization": "Bearer ${CREEK_TOKEN}" }
      }
    }
  }
}
```

OpenClaw expands `${CREEK_TOKEN}` from its environment (or its `.env`) when it
reads the config, so the file holds only the reference; note that
`openclaw mcp show` prints the expanded value. OpenClaw renames each tool for its
model, so `creek.draft` appears as `creek__creek-draft`. What was run: the OAuth
form through `mcp login` and `mcp probe` (11 tools, the default grants'), and the
static form through `mcp probe` (11 tools). The OAuth sign-in needed one
workaround, described under [Known gaps](#known-gaps-on-2026-10-24).

#### Claude Code recipe

Tested with Claude Code 2.1.310. `claude mcp add --transport http` takes the
name, then the URL; `claude mcp add-json` takes a whole entry, which is how the
grants and a timeout are pinned.

OAuth, signing in through Adepthood:

```bash
claude mcp add-json creek '{"type":"http","url":"https://<your-vault-host>:8823/mcp","timeout":120000,"oauth":{"scopes":"vault:read vault:desk"}}'
claude mcp login creek        # or /mcp inside a session; --no-browser prints the URL instead
claude mcp list               # "creek: … (HTTP) - √ Connected"
```

Claude Code identifies itself with its own Client ID Metadata Document, which
Adepthood accepts, and listens on a `localhost` loopback port for the redirect.
`oauth.scopes` pins the request; Claude Code adds `offline_access` itself because
Adepthood advertises it. Do not add an `Authorization` header to an OAuth
entry: Claude Code sends a configured one instead, and reports a rejected one as
a failed connection rather than falling back to OAuth.

Static token, on a self-hosted vault:

```bash
claude mcp add --transport http creek https://<your-vault-host>:8823/mcp \
  --header "Authorization: Bearer $CREEK_TOKEN"
```

What was run: the OAuth form through `claude mcp login` (the consent page listed
the two default grants and "Stay connected") and `claude mcp list` (Connected);
the static form through `claude mcp list` (Connected). Add `"timeout": 120000`
to a static entry too, with `claude mcp add-json`, if it will draft.

#### ChatGPT recipe

Not run (see above); follows OpenAI's documentation as found on 2026-10-24.
ChatGPT connects to remote MCP servers over OAuth from OpenAI's cloud: it
registers itself by Dynamic Client Registration, uses PKCE and sends the
`resource` parameter, all of which Adepthood supports.

1. In ChatGPT on the web, create a custom connector for a remote MCP server. The
   path has moved during 2026 — from Settings, Connectors, Advanced, Developer
   mode, to a Plugins menu that no longer requires developer mode — so follow
   OpenAI's current help article,
   [Developer mode and MCP apps in ChatGPT](https://help.openai.com/en/articles/12584461-developer-mode-and-mcp-apps-in-chatgpt).
2. Enter the vault's address and choose OAuth.
3. Sign in to Adepthood and approve, as above. OpenAI asks the server to issue
   refresh tokens, which is what "Stay connected" grants.

**Which plans can do this is not settled here.** OpenAI's own help pages, as
quoted by search on 2026-10-24, give full MCP (read and write) to Business and
Enterprise/Edu and read/fetch only to Pro, while third-party setup guides
disagree with that and with each other about Plus and Pro. Check OpenAI's current
help page for your plan. OpenAI documents no custom-header setting for these
connectors, so a writer's own model key cannot be sent from ChatGPT.

#### Claude on claude.ai, Desktop and mobile recipe

Not run (see above); follows Anthropic's connector documentation, read on
2026-10-24. A custom connector is added by URL on Free (one connector), Pro,
Max, Team and Enterprise, and is then available in all three apps; on Team and
Enterprise an Owner adds it for the organization and each member then connects.

1. Open **Customize > Connectors** and choose **Add custom connector** (Owners:
   **Organization settings > Connectors**, **Add**, **Custom**).
2. Enter the vault's address. For the OAuth client choose **Use Claude's
   published identity** (its Client ID Metadata Document, which Adepthood
   accepts); **Register automatically** (Dynamic Client Registration) also
   works. Add it, then **Connect**.
3. Sign in to Adepthood and approve. The redirect goes to
   `https://claude.ai/api/mcp/auth_callback`.

Anthropic documents that the hosted apps request the scope a `401` challenge
names — the vault's names the default grants — and add `offline_access`; check
the consent list all the same. Request headers (`static_headers`) are a beta for
a limited set of organizations, and a header name outside the standard set needs
Anthropic's approval, so a writer's own model key cannot be sent from these apps
either.

### Slow tools: set the client timeout above the deadline

`creek.draft`, `creek.author` and `creek.revoice` answer within `CREEK_MCP_SYNC_DEADLINE_SECONDS`
(default `90`) or hand back a job handle — `{status: "accepted", job_id, state:
"running"}` — while the draft keeps composing on the vault; the agent then calls
`creek.jobs.read(job_id)` until `state` is `succeeded` or `failed`. See
[Long calls](#long-calls-progress-a-deadline-and-job-handles-1966). An agent that
sends a `progressToken` sees one stage name per step meanwhile. For this to work
the client must wait longer than the deadline:

| Client | Its timeout | Set it to |
|---|---|---|
| OpenClaw | `requestTimeoutMs` per server (its documented example is 20 000) | `120000` |
| Claude Code | per-server `timeout` in ms; otherwise each request waits at most 60 s for the first response byte | `120000` |
| Claude (hosted apps) | 240 s per tool call | nothing to set |
| ChatGPT | not documented in what was read | nothing settable; the job handle is the fallback |

A client that gives up before the deadline loses that call's answer, not the
draft: a detached `creek.draft` still saves to `07-Voice/Drafts/`. Only one long
call per consumer runs at a time, and a second is refused as `unavailable` —
which, for agents signed in through Adepthood, means one per *agent*: since
[#1976](https://github.com/Geoffe-Ga/Creek-Vault/issues/1976) each OAuth agent
is its own consumer, keyed by its `client_id` (see below).

### A writer's own model key

`creek.draft`, `creek.author`, `creek.revoice` and `creek.reflect` honour the
`X-Creek-Provider` / `X-Creek-Provider-Key` pair on a managed vault, and
`creek.handshake` reports which vendors this vault would spend a key on
(`request_key_providers`). Only a client that can set custom headers can send
them: OpenClaw (`headers`, beside `auth: "oauth"`) and Claude Code (`--header`).
See [A writer's own model key on `/mcp`](#a-writers-own-model-key-on-mcp-1967)
for the rules and the exact snippets.

### What the person sees afterwards

Adepthood Settings lists every connected agent by the name it gave itself, with
its grants in plain words, when it was last used (stamped at sign-in and at each
refresh, not on each call), and **Stop**. A content-free list of what each agent
asked the vault for is the vault's `GET /v1/agent-activity` (contract `0.22.0`,
see [`api.md`](api.md)); the Settings card that shows it is Adepthood's, and is
implemented in adepthood#3542. An OAuth agent's audit stamp is its RFC 9068
`client_id` verbatim (#1976), so the card joins it directly to the agent's grant,
including a CIMD client identified by its metadata URL. Its `sub` still names
the person for vault routing and the managed-vault subject pin. A static-token
agent is recorded under its configured consumer name.

### Client-support matrix (verified 2026-10-24)

Each row was checked against the vendor's own documentation where this session
could reach it. "Search index only" means the vendor host refused this session's
connection, so the claim rests on the vendor page as quoted by a search engine,
not on a read of the page. A row that says "not verified" found no primary source
for MCP client support; it is a statement about the evidence, not about the
product.

| Client | Version checked | Transport | Auth supported | Custom headers possible | Verified on | Source |
|---|---|---|---|---|---|---|
| OpenClaw | 2026.10.7 | streamable-http (also `sse`, stdio) | OAuth (DCR; `openclaw mcp login`), bearer header | yes (`headers`) | 2026-10-24 | `docs/cli/mcp/transports.md` in the published `openclaw@2026.10.7` package ([docs.openclaw.ai](https://docs.openclaw.ai/cli/mcp/transports)); run by hand |
| Claude Code | 2.1.310 | `http` (streamable HTTP), `sse`, stdio | OAuth (CIMD, else DCR), bearer header | yes (`--header`, `headers`) | 2026-10-24 | [code.claude.com/docs/en/mcp](https://code.claude.com/docs/en/mcp); run by hand |
| Claude (claude.ai, Desktop, mobile) | hosted, unversioned | streamable HTTP (SSE for an `/sse` URL) | OAuth (CIMD, DCR, or your own client); `static_headers` in beta | beta, limited organizations; custom names need Anthropic's approval | 2026-10-24 | [Authentication for connectors](https://claude.com/docs/connectors/building/authentication), [Add a connector that isn't in the directory](https://claude.com/docs/connectors/custom/add-unlisted) |
| ChatGPT | hosted, unversioned | remote MCP | OAuth (DCR, PKCE, `resource`), or none | none documented | 2026-10-24 | [help.openai.com 12584461](https://help.openai.com/en/articles/12584461-developer-mode-and-mcp-apps-in-chatgpt), [Apps SDK authentication](https://developers.openai.com/apps-sdk/build/auth) (search index only) |
| Cursor | not checked (docs unreachable) | stdio, SSE, streamable HTTP | OAuth, bearer header | yes (`headers`); an open forum report says extra headers are dropped on `tools/call` | 2026-10-24 | [cursor.com/docs/context/mcp](https://cursor.com/docs/context/mcp) (search index only) |
| Meta Muse | consumer app, unversioned | not verified | not verified | not verified | 2026-10-24 | Meta's help page [How Muse works with Connectors](https://www.meta.com/help/artificial-intelligence/1687253048996149/) (search index only) describes custom connectors Muse builds from a service's API and does not name MCP; third-party guides claiming an MCP route are not primary |
| OpenAI Dot | not verified | not verified | not verified | not verified | 2026-10-24 | No OpenAI page found for dots and MCP; third-party posts describe dots reusing ChatGPT's custom-connector path |
| Claude Duet | research preview (announced 2026-10-21) | not verified | not verified | not verified | 2026-10-24 | No Duet page in Anthropic's docs index ([claude.com/docs/llms.txt](https://claude.com/docs/llms.txt)); press coverage says Duet carries over a Claude account's connectors, which Anthropic has not documented |
| Instinct | no public MCP client found | none found | none found | none found | 2026-10-24 | None found: no public developer documentation; reviews report no API |
| GrokBot | not verified | not verified | not verified | not verified | 2026-10-24 | xAI documents custom remote MCP connectors for Grok ([docs.x.ai/grok/connectors](https://docs.x.ai/grok/connectors), search index only); no xAI page confirming how Grok Bot itself connects one was read |

Verified set: OpenClaw, Claude Code, Claude (hosted), ChatGPT and Cursor support
remote MCP; only OpenClaw and Claude Code were run against a vault. Meta Muse,
OpenAI Dot, Claude Duet, Instinct and GrokBot could not be confirmed as MCP
clients from a primary source on this date.

### Known gaps on 2026-10-24

- **Managed vaults provisioned before #1974 cannot take agent tokens until
  rolled.** A pilot started with `--oauth-authorization-server` now writes
  `CREEK_MCP_RESOURCE_URL` and `CREEK_MCP_AUTHORIZATION_SERVER` into every vault
  Machine it provisions
  ([#1974](https://github.com/Geoffe-Ga/Creek-Vault/issues/1974)); a vault
  provisioned earlier keeps refusing the token until the operator rolls it
  ([provisioning-control-plane.md](provisioning-control-plane.md#mcp-oauth-settings-per-activation-1974)).
  Adepthood also shows no address for a managed vault yet, so the recipes are
  verified against a self-hosted vault only.
- **OpenClaw's OAuth sign-in stops after registration.** Adepthood's
  registration response carries `"logo_uri": null` when the client sent no logo,
  and the MCP TypeScript SDK that OpenClaw 2026.10.7 ships (1.32.0) rejects a
  null there, so `openclaw mcp login` fails with no message right after
  registering. The run above succeeded with that one field dropped from the
  response in transit; it needs a fix on Adepthood's side. Claude Code is not
  affected, because it registers by metadata document rather than by
  registration.

## Network transport (authenticated, epic #757 / #759 / #837)

Local consumers (Claude Code, CrawDad) speak JSON-RPC over **stdio** — the
default, unchanged. To reach a user's per-user-VM vault from a remote
consumer — the Adepthood backend, or an agent the person connects (see
[Agents](#agents-connecting-openclaw-claude-code-or-chatgpt-to-a-vault-1961)) —
the server also serves an **authenticated streamable-http** transport:

```bash
# Generate each consumer token as a high-entropy secret, once, per consumer:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
export CREEK_MCP_CONSUMER_TOKENS="adepthood=<token>;other=<token>"
creek-tools-mcp --transport network --host 127.0.0.1 --port 8000
```

A consumer mid-rotation lists more than one currently-valid token,
comma-separated, inside its own entry — `adepthood=<current>,<incoming>` — see
"Rotating a consumer's secret" below. A single-token entry, as above, is the
steady state and parses exactly as it did before #895.

### TLS is enforced for non-loopback binds (#837)

`--host` defaults to `127.0.0.1`. A **loopback** bind — `127.0.0.0/8`,
`::1`, or the literal hostname `localhost` (case-insensitive) — may still
serve plain HTTP, for local dev; anything else is refused unless
`--tls-cert`/`--tls-key` are both supplied and point at existing files:

```bash
creek-tools-mcp --transport network --host 0.0.0.0 --port 8443 \
  --tls-cert /path/to/cert.pem --tls-key /path/to/key.pem
```

With both flags set, the server serves the Starlette app directly under
`uvicorn` with `ssl_certfile`/`ssl_keyfile` — no reverse proxy is required, and
with `access_log=False` so uvicorn's own request logger, which is on by default
and writes the client address of every request, is suppressed here exactly as it
is on `creek-tools-api` (#1125).

That applies to **this TLS path only**. The loopback path below goes through the
MCP SDK's own uvicorn bootstrap (`server.run(transport="streamable-http")`),
which this repo does not configure, so uvicorn's access log is still on by
default there. The two adapters therefore share one logging posture when TLS is
terminated here, and not when it is terminated in a reverse proxy — worth
knowing if you are relying on the absence of client addresses in the logs.
Alternatively, keep the server bound to `127.0.0.1` (or `localhost`) and
terminate TLS in a reverse proxy in front of it; either path keeps bearer
tokens off the wire in cleartext. A non-loopback bind without TLS exits
immediately with a nonzero status and an error on stderr, before any socket
opens — no partial startup. Note that only an IP literal or the exact
hostname `localhost` is recognised as loopback; any other hostname (even one
that happens to resolve to `127.0.0.1`, e.g. via `/etc/hosts`) is treated as
routable by design and requires TLS.

- **No anonymous access.** Network mode refuses to start unless
  `CREEK_MCP_CONSUMER_TOKENS` is set. It holds `consumer=token` entries,
  `;`-separated; tokens live in the **environment only** (never in code or
  config), mirroring the `CREEK_MCP_ELEVATED_TOKEN` precedent. Generate each
  token high-entropy — `secrets.token_urlsafe(32)` — so a token is never
  guessable; the constant-time comparison only matters against a strong secret.
  A configured token below 32 characters is refused at startup, the same
  floor `CREEK_MCP_ELEVATED_TOKEN` now enforces (#907) — both surfaces share
  one minimum defined once in `creek_mcp/token_policy.py`.
- **A consumer may hold more than one currently-valid token (#895).** A
  `,`-separated list inside one consumer's entry — `adepthood=<old>,<new>` —
  names an *ordered set* of tokens that all currently authenticate as that
  consumer. A single token, as in the example above, is the unrotated steady
  state and parses exactly as it did before this change. The 32-character
  floor applies to every token in the set, not just the first, because a
  rotation is exactly when a fresh secret gets typed in. Two configurations
  are refused at load time rather than silently resolved: naming the same
  consumer twice (`adepthood=a;adepthood=b` — the second entry no longer
  silently overwrites the first) and configuring the same token value more
  than once, whether inside one consumer's set or across two consumers —
  every token value must be **globally unique**, because a shared value would
  be attributed to whichever consumer the verifier happens to scan last,
  auditing the call under the wrong identity.
- **Per-consumer identity.** Each request must present its bearer token
  (`Authorization: Bearer <token>`). The token maps to a consumer name that
  is stamped on every audit-log entry — so remote calls are attributable the
  same way `CREEK_MCP_CONSUMER` attributes stdio calls. A missing or unknown
  token is rejected `401` before any tool runs; comparison is constant-time.
- **Bearer tokens carry a finite lifetime (#837).** Each verified bearer is
  issued an `AccessToken` that expires `CREEK_MCP_TOKEN_TTL_SECONDS` after
  the moment it was verified (default `3600`, i.e. one hour); an unset,
  non-integer, or non-positive TTL value falls back to the default rather
  than issuing a non-expiring token. In practice the SDK's bearer middleware
  re-verifies the `Authorization` header on every request rather than
  caching a session-scoped token, so a consumer that keeps presenting the
  same configured `CREEK_MCP_CONSUMER_TOKENS` secret is re-verified and
  granted a fresh `AccessToken`/`expires_at` on each call; the TTL bounds how
  long any *individually captured* `AccessToken` (e.g. one logged or cached
  outside the server) would remain valid. It does **not** bound the
  configured secret itself and it is not a rotation mechanism — a consumer
  that keeps presenting a value from `CREEK_MCP_CONSUMER_TOKENS` is
  re-verified indefinitely. Dropping a token from the set is what revokes it —
  within seconds when the set lives in a mounted secret file, at the next
  restart when it lives in the environment; see "Rotating a consumer's
  secret" below, and
  [ADR-0009](architecture/ADR/0009-mcp-consumer-token-rotation.md) for why
  overlapping static tokens, rather than short-lived derived credentials, is
  the shape of that runbook.
- **A consumer token reaches only the tools its grants admit (#1964).** Each
  consumer holds a *grant set* drawn from four profiles, and the server
  answers `tools/list` with only the tools that set admits — so the
  `creek.handshake` capability list is the caller's own profile too. A
  `tools/call` outside it is **refused before dispatch** with one constant
  reason, `this credential is not granted the requested tool`, which names
  neither the tool list nor the grants held, and is audited as refused
  (`"outcome": "refused"`) under the tool name only, with no argument summary.
  The decision is transport-neutral policy in
  `creek_mcp/policy.py::admitted_tool`, beside the tier cap, and the grant
  table is `creek_mcp/policy.py::TOOL_GRANTS`:

  | Grant            | Tools |
  |------------------|-------|
  | `vault:read`     | `creek.handshake`, `creek.state.read`, `creek.wheel`, `creek.mine`, `creek.classify.entry`, `creek.lint`, `creek.praxis.read` |
  | `vault:desk`     | `creek.draft`, `creek.author`, `creek.reflect`, `creek.save`, `creek.jobs.read`, `creek.drafts.read` |
  | `vault:journal`  | `creek.journal`, `creek.upload` |
  | `vault:pipeline` | `creek.classify`, `creek.link`, `creek.compile`, `creek.report`, `creek.skills.refresh`, `creek.ingest`, `creek.redact.scan`, `creek.state.render` |

  `creek.ingest` is in `vault:pipeline` and listed to a consumer holding it,
  but a gated remote consumer is refused it at dispatch with
  `this tool is not served to a remote agent`
  (`creek_mcp/policy.py::served_remotely`, #2006).
  The `creek.purge.*` tools are in **no** profile, so a gated consumer never
  reaches them whatever it holds. The default profile for a new agent is
  `vault:read vault:desk`: it can draft and reflect, but cannot journal, and
  cannot run hours of re-classify / re-link / compile passes over the corpus.

  A static consumer is gated by a **grant suffix** on its entry — `@` ends the
  token set, `+` separates the grants, and the suffix covers every token in a
  rotation window:

  ```bash
  export CREEK_MCP_CONSUMER_TOKENS="openclaw=<token>@vault:read+vault:desk;adepthood=<token>"
  ```

  An unknown grant or an empty suffix is refused at startup, naming the
  consumer and the valid grants (never the entry). The verifier stamps the
  grants onto the token's `scopes` — exactly where an OAuth access token
  carries them — and `creek_mcp/policy.py::granted_by_scopes` is the one place
  either becomes a grant set; a token carrying no grant scope holds no grants
  and is refused every tool.
- **An ungated consumer token still grants remote _write_ access.** A consumer
  configured with **no** grant suffix (`adepthood=<token>` above) is
  *ungated*: it keeps exactly the reach a consumer token had before #1964, so
  existing deployments do not break, and startup names every ungated consumer
  on stderr until it is gated. Such a token reaches every non-purge tool at or
  below the `personal` ceiling — including the **write** tools
  (`creek.journal`, `creek.ingest`, `creek.classify`, `creek.link`,
  `creek.report`, `creek.compile`, `creek.save`, `creek.skills.refresh`), not
  just reads — so treat it as a write-capable credential, and prefer a suffix.
  Purge tools stay gated separately by `CREEK_MCP_ELEVATED_TOKEN` (a
  per-consumer bearer alone cannot purge). The one *destructive* path a
  consumer token could reach without the elevated token is now closed:
  `creek.journal`'s update-in-place refuses to overwrite a fragment above the
  caller's ceiling (#970), and remote callers are capped at `personal`, so a
  remote consumer can no longer destroy an `intimate` journal fragment.
- **INTIMATE is never reachable remotely.** The cap is
  **adapter-independent policy**, in `creek_mcp/policy.py::admitted_ceiling`
  — not a property of the MCP transport wrapper. "Remote" is a fact each
  adapter asserts about its own transport (`CallerIdentity.is_remote`),
  never something policy infers from the presence of MCP-specific state.
  That distinction is the whole point of the split: before it, "remote"
  meant "this call carries an MCP access token", so an adapter that stands
  up no MCP request context at all — the Adepthood `/v1` HTTP API (see
  [`docs/decisions/2026-07-31-adepthood-http-application-api.md`](../../docs/decisions/2026-07-31-adepthood-http-application-api.md))
  — would have read as local under the old definition and left the cap
  silently unenforced. The behaviour this page describes is unchanged: a
  remote caller is capped at `personal`, a request for a
  `privacy_tier_ceiling` above it (`intimate` / `all`, or any unrecognised
  value) is **refused before dispatch**, so intimate content is never even
  read for a network consumer. The refusal is audited as refused
  (`"outcome": "refused"`) under the tool name only, with no argument summary
  and the transport-default `open` ceiling rather than the one asked for, so
  the owner sees the attempt on `GET /v1/agent-activity` (#1968). A local stdio
  call is held to the same cap, with its own refusal reason, unless the owner
  started that server with `--allow-intimate`; no setting lifts the cap over the
  network. `_BoundedFastMCP.call_tool` is still the
  MCP-side chokepoint that enforces this; it now renders a verdict
  `creek_mcp/policy.py` decides rather than deciding it itself. The `/v1`
  surface of epic #1071 is specified to reach the same verdict through the
  same module, answering `422 invalid_request` where MCP returns its own
  refusal reason — the two adapters are to agree on the boundary, not on the
  wording. No `/v1` handler is mounted yet (#1074), so today
  `_BoundedFastMCP.call_tool` is the only caller. The audited consumer
  identity moved the same way, for the same reason:
  `creek_mcp/policy.py::effective_consumer` decides whose name lands in the
  audit log from the same `CallerIdentity`, and `_effective_consumer` in
  `creek_mcp/server.py` is now MCP's thin adapter over it, unchanged in
  behaviour.

### Served at `/mcp` inside the `/v1` process (#1962)

A vault that serves `/v1` — the container image (`python -m
creek_mcp.container_runtime`), the Fly vault Machine
(`creek_mcp.fly_vault_runtime`) and `creek-tools-api` — also serves this MCP
server at **`/mcp`** on the same port and TLS listener (8823 in the image),
with no new flag, secret or health probe. An agent connects to the vault URL
plus `/mcp`:

```bash
claude mcp add --transport http creek https://<vault-host>/mcp \
  --header "Authorization: Bearer <consumer token>"
```

- **Same server, same verifier.** The tools are the ones
  `creek-tools-mcp --transport network` serves, authenticated by the *same*
  `ConsumerTokenVerifier` instance as `/v1`: a consumer token that opens `/v1`
  opens `/mcp`, and the remote tier cap applies identically. An unauthenticated
  request is `401` with a `WWW-Authenticate: Bearer` challenge.
- **No `/v1` headers.** MCP negotiates its own protocol version in
  `initialize`, so `X-Creek-Contract-Version` is neither required nor read;
  the ceiling is each tool's `privacy_tier_ceiling` argument, not
  `X-Creek-Tier-Ceiling`.
- **Logged and enveloped like `/v1`.** Every `/mcp` request writes one line on
  `creek_mcp.httpapi.access` (route `/mcp`, the verified consumer), and a fault
  is answered as the published `500 internal_error`. `/mcp` has its own
  concurrency pool and no 30 s request timeout, because a streamable-HTTP
  response is an SSE stream.
- **Exact path.** `/mcp/` and anything beneath it answer exactly as an unrouted
  `/v1` path does. On Fly the edge forwards the whole `/mcp` subtree into the
  vault realm and the replay router replays `/mcp` to the owner's Machine, where
  the replay-state guard applies as it does to `/v1`.
- **Per-agent profiles apply.** The mounted server is the grant-filtered one
  (#1964). A container's consumer-secret file takes the same grant suffix as
  `CREEK_MCP_CONSUMER_TOKENS` (`adepthood=<token>@vault:read+vault:desk`); with
  none the consumer is ungated, and every entry point that serves `/mcp` names
  it on stderr at start.
- **Stateful sessions.** One Machine serves one person, so FastMCP's default
  in-memory session table (`stateless_http=False`) is kept.
- **Bound once.** The tools are bound to the vault when the app is built. If
  the configuration cannot be read at startup, `/v1` still serves (and reports
  the vault unavailable) while `/mcp` is not mounted until a restart; the
  operator is told on `creek_mcp.httpapi.mcp`.

### A writer's own model key on `/mcp` (#1967)

`creek.draft`, `creek.author`, `creek.revoice` and `creek.reflect` honour the two
[ADR-0015](architecture/ADR/0015-request-scoped-byok-on-managed-vaults.md)
headers `/v1` already takes on its model-calling routes, on any call that
arrives over the network transport (stdio never reads them):

| Header | Value |
|---|---|
| `X-Creek-Provider` | `anthropic` or `openai` |
| `X-Creek-Provider-Key` | the writer's own key for that vendor |

On a **managed vault** a call carrying both is composed by the vault — its
grounding, voice and guard — and generated by the writer's vendor, for OPEN and
PERSONAL content only. Nothing else moves: the tier is still derived from the
sources the prompt would carry, so an intimate-derived draft is forced onto the
pinned local model or refused and is never handed to the vendor; the operator's
own cloud key stays refused; a self-connected vault parses the pair but never
spends it. `creek.handshake` reports `request_key_providers` so an agent can
tell before it sends anything — `["anthropic", "openai"]` on a managed vault,
`[]` on a self-connected one and over stdio.

Both or neither. One header alone, an unknown vendor or a value that is not
key-shaped is refused **before dispatch** with a `status: "refused"` envelope
whose `reason` is `/v1`'s fixed `invalid_request` message, "the request does
not satisfy the published schema", and is audited as refused under the tool
name with no argument summary. Neither value is echoed, logged, audited, written
into a job record or a progress message, or forwarded anywhere but the vendor
call it pays for. A composition that outlives the synchronous deadline keeps the
key in its worker for that run only; the job record, its audit entries and the
saved draft never hold it. The agent's `Authorization` credential is never
used as a provider key.

A successful answer names the route that wrote it in `inference_source` —
`request_key:<vendor>`, `pool:creek`, `pool:attested:<vendor>` or `local`, the
labels `/v1` publishes — and `creek.draft` stamps the same value into the saved
draft's frontmatter (`inference_source:`). A refusal, a deterministic Writing
Desk render and a route this vocabulary does not label carry none.
`pool:attested:<vendor>` appears only behind a passing attestation gate, never
for a vendor that is merely named in `CREEK_POOL_VENDOR` (#2040).

**Which clients can send the headers.** Only a client that lets its user set
custom request headers on a streamable-HTTP MCP server:

- **OpenClaw** (2026.3.31 or later) — the streamable-HTTP server entry's
  `headers` map, beside `auth: "oauth"`; the entry below shows the shape, and
  your OpenClaw version's own MCP docs are the authority on the surrounding
  keys:

  ```json
  {
    "creek": {
      "transport": "streamable-http",
      "url": "https://<vault>/mcp",
      "auth": "oauth",
      "headers": {
        "X-Creek-Provider": "anthropic",
        "X-Creek-Provider-Key": "<your Anthropic key>"
      }
    }
  }
  ```

- **Claude Code** — `--header`, once per header:

  ```bash
  claude mcp add --transport http creek https://<vault>/mcp \
    --header "X-Creek-Provider: anthropic" \
    --header "X-Creek-Provider-Key: $ANTHROPIC_API_KEY"
  ```

Hosted **Claude connectors** (claude.ai) and **ChatGPT developer-mode
connectors** sign in with OAuth and cannot send these two headers — ChatGPT
documents no custom headers, and Claude's request headers are a beta for a
limited set of organizations whose non-standard header names need Anthropic's
approval — so their calls carry no writer key: generation on a managed vault
runs on the shared pool or the pinned local model only, and a vault with neither
refuses it. Such a client
reads `request_key_providers` and still cannot use it; the field tells it why
its drafts are pool-or-local.

### Signing in through Adepthood: OAuth on `/mcp` (#1963)

A vault's `/mcp` is an OAuth 2.1 **resource server** when two non-secret
settings are present; Adepthood is the authorization server:

| Setting | Value |
|---|---|
| `CREEK_MCP_RESOURCE_URL` | The URL a person types into their client: the public vault URL plus `/mcp`. Must be `https` (plain `http` only on loopback), with no credentials, query or fragment. |
| `CREEK_MCP_AUTHORIZATION_SERVER` | The issuer, exactly as its RFC 8414 metadata spells it. |
| `CREEK_MCP_JWKS_URL` (optional) | Where the issuer's keys are fetched. Default: the issuer plus `/.well-known/jwks.json`. |

Both or neither: one without the other refuses startup. With neither, the
vault serves static consumer tokens exactly as before, publishes no metadata,
and its `401` names no metadata URL. What a client meets with both set:

```text
GET /.well-known/oauth-protected-resource/mcp     (and the root-level fallback)
→ 200 {"resource":"<CREEK_MCP_RESOURCE_URL>","authorization_servers":["<issuer>"],
       "scopes_supported":["vault:read","vault:desk","vault:journal","vault:pipeline"],
       "bearer_methods_supported":["header"]}

POST /mcp  (no token, or one this vault refuses)
→ 401  WWW-Authenticate: Bearer error="invalid_token",
         resource_metadata="https://<host>/.well-known/oauth-protected-resource/mcp",
         scope="vault:read vault:desk"

POST /mcp  (a token whose scope names no grant)
→ 403  WWW-Authenticate: Bearer error="insufficient_scope", resource_metadata=…, scope=…
```

An access token is accepted only when **all** of these hold
(`creek_mcp/agent_tokens.py`):

- signed `RS256` or `ES256` (never `none`, never `HS*`) by a key the issuer's
  JWKS publishes under the token's `kid`, the header `alg` equal to that key's
  own algorithm; keys are cached 300 s and refetched early for an unknown
  `kid` at most once a minute, keeping the last good set if a fetch fails
  (see "When the issuer rotates its signing key" below);
- `iss` equals the configured issuer and `aud` equals
  `CREEK_MCP_RESOURCE_URL` **exactly** — one string, not a list, so a token
  for another vault is refused;
- `exp`, `nbf` and `iat` hold within 30 s of skew, and `iss`, `sub`, `aud`,
  `exp`, `iat`, `client_id` are all present;
- RFC 9068 `client_id` is a non-blank string of 1–256 characters with no ASCII
  control character (`U+0000`–`U+001F` or `U+007F`), exactly the existing
  `agent-activity` consumer bound. It is never trimmed or truncated. A missing
  or invalid id is refused; there is no legacy fallback to `sub`. Obtain a
  fresh token from an issuer that supplies the claim (refresh or sign in again);
- on a managed vault, `sub` is the vault's own consumer identity.

The token's `client_id` becomes the consumer on the audit and access logs,
the job owner and the per-consumer job slot. Adepthood already issues this
claim (adepthood#3533), and its activity card joins it exactly to
`agent_grant.client_id`. The verified `sub` stays separate: it alone selects
the person's vault at the shared edge and satisfies the managed subject pin.
Historical audit rows keep their original subject-only stamp; no agent is guessed
for an older entry, and the existing `0.22.0` consumer pattern and bound do not move.

#### Revocation on every call (#2005, R3-2)

Owner decision R3-2: the vault checks agent revocation on every call. After a
token passes every rule above, and before any tool is listed or dispatched (or,
at the managed edge, before any replay is prepared), the verifier asks
Adepthood whether the agent's grant still covers it:

```text
POST <adepthood>/internal/vault-provisioning/agent-token-status
Authorization: Bearer <the mounted handoff bearer>
{"sub": "<token sub>", "client_id": "<token client_id>", "iat": <token iat>}
→ 200 {"active": true | false}
```

Only the token's verified claims are sent, never the token. The bearer is the
Creek control plane's mounted handoff bearer, the same one its alerts use; no
user secret is in the request.

| Answer | What the vault does |
|---|---|
| `{"active": true}` | Serves the call, and reuses the answer for `REVOCATION_CACHE_SECONDS` = **30 s** — the longest a revocation can take to land. |
| `{"active": false}` | Refuses with the same `401` as an invalid token, and keeps that answer until the token expires. |
| `401`, `400`, `429`, `5xx`, a redirect, a timeout, a malformed body | Refuses (**fail closed**) unless a fresh `active` answer is cached. Never cached itself, so the next call asks again. |

Answers are cached per `(sub, client_id, iat)`, at most 4096 at once; a
session's simultaneous first requests share one lookup. A token whose `iat` is
not a whole number of seconds is refused without asking. A refusal is logged as
`agent token refused: revoked` or `agent token refused: revocation unavailable`
— never the token, `sub`, `client_id` or URL.

The check is **off by default**. A vault Machine turns it on with both of:

| Setting | Value |
|---|---|
| `CREEK_MCP_AGENT_TOKEN_STATUS_URL` | Adepthood's origin plus `/internal/vault-provisioning/agent-token-status`, `https` only. |
| `CREEK_MCP_AGENT_TOKEN_STATUS_BEARER_FILE` | An owner-only file holding the handoff bearer. |

The edge router takes the same pair as `--oauth-agent-token-status-url` and
`--oauth-agent-token-status-bearer-file`. One without the other, or either
without the OAuth settings, refuses startup. An OAuth vault or edge without
them verifies offline as before and logs at startup that revocation is not
enforced. Static consumer tokens are never checked: they are revoked by
dropping them from the registry.
The `scope` claim still supplies the grants, read exactly as a static
token's grant suffix is. `creek:ungated` in a token is ignored. The remote tier
cap applies unchanged, so a JWT caller asking for `intimate` is refused with
the same reason any remote caller gets. Static consumer tokens keep working on
the same endpoint; `/v1` accepts static tokens only. The token is never
forwarded: no provider, pool or Drive request carries it, and no log line
names a token or a `kid`.

The standalone `creek-tools-mcp --transport network` server reads the same
settings, and with an issuer configured needs no `CREEK_MCP_CONSUMER_TOKENS`.
On the managed-vault Fly edge the replay router answers the metadata itself,
challenges a refused `/mcp` call toward it, and — given
`--oauth-authorization-server` (`CREEK_PILOT_OAUTH_AUTHORIZATION_SERVER`) —
routes an agent's token on `/mcp` by its verified `sub` to that person's vault.

**Managed vaults (#1974).** The same issuer setting makes the provisioning
worker write both settings into every vault Machine it provisions, from the
activation's own encrypted record. `CREEK_MCP_RESOURCE_URL` is the vault URL
handed to Adepthood with `/v1` replaced by `/mcp` — exactly the derivation
Adepthood applies to that URL, so the audience it mints is the resource the
vault verifies (`creek_mcp/provisioning/models.py::mcp_resource_url`). On the
pilot every vault shares `https://<pilot>.fly.dev/mcp`, so each vault keeps
pinning `sub` to its own consumer identity, and per-agent identity rides the
token's `client_id` claim. The Machine is verified against its record exactly:
with settings, only the environment that carries both values routes; without
(any vault provisioned before #1974), only the legacy environment does. A
vault provisioned earlier is moved across by
`--roll-mcp-oauth REQUESTER CONSUMER` once its Machine is stopped; see
[provisioning-control-plane.md](provisioning-control-plane.md#mcp-oauth-settings-per-activation-1974).

### Allocation-specific agent discovery

Contract `0.24` adds `agent_mcp` to authenticated `GET /v1/capabilities`. It is
either the configured `{resource, authorization_server}` of this allocation's
mounted, publicly routed OAuth MCP endpoint, or `null` when agents cannot use
one. Managed private TLS remains unavailable even with OAuth environment
settings because its outer router proxies only `/v1`. Fly replay can advertise
the actual public resource once this allocation has OAuth configured.

This signal differs from the shared edge's RFC 9728 document: that document is
answered before routing authentication and cannot attest to an allocation's
configuration. Legacy allocations report null until rolled; a fresh handshake
then sees their new setup without storing readiness in the application.

Earlier declared minors omit the extension entirely. Unversioned discovery can
read it while subsequent content calls keep their existing supported minor.
Addresses and issuers are clean, bounded HTTPS identifiers, never credentials
or corpus content, and consumers must match them to their own expected resource
and issuer before showing an agent address (adepthood#3545).

### Rotating a consumer's secret (no downtime)

Rotation widens a consumer's token set so the old and new secrets both work,
lets the consumer redeploy onto the new one, then narrows the set back to
one. **The window is not closed until the narrowed set is in force** — until
then the retired secret still authenticates as that consumer, exactly like
the new one.

Where the set lives decides how an edit takes effect (#1965):

| Registry | Served by | An edit takes effect |
|---|---|---|
| Mounted secret file (`CREEK_CONTAINER_CONSUMER_TOKENS_FILE`) | the container image, the Fly vault Machine | within 5 s, on the next request — **no restart** |
| `CREEK_MCP_CONSUMER_TOKENS` | `creek-tools-mcp`, `creek-tools-api` | at the next restart of every process that reads it — an environment is read once |

1. Generate a fresh token for the consumer being rotated:
   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
2. Add it alongside the consumer's current token, comma-separated, current
   value first, keeping any grant suffix:
   ```bash
   # mounted secret file (one consumer per file on a container):
   printf 'adepthood=<current>,<new>@vault:read+vault:desk\n' > ./run-secrets/creek_consumer_tokens
   # or the environment:
   export CREEK_MCP_CONSUMER_TOKENS="adepthood=<current>,<new>;other=<token>"
   ```
3. Let it take effect. A **file** needs nothing more: within 5 s the vault
   prints `creek: consumer credentials: reloaded from the secret file` on
   stderr, followed by the rotation notice. The **environment** needs a restart
   of **every** process that reads it — `creek-tools-mcp`, `creek-tools-api`,
   or both, if the host runs the two adapters side by side; a process that was
   not restarted is still serving the pre-edit set. Either way the rotation
   notice names `adepthood` and its token count; it is the reminder that a
   window is open, not a one-time line to dismiss. From here on, both
   `<current>` and `<new>` authenticate as `adepthood`.
4. Redeploy the consumer onto `<new>` and confirm *at the consumer* that it
   is presenting the new token. (The audit log at
   `<vault>/00-Creek-Meta/audit/mcp.jsonl` attributes every call to
   `adepthood` regardless of which token authenticated it, so it cannot tell
   you which one is in use — check the consumer's own configuration.)
5. Remove `<current>`, leaving only `<new>`:
   ```bash
   printf 'adepthood=<new>@vault:read+vault:desk\n' > ./run-secrets/creek_consumer_tokens
   # or
   export CREEK_MCP_CONSUMER_TOKENS="adepthood=<new>;other=<token>"
   ```
6. Let it take effect, as in step 3: within 5 s for a file — `<current>` is
   `401` on its next call — or by restarting every process from step 3 for the
   environment. **This step is not optional.** Until it is in force,
   `<current>` still authenticates as `adepthood`, and the rotation notice keeps
   firing at every reload and every start as a reminder. Narrowing the set is
   the only thing that actually revokes the retired secret.

Skipping step 5 does not fail loudly; it leaves a permanently widened
credential set that keeps working indefinitely. The rotation notice is the
only pressure against that, so treat it as an open task, not a status line.
Revoking a leaked token outright is step 5 alone: drop it and, on a file, it
stops working within 5 s. See
[ADR-0009](architecture/ADR/0009-mcp-consumer-token-rotation.md) for why
this overlapping-token runbook, rather than short-lived derived credentials,
is the shape of static-token rotation.

#### How a secret file is followed (#1965)

The verifier the container entry points serve is the one instance `/v1` and
`/mcp` both hold (`creek_mcp/credential_reload.py`), so a reload reaches both
surfaces at once.

- **Polled, not watched.** A request arriving 5 s or more after the last look
  re-reads the file — never more often — and compares the SHA-256 of its
  bytes with the bytes the set in force came from, so a same-size rewrite that
  keeps the mtime is still seen and a `touch` is not a reload. Polling rather
  than inotify is deliberate: it works the same on a Fly secret mount, a
  Docker bind mount and a Kubernetes projected volume.
- **Parsed exactly as at boot.** A file the boot path would refuse — a token
  below 32 characters, a consumer named twice, a token value used twice, an
  unreadable grant suffix — is **refused**: one line on stderr
  (`creek: consumer credentials: reload refused: <reason>; the previous
  credential set stays in force`) and the previous set keeps serving, so a
  typo never locks the consumer out and nothing is ever served half-parsed.
  The reason names consumers and lengths, never a token, and no line names the
  file's path or a byte of it. The same refusal is not repeated while the file
  stays unchanged.
- **Grants follow the file too.** Adding, changing or removing a grant suffix
  is a reload like any other; the reloaded consumer carries exactly the grants
  the boot parse would have given it.
- **One identity for the life of a container.** A container's file names one
  consumer, and a reload may rotate that consumer's tokens and grants but not
  replace it: the per-consumer concurrency buckets, the journal's single-owner
  rule and a managed vault's JWT subject pin were all built from it at start.
  A file naming a different identity, or a second one, is refused like any
  invalid edit; serving another identity takes a restart.
- **Unreadable is not empty.** A file that cannot be read for a moment (a
  secret manager mid-swap) keeps the previous set, noted once.
- **Never in the environment.** The reload reads the file directly; no token
  is copied into the process environment or a command line, as at boot.
- **Mount the directory, not the file.** An editor or secret manager that
  writes a new file and renames it over the old one replaces the inode; a
  bind mount of the single file keeps showing the old one. Mount the secret
  directory, as the [container guide](container-runtime.md) does.

#### When the issuer rotates its signing key

An OAuth-serving vault's key cache (`creek_mcp/agent_tokens.py::JwksCache`)
needs no restart either. A token signed by a key the issuer has just published
names an unknown `kid`, which refetches the key set early — at most once a
minute — so the new key is accepted within a minute of its first use. A key
the issuer removes keeps verifying until the next **successful** refresh (the
300 s TTL, or an unknown-`kid` refetch), then is refused. A failed fetch keeps
the last good set, so an issuer outage refuses nothing it already signed; the
outage is logged once on `creek_mcp.agent_tokens` when it begins and once when
it ends, never naming the issuer URL or a `kid`.

The transport is a thin wrapper around the MCP SDK's `TokenVerifier` /
streamable-http app; the tool registry, tier-ceiling rules, and hash-chained
audit are identical to the stdio path.

## Audit log

Every tool invocation appends one entry to
`<vault>/00-Creek-Meta/audit/mcp.jsonl`:

```json
{
  "tool": "creek.mine",
  "args_summary": {"phase": "rising", "limit": 10},
  "tier_ceiling": "open",
  "consumer": "claude-code",
  "timestamp": "2026-05-11T12:34:56+00:00",
  "prev_hash": "..."
}
```

`args_summary` captures the MCP-supplied arguments to the tool (the
ceiling is already a top-level field, so it's not duplicated here).
The vault path is *not* recorded — it's resolved internally from
`load_config()` and never enters the audit trail. Compact summary
rules: long strings become `{"len": N}`, lists become `{"count": N}`,
dicts become `{"keys": [...]}`. A draft request for an
`intimate`-tier fragment never leaks the body into the audit
trail. Hash chaining is provided by `creek.audit.AuditLog`; FEAT-012
adds the per-entry `entry_hash` and a verifier on top — see below.

**The one exception is a handshake against a vault that does not exist**
(#1108). The log lives under `00-Creek-Meta/`, which is also the marker
`creek.handshake` reads to decide `available` — so writing the entry would
create the directory whose absence the entry records, and the *next* handshake
would then report `available: true` for a vault nobody initialised. Rather than
scaffold a vault in order to file the paperwork about its not existing, that one
call is recorded to the server's process log instead, naming the tool, the path
probed, the consumer and the ceiling. Every call against a real vault — every
tool, `creek.handshake` included — is audited exactly as described above.

#### A raised ceiling is also in `privacy.jsonl` (#2377, #2616)

A call above `open` to `creek.skills.refresh`, `creek.mine`, `creek.draft`,
`creek.report`, `creek.state.render`, `creek.mission` or `creek.author` adds
one more entry, to `<vault>/00-Creek-Meta/audit/privacy.jsonl`, where the same
commands with `--include-tier` leave theirs. It names the tool (a report adds
its type, as in `creek.report.voice`), the consumer, the ceiling and the ids of
the notes the run used, never their words. `creek.report` and
`creek.state.render` survey the whole vault, so their list is empty.

The entry is written when the run ends, also when it fails part way or carries
on as a job. A call refused before it reads a note, for a config that cannot
load or an unknown report type, adds none. Neither does a call at `open`.

#### Tamper-evidence (FEAT-012)

Every entry carries two integrity fields:

- `prev_hash` — SHA-256 of the previous line's bytes (chain link).
  Removing or reordering an entry invalidates the chain at the next
  line.
- `entry_hash` — SHA-256 of the entry's payload (excluding
  `entry_hash` and `prev_hash`). Mutating any other field — `tool`,
  `consumer`, `tier_ceiling`, the args summary — invalidates this
  hash on its own, even if the line position survives.

`creek_mcp.audit.verify_mcp_audit_chain(vault_path)` walks both
invariants and raises `MCPAuditChainBrokenError` on the first
mismatch. The walk is cheap (one read pass, one hash per line) and
is safe to call from any operator script. Writes hold an exclusive
`flock` on the log so two processes appending in parallel cannot
interleave half-written lines; concurrent-write safety is exercised
by `tests/test_mcp_audit.py::test_concurrent_process_appends_do_not_corrupt_log`.

#### Write-tool audit fields (FEAT-011)

Write-tool entries add three optional fields on top of the read-tool
schema:

```json
{
  "tool": "creek.save",
  "args_summary": {"target": "thread", "tier": "open", "body": {"len": 4096}},
  "tier_ceiling": "open",
  "consumer": "crawdad",
  "timestamp": "2026-05-12T12:34:56+00:00",
  "created_path": "02-Threads/Active/2026-05-12-saved-thread.md",
  "created_tier": "open",
  "affected_fragment_ids": ["frag-a", "frag-b"]
}
```

`created_path` is the relative path of the produced file (or the
container directory for batch tools like `creek.skills.refresh`);
`created_tier` is the tier the content was written at;
`affected_fragment_ids` is an ID list — never fragment bodies. Tools
that update artefacts **in place** (`creek.classify`, `creek.link`) do
not produce new files, so they omit `created_path` and `created_tier`
from their audit entry.

Journal upsert/withdrawal, document upload (#2069), classification (and the
per-entry classification read, #2068), linking, compilation, ingest (#2079),
purge (#2086), and the write step of manual review share one cross-process
vault-content mutation boundary. This closes stale load-to-write races: a pipeline pass cannot load a
journal fragment, let withdrawal report success, and then recreate the removed
fragment or a derived page. A pass that cannot take the boundary within the
bounded lock wait returns the ordinary structured refusal and is safe to retry.
Inside the engines that wait is `hold_content_mutation`, whose acquisition
timeout is `ContentMutationBusyError` (#2087); manual review keeps its raw
acquisition, so a busy save is recorded on the review's error list instead of
ending the session.

For tools that accept a `body` argument (`creek.save`), the audit entry
records `body_len` rather than `body` — on both the success and the
refusal path — so a fragment body never lands in `mcp.jsonl` verbatim,
regardless of length.

`creek.compile` skips the audit append on no-op re-runs (idempotent
per FEAT-003) — the engine still runs (the LLM call is not yet
skipped), but the audit log does not grow when a re-compile produces
an identical target page.

## Troubleshooting

- **Server appears to hang:** correct. It speaks JSON-RPC over stdio.
  Use `python -m creek_mcp.server` for the same effect.
- **`creek.handshake` answers `available: false`:** the server started but did
  not find your vault. Add `--vault` with the vault's whole path.
- **The assistant cannot find `creek-tools-mcp`:** apps opened from the Dock do
  not read your shell's settings. Use the whole path as `command`, which
  `which creek-tools-mcp` prints.
- **`No module named "mcp"`:** install with `pip install -e .` — FEAT-010
  added the `mcp` SDK to `pyproject.toml`.
- **`creek.draft` returns "LLM provider unavailable":** the server
  loads the LLM lazily so only `draft` requires it. Configure
  `ANTHROPIC_API_KEY` or a running Ollama instance.
- **A tool answers `<surface> unavailable: <TypeName>`:** the served
  vault's config does not load — a `CREEK_CONFIG` naming a missing file
  (`FileNotFoundError`), a key the schema forbids (`ValidationError`), or a
  document YAML cannot parse (`ParserError`, `ScannerError`). The reasons are
  `classification unavailable:` (`creek.classify`), `linking unavailable:`
  (`creek.link`), `redaction scan unavailable:` (`creek.redact.scan`),
  `report unavailable:` (`creek.report` types `voice`, `lexicon`,
  `rhetorical-patterns`, `decisions`, `unnamed`, `fingerprint`, `paradox`
  and `synchronicity`; the other three read no config), `draft unavailable:`
  (`creek.draft`) and `lint unavailable:` (`creek.lint`, only when the
  `paradox` check runs — named, or in the default set once `since` is given;
  it reads `00-Creek-Meta/creek_config.yaml` and ignores `CREEK_CONFIG`),
  each followed by the exception's type name. The response never carries
  the path, the YAML snippet or the offending key, and the server logs one
  WARNING on `creek_mcp.config_refusal` naming the tool and the type only —
  fix the config and retry. `creek.reflect` answers `reflection unavailable:`
  the same way (#2091), logging on `creek_mcp.tools.reflect`. Before
  [#2096](https://github.com/Geoffe-Ga/Creek-Vault/issues/2096) each served
  the exception's text, path included, as FastMCP `isError` text.
- **A tool call answers `isError` with only `<tool> failed (<TypeName>)`:**
  the tool raised an exception it does not translate into a refusal. Every
  Creek tool's unexpected exception reaches the client as its tool name and
  exception type only — never the message, `args` or traceback, which can
  quote a fragment's title or body — on every transport, managed or
  self-hosted, with no opt-out
  ([#2255](https://github.com/Geoffe-Ga/Creek-Vault/issues/2255),
  `creek_mcp/tool_errors.py`). Read the server's own log for the detail.
  Deliberate refusals keep their fixed `reason`; an unregistered name is
  still answered `Unknown tool: <name>`.
- **`--transport network` exits with "refusing to serve on non-loopback
  host ... without TLS":** bind `127.0.0.1`/`localhost` for local dev, or
  pass `--tls-cert`/`--tls-key` (both, pointing at existing files) for a
  routable bind.
- **Fewer mine seeds than expected:** the ceiling is filtering intimate
  fragments by design. `intimate` and `all` need a local server started with
  `--allow-intimate`; use them only when the caller is authorised.
- **"this server may not be asked for a ceiling above 'personal'":** the caller
  asked for your Intimate notes. See
  [An assistant on your computer cannot read your Intimate notes](#an-assistant-on-your-computer-cannot-read-your-intimate-notes).
