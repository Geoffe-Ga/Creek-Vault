# Generation

The `generate` family of commands turns a classified, linked vault into the artefacts you actually publish or use:

- **Reports** — wavelength snapshots, decision contexts, paradox preservation, compost tracking, the Unnamed Digest.
- **Voice Skill Tree** — one `SKILL.md` per frequency / phase / mode / register / thread / eddy, plus two meta skills.
- **Idea mining** — four discovery strategies that surface essay seeds.
- **Drafting** — turns a mined idea into an essay using the activated skill stack.

## Reports

`creek report --type <kind>` renders one of several report types. Each is implemented under `creek/generate/`:

| `--type`              | Output location                            | Source module |
|-----------------------|--------------------------------------------|---------------|
| `tags`                | `00-Creek-Meta/Tag-Garden.md`              | `creek.generate.tags` |
| `unnamed`             | `10-Liminal/Unnamed/Digests/`              | `creek.generate.unnamed` |
| `voice`               | `07-Voice/<register>-profile.md` (profiles) + `07-Voice/Register-Samples/<register>/` (samples) | `creek.generate.voice` — see below |
| `fingerprint`         | `00-Creek-Meta/voice-fingerprint.json`     | `creek.generate.ai_style.fingerprint` |
| `decisions`           | `08-Decisions/Active/`                     | `creek.generate.decisions` — see [`decisions.md`](decisions.md) |
| `lexicon`             | `07-Voice/Lexicon/`                        | `creek.generate.lexicon` |
| `rhetorical-patterns` | `07-Voice/Rhetorical-Patterns/`            | `creek.generate.voice` |
| `mode-profiles`       | `05-Wavelength/Mode-Profiles/<mode>.md`    | `creek.generate.wavelength` |
| `paradox`             | `10-Liminal/Paradoxes/`                    | `creek.generate.paradox` |
| `synchronicity`       | `10-Liminal/Synchronicities/`              | `creek.generate.synchronicity` |
| `wavelength`          | `05-Wavelength/Phase-Maps/`                | `creek.generate.wavelength` |

Compost notes are not a report: `creek compost scan` writes them to `10-Liminal/Compost/`.

Periods are `--period weekly` or `--period monthly`. Wavelength reports contain phase-distribution histograms, dosage trends per frequency, and detected phase transitions.

```bash
# Weekly wavelength snapshot.
creek report --type wavelength --period weekly --vault ~/Obsidian/Creek-Vault

# Monthly Unnamed Digest of unclassified fragments.
creek report --type unnamed --period monthly --vault ~/Obsidian/Creek-Vault

# Surprising cross-source resonances.
creek report --type synchronicity --vault ~/Obsidian/Creek-Vault
```

The `synchronicity`, `paradox`, `unnamed`, and `tags` report types and `creek compost scan` collectively make up the **emergence infrastructure** described in Ontology §10. The exact criteria that decide whether content is surfaced (similarity thresholds, time-gap floors, project-name filters) live in [`emergence.md`](emergence.md).

### Voice register samples (#879)

`creek report --type voice` writes **two** artefacts (`creek.generate.voice`): the rendered profiles at `07-Voice/<register>-profile.md` (as before), and — new in #879 — ranked exemplar copies at `07-Voice/Register-Samples/<register>/<fragment-id>.md`, plus one `_Summary.md` per register. Before #879, `VoiceExemplarCollector.save_exemplars` had no production caller, so this folder was never populated.

**The judgments are a model's (#2161).** Which passages a register keeps, a profile's metaphor families and rhetorical moves, the lexicon's coinages, metaphors and borrowed terms, and the rhetorical-patterns notes all come from the vault's `classification` model route (`creek/generate/voice_judge.py`); each passage's own tier is asked of the router before a prompt is built, and every quotation the model returns is checked verbatim against its passage. The measurements — sentence and paragraph shape, transitions, punctuation, recurring phrases, citation density — stay deterministic. With no model reachable, `creek report --type voice` still writes each profile's measurements (frontmatter `judged: false`, tag `needs-judgment`), chooses no new sample (it still prunes copies whose fragment left or was re-tiered), and exits 1 saying so; `--type lexicon` and `--type rhetorical-patterns` write nothing and exit 1.

```bash
creek report --type voice --vault ~/Obsidian/Creek-Vault
```

```
Voice profiles generated (1): analytical-profile
Register samples written (1): analytical
```

- **Samples are byte-for-byte copies** of the source fragment file (`shutil.copy2`), not excerpts — up to `DEFAULT_MAX_PER_REGISTER` (20) per register. (If the source file disappears mid-run — a concurrent `creek purge`, say — the collector falls back to serialising the fragment from memory, which yields a valid note with an empty body.)
- **The folder is generated; treat it as read-only.** A `<fragment-id>.md` under `Register-Samples/` is overwritten (or deleted) on the next run. Edit the source fragment in `01-Fragments/`, never the copy.
- **Stale copies are pruned automatically.** A fragment that drops out of the top 20, is re-tiered above the run's ceiling, or is deleted from the vault has its copy removed on the next run; the CLI reports `Stale register samples pruned (N)`. Each register's `_Summary.md` carries an `exemplar_digests` manifest of exactly what this tool wrote, and only a file matching that manifest is ever deleted — an operator's own notes in the folder, including a fragment they hand-curated into it, are left untouched.
- **A narrower `--include-tier` prunes what a wider run wrote.** This is the only way to retract above-ceiling copies after a broad run, but it also means the folder always reflects the *last* ceiling a run used, not the union of every ceiling ever run. Each `_Summary.md` records `tier_ceiling` so you can tell which corpus you're looking at. `--include-tier` on this report type follows the [same convention as every other generation flow](#local-first-ergonomics): omitting it is unfiltered, and supplying it narrows.
- **A retraction does not survive the next `creek fill`.** `creek fill` has no `--include-tier` of its own and runs `report/voice` unfiltered, so a narrowed run's retraction lasts only until the next fill, which re-copies every above-ceiling body it removed. `creek report --type voice --include-tier <tier>` is a way to *inspect* a narrower corpus, **not** a durable redaction. To remove content permanently, act on the source fragment — `creek purge` or a tier change in `01-Fragments/` — so the next unfiltered run has nothing to copy.
- **`_Summary.md` is machine state as well as a note.** Its `exemplar_digests` frontmatter key is the prune's authorship record, so it renders as up to 20 64-character hex strings in Obsidian's properties panel. That noise is a deliberate trade: keeping the record *in the note* is what lets it survive `creek purge`'s rewrite of every `.md` in the vault, which is what keeps a purged fragment's copy deletable. Don't hand-edit it — a corrupted manifest disarms the prune (fail-safe: it declines to delete rather than guessing).
- **"Same set" idempotence, not byte-identical files.** A re-run over an unchanged corpus produces the same *set* of files, but `_Summary.md` restamps `generated_at` every time, so it is rewritten even when nothing changed. Exemplar copies themselves are only rewritten from their source.
- **Intimate-tier fragments are never copied**, at any ceiling. The voice proxy's `allow_intimate` consent gate is separate from the tier ceiling and is not exposed on the CLI.
- **Existing vaults need no migration.** Collection reads only frontmatter `creek classify` already writes, so the next `creek report --type voice` or `creek fill` run populates the folder from what's already there.
- **`creek fill` now runs this report** (`report/voice`, after `report/mode-profiles` and before `report/fingerprint` and `report/wavelength` in its step sequence; `report/fingerprint` was added by #2126 so `/v1` letters and reflections have the owner's measured style to write in), so `creek fill` also writes voice profiles and samples — and, via the prune above, `report/voice` is the step in `creek fill` that deletes vault files.

**Known gap** (issue #1211): `creek purge` does not synchronously remove a purged fragment's content from `07-Voice/` derived artefacts. This predates #879 — on an unmodified vault, `creek purge` already leaves a purged body sitting in `07-Voice/<register>-profile.md`. This report's own prune does clear an orphaned register-sample copy the next time it runs, which mitigates the gap for that one artefact; it does not fix it, and it does nothing for the profile.

**MCP divergence** (issue #1204): the `report_type="voice"` MCP tool still writes profiles only, not register samples. That is a recorded decision, not an oversight.

## State (audit report)

`creek state` writes a single weekly snapshot of the entire vault to `00-Creek-Meta/State/<iso-year>-W<week>.md` (with `latest.md` always pointing at the most recent run). It is a **view**, not a pipeline — it re-reads existing fragments, threads, eddies, praxis, synchronicities, and the latest `run-summary.jsonl` line, and never invokes classify, link, or compile.

```bash
creek state --vault ~/Obsidian/Creek-Vault
creek state --vault ~/Obsidian/Creek-Vault --include-tier open
```

`--include-tier` runs the same way round as it does on `creek report` (#968): **omitting it leaves the render unfiltered** — the CLI operator is the vault owner — and supplying it *narrows* what the artefact may contain. Only an explicitly supplied flag is recorded in `00-Creek-Meta/audit/privacy.jsonl`; a bare `creek state` writes no privacy-override entry, because `override_elevates` answers `True` for `all` and auditing the resolved ceiling would log the one case where the operator asked for nothing.

The report is organised in eleven sections, in this order (FEAT-006 + FEAT-007 + FEAT-008):

1. **Wavelength snapshot** — current dominant phase, mode, dosage shares, and any detected transitions over the trailing 28 days. Placed first because phase context interprets every other section (FEAT-007).
2. **Vault summary** — fragment / eddy / thread counts plus the per-frequency distribution (sorted F1..F10, then UNCLASSIFIED).
3. **What the last run classified** (the run yield) — the most recent line of `00-Creek-Meta/Processing-Log/run-summary.jsonl` (model-classified / local-model / unclassified counts and whether a classification model was available).
4. **Liminal Watch** — recently surfaced content under `10-Liminal/Unnamed/` and `10-Liminal/Paradoxes/` (FEAT-007).
5. **Active eddies** — top 10 by `fragment_count`.
6. **Active threads** — top 10 by `last_seen` recency.
7. **Surprising connections** — synchronicities discovered under `10-Liminal/Synchronicities/`.
8. **Praxis that bridge several eddies** (`## Praxis that bridge several eddies`, the hyperedge section) — praxis whose `derived_from` fragments span two or more eddies.
9. **Drift warnings** — broken wiki-links and stale (link-isolated, ≥90-day-old) fragments.
10. **Suggested questions** — 4-5 phase-aware essay prompts derived from `creek.generate.mining.phase_filtered_seeds`. Bottoming Out / Diminishing / Withdrawal surface compost and synchronicity prompts; Rising and Peaking surface drafting prompts; Restoration mixes both (FEAT-007).
11. **Housekeeping** — the most recent `creek lint` summary, appended verbatim (FEAT-008).

Empty sections render an explicit `_No surfacing this week._` placeholder rather than disappearing — operators can tell at a glance whether a section had nothing to surface or whether the generator skipped it. Re-running in the same ISO week overwrites the existing file (idempotent).

`latest.md` is created as a symlink where the filesystem supports it (POSIX hosts) and falls back to a copy on Windows or networked filesystems that reject `symlink(2)`. No path anywhere in the artefact is absolute — the header renders the vault's leaf directory name only, section 9's drift rows are rendered vault-relative, and section 11's appended lint report is too — so committing or sharing the artefact does not leak an operator's home directory. Sections 9 and 11 are the reason that sentence used to be false, and both trace to the same scanner: `BrokenLinkScanner` and `OrphanScanner` return `str(path)`, which is absolute on a normal call. Section 9 rendered those paths verbatim, and `creek lint`'s `broken-links` check did too — which matters because section 11 appends the lint report *verbatim*, at `intimate` and above, and that includes a bare `creek state` (default ceiling `all`). Either route put an aged, unlinked `intimate` fragment's slugified title into the artefact inside a `/Users/...` path. Both are now rendered `relative_to(vault_path)`, as every other lint check already was.

### What each section does at a tier ceiling (#969)

Every section except **What the last run classified** narrows with the ceiling, and the artefact then records the highest tier it actually admitted (see below). Read this table before choosing a ceiling — several of these exclusions are surprising the first time:

| # | Section | Behaviour below the ceiling |
|---|---------|-----------------------------|
| 1 | Wavelength snapshot | Surveys the admitted corpus only. `Fragments observed:` is a per-tier count, and a count discloses the existence of what the rest of the report omitted. |
| 2 | Vault summary | Same: counts and the frequency histogram are over admitted fragments, and the eddy/thread counts count *admitted* eddies and threads, so §2 cannot contradict §5/§6. |
| 3 | What the last run classified | **Ungated, deliberately.** The last line of `run-summary.jsonl` describes one pipeline *run* — a run id, a timestamp, three integers and a flag — and names no fragment, so there is nothing in it to filter by. |
| 4 | Liminal Watch | A note is admitted only if its *raw* front matter is within the ceiling. `10-Liminal/Paradoxes/` has two producers, and both write an explicit `privacy_tier` that gates the note. **Detector-written** notes (`creek report --type paradox`, via `creek.generate.paradox.create_paradox_note`) carry the more sensitive of their two fragments' tiers; an `intimate` one keeps its excerpts and tension in the gitignored `10-Liminal/Compost/intimate-stubs/` and points at them (#1506). **Save-written** notes (`creek save --target paradox`) carry the tier they were saved at (#1491). A note missing the key, hand-written or older than #1506, fails closed to `intimate`. |
| 5 | Active eddies | `Eddy` carries no `privacy_tier`, so its tier is *derived*: the maximum over the tiers of every fragment whose `eddies` wikilinks name it. An eddy with one `open` and one `intimate` member is `intimate`. **An eddy no fragment names has no tier evidence at all and is admitted only at `intimate` or broader** — including the "no fragments loaded, fall back to the stored `fragment_count`" path. |
| 6 | Active threads | The same rule over `threads` wikilinks. |
| 7 | Surprising connections | A row survives only when *both* endpoint ids resolve to admitted fragments. |
| 8 | Praxis that bridge several eddies | A praxis is admitted only when **every** id in its `derived_from` resolves to an admitted fragment; an empty `derived_from` names no evidence and is excluded. The spanned eddy set is then **intersected with the admitted eddies of §5** — being named by an admitted fragment is not enough, since an `open` fragment's front matter can name an eddy that derived `intimate` from a sibling member. The intersection runs before the "spans 2+ eddies" cut, so an excluded eddy can neither render in `spans:` nor pad the count that decides whether the row appears at all. |
| 9 | Drift warnings | Broken-link sources and orphan paths are kept only when they are admitted fragment files. A broken link's *target* has no note to tier, but the target string is text authored inside the source fragment, so it carries the source's tier — which is gated. Every rendered row is attributable to an admitted fragment. |
| 10 | Suggested questions | **The whole section is dropped below `--include-tier personal`**: the shared tier filter *summarises* a personal fragment as `[Personal-tier summary: <title>]` rather than dropping it, so at an `open` ceiling a personal title could otherwise ride out inside a prompt. At `personal` and above the miner runs under the ceiling *and* is handed a corpus this generator has already narrowed — the mining loaders gate `01-Fragments` and `10-Liminal` but take no override at all for `02-Threads` / `03-Eddies`, so a thread whose every member is above the ceiling would otherwise title a prompt. Threads and eddies are replaced with §5/§6's admitted lists; fragments are intersected by id, because the miner reads the tier off the *model* (missing key → `unclassified`) where §5's cutoff reads the raw front matter (missing key on a fragment → `personal`, which ranks the same). |
| 11 | Housekeeping | Rendered **only at `--include-tier intimate` or broader**. It is a verbatim copy of a `00-Creek-Meta/Processing-Log/lint-*.md` artefact that embeds titles and tag names, and `creek lint`'s tag survey deliberately runs at `all` so it cannot report "no orphan tags" about a vault that has them. There is no row-level tier to filter on, so the section is admitted whole or not at all. |

### The artefact stamps its own tier

`write()` prefixes the report with three scalar front-matter keys:

```yaml
---
type: state-report
privacy_tier: <highest tier the render actually admitted>
tier_ceiling: <the --include-tier the render ran under>
---
```

`privacy_tier` is what `creek.state.read` compares an MCP caller's ceiling against — not `tier_ceiling`, which is recorded for the audit trail only. Comparing the render ceiling would refuse a broad render over a narrow corpus for no reason: a report produced at `--include-tier all` over a vault holding nothing above `open` contains nothing above `open` and stays readable at `open`.

A report that admitted nothing stamps `open`, not `intimate`. The empty case here means "the document contains no tiered content", which is knowledge; failing closed would make a freshly-`creek init`-ed vault's first report unreadable at every ceiling below `intimate`.

"Highest tier the render actually admitted" is the maximum over one entry per admitted fragment, eddy, thread, praxis and Liminal-Watch note, plus two contributions that are only knowable once the sections have rendered: the `10-Liminal` notes §10 mined from subfolders the Liminal Watch does not walk (`Compost`, chiefly), and an escalation to `intimate` whenever §11 rendered a lint report. **Every section that can emit content has to be accounted for in exactly one of those three places.** A section that emits a title without contributing a tier makes the stamp under-report, and `creek.state.read` then serves the document below the tier it actually carries — the read gate fails open. That was the shape of both bugs the #969 review found: §8 rendered an eddy that was not in §5's admitted list, and §10 titled a prompt with a thread that was not in §6's.

Three scalars is a constraint, not a coincidence: CrawDad keeps a report's `raw_markdown` *including* front matter and feeds it into prompts, and its bullet regex is `^\s*-\s+`, so a block-style YAML list in the stamp would be misread as a report bullet.

### Upgrading a `latest.md` written before the stamp

A pre-#969 `latest.md` carries no stamp, and an unreadable or absent `privacy_tier` fails closed to `intimate`. That is *accurate* rather than merely cautious: every such report was rendered completely unfiltered, i.e. at the equivalent of `--include-tier all`.

The consequence is that the next `creek.state.read` at the MCP default `ceiling=open` (CrawDad, `/creek`, `/creek phase`, `/creek wavelength`) answers `status: "refused"`. Recovery is one command and loses nothing:

```bash
creek state --vault ~/Obsidian/Creek-Vault --include-tier open
```

or an MCP `creek.state.render`, which re-renders and re-stamps at the caller's ceiling. The ISO-week archive files are untouched, and `ceiling=all` admits every stamp — including the unstamped legacy one — so no report is ever permanently unreachable.

**`latest.md` is a single slot shared across ceilings**, kept single deliberately: per-ceiling filenames would multiply artefacts in the operator's vault and break `latest.md` as the documented session-start context. So an `open` render replaces a richer `all` render's report for *everybody*, including subsequent CLI reads. A caller that wants the broader report re-renders at the broader ceiling. Note that the MCP `creek.state.render` default ceiling is `open`, so a bare MCP render narrows `latest.md` for the whole vault.

### Size budget (FEAT-007)

`latest.md` is the session-start context for CrawDad and Claude Code: it must fit in a single Claude context window. `./scripts/check-all.sh` enforces a **50,000-token budget** (≈200KB at a conservative four-characters-per-token estimate) via the `creek state-budget` command:

```bash
# Standalone budget check (set CREEK_VAULT or pass --vault).
creek state-budget --vault ~/Obsidian/Creek-Vault
```

A budget failure is **not** a cap to raise. It is a quality signal that the compiled layer is fragmenting; the fix is consolidation via `creek lint`'s synchronicity and tag-cluster checks, not a higher cap. The failure message names the three largest sections so the operator can see at a glance which surface is overgrowing.

## Voice Skill Tree

`creek skills` writes a tree of `SKILL.md` files under `<output>` (default `<vault>/creek-skills/`):

```
creek-skills/
├── frequencies/
│   ├── F1/SKILL.md
│   ├── F2/SKILL.md
│   └── …                                           # F1..F10 (APTITUDE)
├── phases/{rising,peaking,withdrawal,diminishing,bottoming_out,restoration}/SKILL.md
├── modes/{inhabit,express,collaborate,integrate,absorb}/SKILL.md
├── registers/{confessional,analytical,playful,prophetic,instructional,raw,conversational}/SKILL.md
├── threads/<thread-id>/SKILL.md
├── eddies/<eddy-id>/SKILL.md
└── meta/
    ├── voice-core/SKILL.md
    └── style-guide/SKILL.md
```

Each `SKILL.md` is a Claude Code skill — name, description, when to invoke, and 3–5 high-confidence exemplar fragments quoted with provenance. The intent is twofold:

1. **Voice grounding for `creek draft`.** When you mine an idea and ask for a draft, the matching skills are stacked into the prompt as exemplars.
2. **Self-knowledge.** The tree itself is a map of your thinking — what you actually write about, in what register, in which phase.

```bash
creek skills generate --generate --vault ~/Obsidian/Creek-Vault
```

Re-run any time after ingesting / classifying. Each run replaces the earlier tree: every file is rewritten, and a skill file an earlier run wrote and this one did not is removed (#1280), such as a thread that was renamed or is now above the ceiling. The `.SKILL.md` and `--signature-only` `.SIGNATURE.md` files are replaced separately, and a skill you wrote yourself is never removed.

A tree generated before August 11, 2026 may still quote personal fragments and name threads built from them. `creek lint` reports one as `stale-skills` and names the command that replaces it.

## Mining

`creek mine` runs five idea-discovery strategies and prints a deduped table of seeds, best first:

| Strategy            | What it finds |
|---------------------|---------------|
| `liminal-cross-eddy` | Fragments that bridge two otherwise-disjoint eddies — boundary objects. |
| `thread-terminus`   | Threads that have gone quiet. The synthesis essay you haven't written. |
| `resonance-chain`   | Long chains of resonances that span a topic across time. |
| `wavelength-phase`  | Practices you wrote down in the phase you are in: the one you name with `--phase`, or the one most of your last four weeks of notes were sorted under. |
| `unexplored-ontology` | Corners of your voice you have never written from. They have no note behind them, so they come after every idea that has. |

```bash
# Print the top 10 ideas across all strategies.
creek mine --vault ~/Obsidian/Creek-Vault --limit 10

# Filter to ideas that fit a current Withdrawal phase.
creek mine --vault ~/Obsidian/Creek-Vault --phase withdrawal --limit 5
```

Each `IdeaSeed` has a strategy, a score, the contributing fragments, and a hint about the angle. You'll typically pick one (`--index N`) to feed into `creek draft`.

### Similarity is the embedding model's, or nothing (#2162)

Two strategies ask whether two texts say the same thing: `liminal-cross-eddy`
(does an unnamed note orbit an eddy?) and `thread-terminus` (has an essay with
an echoing title already been published?). Both compare embeddings in the
vault's own space at its calibrated `embeddings.similarity_threshold` (a pooled
route's pin on a managed vault). There is no keyword fallback: the Jaccard
overlap and its `mining.similarity_liminal` key are gone, and an old config that
still sets the key loads with it ignored.

- With no embedding model, a strategy that has texts to compare stops the run:
  `creek mine` / `creek draft` print `Mining aborted: …` and exit 1;
  `creek.mine` / `creek.draft` refuse `embedding model unavailable`
  (`inference_unavailable` on `/v1`); `creek state` renders its suggested
  questions as unavailable.
- Each text is sent with the tier of what it is made of — a liminal note's own,
  an essay file's raw tier, a thread or eddy's compiled-page sources (uncompiled
  or unresolvable is `intimate`). A text the route may not see leaves its
  candidate unscored; the strategy's diagnostic says how many.

### Compiled-layer routing (FEAT-004)

`creek mine` and `creek draft` route through the compiled layer first.
For every thread, eddy, or frequency the strategy needs, the miner
reads the relevant `02-Threads/` / `03-Eddies/` / `06-Frequencies/`
page (produced by `creek compile`, FEAT-003) and uses its body and
provenance instead of rescanning raw fragments. When a compiled page
is missing the miner falls back to fragments and appends a
`compile-needed` entry to `<vault>/00-Creek-Meta/Processing-Log/
compile-gaps.jsonl`; `creek lint` surfaces these gaps later so the
operator can recompile.

Each compiled page carries a `privacy_tier`: the strictest among its sources
and the notes they were split from. A re-compile raises it when a source became
stricter and never lowers it, because the level on the page may be your own
mark. If you mark a source `intimate` later, compile the page again to update
it. A page compiled before this was added has no level and reads as `intimate`.

The contract is the four-verb rule documented in
`00-Creek-Meta/Skills/query.SKILL.md` (compile-then-query): compile
once, read many. Routine reads should not bypass it.

The escape hatch is `--bypass-compiled` on both commands:

```bash
# Diagnostic: read fragments directly, skipping the compiled layer.
creek mine  --vault ~/Obsidian/Creek-Vault --bypass-compiled
creek draft --vault ~/Obsidian/Creek-Vault --bypass-compiled --index 0
```

When set, the flag emits a stderr warning ("the compiled-layer-first
contract is being side-stepped"). Use it for verification — for
example, comparing a compiled page against its source fragments — not
as a default mode of operation.

## Drafting

`creek draft` takes a mined idea, assembles the skill stack (frequency + phase + mode + register skills, plus the voice-core meta skill), gathers the source material (compile-first: the relevant compiled-layer page bodies, with fragments retained for exact-quote provenance traversal), prompts the LLM, and saves the draft to `07-Voice/Drafts/<date>-<slug>.md`.

```bash
# Draft the top idea using the currently configured LLM.
creek draft --vault ~/Obsidian/Creek-Vault

# Pick the third-ranked idea and override the phase.
creek draft --vault ~/Obsidian/Creek-Vault --index 2 --phase peaking


# Prepend a voice-core text file to the prompt.
creek draft --vault ~/Obsidian/Creek-Vault --voice-core ./voice-core.md
```

Each draft carries full provenance frontmatter:

```yaml
draft:
  source_idea: idea-7c3a8d
  strategy: liminal-cross-eddy
  contributing_fragments:
    - frag-9c1f3a2b8e02
    - frag-5d4e9c1a7f31
    - frag-2a6b8e3c9d44
  skill_stack:
    - skills/frequencies/F1
    - skills/phases/withdrawal
    - skills/modes/integrate
    - skills/registers/confessional
    - skills/meta/voice-core
  llm:
    provider: ollama
    model: mistral
  generated_at: 2026-04-28T17:50:00Z
```

This means every draft can be **re-run** later from the same seed and skill stack — useful for tracking how the same idea drafts differently as the vault grows.

### Voice fidelity (FEAT-040)

The goal of generation is text that sounds like **you**, measured from your own writing — not text that merely avoids a generic "AI" checklist. Three pieces make that vault-relative:

- **The fingerprint.** `creek report --type fingerprint` profiles your genuinely-authored vault content into a `VoiceFingerprint` (`00-Creek-Meta/voice-fingerprint.json`): a per-feature rate (em-dash density, transition-opener rate, AI-vocabulary rate, triad rate, …) plus the fragment support behind each. An **authorship filter** weights sources by how much of the text is really yours — journal and long-form markdown count fully; only the *your-turn* side of chat exports survives, and at a lower weight — so the baseline reflects you, not the assistants you talked to.
- **The guard.** During `creek draft`, after composition the draft is sanitized and scored for **voice distance** against the fingerprint. The score is reported, never acted on: the draft is saved as composed (after sanitizing) whatever its distance. `--no-llm` does not change the voice check, which never calls a model; it skips the opt-in `--cohesion` pass.
- **The stamp.** The final `voice_distance`, the residual `voice_findings`, and a machine-readable `voice_guard_status` are written into the draft's frontmatter, so you can later see how far each draft sat from your voice at generation time. It is an attestation, not a verdict: the `voice-fidelity` lint check re-measures every draft's body rather than reading the stamp, because a stamp records what one earlier run measured against the fingerprint, config and scoring of that moment (#1936).

Three refinements make the proxy reflect the *right* you:

- **Audience-weighted authority.** Since #2161 a model, not a multiplier, chooses each register's exemplars; it is shown each candidate's audience and asked to prefer public-facing work when two are equally strong. `voice_audience_weighting` now weights only a profile's measured citation density, so the citation habits of your published work dominate how drafts are told to quote sources. `INTIMATE` stays excluded by the privacy-tier ceiling and consent gates the exemplar collector applies before the model sees anything. See [configuration: `voice_audience_weighting`](./configuration.md#voice_audience_weighting--graduated-voice-authority) for the full mechanism and the two additional maps (`platform_authority`, `audience_authority`) that scope the separate voice *fingerprint*.
- **Citation density.** The proxy measures how often you reference and quote sources (quotation spans, attribution phrases, `[1]` / author-year markers, links) — audience-weighted so the heavy-citation habit of public work shapes drafts. When it is prevalent, the generated voice skill says so explicitly.
- **A loud report, never a silent pass.** Every outcome stamps `voice_guard_status`: `measured`, or `skipped:{disabled,no_fingerprint,thin_fingerprint}`, and prints one plain-words line on stderr. A skip is loud (stderr + frontmatter), never silent. Drafts saved before #2162 may carry the retired rewrite-loop codes (`rewritten`, `measured_only:*`); they are read back verbatim.

#### The AI-style tells are report-only measurements (#2162)

The tells in `creek/generate/ai_style/` (`lexical.py`, `rhetorical.py`, `discourse.py`, and the `voice_distance` built from them) are **measurements, not judgments**. Owner decision, 2026-12-22: they are kept, not turned into a model judge and not deleted, and they **never pass, fail, block, reject or rewrite** a draft. They measure how far a text's register sits from your own measured rates and report it. Where each surface stands:

| Surface | What the tells do | What they no longer do |
| --- | --- | --- |
| `creek draft` / `creek.draft` | `voice_distance`, `voice_findings`, `voice_guard_status: measured` and the end-state `voice_rating` on the saved draft; one stderr line | Trigger a model rewrite, or decide whether to keep one. The rewrite loop and its keys `ai_style.voice_distance_target` and `ai_style.max_revision_passes` are gone; an old config that sets them loads and ignores them |
| `creek author` / `creek.author` (Writing Desk) | The end-state voice rating: a `voice:` line from `creek author`, `voice_rating` on the `creek.author` response, both logged to `00-Creek-Meta/voice-ratings.jsonl` | Raise `voice_fidelity` reflection findings that turned `PASS` into `REVISE`, re-rendered the draft and escalated it |
| `creek.revoice` | `voice_check.voice_rating`, `voice_applied` and the `off_voice` diagnostic | Earn the one bounded retry, or pick between two attempts. The retry is earned only by lost headings or citations, and its feedback names only those |
| `creek voice-check` | The distance against `--max-distance` (default `voice_distance_upper`), "in voice" or "diverges from voice", and the findings | Exit non-zero. It exits `0` whatever the distance (`2` for a missing file), so no pre-commit or CI hook can use the tells as a gate |
| `creek lint` (`voice-fidelity`) | A finding line per draft over `voice_distance_upper`, in the lint report | Nothing changed: lint has always only reported, and `creek lint` exits `0` on findings |
| `python -m creek.author.revoice_check` | The verdict JSON, `off_voice` included | Exit `1` for off-voice; only lost apparatus exits `1` |

The rule behind it is the No AI Stand-ins rule: no keyword, regex or word-list check answers where a model should judge. The tells count words and constructions against your own rates. That is a measurement worth reading, so it stays and is reported. It is not a judgment of whether the prose is good or in your voice, so it is never allowed to act like one.

**The check.** `creek voice-check <file> [--vault <path>] [--max-distance <float>] [--json]` scores one markdown file against the vault's voice fingerprint and reports whether it sits in voice or diverges past the ceiling. It **exits `0` either way** (`2` for a missing file): since #2162 the tells are report-only, so this command is a measurement you read, not a gate a hook can fail on. With `--max-distance` omitted the ceiling is the vault's configured `voice_distance_upper`, the same ceiling `creek draft` and `creek lint` report against. An un-profiled vault (no persisted `00-Creek-Meta/voice-fingerprint.json` and no eligible self-authored fragments) prints a notice pointing at `creek report --type fingerprint`. The scan is fully offline — no LLM, no consent.

**The diagnostic.** `creek voice-authenticity --vault <path> [--draft <file>] [--json]` is a read-only audit: it reports the audience mix and whether weighting is active, the AI-corpus-leak fraction (claude/chatgpt content still feeding the proxy), and — given `--draft` — the recorded voice-guard status. Use it after a `--refresh-ai-chat` migration to confirm the leak dropped.

> **Voice distance is not an AI detector.** It is a *probabilistic, vault-relative* signal — how far a draft sits from **your own measured writing**, not whether text "is AI". A high distance is a prompt to revise toward your voice, never proof of authorship. Humans and tools are unreliable at AI detection; these scores are for *your* review, never an accusation.

## Mission and values for Reconcile

`creek mission` drafts a personal mission statement and three to seven values from your own writing, in your voice, shaped as a document Reconcile keeps on its Personal page. Over MCP the same thing is `creek.mission` ([mcp](./mcp.md#mission-and-values)).

```bash
# Draw on your open fragments (the default ceiling).
creek mission --vault ~/Obsidian/Creek-Vault

# Include personal fragments too (recorded in the privacy audit log).
creek mission --vault ~/Obsidian/Creek-Vault --include-tier personal

# Draw on fewer notes, and steer the wording with your voice core.
creek mission --vault ~/Obsidian/Creek-Vault --limit 6 --voice-core ./voice-core.md
```

**What it reads.** Only your own fragments: `source.author: self`, no `author_slug`, and never a `reference`. The ones closest in meaning to what you value come first, whatever words they use: Creek compares each fragment's saved embedding with one fixed sentence about values, and counts no phrases and no labels. So run `creek link --method embeddings` before it. A fragment that is new or edited since then is left out, and the command says how many were. With no embeddings, or no model to embed the sentence with, it stops, exits 1 and saves nothing. A fragment above the ceiling is left out entirely, not summarised. A fragment `creek classify` has not tiered yet counts as personal, so it needs `--include-tier personal`, and one that never recorded a `privacy_tier` at all counts as intimate.

**How it is routed.** One model turn on the `generation` stage, keyed by the most sensitive fragment it carries, so an intimate mission stays on the local model or is refused. The style preamble from your voice fingerprint is included, as on `creek draft`.

**What comes back.** The model answers in JSON, and Creek renders it itself, so the output always has the same shape:

```markdown
## Mission
One paragraph, in the first person.

## Values

### Honesty
What it means for how you act.

### Care
...
```

Reconcile splits a Document into Atoms at blank lines, so each value is its own Atom, and the same text works as a group's founding Document. The title fits Reconcile's 1 to 120 code-point limit. The draft names no person, group or place: a mission statement tied to a name is exactly the kind of record Reconcile works to protect. The note saved to `07-Voice/Mission/<date>-<slug>.md` records `source_fragments` and the sources' most sensitive `privacy_tier`, and its body is the paste-ready text. Read it through before you use it; only you can say whether it is true.

## Local-first ergonomics

All generation flows (`mine`, `draft`, `report`, `skills`) respect the privacy tier configuration via the shared filter in `creek/classify/privacy_filter.py`. By default:

- `intimate` fragments are **excluded** from prompts entirely.
- `personal` fragments contribute a title-only summary, not the full body. The exception is `creek draft` with a model that runs on this computer, which reads them in full (see below).
- `open` (or `public`) fragments contribute full content.
- `unclassified` fragments are treated as `personal` — a title-only summary, same as `personal` (changed in #876; they used to pass through with their full body). Untiered content is content nobody has vouched for, so an unreviewed body can no longer reach an LLM prompt by default. Since #961 the MCP read surface agrees: an untiered fragment needs a `personal` ceiling there too. **Run `creek classify` before generation flows** so each fragment carries an explicit tier — `creek fill` prints a hint counting the untiered fragments it finds. Fragments carrying a tier value the classifier doesn't recognise (e.g. hand-edited frontmatter, a forward-incompatible schema migration) fail **closed** to `intimate` and emit a warning that names the fragment ID.

**A model on your own computer reads `personal` notes in full** ([#2550](https://github.com/Geoffe-Ga/Creek-Vault/issues/2550)). This holds for `creek draft` and `creek compile` when the `generation` stage is an Ollama model served from this computer (`localhost` or another loopback address). It doesn't hold for a cloud model, for an Ollama on another computer, or for an Ollama model whose name ends in `cloud`, which Ollama runs on its own servers. `creek draft --include-tier open` keeps to titles. The run is recorded like one with `--include-tier personal`. `intimate` notes are not part of this: a draft leaves them out, and a compiled page gets their titles only.

You can override with `--include-tier {open,personal,intimate,all}` on any of those commands. The default (`open` or omitting the flag) keeps the policy above. `personal` lets personal bodies through unredacted; `intimate` and `all` let intimate bodies through as well. Any value that elevates inclusion above the default appends an entry to `<vault>/00-Creek-Meta/audit/privacy.jsonl` capturing the timestamp, command, operator, tier, and the IDs of the fragments the run used. For `skills` those are the fragments quoted as exemplar passages (#1281), so a `--signature-only` run lists none, and neither does a thread or eddy skill, which is built from its fragments without quoting them. Over MCP, `creek.skills.refresh` (#2377), `creek.mine`, `creek.draft`, `creek.report`, `creek.state.render`, `creek.mission` and `creek.author` (#2616) record the same thing when their ceiling is above `open`. `report` and `state` survey the whole vault, so their entry records the run and its list is always empty.

## Common patterns

```bash
# Weekly cadence.
creek classify --vault ~/Obsidian/Creek-Vault --method llm
creek link     --vault ~/Obsidian/Creek-Vault --method embeddings
creek report   --type wavelength --period weekly --vault ~/Obsidian/Creek-Vault
creek mine     --vault ~/Obsidian/Creek-Vault --limit 10

# When you want to publish.
creek skills generate --generate --vault ~/Obsidian/Creek-Vault    # refresh the tree
creek draft  --vault ~/Obsidian/Creek-Vault --index 0     # draft top idea
$EDITOR ~/Obsidian/Creek-Vault/07-Voice/Drafts/2026-04-28-*.md
```
