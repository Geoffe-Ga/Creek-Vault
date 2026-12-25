# Linking

`creek link` connects fragments along three axes:

| Linker        | Surfaces       | Backed by                                  |
|---------------|----------------|--------------------------------------------|
| `embeddings`  | **Resonances** | `sentence-transformers` cosine similarity. |
| `threads`     | **Threads**    | Sliding-window union-find over timestamps + embedding similarity. |
| `eddies`      | **Eddies**     | Density-based clustering on the resonance graph. |

The `temporal` method was deleted in [#2159](https://github.com/Geoffe-Ga/Creek-Vault/issues/2159): it scored pairs by a hand-weighted label score and wrote nothing. Every stage now writes a model-backed result or refuses.

You can run a single linker or all of them. Most users run all three after every classification pass:

```bash
creek link --vault ~/Obsidian/Creek-Vault --method embeddings
creek link --vault ~/Obsidian/Creek-Vault --method threads
creek link --vault ~/Obsidian/Creek-Vault --method eddies
```

## Resonances (embeddings)

`creek.link.embeddings.EmbeddingLinker` encodes each fragment's text and emits a resonance edge whenever the cosine similarity meets or exceeds `EmbeddingsConfig.similarity_threshold` — a pair sitting exactly on the threshold resonates.

### What is embedded on each route

The text depends on the route, and is defined once in `creek/embedding_text.py` (`recipe_for_route` in `creek/link/embeddings.py` holds the table):

| Route | Embedded text | Why |
|---|---|---|
| `local` (the sentence-transformer on a self-hosted vault) | The title, a blank line, then the first 1,000 characters of the body, whitespace collapsed and cut back to a word boundary (#2313). | Nothing leaves the vault (ADR-0004), so same-titled fragments, such as a chat export's many `messages`, get vectors of their own. |
| `pool`, and every `request_key:*` route (a managed vault) | The title alone. | Whether a body excerpt may leave a managed vault is the owner's decision, #2314. |

The similarity threshold is unchanged (0.75, tuned on titles; ADR-0004). Longer texts may move MiniLM's cosine distribution, which has not been re-measured.

**After an upgrade.** A cached vector embedded from the title alone stays in use until the pass replaces it (a *due* vector): the next `creek link --method embeddings` re-embeds those fragments a checkpoint batch at a time, fragments with no vector first, and a stopped run keeps the rest. Until then the run summary says how many served vectors are still from titles (`N served vector(s) still from titles alone, due a re-embed`). The Writing Desk and reflection grounding serve a due vector too, so they spend no live embed on it. `--rebuild` drops the cache and re-embeds everything, as before.

> **Resonance edges are not persisted.** They are computed in memory, counted, and dropped. There is no resonance writer anywhere in the codebase and `Fragment` has no `resonances` field — only `threads` and `eddies`. The only thing `--method embeddings` writes is the vector cache at `00-Creek-Meta/embeddings.parquet`, which the `threads` and `eddies` linkers then reuse. Earlier revisions of this page documented a `links: resonances:` frontmatter block; no version of Creek has ever written one. Persisting resonances is unbuilt work, not a regression.

### Reading the run summary

`creek link --method embeddings` reports three counts, and they legitimately differ:

| Count      | Meaning                                                                        |
|------------|---------------------------------------------------------------------------------|
| `scanned`  | Fragments loaded from the vault — the corpus size.                              |
| `computed` | Vectors the local model actually produced this run — cache misses only.         |
| `cached`   | Rows in `00-Creek-Meta/embeddings.parquet` after the run.                       |

`computed` is zero on a warm cache — that's normal, not a failure. It's the number this line used to report as "embedded" regardless of whether the model did anything. `cached` is the whole cache rewritten from fresh hits plus any newly-computed vectors, so a fully warm run reports the entire corpus under `cached` while `computed` sits at zero.

`no vectors written` after a run that reports vectors `computed` means the cache write itself failed — check the log for the warning. Linking still succeeded and the resonance count is still accurate; the only cost is that those vectors get recomputed next run instead of served from cache. On an empty vault, `no vectors written` just means there was nothing to cache.

### Tuning

Defaults are tuned for the `all-MiniLM-L6-v2` model. If you switch models, recalibrate via `embeddings.similarity_threshold`:

| `similarity_threshold` | Effect                                                    |
|------------------------|-----------------------------------------------------------|
| 0.85+                  | Tight — surfaces only near-paraphrases.                   |
| 0.75 (default)         | Balanced — finds genuine semantic connections.            |
| 0.65                   | Loose — pulls in distant relatives; expect noise.         |

## Threads

A **thread** is a chain of fragments that span a topic across time. `creek.link.threads.ThreadDetector` slides a window over the timestamped fragments, joins two fragments when the cosine similarity of their embeddings exceeds `thread_similarity_threshold`, and writes a thread note under `02-Threads/{Active,Dormant,Resolved}/` for each connected component.

Configuration (from `LinkingConfig`):

```yaml
linking:
  thread_window_days: 30                    # sliding window for pairing
  thread_similarity_threshold: 0.6          # cosine a pair must exceed to union
  thread_min_fragments: 3                   # minimum fragments per thread
  thread_split_similarity_step: 0.1         # tightening step when over the ceiling
```

Similarity is the only join. There is no frequency-label gate and no frequency-only fallback: a fragment without a vector joins no thread, and a `threads` pass with no vector at all is refused (`inference_unavailable` on `/v1`).

**How the pairs are measured** (#2299). The in-window pairs are compared a tile at a time — a float32 matrix product of up to 512 anchors against up to 2,048 candidates, scaled by each row's inverse norm — not one pair at a time in Python. The window is the same `t_b - t_a > thread_window_days` test as before, on integer microseconds. A matrix product rounds differently from the old per-pair `np.dot`, so a pair whose tile cosine lies within `(8d + 24) × 2⁻²⁴` of the threshold (about 5e-4 at 1,024 dimensions, twice the worst-case error of both computations), or that involves a zero, non-finite or extreme-norm vector, is measured exactly as before and keeps the same side of the strict threshold. Thread output is unchanged.

**Nothing-changed passes reuse their windows.** Windows are anchored on fixed time buckets one window wide. Each bucket's joins are remembered beside the vector cache in `00-Creek-Meta/embeddings.parquet.threads.json`, keyed by a digest of its members' ids, instants and vectors, the threshold and the window width. A pass reuses every bucket whose key it finds and computes only the rest, so a nothing-changed pass computes no similarity and a new fragment recomputes at most the two buckets it touches. The memo holds digests and member offsets, never an id, title or vector; a missing or damaged memo is ignored and every bucket runs.

Threads are **directional** (oldest → newest) and have a **terminus** — the most recent fragment. The `creek mine` strategy `thread-terminus` uses these as essay seeds (a thread that's gone quiet often means there's a synthesis waiting to be written).

## Eddies (density)

An **eddy** is a tight cluster in the resonance graph. `creek.link.eddies.EddyDetector` runs density-based clustering and writes one note per cluster under `03-Eddies/`. Where threads are *temporal*, eddies are *non-directional*: many fragments densely linked to each other, possibly years apart.

Configuration (from `LinkingConfig`):

```yaml
linking:
  eddy_eps: 0.3                   # max cosine DISTANCE for a DBSCAN neighbour
  eddy_min_samples: 5             # neighbours needed to be a core point
  eddy_correlation_threshold: 0.3 # above this |Spearman|, it's a thread, not an eddy
  eddy_min_fragments: 5           # minimum cluster size
  eddy_split_eps_step: 0.05       # tightening step when over the ceiling
```

### Tuning eddy density

| `eddy_eps` | Effect                                                            |
|------------|-------------------------------------------------------------------|
| 0.20       | Tight — an edge only at cosine ≥ 0.80; many small, sharp eddies.   |
| 0.30 (default) | Balanced — an edge at cosine ≥ 0.70.                          |
| 0.40       | Loose — an edge at cosine ≥ 0.60; expect large, diffuse eddies.    |

Eddy ids are **content-stable**: derived from the sorted member fragment ids, so re-detecting the same cluster over the same corpus produces the same id and therefore updates the same page instead of minting a new one. A membership change deliberately yields a new id — a different membership is a different eddy.

## Message streams and cluster size

Both detectors assume a corpus whose clusters are separated by low-density regions. A continuous chat stream is not such a corpus: short messages from one channel are semantically homogeneous and temporally unbroken, so the epsilon-graph over them is one connected component and the sliding windows chain end to end. Left alone, an entire message corpus collapses into a single eddy and a single thread — whatever thresholds are chosen. Full reasoning: [ADR-0008](architecture/ADR/0008-bounding-cluster-degeneration-in-message-streams.md).

Three mechanisms bound this.

**Segmentation.** Before any similarity graph is built, fragments from a `stream_platforms` platform are cut into conversation episodes and clustered independently. Every other fragment shares one domain, so cross-source eddies and multi-year threads over long-form material are unchanged.

```yaml
linking:
  stream_platforms: [discord, email]   # [] disables segmentation entirely
  stream_episode_max_gap_hours: 24     # silence that ends an episode
  stream_episode_max_span_days: 30     # backstop for a never-idle channel
```

**Naming.** Titles come from TF-IDF-scored distinctive terms, so a term carried by most of the corpus can never become a title. When suppression leaves no term standing — the normal outcome for identically-titled messages — the cluster is named structurally from its dominant source and date span, e.g. `Aspiring Drag Queens, Mar 2023`. Titles are made unique within a run, since a page title is interpolated straight into a `[[wiki-link]]`, and every generated page now carries a non-empty `description`. The title is also the page's file name, because that is what Obsidian opens when a link is clicked, so it holds no character a file name can't, and no eddy takes a thread's title (#2455). A page from before that, if you haven't edited it, is saved again under its title by the next pass that finds its cluster.

**Cluster-size ceiling.** A guardrail, not the cure:

```yaml
linking:
  cluster_size_ceiling: 500       # never split below this many members
  cluster_max_fraction: 0.10      # max share of the corpus; 1.0 opts out
  cluster_split_max_depth: 3      # re-clustering rounds; 0 disables splitting
```

The effective ceiling is `max(cluster_size_ceiling, floor(corpus_size × cluster_max_fraction))`, so ordinary vaults never trip it. A cluster over the ceiling is re-clustered at a tighter `eddy_eps` / `thread_similarity_threshold`; one that is still oversized after the budget is spent is **discarded to noise** — its members carry no `eddies:` / `threads:` link at all. Each discard logs a `WARNING` naming the domain and the size, and the count is reported by `creek link`.

## Synchronicities

`creek.generate.synchronicity.SynchronicityDetector` (run via `creek report --type synchronicity`) flags resonance edges that are **surprising** — fragments from very different sources or registers that the embeddings consider similar. These are the most interesting findings in practice; they often surface unconscious connections between, say, a therapy reflection and a software design note. Output lands in `10-Liminal/Synchronicities/`.

The exact criteria for "surprising" — cosine similarity > 0.9, different source types, > 30 days apart, and "still working on X"-style status updates filtered out — live in [`emergence.md`](emergence.md) alongside the other §10 emergence sub-systems.

## Reading the graph

Every linker writes both directions of every edge. The fragment frontmatter shows local neighbours; the thread / eddy notes show connected components; and `creek report --type linking` prints aggregate statistics:

```
Resonances:        12,431 edges across  3,206 fragments
Threads:                89 chains, longest: 47 fragments
Eddies:                 26 clusters, largest: 312 fragments
Synchronicities:       143 surprising edges
Mean fragment fan-out: 7.7
```

`creek link` itself also reports the largest cluster it emitted, which is the one number that tells you whether detection degenerated:

```
17 eddy(ies) detected, 17 eddy file(s) written to 03-Eddies/, 4120 fragment(s)
updated with `eddies:` wiki-links, largest cluster: 312 fragment(s).
```

Re-clustering and discards are only mentioned when they happened:

```
… largest cluster: 480 fragment(s), 2 oversized cluster(s) re-clustered,
61 fragment(s) discarded as unsplittable.
```

## What `creek process` runs

`creek process`'s link stage is not a fifth linker — it calls the same `run_link` entry point this page documents, twice, in this order:

```
creek link --method eddies      # then
creek link --method threads
```

Three consequences worth knowing:

- **`embeddings` is not run.** It persists nothing a subsequent stage needs: the vector cache it would warm is written by the `eddies` pass anyway. Running it would only add the O(n²) `find_resonances` pass for a result nothing can store. Run `creek link --method embeddings` explicitly if you want the resonance count reported.
- **The scope is the whole vault, not the files you just ingested.** `run_link` reloads every fragment under `01-Fragments/`, which is the only way a new note can join an eddy of older notes and the only way membership-derived cluster ids stay coherent. The cost is one DBSCAN pass plus one union-find pass per `creek process`.
- **The two calls stay two calls deliberately.** Frontmatter is rewritten from the whole in-memory fragment model, so a stage that ran off a shared, once-loaded fragment list would overwrite the other stage's wiki-links with an empty list. Each call re-reads what the previous one wrote.

### Stale pages on a growing corpus

Eddy and thread ids are derived from their sorted member fragment ids. That is what makes re-running idempotent on an *unchanged* corpus — the same membership re-mints the same id and the same filename. But when membership changes (you ingest one more note into a cluster) the id changes too, so a **new** page is written and the previous one is left behind. With `creek process` on a schedule these accumulate.

The pass that writes the new page also takes the old page's link off its members ([#1381](https://github.com/Geoffe-Ga/Creek-Vault/issues/1381)). It does so only when every fragment citing the old page is now in a cluster that has a page. A fragment that fell out of every cluster keeps its link, and then so do the others, because a title is as private as the most private fragment citing it. Pages written before Creek recorded a digest of what it wrote (`generated_sha256`) keep their links too.

`creek lint` reports the page nothing cites as `orphan-compiled`. [`creek archive-superseded`](cleaning-and-purge.md#archiving-superseded-pages) moves it out of the way. No link pass, `creek process` run or schedule does that for you.

## Naming eddies and threads

A cluster's name is a judgment, so a model makes it ([#2159](https://github.com/Geoffe-Ga/Creek-Vault/issues/2159)). After detection, `creek.link.cluster_names` sends the vault's `classification` route short excerpts of up to eight members and asks for a two-to-six-word name. On `POST /v1/links` the writer's relayed key (contract `0.46`) is tried first. Each member's own privacy tier is checked before the prompt is built: an INTIMATE member is only ever shown to an intimate-eligible (local) route, so a cluster with INTIMATE members is named by the vault's local model when it has one, else from its other members, else not at all.

When no model could name a cluster (none configured or reachable, none allowed to see any member, or a failed answer), the page is still written and its members still linked. The title is a placeholder built from where and when the members came from, plus the cluster id so it is unique across runs (`Aspiring Drag Queens, Mar 2023 (eddy-1a2b3c4d)`), and the page is tagged `needs-name`. `creek link` reports `N page(s) left unnamed`, `creek.link` and `POST /v1/links` report `names_pending`, and the stage is recorded `partial`. The next pass with a model names the page, replaces the placeholder page and moves its members' links. A page that already has a name keeps it, and the model is not asked again.

## Cost / cadence

Embeddings run **locally** by default (CPU-only) and a 10k-fragment vault rebuilds in ~10–20 minutes. Re-running is cheap because embeddings are cached at `<vault>/00-Creek-Meta/embeddings.parquet` and only stale rows are recomputed.

## Common patterns

```bash
# After ingesting a big new export.
creek classify --vault ~/Obsidian/Creek-Vault --method llm
creek link     --vault ~/Obsidian/Creek-Vault --method embeddings
creek link     --vault ~/Obsidian/Creek-Vault --method threads
creek link     --vault ~/Obsidian/Creek-Vault --method eddies
creek report   --type synchronicity --vault ~/Obsidian/Creek-Vault

# After tuning the embedding threshold.
creek link --vault ~/Obsidian/Creek-Vault --method embeddings --rebuild
```
