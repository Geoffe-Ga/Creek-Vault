# privacy-tier.SKILL.md

**Concern:** the open / personal / intimate ladder
**Layer:** schema → gates every read, write, and generation flow
**Budget:** ≤1500 tokens
**Loaded by:** Claude Code, CrawDad, the MCP server, every CLI verb that reads or generates from fragments

## The three tiers

Privacy tiers come from spec §13.2. They are the first thing any agent checks before reading a fragment body, generating a derivative, or surfacing a summary.

The human sets the tier. Creek and its agents never raise or lower one by judging what a note is about: a note nobody marked is `personal`.

| Tier | What it holds | Default handling |
|---|---|---|
| **`open`** | What the human marked public | Full body available to every flow. |
| **`personal`** | Everything the human hasn't marked, journals included | Title + summary only by default. Body included only when the operator passes `--include-tier personal` (or higher) for that call, with an audit entry. |
| **`intimate`** | What the human marked intimate, one note or a whole import at a time | Excluded entirely by default. Included only when the operator passes `--include-tier intimate` (or `all`) *and* explicit consent is on file. Never enters voice-proxy generation without explicit consent. |

Tier names use these spellings, no synonyms: **`open`**, **`personal`**, **`intimate`**. The legacy value `public` was renamed to `open` per INC-003; only `open` is canonical going forward.

## Fail-closed defaults

The system fails closed: when in doubt, restrict.

| Situation | Default tier |
|---|---|
| A fragment nobody marked, or whose tier field is missing | `personal` |
| The tier can't be read (a typo, an unreadable file), or a compiled page has none | `intimate` |
| Fragment touches an intimate-tier source even briefly during a conversation | `intimate` (the conversation inherits the most-restrictive contributing tier — a rule the *agent* applies when it picks the `--tier`/`tier` value for a derived save; `creek save` and `creek.save` never compute this themselves) |
| Liminal note (Paradox / Unnamed / Synchronicity / Compost) | inherits the most-restrictive tier of its contributing fragments — the agent determines that tier and passes it explicitly; the tooling does not derive it |
| Reflection or save generated during a session that touched intimate content | `intimate` until the human explicitly down-tiers, per `save.SKILL.md` |

The rule, in one line: **unmarked → `personal`; unreadable → `intimate`.** Never `open`.

## Per-tier inclusion behaviour for the four generation verbs

The four generation verbs — `creek mine`, `creek draft`, `creek report`, `creek skills` — share a single privacy filter (the `creek.classify.privacy_filter` module). They do not get to drift out of agreement with each other.

| Verb | `open` | `personal` (default) | `personal` (with `--include-tier personal`) | `intimate` (default) | `intimate` (with `--include-tier intimate` + consent) |
|---|---|---|---|---|---|
| `creek mine` (blog-idea seeds) | full body | title + summary | full body | excluded | full body, audit logged |
| `creek draft` (essay generation) | full body | title + summary | full body | excluded | full body, audit logged |
| `creek report` (wavelength / voice / threads reports) | full body in report | title + summary in report | full body in report | counted in metrics only; never quoted | full body, audit logged |
| `creek skills` (voice-skill tree exemplars) | exemplar passages allowed | **excluded** — no exemplar contribution at the default ceiling (omitted, not summarised: a title-only stub in `## Exemplar Passages` would be a fabricated exemplar leaking the title) | full body for exemplar selection | **never used as exemplars**; do not contribute even with `--include-tier intimate` *unless* `allow_intimate=True` plus consent | exemplar passages allowed, audit logged |

Two flow-level rules that override the table:

1. **Voice proxy: always opt-in.** Even with `--include-tier intimate`, intimate fragments contribute to the voice-skill tree only when the human has explicitly opted in (`SkillTreeGenerator(allow_intimate=True)` and consent on file). The tier flag alone is not enough.
2. **Audit on elevation.** Any call that uses `--include-tier personal`, `--include-tier intimate`, or `--include-tier all` writes an entry to `00-Creek-Meta/audit/privacy.jsonl` recording the timestamp, command, operator, tier, and the ids of the fragments the run used. `creek report` and `creek state` survey the whole vault, so their list is empty. Calls without elevation do not write audit entries.

## What the agent must never do

1. **Never write `tier: open` by default.** When the human hasn't said, write `personal` (or `intimate`, per the fail-closed table).
2. **Never include a personal-tier body in a generation prompt without `--include-tier personal` (or higher).** Title + summary is the default contract.
3. **Never include an intimate-tier fragment in any generation flow without explicit consent on file.** A `--include-tier intimate` flag without consent fails closed.
4. **Never let a Liminal note bypass tier inheritance.** An Unnamed / Synchronicity / Compost note derived from a `personal` and an `intimate` fragment is saved with `--tier intimate`. **Paradox is not an exception**: `creek save --target paradox` honours the tier you pass, diverting an intimate body to the gitignored stub directory while the paradox note itself still lands in `10-Liminal/Paradoxes/` — see `paradox.SKILL.md` rule 5.
5. **Never silently down-tier.** `creek save`, `creek.save`, `creek.journal` and `creek.upload` all refuse outright when `--tier`/`tier` is omitted — there is no default and no inheritance. If a source fragment is marked `intimate`, the calling agent must pass `--tier intimate` (or `tier: "intimate"` over MCP) itself; the tool never infers a tier. A journal entry the human didn't mark is `personal`, whatever it is about: an omitted tier once defaulted to `open` and filed private writing in the clear ([Creek-Vault#1494](https://github.com/Geoffe-Ga/Creek-Vault/issues/1494)).

## Frontmatter

Every fragment, compiled page, and Liminal note carries:

```yaml
privacy_tier: open | personal | intimate
consent: explicit | inherited      # required when tier is intimate
```

`consent: explicit` requires a human-confirmed consent record at the operation that produced the note (an interactive prompt or documented human sign-off). `consent: inherited` is acceptable only when the originating fragment already carries `consent: explicit`.

## Canonical taxonomy

Tier names verbatim: **`open`**, **`personal`**, **`intimate`**. Wavelength and frequency tags follow the canonical taxonomy (INC-019); see `compile.SKILL.md` and `wavelength-aware.SKILL.md`.

## Reference

- Spec §13.2 (Privacy Tiers); §13.5 (Consent Architecture).
- INC-003 (the `public` → `open` rename).
- SEC-006 (intimate fragments must not leak into mine / draft).
- `creek.classify.privacy_filter` (the canonical implementation).
- `save.SKILL.md` for save-time tier defaults; `wavelength-aware.SKILL.md` for the snapshot's read scope.
