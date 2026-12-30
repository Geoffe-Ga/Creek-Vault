# `creek lint` — unified vault hygiene

`creek lint` is the named entry point for the operations that
[`docs/emergence.md`](emergence.md) calls Tag Garden, Unnamed Digest,
Synchronicity, Compost, and Paradox Preservation, plus three new
deterministic checks (broken wiki-links, orphan compiled pages, and
schema-skill size budgets). FEAT-008 implements it as one verb so the
rest of the system (CrawDad, agents, the audit report) can call into a
single surface instead of five.

## Non-negotiable rules

Lint is *not* a generic-wiki lint. The following rules are pinned in
the module docstring at `creek/lint/__init__.py` and verified by the
regression tests in `tests/test_lint.py`:

1. **Lint never resolves paradoxes.** Detected contradictions route to
   `10-Liminal/Paradoxes/`. The existing `ParadoxDetector` writes the
   note; lint only counts and summarises.
2. **Lint never auto-creates compiled pages.** Missing-page candidates
   are surfaced as suggestions only. The human (or `creek compile`)
   decides when an Unnamed pattern earns a Thread or Eddy.
3. **Lint never deletes orphan fragments.** Isolated insights belong
   somewhere even when not yet linked. Only orphan *compiled* pages
   are surfaced — and even those are suggestions, not deletions.

## CLI surface

```bash
creek lint                                  # all deterministic checks
creek lint --check paradox                  # one specific check
creek lint --check broken-links --check tags  # multiple checks
creek lint --since 7d                       # include semantic checks
```

| Flag | Meaning |
|---|---|
| `--check NAME` | Run only the named check(s). Repeatable. |
| `--since DURATION` | Incremental window. Accepts `7d`, `1w`, `1mo`, `30d`. Also triggers semantic checks. |
| `--vault PATH` | Vault root. Falls back to config. |

### Check names

Deterministic (always run by default):

- `broken-links` — wiki-links / relative links that do not resolve.
  Surveys every live `*.md` in the vault except two directories holding
  Creek's own machine-written documents *about* the vault:
  `00-Creek-Meta/Processing-Log/` and `00-Creek-Meta/State/` both
  render findings back as vault content — three successive `creek
  lint` runs over a vault holding ONE genuine broken link reported 1,
  then 2, then 3. Superseded pages under `00-Creek-Meta/Archive/` are
  not live, so they are neither surveyed nor a page a link can
  resolve to (#1381). Nothing else is withheld:
  `00-Creek-Meta/Tag-Garden.md` stays surveyed, since it emits real
  `[[fragment-id]]` links. A link written inside a code span or a
  fenced block is a syntax example and is never reported (#1460).
  `creek clean broken-links` shares this same scanner and scope.
- `unparseable` — corpus files whose frontmatter will not load, reported
  with their path and the exception class that stopped them. These are the
  files every other pass *silently skips*: the reader, purge, hygiene and
  reflect each guard the load and continue at `DEBUG`, so a corrupt fragment
  is in no scan and no report and nothing else will ever mention it (#926).
  Scans the same three subtrees the reader walks — `01-Fragments`,
  `09-Reference`, `11-Other-Authors` — since a corrupt note is equally
  invisible under any of them. The exception *class name* is reported and
  never the parser's message: the file's `privacy_tier` is unknown precisely
  because it would not parse, so nothing from inside it is quoted back.
- `nonstring-id` — corpus files whose `id` YAML types as something other
  than a string. `id: 12345` reads to a human as an id and resolves under
  `SafeLoader` to an `int`, and every reader of the per-directory id index
  requires `isinstance(id, str)` — so the file is invisible to *identity*:
  never indexed, never resolved by `find_fragment`, and the next write for
  the logical id `"12345"` quietly mints a second file beside it (#1291).
  Normalising it away with `str(id)` was rejected, because that merges two
  identities the vault never said were the same; the writer stays strict and
  this check makes the hazard visible instead. Reports the path and the type
  the id resolved to, never the id's own text — same reasoning as
  `unparseable` above. The remedy is one character each side: quote it.
  A file whose header will not parse at all is `unparseable`'s finding, not
  this one, so a single broken file is reported once.
- `orphan-compiled` — Threads / Eddies / Praxis pages that nothing in
  that same surveyed set links to (a page's link to itself does not
  count). A page is never a candidate when its frontmatter `type` is
  one Creek's own `IndexGenerator` writes (`frequency-index`,
  `thread-index`, `eddy-map`, `temporal-index`, `source-index` — the
  set `creek.generate.indexes.GENERATED_INDEX_TYPES`): these are
  Dataview query notes nothing is ever expected to link. Before this
  exclusion existed, a vault that had run `creek index` reported `13
  orphan compiled page(s)`, all thirteen false — twelve of them
  generated-index pages, the thirteenth cited only from an
  `08-Decisions` brief the old fragments-only survey never read.
  The exclusion needs an *explicit* declaration: a page with no `type`
  key, an unrecognised `type`, no frontmatter at all, or a header YAML
  cannot parse stays a candidate and is still reported when nothing
  links it. The default has to fall that way — were it the other way,
  any page could exempt itself from the check by writing a broken
  header, and a check that falls silent is the same end state as the
  false-positive storm it replaces.
- `skill-size` — `.SKILL.md` files over their declared word budget
  (proxy for the ≤1500-token limit pinned by `lint.SKILL.md`); also
  enforces ≤3000 words on root `AGENTS.md`.
- `tags` — single-use tags surfaced as orphans (never auto-deleted).
- `compost` — counts of recorded compost notes under `10-Liminal/Compost/`.
- `draft-grounding` — drafts whose stamped grounding scores
  (`derivative_score` / `grounding_score`) fall outside the configured
  `draft.derivative_upper` / `draft.grounding_fraction_lower` bounds.
- `voice-fidelity` — drafts whose distance from your *measured voice*
  exceeds `ai_style.voice_distance_upper` (see below).

- `decision-source` — Decision notes whose source fragment is `intimate`,
  reported as `source-intimate`, or no longer in the vault, reported as
  `source-missing`. A Decision note is named after its source fragment's
  title, and since #1431 `creek fill` no longer writes one
  for an `intimate` fragment, but notes older runs wrote are still there
  (#1488). The finding gives the note's path and the fragment id, never the
  title. It offers no fix, on purpose: the note may hold prose you wrote, and
  renaming it breaks links to it, so renaming or deleting it is yours to do.
- `duplicate-source` — source files held as fragments by two different
  ingestors, which `creek process` could do before #1304. Each fragment is
  listed with its id, path, platform and body length. Several fragments from
  *one* ingestor, like a workbook's sheets or a module's functions, are not
  duplication and are not reported (#1384). See
  [ingestion](./ingestion.md#upgrading-a-vault-ingested-before-this-change)
  for what to do about one.
- `stale-skills` — voice skills in `creek-skills/` generated before personal
  text was kept out of them, counted per folder and with the command that
  replaces them (#1280). No file is named, because a thread or eddy skill's
  filename is its title.
- `privacy-level` — notes with a lower privacy level than their original
  Markdown file names, listed by path with both levels. Before #1406, one slip
  in a file's header, such as a second colon in the title, lost its
  `privacy_tier: intimate` and the note was filed as `personal`. A new import
  does not change the level of a note already filed, so this finds them (#2632).
  Nothing in the vault says who set a level, so a note you lowered yourself is
  listed too. That is not an error, and the list goes quiet once the original
  says the same. To correct a note, change `privacy_tier` in the note; Creek
  never changes it for you. A header that can't be read counts as `intimate`,
  as it does on import. The check looks for originals where the note says they
  are and, outside the vault, under the source folders in `creek_config.yaml`.
  When one is gone, the note can still show a header Creek kept in its text;
  otherwise the summary counts the note as one it can't check. It also counts
  notes and folders it didn't look in, because they are links out of the vault
  or can't be opened.

Semantic (run when `--since` or an explicit `--check` is passed):

- `paradox` — contradictions routed to `10-Liminal/Paradoxes/`.
- `synchronicity` — surprising cross-source resonances already on disk.
- `unnamed` — fragments whose primary frequency is `unclassified`,
  wherever they live, plus anything physically under `10-Liminal/Unnamed/`.

### Voice fidelity (FEAT-040)

The `voice-fidelity` check walks `07-Voice/Drafts/`, measures each draft's
body against your voice fingerprint, and surfaces one finding per draft
whose `voice_distance` exceeds `ai_style.voice_distance_upper` (default
`0.35`). Each finding names the most divergent features and a remediation
hint — re-run `creek draft` or revise toward your voice. It runs by default,
or on demand with `creek lint --check voice-fidelity`. If no fingerprint
exists yet it emits a single informational finding (run the profiler first)
rather than failing. Like every lint check it only **reads** — it never
rewrites or deletes a draft.

Every draft is re-measured, stamp or no stamp (#1936). The generation-time
guard still stamps `voice_distance` / `voice_findings` into frontmatter as
its attestation, but the audit pass does not read them to decide: a stamp
records what an earlier run measured, against the fingerprint, config and
scoring of that moment, so trusting it would let the same prose reach two
verdicts. What the ceiling means in practice: `voice_distance` is the union
of the per-tell-family divergences that clear their own margins, so **one
family diverging by more than about one occurrence per 371 words is enough
to surface a draft**, and milder divergences have to accumulate across
families. A divergence smaller than a family's own margin is treated as
ordinary variation and never surfaces — which is why prose in your own
measured voice scores exactly `0.0000`.

> **This is not an AI detector.** Voice distance is a *probabilistic,
> vault-relative* signal: it measures how far a draft sits from **your own
> measured writing**, not whether text "is AI". A high distance means "this
> reads less like you than your baseline" — a prompt to revise toward your
> voice, never proof of authorship and never an accusation. Humans and tools
> are unreliable at AI detection; this check exists to surface drafts for
> *your* review, not to convict. Do not use it to accuse anyone of using AI.

## Output

Each run writes a per-run report at
`00-Creek-Meta/Processing-Log/lint-<iso-date>.md`. The processing log
is append-only — successive runs in the same day overwrite that day's
file but do not touch prior days.

The next `creek state` run reads the most recent lint report and
appends it to the audit report under the `## Housekeeping` section
(FEAT-008 acceptance criterion).

## Composition with other verbs

- `creek compile` — compile reads what lint flags, but lint never
  compiles. The decision to materialise a compiled page stays with the
  human.
- `creek state` — appends the latest lint report. Section ordering is
  pinned by FEAT-006 / -008 tests.
- `creek report --type {tags,unnamed,…}` — preserved as thin wrappers
  over the original generators for backwards compatibility.

## See also

- [`emergence.md`](emergence.md) — the §10 emergence subsystems lint
  unifies.
- [`00-Creek-Meta/Skills/lint.SKILL.md`](../../00-Creek-Meta/Skills/lint.SKILL.md)
  — the schema skill that load-bears these rules.
- `FEAT-008` — the implementation plan (use `git log --grep='FEAT-008'`
  for the originating commits; `plans/git-issues/` was retired in #243).
