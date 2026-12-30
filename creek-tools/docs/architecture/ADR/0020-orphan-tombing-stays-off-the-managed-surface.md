# ADR-0020: Orphan tombing stays off the managed surface

- **Status**: Proposed. An agent wrote this record for #2241, which asks for the
  decision to be written down; the owner accepts or replaces it.
- **Date**: 2026-12-02
- **Driving issue**: #2241 (a managed vault cannot fill five Liminal folders),
  found by the every-folder lane of #2185.

## Context

`10-Liminal/Orphaned` holds units a source no longer contains. Only a
directory ingest fills it: `creek ingest` (and `creek sync`, which drives
one) walks a whole source, and `creek.ingest.pipeline.tomb_missing_units`
soft-tombs each ledgered unit the walk did not see, moving its fragment into
`Orphaned` so a unit that reappears can be restored with its id (#674,
#1577).

A managed vault is reached only through `/v1` and MCP. Nothing reaches it as
a directory. Each unit arrives as one named document: `POST /v1/uploads`,
`PUT /v1/journal-entries/{external_id}`, the Drive connector, or MCP
`creek.journal` and `creek.upload`. A unit leaves only when its owner says so:
`DELETE /v1/journal-entries/{external_id}` purges the fragment, its ledger rows
and its embedding, and leaves a content-free withdrawal tombstone (#1799,
#2233). The every-folder lane (#2185) therefore lists `Orphaned` in
`_CLI_ONLY`.

## Decision

Orphan tombing is not added to the managed surface. `10-Liminal/Orphaned`
stays a folder that only the CLI fills, and the lane keeps it in `_CLI_ONLY`
with this record as its reason.

1. **There is nothing to diff.** Tombing compares a full pass over a source
   with the ledger. A managed vault never receives a full pass, so "a unit the
   source no longer has" cannot be observed. A route that tombed on a partial
   view would orphan every unit the caller did not happen to resend.
2. **Removal is explicit, and it is erasure.** On a managed vault, a unit the
   owner no longer wants is withdrawn, and withdrawal must leave no copy.
   Moving the fragment into `Orphaned` instead would keep the words the owner
   asked to remove, which contradicts the withdrawal contract.

## Consequences

- `10-Liminal/Orphaned` stays empty on a managed vault. That is the correct
  state, not a gap.
- A future managed source that does deliver whole passes, such as a Drive
  folder sync that re-lists a folder, would reopen this record. It would need
  its own ledger scope so a pass can tomb only what that source previously
  delivered.
- The lane's `_CLI_ONLY` entry for `Orphaned` names this record. Since contract
  `0.68` (#2611) that entry is the folder's mark in
  `creek/vault/folder_writers.py`, and `GET /v1/pipeline/status` serves it as
  `command_line_only: needs_whole_source`.
