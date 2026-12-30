# Emergence infrastructure

The Creek Ontology §10 carves out five emergence sub-systems — places where the vault is allowed to grow patterns the ontology itself does not predict. Each is implemented under `creek/generate/`, surfaced via `creek report --type <kind>`, and pinned by tests in `tests/`. This page documents the *exact* criteria that decide whether content is surfaced, so a missing pattern is recognisable as a bug rather than mistaken for intended behaviour.

> **FEAT-008** unifies all five subsystems under one verb: `creek lint`. The deterministic checks (broken wiki-links, orphan compiled pages, schema-skill size budgets, tags, compost) always run; the semantic checks (paradox, synchronicity, unnamed) run when `--since` is passed. See [`docs/lint.md`](lint.md) for the CLI surface and the non-negotiable "never resolve / never auto-create / never delete" rules. The legacy `creek report --type <kind>` entry points remain as thin wrappers.

The audit below maps each §10 criterion to its code path and test, so a future change that drifts from the spec lights up red.

| Spec | Module | Status |
|---|---|---|
| §10.1 Unnamed Digest | [`creek/generate/unnamed.py`](../creek/generate/unnamed.py) | ✅ implemented |
| §10.2 Paradox Preservation | [`creek/generate/paradox.py`](../creek/generate/paradox.py) | ✅ implemented |
| §10.3 Synchronicity Detection | [`creek/generate/synchronicity.py`](../creek/generate/synchronicity.py) | ✅ three criteria pinned, the fourth a model's judgment (#2238) |
| §10.4 Compost Tracking | [`creek/generate/compost.py`](../creek/generate/compost.py) | ✅ implemented |
| §10.5 Emergent Tag Garden | [`creek/generate/tags.py`](../creek/generate/tags.py) | ✅ implemented |

---

## §10.1 — Unnamed Digest

`UnnamedDigestGenerator` collects fragments under `10-Liminal/Unnamed/` (skipping the `Digests/` subfolder) within a seven-day window and writes a digest at `10-Liminal/Unnamed/Digests/<iso-year>-W<week>.md`.

| Criterion | Implementation |
|---|---|
| **Weekly cadence** | Digest filename is `<iso-year>-W<week>`; runs are de-duplicated by week. |
| **Embedding similarity within Unnamed** | Cosine similarity over embeddings of the notes' titles, made by the local model or, on a hosted vault asked through `creek.report`, on the route its link pass uses ([#2633](https://github.com/Geoffe-Ga/Creek-Vault/issues/2633)). An intimate title is never sent to a hosted route, and the digest says how many notes were left out. Threshold defaults to **0.7** (deliberately loose so faint clusters surface). |
| **Surface clusters** | Fragments are grouped by similarity; the digest renders one section per cluster with excerpts. |
| **Reflection prompt** | A non-prescriptive prompt asks what the clustered fragments share that the current ontology cannot express. |

CLI: `creek report --type unnamed --period weekly --vault <vault>`.

Each entry keeps its note's id beside the link, as a comment Obsidian does not show. When a note is purged, every digest that lists it is deleted ([Cleaning and purge](cleaning-and-purge.md#purge-right-to-be-forgotten)).

History persists to `00-Creek-Meta/Processing-Log/unnamed-history.json` so each run reports growth deltas. Each entry records the `tier_ceiling` it was taken under, and growth is only compared between entries at the same ceiling; an entry without one reads as `all`.

---

## §10.2 — Paradox Preservation

`ParadoxDetector` finds contradictory stances *across* fragments from the same person without resolving them. A paradox is **always** kept and **never** flattened — it is a data point about polygnostic experience, not an error.

A paradox is a model's judgment (#2160, epic #2155). Candidate pairs are fragments whose cached embeddings have cosine similarity of at least 0.7 (pairs at different structural levels only when `lint.paradox_cross_level` is on); the vault's `classification` model route reads each pair and says whether they take contradictory stances, naming the tension in one neutral sentence. Each passage's own tier is asked of the router before a prompt is built, so an intimate body only reaches an intimate-eligible route. The four label rules (opposite phase, opposite confidence on a shared thread, medicine-versus-toxic dosage, title contradiction keywords) are deleted.

Output: a note in `10-Liminal/Paradoxes/` linking both fragments, the model's tension, the model's name (`judged_by`), the more sensitive of the two fragments' `privacy_tier`s (#1506), and the `#paradox` tag plus shared frequency tags. CLI: `creek report --type paradox`. With no cached vectors it exits 1 (`no embeddings cached`); with candidates and no model it exits 1 too, writing nothing. `creek lint`'s paradox check now lists the recorded pairs rather than detecting any.

Re-running is idempotent (#1320) — a fragment pair already captured by an existing note is skipped, never rewritten, so a note you have annotated survives every later run. The key is the note's `fragments:` frontmatter, not its filename: the filename embeds the detection date, so before #1320 a weekly run left one copy of every paradox per calendar day. Vaults that already hold those copies are told so, by count and by path, on the next run — and nothing is deleted for you, because which copy carries your reflection is not a judgement the generator gets to make.

---

## §10.3 — Synchronicity Detection

`SynchronicityDetector` filters resonance pairs already discovered by the linking pass down to the candidates that meet **all three** criteria below; a model then decides which candidates are meaningful coincidences, and only those are written. The strictness is deliberate — synchronicities are reflective prompts, not knowledge links.

| Criterion (§10.3) | Pinned threshold |
|---|---|
| Semantic similarity strictly **>** 0.9 | `DEFAULT_SIMILARITY_THRESHOLD = 0.9` |
| Source types are **different** | `fragment_a.source.platform != fragment_b.source.platform` |
| Created **>** 30 days apart | `DEFAULT_MIN_TIME_GAP_DAYS = 30` |

§10.3's fourth criterion, "not obviously about the same project", was approximated by a regex status-phrase and proper-noun filter; #2160 deleted it rather than guess meaning from keywords, which left cosine as the only filter. Since #2238 the vault's `classification` model answers it: `LiminalJudge.coincidences` in [`creek/generate/liminal_judge.py`](../creek/generate/liminal_judge.py), on the paradox report's routes, per-tier admission (a fragment with no `privacy_tier` counts as `personal`) and strict-JSON verdicts, with the model pin as the admission test over MCP. With no model, no admitting route, or an unusable answer the report refuses and writes nothing (`creek report` exits 1; `creek fill` reports the step failed and carries on); it never falls back to the threshold alone, and the regex filter does not come back. A pair the model declines is not recorded and is asked again next run. The pinned values live in [`creek/generate/synchronicity.py`](../creek/generate/synchronicity.py); the regression tests in [`tests/test_synchronicity.py`](../tests/test_synchronicity.py) cover each criterion. A regression PR that loosens any threshold without updating both tests and this doc fails the build.

Output: `10-Liminal/Synchronicities/<id>.md` linking the pair, the cosine score, the time gap in days, the model's one-sentence `meaning` and `judged_by`, and a reflection prompt. CLI: `creek report --type synchronicity`. With two or more fragments and no cached vectors it exits 1 (`no embeddings cached`), since nothing was compared.

---

## §10.4 — Compost Tracking

`CompostTracker` surfaces threads, fragments, and projects that have died or been abandoned and writes a compost note that **preserves** rather than deletes. Three detection paths:

1. **Thread dormancy** — `last_seen` is older than `dormancy_days` (180 by default), or a `Thread.status` is `resolved`. `creek link` resolves every old thread by age, so the note says how long it has been quiet; only a thread resolved early says "Thread marked resolved" (#2573).
2. **A plan given up (FEAT-018, #2479)** — a model reads each note and answers plain questions about it: which plan it is about, whether that was finished, whether the writer means to go back to it, and whether it was dropped. Dropped, unfinished and not going back files it; answers that point both ways send it to `10-Liminal/Compost/Review/` for you to decide. Without a model, a similarity gate against example passages (`creek/generate/exemplars/compost.yaml`) stands in, and everything it finds goes to that review folder. The gate used to choose what the model read, and let through almost nothing: of twelve made-up notes about abandoned plans the closest scored 0.38 against a floor of 0.6.
3. **Project silence** — a tag appears in at least `project_min_fragments` fragments but has not been mentioned for more than `project_gap_days`.

Privacy: intimate-tier fragments are skipped by default (never sent to the model or the similarity gate), respecting the same policy as `creek.classify.privacy_filter`. Fragments carrying `paradox` in `emotional_texture` are skipped too — paradoxes are contradiction-holding notes by design, not compost candidates. Since [#1210](https://github.com/Geoffe-Ga/Creek-Vault/issues/1210) that is the only field consulted: `emotional_texture` is where the ontology spec puts the marker and where the classifier writes it, so a bare `paradox` entry in `tags` no longer withholds a fragment.

Configuration lives under `compost:` in `creek_config.yaml`:

```yaml
compost:
  embedding_threshold: 0.6       # without a model: how close to an example
  llm_verification: true         # false: never use a model for this
  review_queue_relpath: "10-Liminal/Compost/Review"
  skip_paradox: true
  exemplars_relpath: null        # null → packaged default
```

The compost note records:

- **What the idea was** — title plus one-paragraph summary.
- **Why it composted** — the model's one-sentence reason (or the similarity, when no model is used).
- **What energy / insight it contained that may still be alive** — unresolved questions, active frequencies.
- **Links to referencing fragments** — wiki-links so the compost stays reachable.
- **Where the judgment came from** — `verifier_reasoning` holds the model's reason, or `embedding_similarity` the score when no model was used, so you can check a decision later.

Output: `10-Liminal/Compost/<date>-<sanitised-title>[-N].md` (canonical) or the same filename under `10-Liminal/Compost/Review/` (ambiguous, awaiting triage). `[-N]` is a collision ordinal, present only on the second and later notes that want the same name; a title is not an identity, so the path is resolved by ownership — `-1`, `-2`, … are probed until one is free or already records this candidate's source — and a note recording a different source is never overwritten. The ordinal is a bare integer on purpose: a project candidate's source id *is* its tag, which can be intimate-derived, and no identity-derived string belongs on the filesystem.

Detection (#882): `creek compost scan [--vault PATH] [--no-llm] [--dry-run] [--yes]`. It counts what there is to read and says how many calls that is, one for each note, then asks before the first one if you are at the keyboard. `--dry-run` stops after the count. Each note is filed as it is judged, and a note the model says no about is remembered by a digest of its text (`00-Creek-Meta/State/compost-judgments.json`), so a second scan reads only what is new or changed and a scan you stop carries on where it was. A note the model gives no usable answer about is counted and asked about next time; three in a row stop the scan. With `--no-llm` everything found goes to the review folder: a resemblance is a suspicion, not a finding. Without `--no-llm` a missing model is a refusal, because this command writes to the vault. Intimate notes never reach a model.

Config: `compost.llm_verification: false` is the standing form of `--no-llm`. `compost.embedding_threshold` (or `--embedding-threshold`) and `compost.exemplars_relpath` (vault-relative, like `compost.review_queue_relpath`) shape the search without a model and are not read with one.

Cleaning older notes (#1403): `creek compost rewrite [--vault PATH] [--apply] [--yes]`. Scans before #1311 could name intimate and paradox fragments in a note's filename, frontmatter and body, and no later scan repairs one, because its source already counts as composted. This command lists what is wrong in `10-Liminal/Compost/` and the review queue, and changes it only with `--apply`: a note that would not be written today is removed, one that names a fragment it should not is rebuilt from the others, one whose source was retitled is renamed, and the report is brought up to date. A note you edited is listed and never changed, and so is one whose source or fragments are no longer in the vault. No model or embedding runs.

`creek fill --with-compost` then regenerates `10-Liminal/Compost/_Compost-Report.md`, the Dataview overview across whatever the scan filed.

Calibration (FEAT-028): `creek compost calibrate [--fixture FIXTURE.yaml] [--json PATH] [--floor-recall 0.8] [--floor-precision 0.85] [--no-verifier] [--vault PATH]`. `--vault` picks whose `creek_config.yaml` names the models; without it, the working directory's. Puts each entry to the model, as a scan does, or with `--no-verifier` to the similarity gate, against a hand-labelled fixture (default: `tests/fixtures/compost-calibration.yaml`, 20+ positives × 20+ false-positive-risk negatives) and reports recall, precision, F1, false-positive rate, and per-stage hit counts (embedding-passed / verifier-yes / verifier-no / routed-to-review). `--floor-recall` and `--floor-precision` exit non-zero on a regression so a CI job can gate on detector quality. `--no-verifier` runs embedding-only for offline calibration.

---

## §10.5 — Emergent Tag Garden

`TagGardenGenerator` maintains `00-Creek-Meta/Tag-Garden.md` and a per-run history at `00-Creek-Meta/Processing-Log/tag-history.json`.

| Criterion | Implementation |
|---|---|
| List all tags in use with counts | Vault scan computes `{tag: count}`. |
| Highlight tags that are growing rapidly | History delta against last run; `new_tags` and `growing_tags` reported separately. |
| Flag tag clusters that may indicate a new Thread or Eddy | Co-occurrence analysis surfaces clusters above a configurable threshold. |
| Quarterly suggestion of consolidation / splits | The CLI accepts `--period quarterly`; tag-similarity (SequenceMatcher) suggests consolidations when two tags overlap > 0.85. |

Output: `00-Creek-Meta/Tag-Garden.md`. CLI: `creek report --type tags --period quarterly`.

---

## Pinning the thresholds

Every numeric threshold above is pinned by a regression test in `tests/`. Changes to:

- `DEFAULT_SIMILARITY_THRESHOLD` (synchronicity)
- `DEFAULT_MIN_TIME_GAP_DAYS` (synchronicity)
- The Unnamed-Digest similarity floor (0.7)
- The Tag-Garden growth detection deltas

require the corresponding test and this doc to move together. If you find a §10 criterion you cannot locate in code, open a GitHub issue (use a `BUG-*` prefix in the title so the design-trace lineage stays grep-able) rather than letting the gap go un-tracked.

---

## See also

- [`generation.md`](generation.md) — `creek report --type` table.
- [Ontology §10](../../docs/Ontology/creek_ontology_agent_prompt.md) — full spec.
- [`linking.md`](linking.md) — embedding linker that feeds the synchronicity and unnamed-digest detectors.
