# ADR-0019: A managed vault carries a whole digital life within a 50,000-fragment envelope, and is operator-readable under access safeguards

- **Status**: Accepted (owner decisions, 2026-11-30)
- **Date**: 2026-11-30
- **Decider**: Geoff Gallinger, repository owner. He answered a decision
  sheet on 2026-11-30 and two follow-up questions the same night: the
  50,000-fragment envelope (decision 1) and operator access (decision 5a).
  The answers are recorded in #2209 and in the "Owner decisions (2026-11-30)"
  tables of epic #2188 and of
  [Geoffe-Ga/adepthood#3863](https://github.com/Geoffe-Ga/adepthood/issues/3863).
  An agent wrote this record down; it decided nothing.
- **Driving issue**: #2209; epic #2188.
- **Amends**:
  - [ADR-0014](0014-provider-managed-custody-for-ordinary-fly.md), by an
    appended section: the ciphertext-only target recorded at lines 117-119
    (as of `79787ae7`) is withdrawn for the managed vault.
  - [ADR-0013](0013-demand-provisioned-vault-lifecycle.md), by a dated note
    on the word "confidential", the allocation (Decision 3) and the fleet
    target (Decision 7).
  - The D04 record,
    [`docs/decisions/2026-10-06-d04-local-model-capacity-envelope.md`](../../../../docs/decisions/2026-10-06-d04-local-model-capacity-envelope.md),
    by a dated note: the allocation item is answered and the envelope is set.
  - [ADR-0017](0017-release-pilot-budget-15-allocations-usd-60.md) is
    cross-referenced only. Its cap of 15 live allocations is unchanged.
- **Paired record**:
  [adepthood ADR 0011](https://github.com/Geoffe-Ga/adepthood/blob/main/docs/adr/0011-vault-use-case-and-capacity.md)
  ([Geoffe-Ga/adepthood#3877](https://github.com/Geoffe-Ga/adepthood/issues/3877)),
  which amends adepthood ADR 0009 and ADR 0007 to match.

## Context

Before 2026-11-30 no document fixed how large a Corpus is, how long an
import may take, how many vaults to design for, or what a managed vault is
once keys are held by the user.

- ADR-0014's 2026-10-07 supersession section (lines 117-119 at `79787ae7`) records a
  decided target that journal content reach a managed vault "only as
  ciphertext" under the person's key, which the vault "would store and sync
  ... without being able to read it". A vault that holds only ciphertext
  cannot classify, link or reflect while the person is away.
- ADR-0013 Decision 3 (lines 113-115 at `79787ae7`) leaves CPU, memory and volume size as
  "configurable driver policy". The D04 record lists "keep
  `shared-cpu-1x / 1024 MB` or resize" as a pending owner decision.
- ADR-0013 Decision 7 (lines 170-172 at `79787ae7`) sets review triggers at 500 activated
  vaults and 1,000 provisioned volumes, with no design target below them.

**What was measured** (2026-11-30, at `b2ee777`; the full table and its
caveats are in epic #2188). On a synthetic vault with the production
dependency set, one pinned core and no model call, a full pass over 13,000
fragments cost 332 CPU-seconds, about 1 h 51 min of wall time at the 5% duty
cycle. `eddies` peaked at 1,065 MB of resident memory. These are lower
bounds, and `temporal` and `threads` are measured in their worst (single
ingest instant) case.

## Decision

The owner's answers, numbered as on the decision sheet, all dated
2026-11-30. Each item names the sub-issues that implement it.

1. **What a Corpus holds: a whole digital life** (ChatGPT, Claude and Discord
   histories, Obsidian vaults, Drive folders). **Envelope: 50,000 fragments
   per managed vault**, confirmed in the follow-up. The figure is to be
   measured by the capacity harness of #2205 and replaced by its committed
   report where they differ. Epic #2188 states it at 1,024 dimensions on
   1,024 MB. Implemented by #2189, #2190, #2193 (memory and rewrite costs),
   #2199 to #2201 (index and incremental passes) and #2205.
2. **Time to usable after an import: by tomorrow.** The import is handed off;
   the app says when it is done. Jobs therefore run for hours unattended and
   must resume: #2203 (a job interrupted by a restart resumes at the next
   start) and #2202 (a pass takes the content lock per batch). The Machine
   staying up for a job is #2204, still open.
3. **Who needs a vault: an opt-in depth.** The vault is not on the journal
   floor's critical path. The Adepthood side records what follows for its
   floor.
4. **Fleet to design for: about 100 activated vaults.** This is a design
   target. ADR-0013 Decision 7's review trigger at 500 stays, and ADR-0017's
   cap of 15 live allocations is unchanged until the owner raises it. The
   per-fleet control-plane costs are fixed by #2207, after #2195 and #2198;
   #2197 removes the cold-wake timeout mismatch.
5. **Where the reading happens: in the vault, any time.** The vault keeps
   working plaintext (or its own key), so background passes run unattended.
   ADR-0014's ciphertext-only target is withdrawn for the managed vault by
   the section appended to it; `provider_managed`, operator-readable custody
   continues to describe the managed vault.
5a. **Operator access: mitigate as far as possible.** The owner named a
   tamper-evident access log off the vault and visible to the owner; the
   owner notified of any operator or break-glass access; no standing shell
   or database access, break-glass only with a recorded reason; no
   plaintext in logs, traces or error reports; per-vault keys for data at
   rest; least-privilege roles. The work is epic
   [Geoffe-Ga/adepthood#3885](https://github.com/Geoffe-Ga/adepthood/issues/3885).
   Creek's part, listed by sub-issue in ADR-0014's appended section, is #2210
   (access log), #2211 (no plaintext in operator logs), #2212 (Fly API
   allowlist and body handling), #2213 (operator grants), #2214 (no standing
   Fly access), #2215 (snapshots) and #2216 (per-vault keys, later).
6. **What the vault is, physically: files plus a real index.** The folder
   stays the truth; a rebuildable sidecar index serves reads and passes
   (#2199, then #2200 and #2201). Against
   [ADR-0004](0004-embeddings-stay-local.md) and
   [`docs/linking.md`](../../linking.md): the embeddings cache remains a
   separate parquet (`00-Creek-Meta/embeddings.parquet`), and the new index
   is derived data beside it.
7. **Where heavy passes run: stay small, go incremental.** Keep
   `shared-cpu-1x` and 1 GB. The Machine is not resized, and pacing is
   permanent. This answers ADR-0013 Decision 3's allocation and D04's pending
   allocation item: keep. Implemented by #2189 to #2194 and #2201, and
   #2196 drops to P3 because no resize is planned.

**INTIMATE is unchanged.** Ordinary Fly still reports
`attested_confidential=false` and cannot receive INTIMATE over `/v1`
(ADR-0014, "INTIMATE remains local").

## Open and deferred

These are not decided by this record. Each stays open where it is filed.

- #2204: the vault owns its idle exit (`needs-spec`: Fly behaviour to
  confirm).
- #2206: embed a fragment's body, not only its title. Shipped for the local
  route (#2206, #2311 to #2313, noted 2026-12-11): it embeds the title and a
  bounded body excerpt, with no egress, so nothing changes on a managed vault,
  which has no local model. The hosted routes, `pool` and `request_key:*`,
  still embed titles: whether a body excerpt may leave a managed vault waits
  on the owner (#2314, a privacy call).
- #2208: a rolling converge on a vault-image release at 100 vaults
  (`needs-spec`: revisits owner decision R2-1).
- #2214, #2215 and #2216: no standing Fly access, snapshot retention, and
  per-vault keys under an external key service (each `needs-spec`).
- D04's other pending items (model and license, concurrency caps, the
  reflection protocol, and USD per account-month) stay pending, as does the
  real-hardware evidence plan of #1850.
- Where 100,000 fragments lands: epic #2188 estimates that classifying them
  with a model at five calls in parallel takes about 17 hours, so an import
  that size would continue over more than one night. The ceiling comes from
  #2205, not from this record.

## Consequences

- Every pass must be incremental, and memory must not grow with the total
  size of bodies. A pass at the envelope runs for hours at the 5% duty
  cycle, which is why jobs must resume (#2203) and why the Machine must stay
  up for them (#2204).
- The control plane is fixed for about 100 vaults without a hosting
  redesign. ADR-0013 Decision 7's triggers and ADR-0017's cap stand.
- An activated managed vault holds content its operator can read.
  `provider_managed` custody describes it, and the owner's mitigations, not
  a ciphertext target, are what limit operator access. No public claim may
  describe a managed vault's stored content as unreadable by the operator.
- Nothing here is a public claim. Each claim waits for adepthood B24
  ([adepthood#3076](https://github.com/Geoffe-Ga/adepthood/issues/3076)).
