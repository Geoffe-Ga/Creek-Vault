# Decision support

The decision-support layer (Ontology §12) detects decision-relevant fragments, drafts a Decision note in the vault, gathers cross-vault context, and enforces the **anti-manipulation guardrails** in §12.4 — the rules that keep this from becoming a recommender system.

This page is the user-facing manual for what the implementation actually does. It complements [`generation.md`](generation.md), which lists the CLI route, and [Ontology §12](../../docs/Ontology/creek_ontology_agent_prompt.md), which is the spec.

---

## Lifecycle

A Decision moves through the five statuses defined on `DecisionStatus`:

```
sensing → deliberating → committing → enacted → reflecting
```

| Status | Folder | Meaning |
|---|---|---|
| `sensing` | `08-Decisions/Active/` | Something feels like a decision is forming. Detector creates the draft here. |
| `deliberating` | `08-Decisions/Active/` | Options listed; criteria being weighed. |
| `committing` | `08-Decisions/Active/` | A direction has emerged; preparing to enact. |
| `enacted` | `08-Decisions/Archive/` | Decision lived out. Note moved to Archive. |
| `reflecting` | `08-Decisions/Archive/` | Looking back from a distance. Note stays in Archive. |

Statuses are advanced by `DecisionDetector.update_decision_phase(decision_id, new_phase, vault_path)`. The function rewrites the frontmatter `status` field and moves the file between `Active/` and `Archive/` automatically. Invalid statuses raise `ValueError` — there is no silent fallback.

The decisions pass (`creek report --type decisions`, MCP `creek.report`) files completed decisions too (#2137). When the owner advances a note's `status:` to a complete phase (`enacted` or `reflecting`) by editing it, the next run moves it from `Active/` to `Archive/` through the same move, under its own name, so `[[wikilinks]]` to it keep resolving and a note whose status already reads the phase is moved byte-for-byte. The phase is the owner's declaration, read as written: no keyword, rule or model infers it. The move is idempotent, asks no model, runs only after the run's judgment succeeds (a refused run still writes nothing), and touches only notes whose source fragment this run's privacy screens admitted, since the archived path, which carries that fragment's title, is reported back. A note naming no source fragment stays where it is. The CLI prints `Decision notes archived (N): …`; MCP lists the archived paths in `report_paths` after the written ones.

The move never lands on an occupied path. A filename is not an identity here either, so if the destination folder already holds a note of that name the mover takes the next free collision ordinal (`-1`, `-2`, …) rather than replacing it — the note already there is left byte-for-byte alone, whoever wrote it. Unlike a fresh draft, a move claims no existing note as its own: even a note recording the same source fragment is a *second* decision, with its own `id` and its own prose, and is stepped over rather than refreshed. The ordinal cannot creep, because a move frees its old name as it takes the new one: a decision shuttled between `Active/` and `Archive/` reclaims `<date>-<sanitised-title>.md` on every leg. If every probed name is taken the move raises `RuntimeError` **before** the `status` rewrite, so a failure leaves the note exactly where and as it was.

The frontmatter follows `creek.models.Decision`: `id`, `title`, `status`, `opened`, `decided`, `frequency_context`, `wavelength_phase_at_opening`, `relevant_threads`, `relevant_praxis`, `options`, `criteria`, `outcome`, `tags`. The opening wavelength phase is captured at draft time and is **never** rewritten by later phase advances — the historical record matters more than tidying the frontmatter.

---

## Detection (DecisionDetector)

A decision is a model's judgment (#2160, epic #2155). `generate_decisions`
sends every admitted fragment not already captured by a note to the vault's
`classification` model route (`creek/generate/liminal_judge.py`), ten to a
prompt, each with its title and an excerpt of its body, and asks whether the
writer is in the middle of a decision of their own. A fragment is a candidate
only where the model says so, and the candidate carries the model's own
one-line reason (softened by the §12.4 guard below), the model's name
(`judged_by`) and `detection_method: model`. The title keywords, the
`praxis_potential`/`confidence`/frequency-pair pattern and the fixed
0.6/0.7/0.9 confidences are deleted.

The privacy screens run first: the tier ceiling and the unconditional
intimate screen, so no intimate body reaches any model. A fragment the model
judged *not* a decision is recorded in
`00-Creek-Meta/State/decision-judgments.json` (its id and the SHA-256 of the
body it read) and not sent again until its body changes. With fragments to
judge and no reachable model, or a failed call, the report refuses and writes
nothing: `creek report --type decisions` exits 1 saying so, and MCP
`creek.report` answers `no model available to judge the report` (or `the
report's judgment failed`).

Each candidate captures `wavelength_phase_at_detection` and the active `frequency_context` so the eventual Decision note can preserve the felt-sense of when the question first surfaced.

---

## Drafting (`create_decision_note`)

`DecisionDetector.create_decision_note(candidate, vault_path)` writes a draft to `08-Decisions/Active/<date>-<sanitised-title>[-N].md` with:

- `status: sensing`
- `opened: <today, LA-tz>`
- `wavelength_phase_at_opening` carried over from detection
- a body skeleton with `## Source Fragments`, `## What Is Being Decided` (the model's reason, with the options the note mentions), `## Options`, `## Criteria`
- two `_Option 1_` / `_Option 2_` placeholders the user fills in

`[-N]` is a collision ordinal, and it appears only on the second and later notes
that want the same name — the ordinary one-decision-per-title case still gets
`<date>-<sanitised-title>.md`, and no existing note is renamed, so `[[wikilinks]]`
keep resolving. A title is not an identity, so the path is resolved by ownership:
`-1`, `-2`, … are probed until one is free or already records this candidate's
source fragment, and a note belonging to a different fragment is never
overwritten (a vault damaged by the previous unconditional write heals on the
next run, the displaced source taking the next free ordinal). The disambiguator
is a bare integer on purpose — no identity-derived string belongs in a filename.

The file is human-edited from there. Status advances are operator-driven, not automatic; the decisions pass only files a note the operator completed (see Lifecycle).

---

## §12.4 anti-manipulation guardrails

`soften_directives(text)` strips directive, urgency, and scarcity framings from every reason a model gives before a Decision note records it (#2160; it guarded the context gatherer, deleted with its Jaccard matching because nothing called it). The patterns and replacements are defined in `_DIRECTIVE_REPLACEMENTS`:

| Pattern (case-insensitive) | Replacement |
|---|---|
| `you should` | `one option is to` |
| `you need to` | `one possibility is to` |
| `you must` | `one possibility is to` |
| `the best option` | `one option` |
| `the right choice` | `one possibility` |
| `it's clear that` | `one reading is that` |
| `obviously` | `from one perspective` |
| `act now` | `act when it feels right` |
| `before it's too late` | `when the moment feels right` |
| `last chance` | `a moment that is present` |
| `this is permanent` | `some considerations include` |
| `this is irreversible` | `some considerations include` |

The contract is one-way: guardrails only **soften** language. A future PR that adds new directive patterns must extend `_DIRECTIVE_REPLACEMENTS` (and a regression test) so the guardrail keeps working as the model the system reads from changes.

These guardrails are tested in `tests/test_decisions.py`; any change to `_DIRECTIVE_REPLACEMENTS` shows up there.

---

## Re-opening behaviour

The lifecycle is conventionally one-directional: a decision in `enacted` or `reflecting` lives in `Archive/`. To re-open, advance the same `decision_id` back to `committing` (or earlier) — `update_decision_phase` will move the file from `Archive/` back into `Active/` and update the `status` frontmatter field. There is no re-open prevention guard; the file move is the audit trail.

`opened` is preserved across phase changes; `decided` is set when the operator transitions to `enacted` (the model permits `None`, so a re-opened decision can leave `decided` empty until it commits again).

---

## CLI route

```bash
creek report --type decisions --vault ~/Obsidian/Creek-Vault
```

Drives the detector across `01-Fragments/`, drafts notes for newly-detected candidates under `08-Decisions/Active/`, and refreshes the context block (with guardrails applied) on every Active decision. See [`generation.md`](generation.md#reports) for the shared `--type` table.

---

## See also

- [`generation.md`](generation.md) — broader generation surface, including `report --type decisions`.
- [Ontology §12](../../docs/Ontology/creek_ontology_agent_prompt.md) — full spec.
- `creek/models.py:Decision`, `DecisionStatus`, `DecisionCandidate` — frontmatter schema.
