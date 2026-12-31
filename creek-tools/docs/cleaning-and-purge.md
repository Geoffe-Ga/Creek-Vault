# Cleaning and purge

Two adjacent command groups and one command handle vault hygiene:

- **`creek clean`** — non-destructive maintenance: orphans, stale reviews, broken links, duplicates.
- **`creek archive-superseded`** — moves the thread and eddy pages a later link pass replaced out of the way. Deletes nothing.
- **`creek purge`** — destructive deletion (right-to-be-forgotten): fragments, sources, classifications, date ranges, the whole vault, and lines of a kept report.

`clean` finds problems and reports them. `purge` deletes things. They're separate tools because mistaking one for the other would be expensive.

`clean` has **no write mode at all** — no `--apply`, no `--fix`. Its scanners expose `scan()` and nothing else. Until #1039 the four scan subcommands each carried an `--apply` flag that printed a red `APPLY` banner and then changed nothing; the flag was removed rather than implemented. Acting on a `clean` report means running `creek purge`, by hand, on the entries you chose.

> Purge does best-effort deletion. It is **not** anti-forensic — modern SSDs and copy-on-write filesystems retain old block contents even after a successful unlink. See the [threat model](security/threat-model.md) for the full set of guarantees Creek does and doesn't make.

---

## Cleaning

### `creek clean orphans`

Identifies fragments with **zero incoming and outgoing links** that are older than N days. These are typically failed ingestions, single-shot notes that never connected to anything, or fragments whose links pointed to since-deleted siblings.

```bash
creek clean orphans --vault ~/Obsidian/Creek-Vault --age-days 30
```

Links are resolved by every name a page answers to — filename stem, frontmatter `title`, and each `aliases` entry — not by filename alone (#1225, the same fix #887 made for `broken-links`). A fragment linked as `[[Messages]]` credits the page whose file is `2020-09-26-Messages.md`, so it is not reported. A link that only points at its own file does not rescue the page from the list.

Output is a markdown report — orphans are not deleted automatically. Pipe the IDs into `creek purge fragment` if you want them gone.

### `creek clean stale-reviews`

Surfaces fragments that have been sitting in the review queue for longer than N days. Helps catch the long tail of "I'll classify that later".

```bash
creek clean stale-reviews --vault ~/Obsidian/Creek-Vault --age-days 14
```

### `creek clean broken-links`

Scans the vault for wiki-links pointing to nonexistent files — the same scanner and vault-wide scope as `creek lint`'s `broken-links` check; see [`lint.md`](lint.md#check-names) for the withheld report folders and why. Common causes: a target was renamed, a target was purged, a typo.

```bash
creek clean broken-links --vault ~/Obsidian/Creek-Vault
```

The report groups broken links by source file so you can fix them in batches. A source is any surveyed page, not only a fragment — a thread, a decision brief or a wavelength observation can carry a stale link too.

### `creek clean duplicates`

Runs the dedup sweep (`creek.clean.dedup`) and emits a review report. Two strategies are layered:

1. **Normalized exact-match** — strips whitespace and frontmatter, then compares hashes. Catches multiple ingests of the same export.
2. **Embedding-based near-duplicates** — flags fragments whose cosine similarity exceeds `DeduplicationConfig.semantic_threshold`. Catches paraphrased reposts.

```bash
creek clean duplicates --vault ~/Obsidian/Creek-Vault
```

Like orphans, dups are reported, not auto-deleted — you decide which copy to keep.

### `creek clean report`

Aggregate health summary: fragment count, orphan rate, broken-link rate, mean fan-out, review-queue depth, recent classification accuracy. Useful as a weekly check-in.

```bash
creek clean report --vault ~/Obsidian/Creek-Vault
```

---

## Archiving superseded pages

A thread or eddy that gains a note gets a new page, and its old page stays behind ([linking](linking.md#stale-pages-on-a-growing-corpus)). This command finds those old pages and moves them.

```bash
creek archive-superseded --vault ~/Obsidian/Creek-Vault           # list only
creek archive-superseded --vault ~/Obsidian/Creek-Vault --apply   # move them
```

A page is moved only when all of this holds:

- It is under `03-Eddies/` or `02-Threads/{Active,Dormant,Resolved}/`.
- Its `id` is `eddy-` or `thread-` and eight hex digits. `Eddy-Map.md` and `Thread-Index.md` are never moved.
- No fragment in the vault names it, in `eddies:`, `threads:` or its text. If a note cannot be read, nothing is moved, since what it cites is unknown.
- It is byte for byte what Creek wrote. Creek records a digest in each page it writes (`generated_sha256`). A page you edited is left where it is and listed. So is a page with no digest, because it was written before Creek recorded one.

**Where it goes.** `00-Creek-Meta/Archive/`, under the page's own vault path, so `03-Eddies/x.md` becomes `00-Creek-Meta/Archive/03-Eddies/x.md`. Its bytes do not change, so its header still says what it said about privacy. No report, draft, skill, lint check, link index or MCP read takes an archived page for a live one, so `creek lint` reports a link to one as broken. To bring a page back, move the file back. Each move is written to `00-Creek-Meta/Processing-Log/provenance.jsonl`.

**Erasure still reaches it.** A scoped purge scrubs links, ids and counts in an archived page as it does in a live one, and `creek purge vault` destroys the archive.

**Decision: it never runs by itself** ([#1381](https://github.com/Geoffe-Ga/Creek-Vault/issues/1381)). `creek process`, `creek link` and the scheduled passes do not call it. Moving a page of your vault is your step to take, and a schedule should not take it. Superseded pages are archived, not deleted, because one may hold something Creek could not tell was yours.

---

## Purge (right-to-be-forgotten)

`creek purge` is destructive. Every command:

1. **Refuses without confirmation** unless you pass `--yes`.
2. **Records an audit entry** by appending one JSONL line to `<vault>/00-Creek-Meta/audit/purge.jsonl` with the criteria, the affected fragment IDs, and the operator. The file is hash-chained — see [Audit trail](#audit-trail) for the integrity guarantees.
3. **Scrubs every reference** — wiki-links **and markdown links** pointing at the deleted fragment(s) are removed from every other `.md` file in the vault, and every word-boundary mention of the deleted fragment ID is replaced with the `[purged]` placeholder across YAML frontmatter (e.g. `source_fragments: […]` in drafts and mining ideas) and body text. The walk covers all `.md` files in the vault, including `04-Praxis/`, `05-Wavelength/`, `06-Frequencies/`, `07-Voice/Drafts/`, `08-Decisions/`, `09-Reference/`, `10-Liminal/`, and `00-Creek-Meta/Skills/` (deployed skill tree) — treat this list as illustrative, not exhaustive, when doing a post-purge audit. The reports you keep are the exception: see step 13. The compliance audit log itself (`00-Creek-Meta/audit/purge.jsonl`) is JSONL, not Markdown, and is intentionally excluded — `affected_fragments` in audit entries keeps the real ID for forensic reconstruction (GAP-004).

   A wiki-link is matched **the way Obsidian resolves one**, not by string equality against the title (#903). `[[secret title]]`, `[[SECRET TITLE#Heading]]` and `[[Secret Title#h|display]]` all reach `Secret Title.md`, and all three used to survive the purge with the private title intact. The scrub now finds every link with one bracket regex, strips the `#heading` and `|alias` suffixes exactly as `LinkIndex.resolve` documents its caller doing, and compares `casefold()` to `casefold()` — the same relation the link index falls back to. Two names are scrubbed, not one: the declared `title` **and** the filename stem, because this vault's paths are title-derived and `01-Fragments/Journal/2026-03-11 therapy session.md` is itself the private string.

   Three names are scrubbed, not two: the declared `title`, the filename stem, **and** every entry in the page's own `aliases:` list (#1622). The name set is taken from `creek.vault.links.page_names` — the same function the surviving-claimant scan reads *other* pages with — because asking a narrower question of the purged page than of every other page in the vault is precisely what left `[[Codename Raven]]` standing after a purge of a fragment declaring that alias.

   **Markdown links are matched on their target, never on their display text** (#1622). `[text](Secret%20Title.md)` is a vault link — it is the shape `BrokenLinkScanner` has always counted in the link graph — and it survived the purge with the private title in the URL. The target is normalised the way a vault path resolves to a page name: any `#anchor` or `?query` suffix is dropped, a `<...>`-wrapped target is unwrapped, the URL is percent-decoded (Obsidian writes `Secret%20Title.md` whenever it generates the link itself), the folder prefix and a `.md` extension are stripped, and what remains goes through the *same* exact-before-folded decision the wiki-link pass uses. Removals are counted separately, as `markdown_links_removed`, on the CLI and in the audit `outcome` line; `wikilinks_removed` / `references_scrubbed` keep meaning wiki-links only.

   An **unencoded space inside the target is part of the path**, not the end of it. CommonMark ends a destination at whitespace only when a quoted `"title"` follows, so `[t](Secret Title.md "note")` links to `Secret Title.md` while `[read them](Secret Title Notes.md)` links to `Secret Title Notes.md` — a different page, which the purge leaves alone. Reading the first whitespace-delimited token unconditionally (as `BrokenLinkScanner` does, where a wrong guess only miscounts) would delete an operator's live link to a page this purge never touched.

   Two things are deliberately **out of scope**, and both are pinned by test. An external link whose display text merely collides with the title — `[Secret Title](https://example.com/unrelated)` — is left byte-identical: it points at something the purge never touched, and the string it would leave behind is prose either way. Bare prose mentions of the title are likewise untouched; this step scrubs links plus word-boundary fragment-ID mentions, and widening it to arbitrary title text would make it a redaction pass rather than a link scrub. `creek redact` is the tool for that.

   A **surviving** page's own `aliases:` entry is never edited (#1622). An `aliases` entry names the page it is written on, so deleting one destroys a live page's declared identity rather than removing a reference to the purged one. The *link* spelled that way is still removed — the exact-case shelter subtracts the purged page's own spellings, so a survivor claiming the purged name cannot switch the primary scrub off — but the frontmatter stays byte-identical.

   The fold stops at exactly one place, and stopping there is the point. `LinkIndex.resolve` tries its **exact-case** index before the folded one, so when two pages differ only in case — one being purged, one surviving — `[[ALPHA]]` names the survivor while `[[Alpha]]` names the target. A link spelled the way a *surviving* page spells itself is left alone. Over-matching on this path destroys an operator's live link to a page the purge never touched, which is as unacceptable as leaving the private title behind; both directions are pinned by test. The shelter never covers the purged page's **own** exact-case spelling: it exists for a case variant, and letting it cover the page's own name would mean any other `.md` claiming that string — a sibling fragment titled the same thing, an intimate-body stub, an Adepthood staging file this purge deletes moments later — switched the primary scrub off and left `[[Secret Title]]` standing.

   The rewrite is **byte-level** (#948). `read_text`/`write_text` could not scrub a file that is not valid UTF-8 at all — the reference simply survived, in a file the audit log reported as clean — and on a file that *is* valid it applied universal-newline translation, so removing one wiki-link from a CRLF note silently converted every line ending in it. Reading and writing bytes removes both: the substitution moves the bytes it was asked to move and no others. Only the captured link *target* is decoded, and a target that is not valid UTF-8 cannot equal a title, so no lossy decode is ever performed and no U+FFFD is ever written.

4. **Removes embeddings** from `<vault>/00-Creek-Meta/embeddings.parquet` (GAP-001). Per-fragment / per-source / per-date-range purges drop matching rows; `creek purge vault` deletes the file outright.
5. **Sweeps the intimate-body stub** (GAP-012). `creek save` of an `intimate`-tier answer writes a title-only note and routes the full body to a stub under `10-Liminal/Compost/intimate-stubs/`, recording the link in the note's `saved_from.intimate_body_pointer`. Whenever a scoped purge (`fragment` / `source` / `daterange`) deletes a note carrying that pointer, it now follows the pointer and deletes the stub too, so the full intimate body does not survive the request. The pointer is resolved relative to the vault root; a missing/empty pointer, an already-deleted stub, or a pointer that resolves outside the vault are all tolerated as no-ops. The count of stubs removed is reported in the audit `outcome` entry as `intimate_stubs_removed`. (`creek purge vault` already removes the stub by wiping all of `10-Liminal/`.)
6. **Sweeps the staged Adepthood source** (#845, widened by #1023). The two Adepthood MCP write tools keep the raw material they were handed inside the vault: `creek.journal` stages each entry's full body as markdown under `00-Creek-Meta/adepthood/journal/`, and `creek.upload` stages each uploaded document's bytes verbatim under `00-Creek-Meta/adepthood/uploads/`. Both record that vault-relative path in the produced fragment's `source.origin_key`, and every scoped purge (`fragment` / `source` / `daterange`) follows that key and deletes the staged file too — otherwise the full plaintext entry, or the whole uploaded document, outlives the request that was supposed to erase it. **Both roots are swept, not just the journal one**: an upload that never reached the sweep would recreate #845 on a new surface, silently, with a green journal-only test suite. Deletion is scoped to the staging roots themselves, so a hand-edited or malicious `origin_key` (`../x`, `01-Fragments/other.md`) is logged and ignored rather than followed; a missing, empty, or already-deleted key is a no-op. `creek purge vault` sweeps both directories wholesale, because it deliberately preserves `00-Creek-Meta/` and the content-folder wipe would otherwise never reach them; that walk is non-recursive and skips anything that is not a file, so a stray subdirectory cannot abort a whole-vault RTBF request. The count is reported in the audit `outcome` entry as `journal_staged_removed` — a journal-era name kept deliberately, because `purge.jsonl` is append-only and a rename would break every log already written.
   **The copy of a picture or a scanned PDF goes too** (#2436). Creek keeps one under `01-Fragments/Images/Originals/`, named after the note's `source.original_file`, and deletes it with the first of its notes: a scan holds the erased page whichever of its pages you name. The notes of its other pages stay, with their text, and the link to the scan at the top of each is removed. It is counted in `journal_staged_removed`.
7. **Sweeps the derived voice artifacts** (#1211). The voice subsystem does not merely reference a fragment, it **copies its body**, so step 3's reference scrub leaves the erased content on disk in three shapes: `07-Voice/Register-Samples/<register>/<id>.md` is a byte-for-byte `copy2` of the fragment file (#879); `07-Voice/<register>-profile.md` renders each exemplar body verbatim under `### Sample Passages`; and `07-Voice/Lexicon/glossary.md` plus `07-Voice/Lexicon/Metaphors/<domain>.md` quote whole source sentences. Every scoped purge (`fragment` / `source` / `daterange`) deletes the matching artifacts, and it does so **before** the reference scrub — the lexicon's only link back to the fragment is a `[[<id>]]` wikilink, which the scrub rewrites to `[[[purged]]]`, so a sweep running afterwards would be blind to exactly the notes quoting the body. Matches are **deleted, not edited**: a derived note is a function of the corpus, so excising one passage would leave the purged fragment's statistical residue (its n-grams, its contribution to every count) behind while the note went on advertising a total it no longer has. All four are regenerated by `creek report --type voice` and `creek report --type lexicon`. The count is reported in the audit `outcome` entry — and by the CLI — as `voice_artifacts_removed`.

   **Re-run the reports afterwards.** These are *shared* derived notes: the profile or glossary deleted because it quoted the purged fragment also held every other fragment's legitimately-retained content, and that content stays gone until `creek report --type voice` and `creek report --type lexicon` regenerate it from the corpus that remains. The CLI prints the same reminder whenever `voice_artifacts_removed` is non-zero.

   Three boundaries are deliberate. `07-Voice/Rhetorical-Patterns/<register>.md` is **not** swept: it holds move *counts* only, so nothing attributable to a fragment lands there and deleting it would be destruction without a leak to justify it. `07-Voice/Drafts/` is **not** swept either: those are the operator's own essays, and a fragment purge has no mandate to delete them. It does take out the prompt an older draft kept (step 12). `07-Voice/Register-Samples/<register>/_Summary.md` stays too: it is #879's manifest, which the next prune needs in order to remove stale copies. It lists each sample by id and title, and both go from the line of a purged fragment. It holds no body text. That last claim is *not* unconditional: `_is_safe_sample_stem` in `creek/generate/voice.py` documents a crash window (#879 territory) in which a fragment body can land in `_Summary.md` instead. Closing that race is out of scope for this sweep.

   One design gap is recorded rather than papered over: a register profile stores exemplar **bodies and no fragment ids at all**, so there is no recorded provenance to key its sweep on. That pass therefore matches on the purged fragment's own body text — exact, since the generator emits each passage verbatim, and still reached from the id the caller holds (id → fragment file → body) — but it is a content match standing in for a link the format never wrote down. Recording exemplar ids in profile frontmatter would make it a real one.

   That content match has one failure mode, and it is reported rather than swallowed. The body is re-read from the fragment file under **strict** UTF-8, never taken from the lossy read the purge's match loader performs for a non-UTF-8 file (#910) — a body with U+FFFD substituted for its bad bytes cannot match a profile quoting the real ones, so the sweep would find nothing and still report success. When the strict read fails, the id-keyed passes still run (the `Register-Samples` stem and the `[[<id>]]` lexicon wikilink do not depend on the body, so those artifacts are still erased), a `WARNING` names the fragment id, the id appears on the result's `voice_body_undecodable`, the CLI prints `Voice sweep INCOMPLETE for: <id>`, the MCP payload reports `status: "partial"` and carries the `voice_body_undecodable` list (#1246, contract `0.4`), and the audit `outcome` line is written with `status="partial"` and `failure_reason="UnicodeDecodeError"`. An erasure that fell short never certifies itself as complete — on any surface. Whether a result is complete or partial is decided in one place, `PurgeResult.outcome_status`, which is what keeps the audit line and the MCP payload from disagreeing about the same purge.

8. **Erases the notes written from a pair** ([#2366](https://github.com/Geoffe-Ga/Creek-Vault/issues/2366)). `creek report --type paradox` and `--type synchronicity` each write a `10-Liminal/` note about exactly two fragments, holding both titles and a sentence a model wrote after reading them. The reference scrub took the erased id and links out and left those words. Every scoped purge now deletes such a note when either fragment goes, and the `intimate-stubs/` file an `intimate` paradox keeps its words in, even if the note that pointed at the stub is already gone. The notes are counted as `pair_notes_erased`, the stubs as `intimate_stubs_removed`.

   **What you wrote is kept.** If there is anything of yours under the note's reflection prompt, the note stays, with that section and your own front matter; everything above the prompt is replaced by a line saying it was erased. Writing *above* the prompt goes with the rest, because nothing there tells it apart from the model's sentence. Such a note also keeps its filename, which for a paradox is built from the two fragment ids. A `creek save --target paradox` note is your own page and names no pair, so it only gets the ordinary reference scrub.

   A purge made before this existed left its pair notes standing under a `[purged]` id. The next scoped purge of any fragment clears those too, and counts them.

9. **Erases the vault writer's own records** ([#2131](https://github.com/Geoffe-Ga/Creek-Vault/issues/2131)). `VaultWriter` notes the id and filename of every page it writes in that folder's `.id-index.jsonl`, and its id and path in `00-Creek-Meta/Processing-Log/provenance.jsonl`. A filename is built from the title, and a `04-Praxis/` page's title is its source fragment's first sentence, so both files used to keep the erased words. Every scoped purge (`fragment` / `source` / `source-path` / `daterange`) now removes each row naming a page it deleted, by id in every folder's index and by filename in the page's own folder. The rows are counted in `ledger_rows_removed`, in a dry run as well as a real one.

   `provenance.jsonl` is hash-chained, so the surviving rows are re-chained after a removal. That is right for this file and no other: it is an operational record, and the erasure itself is accounted for in `audit/purge.jsonl`, which no purge rewrites. A link that was already broken before the purge stays broken, so an earlier edit is still detected. An index line too damaged to parse is matched as text; if it names the purged page, the whole index file is removed and rebuilt from the folder's own notes on the next write, because the damaged line may also hold a neighbour's record.

   Older vaults hold the provenance log as one JSON array, `provenance.json`, until the next write migrates it. A purge cleans that file too ([#2351](https://github.com/Geoffe-Ga/Creek-Vault/issues/2351)), and the rows it keeps still migrate. If the array will not parse and its text names the purged page, it is emptied: the migration would discard it unread.

10. **Erases the letters that were shown the fragment** ([#2530](https://github.com/Geoffe-Ga/Creek-Vault/issues/2530)). A letter the vault wrote for `POST /v1/letters` may speak of a past note in words no scrub can find. It keeps the id of every past note it was shown, quoted or not, and goes when one of them does. A letter is a fragment of its own, so it is counted in the fragments affected and listed among the deleted files. A note you filed yourself with `creek save --target ai-as-user` gets only the ordinary scrub.

11. **Reaches notes you moved to `10-Liminal/Unnamed/`, and the digests that quote them** ([#2369](https://github.com/Geoffe-Ga/Creek-Vault/issues/2369)). Every scoped purge looks for fragment notes there as well as under `01-Fragments/`. Each file that holds the purged fragment's id goes, so a copy goes with the original, even if you edited the copy's date or source. Each file counts in the fragments affected, and the fragment's id is listed once. A page you filed with `creek save --target unnamed` is your own and stays.

    A weekly digest (`10-Liminal/Unnamed/Digests/`) holds the title and first words of each note it lists. A digest that lists the purged fragment is deleted and named among the deleted files, in a dry run too. So is one an earlier purge left with the link gone and the words still there. `creek report --type unnamed` writes this week's digest again without the note. It has no way to write an earlier week's, so a deleted older digest does not come back. Anything you wrote in the digest file goes with it.

    A digest keeps the id of each note it lists, as a comment Obsidian does not show, and that is how a purge finds it. One written before digests kept ids is found by the note's file name, title or first words. If all three have changed since that digest was written, the purge cannot tell that it lists the note.

12. **Takes the fragment's words out of the pages Creek wrote from it** ([#2614](https://github.com/Geoffe-Ga/Creek-Vault/issues/2614)). The reference scrub removes ids and links, and these pages also hold a title, a passage, or a model's sentence:

    | Page | What a scoped purge does |
    |---|---|
    | `07-Voice/Drafts/*.md` | Removes `prompt:` from the front matter of every draft Creek wrote. It held the whole text of each source note. Nothing else in the draft changes. New drafts keep `prompt_sha256`, a hash. |
    | `creek-skills/**/*.SKILL.md` | Removes the passages quoted from the fragment. The rest stays. |
    | `08-Decisions/**/*.md` | Deletes the decision Creek found in the fragment. One you wrote yourself gets the ordinary scrub. |
    | `10-Liminal/Compost/**/*.md` | Deletes the note about the fragment. A note about a thread or a project loses the fragment, and goes with its last one. |
    | Pages from `creek compile` | Removes each claim that cites the fragment, a claim made from several notes included. A page with no other claim is deleted. |
    | `05-Wavelength/Phase-Maps/*.md` | Removes a title that stands without a link. Only an intimate note's did, and nothing says whose it was. Phase maps no longer name one ([#2615](https://github.com/Geoffe-Ga/Creek-Vault/issues/2615)). |

    What `creek compile` logged about the fragment in `Processing-Log/paradoxes-during-compile.jsonl` goes as well, counted in `ledger_rows_removed`.

    **A deleted page takes your edits with it.** That includes the options and criteria you filled in on a decision. Every deleted page is named among the deleted files, and `--dry-run` lists them first. Links to it are removed from the rest of the vault.

    The pages come back without the fragment when their command next runs: `creek skills generate`, `creek compile`, `creek report --type wavelength`. A page an earlier purge left with `[purged]` where the id was, and the words still there, is cleaned by the next scoped purge.

    **Not covered.** A draft you started from a mined idea can carry a note's title as its own title and file name, and the essay may tell what the note said. Creek leaves both, because the draft is yours. To erase them, delete or rename the draft.

13. **Says which kept reports still name the note, and changes none of them** ([#2631](https://github.com/Geoffe-Ga/Creek-Vault/issues/2631)). Past reports are yours to keep, so a scoped purge leaves every byte of them, ids and links included. These are `State/*.md`, `Processing-Log/lint-<date>.md` and `Processing-Log/review-queue-<time>.md` under `00-Creek-Meta/`. For each one that names an erased note, the purge and its `--dry-run` print the lines and the command that opens them:

    ```
    Kept reports that name the erased notes. No report was changed. Each command shows the lines, and with --apply it redacts them:
      00-Creek-Meta/State/2026-W07.md, lines 14, 32: creek purge redact-report 00-Creek-Meta/State/2026-W07.md --lines 14,32 --vault /Users/you/Creek-Vault
    ```

    The audit log and the `creek.purge.*` tools carry the same places as `report_mentions`. They hold paths and line numbers, never the words. A report Creek could not read in full is named too, in `reports_unread`, so an unread report is never taken for a clean one.

    **What it looks for.** The id, title, aliases and file name the note has now, and the names of a decision, compost note or practice page that went with it. A title counts as a whole phrase in any case. A name that is one word, very short or only a date counts where it stands alone: in a link, quotes, code or bold, as a file name, or as a whole list item. So a line can be about another note with the same name, and a line that tells what the note said without naming it is not found. Look before you redact.

    **A purge leaves `latest.md` as it is too.** An assistant that reads it still sees the old names until you redact it or `creek state` writes the next one. `creek state` copies the last lint report into it, so run `creek lint` first.

    A journal entry withdrawn over `/v1` is different: its id and links are taken out of these reports, as before, and no places are listed.

### Concurrent writers

Every purge — each `creek purge` command and each `creek.purge.*` MCP tool — runs its engine call inside the vault content-mutation lock (`00-Creek-Meta/locks/content-mutations.lock`), the lock `creek ingest`, `creek classify`, `creek link`, `creek compile` and the remote journal and upload paths take ([#2086](https://github.com/Geoffe-Ga/Creek-Vault/issues/2086)). Without it a purge could delete a fragment between a classify pass's load and its write, and the pass would then write the fragment straight back.

- **Busy.** If another writer holds the lock for more than 10 seconds, a `creek purge` command prints `vault content mutation busy: another Creek writer holds this vault; retry once it finishes.` and exits **1** having deleted nothing; the MCP tools answer `{"status": "refused", "reason": "vault content mutation busy"}`, and that refusal is audited like every other purge outcome. Only a timeout *acquiring* the lock reads busy: a lock timeout raised under the hold may follow deletions that already landed, so the MCP tools keep reporting it as the fixed `purge engine failed` and the CLI lets it propagate. That fixed reason is what every MCP purge engine failure answers: the exception's own text, such as an `OSError`'s vault path, stays on the `creek_mcp.tools.purge` operator log record and is never served ([#2084](https://github.com/Geoffe-Ga/Creek-Vault/issues/2084)).
- **`--dry-run` takes the lock too.** A preview reads the same snapshot a real purge would act on, and a preview read mid-ingest would count a vault that is about to change. A busy dry run exits 1 the same way.
- **Prompts run outside the lock.** The `Continue?` confirmation, the `purge source` count preview and the `purge vault` path phrase all happen before the lock is taken, so an operator reading a prompt never stalls other writers.
- **The vault is validated before the lock.** Taking the lock creates `00-Creek-Meta/locks/`, and the engine writes `00-Creek-Meta/audit/purge.jsonl`, so every `creek purge` command first checks that `--vault` holds `00-Creek-Meta/` and `01-Fragments/` (and `purge vault` its `00-Creek-Meta/creek_config.yaml` marker too). A mistyped or non-vault path exits **1** with `does not appear to be a Creek vault` and is left exactly as it was ([#2098](https://github.com/Geoffe-Ga/Creek-Vault/issues/2098)).
- **`PurgeEngine` itself takes no lock.** `DELETE /v1/journal-entries/{external_id}` already holds the lock when it calls the engine, and the lock is not reentrant; each caller owns the boundary.

### `creek purge fragment`

Delete a single fragment by ID:

```bash
creek purge fragment frag-9c1f3a2b8e02 --vault ~/Obsidian/Creek-Vault
```

Use this when you've already identified the unwanted fragment (e.g. via `creek clean orphans`). It deletes every note under `01-Fragments/` and `10-Liminal/Unnamed/` that holds the ID, not only the first one it finds.

A short chat message may have been [joined with others](classification.md#short-chat-messages-are-joined-first) into one note. Asked for the message's old ID, Creek erases that note **whole, with every message in it**, because it can't tell for certain which of the words belong to the one you named. `--dry-run` says so first: `Joined chat messages erased: 3.` To keep the others, copy them out of the note before you purge. The IDs of all its messages count as erased, wherever a page, a log or a list names one. An erasure by source or by date matches a joined note exactly when it would have matched its messages.

### `creek purge source`

Delete every fragment ingested from a given source. Two complementary modes (INC-008):

- **By platform** (positional argument). Matches against `source.platform`. Useful when you want to wipe everything from a specific exporter:

  ```bash
  creek purge source claude --vault ~/Obsidian/Creek-Vault
  creek purge source discord --vault ~/Obsidian/Creek-Vault
  ```

- **By source path** (`--source-path`). Matches against `source.original_file` in each fragment's frontmatter. The `--match` mode controls how the path is compared:

  ```bash
  # Exact path equality (the default).
  creek purge source --source-path ~/exports/unwanted.zip --vault ~/Obsidian/Creek-Vault

  # Substring containment — handy when staged files share a directory.
  creek purge source --source-path /exports/2026-04 --match substring --vault ~/Obsidian/Creek-Vault

  # Regex — fail fast on a malformed pattern; no silent mismatches.
  creek purge source --source-path "diary-2026-04-2[0-9]\.md$" --match regex --vault ~/Obsidian/Creek-Vault
  ```

Pass exactly one of the two modes; mixing them is a usage error. Both modes record the chosen criteria — including `--match` — to the audit log so an operator can reconstruct what each purge actually targeted.

### `creek purge classifications`

Resets every fragment's classification fields to `unclassified` without deleting the fragments themselves. Run this when you want a clean slate before the model re-classifies:

```bash
creek purge classifications --vault ~/Obsidian/Creek-Vault
creek classify --vault ~/Obsidian/Creek-Vault --method llm --force
```

### `creek purge daterange`

Delete every fragment created within a date range. The range is inclusive on both ends and matches `ingested` timestamps:

```bash
creek purge daterange 2025-01-01 2025-01-31 --vault ~/Obsidian/Creek-Vault
```

### `creek purge redact-report`

Show lines of a report that a purge kept, and blank them if you want to. A purge prints the whole command:

```bash
creek purge redact-report 00-Creek-Meta/State/2026-W07.md --lines 14,32,40-52 --vault ~/Obsidian/Creek-Vault
creek purge redact-report 00-Creek-Meta/State/2026-W07.md --lines 14,32,40-52 --vault ~/Obsidian/Creek-Vault --apply
```

The first shows each line and what it would become, and changes nothing. The second replaces all the words of each line with `[redacted by owner]`. This can't be undone. A list item stays a list item and a table row keeps its cells, and no other line changes, so the other line numbers a purge gave you stay right. If `creek state` or `creek lint` has written the report again since, the numbers are old: run the first command again before the second.

It opens only the reports named in step 13, and refuses any other file, a link that leads out of those folders, a line the report does not have, and a line of the header, which Creek reads. `--apply` takes the same lock as every purge and records the path and line numbers in `audit/purge.jsonl` as `redact-report`.

A later purge does not list a line you redacted.

### `creek purge vault`

Nuclear option: destroys every fragment, thread, eddy, and resonance. Leaves the directory structure intact. This is **never** undoable.

Since #1453 it also sweeps `00-Creek-Meta/`, **deny-by-default**: every regular file under that directory is destroyed unless it appears in the keep column of the table below. The default used to be the other way round — `00-Creek-Meta/` was preserved whole — which meant a whole-vault right-to-be-forgotten request left behind the ingest ledger (source path → fragment id → a full unsalted SHA-256 of the body), the provenance log (whose paths are built from fragment *titles*), the consent log (operator name and original source directory), the dedup manifest (content-hash → id) and the Discord capture-staging root (raw plaintext).

The scaffold `creek init` deploys — `Ontology/` and `Skills/` — is **swept too**. It looks like a safe keep and is not: `Skills/` is explicitly where operators drop their own skill files, so it holds first-class operator content that may quote a fragment. Keeping it would have made this purge *weaker than a scoped one*, which already scrubs titles and fragment ids out of `00-Creek-Meta/Skills` via the reference pass. Nothing is lost that the tool cannot restore — `creek init --vault <path>` redeploys both trees and `creek skills sync` redeploys the skill tree alone.

Inverting the default is the point. An enumerated wipe-list stops being correct the moment somebody adds a twenty-first artifact, and it fails *silently*: nothing goes red when a new leak appears. Under deny-by-default a new artifact is destroyed by an erasure unless somebody deliberately writes down why it should survive. `tests/test_purge_meta_survivors.py` pins this table against `creek/purge/meta.py`, so a keep-list change that is not documented here fails the build, and vice versa.

#### What survives `creek purge vault` under `00-Creek-Meta/`

<!-- META-SURVIVOR-TABLE:BEGIN -->

| Path (under `00-Creek-Meta/`) | Disposition | Reason |
| --- | --- | --- |
| `creek_config.yaml` | keep | The vault marker `purge_vault` checks for (GAP-003). Delete it and `creek` stops recognising the directory as a vault — including for the *next* purge, whose marker check would refuse. Holds operator configuration and no vault-derived content. |
| `audit/purge.jsonl` | keep | The erasure record itself. |
| `audit/privacy.jsonl` | keep | Privacy-tier ratchet history. |
| `audit/redact.jsonl` | keep | Redaction record — what was scrubbed, and when. |
| `audit/mcp.jsonl` | keep | Hash-chained MCP tool audit log with its own chain verifier. An MCP-invoked purge appends to it *around* the purge, so sweeping it would destroy the chain the operation is about to write into. |
| `locks/content-mutations.lock` | keep | Empty cross-process coordination file shared by every `01-Fragments` writer: journal upsert/withdrawal, ingest and its vault migrations, `creek process`, Discord ingest, purge itself, and classify/link/compile/manual-review writes. `creek purge vault` holds this very lock while it sweeps, which is one more reason its inode must survive. Deleting a held advisory-lock path would let another process create and lock a different inode, splitting the load-to-write critical section. It contains no vault-derived content. |
| `locks/embeddings.lock` | keep | Empty cross-process coordination file for cache save, scrub, and erasure verification. Deleting a held advisory-lock path would let another process create and lock a different inode, splitting the critical section. It contains no vault-derived content. |
| `locks/index.lock` | keep | Empty cross-process coordination file taken only while a corrupt fragment index is discarded and recreated ([#2199](https://github.com/Geoffe-Ga/Creek-Vault/issues/2199)). Deleting a held advisory-lock path would let another process create and lock a different inode, so two openers could each discard the other's fresh index. It contains no vault-derived content. |
| `locks/staged-uploads.lock` | keep | Empty cross-process coordination file serialising the staged-upload queue ([#2129](https://github.com/Geoffe-Ga/Creek-Vault/issues/2129)): staging, which decides its caps and order under it, and erasure, which removes a purged document's queued copies under it. Deleting a held advisory-lock path would let another process create and lock a different inode, so two stagers could decide the caps and the order at once. It contains no vault-derived content; the queue it guards, under `State/staged-uploads/`, is swept. |
| `index.sqlite3` | wipe | The fragment metadata index ([#2199](https://github.com/Geoffe-Ga/Creek-Vault/issues/2199)): derived data holding every fragment's title, tier, ids and the bodiless fields the link stages read (dates, source series, hierarchy; [#2201](https://github.com/Geoffe-Ga/Creek-Vault/issues/2201)) and a reflection looks past notes up by (frequency, phase, dosage, mode, orientation, register and links; [ADR-0022](architecture/ADR/0022-reflections-read-beside-past-notes.md)), so it is as sensitive as the fragments and goes with them. The next `creek` open rebuilds it from whatever markdown remains. |
| `Processing-Log/purge-log.json` | keep | The pre-Batch-C spelling of `audit/purge.jsonl`. It is migrated into the new log automatically — but only when the new log is empty, which it is not in any vault that has purged before; otherwise the migration warns and skips. Sweeping it would destroy un-migrated erasure records in the common case. |
| `Skills/lint.SKILL.md` | wipe | `creek init` scaffold — but `Skills/` is explicitly the directory operators drop their **own** skills into (`deploy_skills` creates it for exactly that, and `detect_drifted_skills` compares only the canonical set so operator files are left alone). A custom skill may quote a fragment's title, id or body. Keeping the prefix would make the whole-vault purge weaker than a scoped one, which already scrubs this tree via `_scrub_references`. Restore with `creek skills sync`. |
| `Skills/.gitkeep` | wipe | Same prefix; redeployed by `creek init`. |
| `Ontology/creek_ontology_agent_prompt.md` | wipe | `creek init` scaffold, swept on the same terms — the directory is operator-writable and nothing here is a compliance record. Restore with `creek init --vault <path>`. |
| `Ontology/.gitkeep` | wipe | Same prefix; redeployed by `creek init`. |
| `Templates/.gitkeep` | wipe | A folder older vaults have. Creek never wrote to it, and `creek init` no longer makes it (#2423). |
| `Scripts/.gitkeep` | wipe | The same: older vaults have it, and `creek init` no longer makes it (#2423). |
| `Archive/03-Eddies/2023-03-01-Kiln.md` | wipe | A superseded thread or eddy page (#1381). It was compiled from fragments, so it goes with them. |
| `embeddings.parquet` | exempt | Destroyed, but by `_delete_cache_file()`, which reports the row count it removed. Sweeping it first would silently zero that number. Exempt means "another pass owns destroying this", not "this survives". |
| `State/ingest/markdown.jsonl` | wipe | The ingest ledger, one file per source. Maps source path → fragment id → full unsalted SHA-256 of the body. The leak #1453 was filed for. |
| `State/ingest/upload.jsonl` | wipe | Same, for the `creek.upload` MCP tool's ledger. |
| `State/latest.md` | wipe | Renders eddy, thread and praxis **titles** verbatim. |
| `State/2026-W33.md` | wipe | Dated state snapshots, same content as `latest.md`. |
| `State/sync/last-run.json` | wipe | Sync cursor; names synced sources. |
| `State/discord/cursor.json` | wipe | Discord read cursor; names channels. |
| `State/discord/capture-staging/messages/general/messages.json` | wipe | Raw captured plaintext, nested two levels deep. Swept by the recursive walk — **not** by `ADEPTHOOD_STAGING_RELDIRS`, whose walker is non-recursive by design and would sweep nothing here. |
| `State/staged-uploads/0b6f2a3e-8c1d-4e5f-9a7b-1c2d3e4f5a6b.bin` | wipe | A queued upload's bytes: the document in plaintext, waiting for a busy vault to free ([#2129](https://github.com/Geoffe-Ga/Creek-Vault/issues/2129)). Its `.json` record and any `.purged` mark go with it. A scoped purge erases a document's queued copies itself; this sweep is what erases every other one. |
| `State/.gitkeep` | wipe | Scaffold marker under a non-kept prefix; `creek init` redeploys it. |
| `Processing-Log/provenance.jsonl` | wipe | Records each written fragment's absolute path, and that path is built from the fragment's **title** — cleartext, and worse than any hash. Already documented as "not compliance-grade, allowed to be lossy", which forecloses a compliance defence for keeping it. |
| `Processing-Log/consent-log.json` | wipe | Original source directory and the operator's name. |
| `Processing-Log/run-summary.jsonl` | wipe | Per-run ingest counts and source names. |
| `Processing-Log/tag-history.json` | wipe | Tag history derived from fragment content. |
| `Processing-Log/unnamed-history.json` | wipe | Naming history derived from fragment content. |
| `Processing-Log/compile-gaps.jsonl` | wipe | Compile diagnostics quoting fragment material. |
| `Processing-Log/joining-chats.jsonl` | wipe | Ids of the joined notes a killed pass was making (ADR-0023). It is there only until the next pass. |
| `Processing-Log/llm-progress.jsonl` | wipe | Per-fragment LLM progress, keyed by fragment id. |
| `Processing-Log/paradoxes-during-compile.jsonl` | wipe | Quotes fragment content. |
| `Processing-Log/.gitkeep` | wipe | Scaffold marker under a non-kept prefix; `creek init` redeploys it. |
| `dedup-manifest.json` | wipe | content-hash → fragment_id. A plaintext-confirmation oracle joined to the id. |
| `voice-fingerprint.json` | wipe | Derived from the operator's own writing. |
| `Temporal-Index.md` | wipe | Index naming fragments and titles. |
| `Source-Index.md` | wipe | Index naming source paths. |
| `Tag-Garden.md` | wipe | Index naming tags derived from content. |
| `Inbound/ch1/staged.md` | wipe | Staged inbound content awaiting ingest — source plaintext. |
| `audit/compile-t1.hash` | wipe | `audit/compile-<target_id>.hash` is a content hash, not a compliance record. |

<!-- META-SURVIVOR-TABLE:END -->

##### What a row in that table does *not* promise

<!-- META-SURVIVOR-POLICY:BEGIN -->

A `keep` or `exempt` row shelters **exactly one regular file, at exactly that path**. That is a constraint on the list itself, not just an observation about today's entries: a row added with a *directory* in mind would silently shelter nothing, because the match is path equality. Six edges follow, and four of them were real defects (#1484, #1485, #1562):

| Edge case | Disposition |
| --- | --- |
| `directory-at-a-shelter` — a directory standing where a `keep` or `exempt` row names a file, e.g. `00-Creek-Meta/audit/redact.jsonl/` | swept |
| `link-the-purge-breaks` — a symlink under `00-Creek-Meta/` whose target this purge itself destroys, e.g. one pointing into `01-Fragments/` | unlinked |
| `link-to-a-surviving-directory` — a symlink to a directory this purge does not destroy | left alone |
| `link-through-a-wiped-alias` — a symlink whose *final* target survives, reached through an intermediate link that lives inside a content folder | unlinked |
| `link-traversing-a-wiped-directory` — a symlink whose target *path* walks through a content-folder directory before climbing back out to a surviving target | unlinked |
| `link-named-in-another-case` — a symlink naming a content folder in a spelling the filesystem accepts but a string comparison does not, e.g. `../01-fragments/Journal` | unlinked |

- **A directory standing where a keep names a file is swept.** If `00-Creek-Meta/audit/redact.jsonl` or `00-Creek-Meta/embeddings.parquet` exists as a *directory*, the sweep walks into it and destroys everything inside, recursively, exactly as it would under any other name. The alternative — sheltering the subtree — turns one documented survivor into an unbounded number of undocumented ones on a right-to-be-forgotten path, while this table goes on claiming the vault is clean. Only a directory defeats a shelter; a symlink standing at a keep path is still sheltered, because a link is a single alias and cannot hide a subtree behind it.
- **A symlink this purge breaks is unlinked, never followed — whatever it once pointed at.** `purge vault` wipes the ten content folders *before* it sweeps `00-Creek-Meta/`, so a link there that pointed into one of them is broken by the time the sweep meets it. That is true of a link to a fragment *file* and equally of a link to a *directory of fragments*: once the wipe has run, both are dangling, and a dangling link is destroyed regardless of what it used to resolve to. The residue that matters is not the body the link no longer reaches but the **target string** it carries, and this vault's paths are title-derived — `01-Fragments/Journal/2026-03-11 therapy session.md` is itself private text. Unlinking removes the alias and nothing else, so a link out of the vault is taken without its target being touched.
- **A symlink to a directory that outlives the purge is left alone**, matching the content wipe: the tree behind it is not this purge's to claim. That exemption is narrower than it looks. It holds for a target the purge does not destroy — an out-of-vault tree, or something under `00-Creek-Meta/` itself. A link *into* a content folder is not a surviving directory link; it is a link about to dangle, and it is unlinked.
- **"Does this purge break the link" is asked of the whole resolution chain, not of its final destination** (#1562). The first three rows are decided by following the link one hop at a time and asking, of *every* path the resolution walks through, whether the content wipe is about to destroy it. Asking only where the chain ends — `Path.resolve()`, which collapses every hop and every `..` — answered "survives" for all three while the apply run met a dangling link and unlinked it: preview `0`, apply `1`, the #1485 divergence again. An intermediate *alias* inside `01-Fragments/` is destroyed by the wipe even when the tree it points at is outside the vault; a target path that walks through `01-Fragments/Journal/sub/../../..` needs `sub` to exist to resolve at all; and a hop is compared to the ten content folders by **filesystem identity** (`Path.samefile`) rather than by string, because on a case-insensitive filesystem `01-fragments` and `01-Fragments` are one directory and only the second spelling matches as text. The walk is capped at 40 hops, and a link that exhausts the cap — a symlink loop — is reported as *not* broken: this predicate can only ever widen what the sweep destroys, so it fails open, never closed.

##### Directories

<!-- META-DIR-POLICY:BEGIN -->

The table above gives a disposition to **files**. Directories are decided separately, and by a rule rather than a list (#1547): after the file sweep, `creek purge vault` removes every directory under `00-Creek-Meta/` that the sweep left **empty**, bottom-up. A whole-vault purge used to leave them all standing, so `00-Creek-Meta/State/discord/capture-staging/messages/secret-therapy-channel/` survived a right-to-be-forgotten request as an empty but *named* folder — and a Discord channel name is routinely identifying. That is the residue #1485 argued about for a dangling symlink's target string, on a directory entry instead: the body is gone and the name is not.

| Directory under `00-Creek-Meta/` | Disposition | Reason |
| --- | --- | --- |
| Any directory still holding a file — `audit/` (four keeps), `Processing-Log/` when the legacy `purge-log.json` is present | survives | It is not empty. `rmdir` refuses a non-empty directory, so a surviving keep keeps its parent, and the compliance log stays reachable. |
| `00-Creek-Meta/` itself | survives | Holds `creek_config.yaml`, the marker the *next* purge's check looks for. The walk never removes its own root regardless. |
| The `creek init` scaffold roots — `State/`, `Ontology/`, `Skills/` | removed when empty | The same argument this page already makes for their *contents*: `creek init --vault <path>` redeploys all of them and `creek skills sync` redeploys the skill tree alone. You are already told to re-run `creek init` after a vault purge. |
| Every other directory, including nested ones — `State/discord/capture-staging/messages/<channel>/` | removed when empty | The name is the leak. |

Two properties are load-bearing and worth stating outright. The removal uses **`rmdir`, never `rmtree`** — it refuses a directory that is not empty, so the worst a bug in this pass can do is leave a directory standing, never destroy content on a wrong turn. Every filesystem error the pass can hit — `PermissionError` on a read-only directory, `EBUSY` on a mount point, or a concurrent writer putting a file back into a directory just judged empty — is caught and turned into exactly that outcome, a standing directory and a WARNING, rather than escaping into `purge_vault`. A tidiness pass must never veto an erasure, and `creek purge vault` catches only `ValueError`, so an escape would surface as a raw traceback after the content erasure had already completed. And a **symlink is never descended**: `Path.is_dir()` follows a link, so a pass that asked that question first would walk *through* a link and remove a tree outside the vault entirely. A link counts as an occupant of the directory holding it, which keeps that directory standing.

Nothing here is counted. An empty directory destroyed no content, so it is not a `meta_artifacts_removed` artifact and no number a purge reports moves because of it — which is what keeps a `--dry-run` preview and its apply twin agreeing. A dry run skips the pass entirely rather than simulating it, exactly as it removes no files. One residue is left standing and is named rather than hidden: a *surviving* symlink that pointed at a directory this pass then prunes is left dangling, still carrying its target string. That is the pre-existing shape of the surviving-directory-link exemption in the row above — such a link survives with the same string whether or not its target was pruned — not something the directory pass introduces.

<!-- META-DIR-POLICY:END -->

`Meta artifacts removed` in a `--dry-run` preview is the number the apply run really performs, that last edge included. The two runs meet different filesystems — a preview does not wipe the content folders, so a link into them is still resolvable at the moment the sweep classifies it — so the sweep asks whether this purge is *about to* destroy the link's target, not merely whether it already has. Getting that wrong is not a cosmetic mismatch: a preview that reports `0` before an apply that removes `1` is the same class of defect as #1485 itself, read in a mirror.

<!-- META-SURVIVOR-POLICY:END -->

Two consequences an operator will notice:

- **The scaffold must be redeployed.** Run `creek init --vault <path>` (or `creek skills sync` for the skill tree alone) after a vault purge. Any skill file you authored yourself is gone, deliberately.
- **Consent must be re-recorded.** `Processing-Log/consent-log.json` is destroyed, so the next ingest asks again. That is deliberate: the log names the original source directory and the operator.
- **Re-ingesting the same source produces the same fragment id.** Destroying the ledger does *not* make a purged id unreissuable, and nothing in `creek purge` can. `generate_fragment_id` hashes source path, mtime-derived timestamp and content, and `MarkdownIngestor._resolve_timestamp` is a pure function of epoch mtime precisely so ids reproduce. Verified by removing the ledger directory from a vault entirely and re-ingesting: the same id came back. Anyone able to re-derive the id already holds the plaintext it was derived from, so the id discloses nothing they did not have; what the erasure removes is the vault's own stored *mapping* from source path and content hash to that id. Making a purged id unreissuable would require salting fragment ids, which is a separate change.

Before the wipe loop runs, the engine verifies that the target directory is a Creek vault by checking for the `00-Creek-Meta/creek_config.yaml` marker file that `creek init` deploys (GAP-003). The check runs *before* the intent audit line is written, so a refusal leaves the audit log untouched. Both the interactive and `--force-non-interactive` paths go through the same check — no carve-out. A `--vault` typo that points at an unrelated directory with coincidentally numeric-prefix folders therefore exits non-zero with a clear message naming the marker the engine looked for, rather than silently wiping the wrong tree.

The engine also reads every fragment under `01-Fragments/` for its `id` before the wipe runs (#1340) — the census has to happen while the files still exist, because it is what lets the audit log name what the wipe is about to destroy. That read is the operation's one scaling cost: `creek purge vault` now scales with fragment count rather than folder count, the same O(fragments) cost `creek purge fragment` / `source` / `daterange` already pay for parsing every fragment in `01-Fragments/`. Measured at roughly 1.1s per 5,000 fragments, so on the order of 8s for a 35k-fragment vault — a real cost against a wipe that used to be O(folders), but small beside the `rmtree` it precedes.

Before this fix, the audit log's fragment count was the *folder* count: `fragments_deleted` reported `len(deleted_files)`, and `deleted_files` held only the top-level entries of each content folder. A vault holding 500 fragments in `01-Fragments/Conversations` wrote `fragments_deleted: 3` and `affected_fragments: []` to `purge.jsonl` — three directory entries, two of them empty — while destroying all 500; it now writes `fragments_deleted: 500` and all 500 ids. `deleted_files` — the list the CLI renders as its `Deleted files` table, capped at 20 rows with a note of how many it hid — now names the regular files a wipe destroyed, recursively, and never the directory that held them; an empty directory contributes no entry and is still removed from disk. A symlink is never walked through: a symlink to a file is named, because the alias really is unlinked, but a symlink to a directory contributes nothing, because `shutil.rmtree` refuses to walk into one and the tree behind it is not this purge's to claim.

Both surfaces that render `deleted_files` bound it, and both state the remainder rather than dropping it silently (#1454). The CLI caps its table at 20 rows and prints how many it hid. The MCP payload caps the list at 100 paths and carries `deleted_files_total` — the true count — alongside a `deleted_files_truncated` flag; those filenames are title-derived, so an uncapped list is megabytes of *content* pushed into the calling model's context on a large vault. The two caps are deliberately separate numbers: one bounds a scrollback, the other bounds a context window. Nothing else about the payload changed — every `PurgeResult` field still reaches the caller by model dump, which is the property #1246 introduced and a pinned test now protects.

Both vault walks the engine performs — the fragment census and the vault-wide reference scrub — refuse anything that links out of the vault (#1454). They were the module's last two unguarded walks, next to pointer-following paths (`_resolve_pointer_in_vault`, `_in_any_staging_root`, `_contained_voice_artifact`) that had been fail-closed for some time. A planted `01-Fragments/x.md -> /elsewhere/notes.md` was read for its declared `id`, that id was copied verbatim into the append-only `purge.jsonl`, and `creek purge classifications` rewrote the link's target in place — `write_text` follows a symlink. A planted `01-Fragments/ext -> /elsewhere/` was worse and inconsistent: `rglob` recurses through a directory link on Python 3.11/3.12 and, since gh-77609, does not on 3.13, so the same vault behaved differently per interpreter. Both walks now use `os.walk(followlinks=False)` plus the one shared containment predicate, `creek._containment.escaping_child`, and both fail closed — a link whose containment cannot be proven is refused, not admitted. The refusal is logged at `WARNING` naming the link *as walked* and never its resolved target, which would be the exfiltration oracle the guard exists to close. An alias that stays inside the vault is still followed: containment is about leaving the vault, not about being a link.

Outside of `--dry-run`, the command then refuses to proceed unless one of these is true:

- **Interactive run.** stdin is attached to a real TTY and the operator types the **absolute path** of the vault when prompted (not the literal string `"yes"`). Typing the wrong path aborts.
- **Explicit non-interactive opt-in.** The command was invoked with `--force-non-interactive` *and* a valid `--confirm-text "I understand this is irreversible"`. This path emits a `WARNING` log entry so the audit trail records the bypass.

A piped or redirected stdin without `--force-non-interactive` exits non-zero with a clear message — closing the OPS-002 gap where a misbehaving cron job could satisfy the prompt programmatically.

```bash
# Interactive (recommended): prompts for the absolute vault path.
creek purge vault --vault ~/Obsidian/Creek-Vault

# Explicit non-interactive opt-in (CI / scripted teardown):
creek purge vault \
    --vault ~/Obsidian/Creek-Vault \
    --confirm-text "I understand this is irreversible" \
    --force-non-interactive
```

#### Migration note (OPS-002)

Earlier versions accepted any of the following as valid confirmation:

```bash
# Old (≤ Batch G-1): both forms worked.
echo "I understand this is irreversible" | creek purge vault --vault ... --yes
creek purge vault --vault ... --confirm-text "I understand this is irreversible"
```

Both now fail closed:

- **Piping the phrase** is rejected because stdin is no longer a TTY. Wrap the call with `--force-non-interactive` and pass `--confirm-text` explicitly.
- **The interactive prompt** no longer accepts the literal phrase; it asks for the absolute vault path. Operator runbooks that scripted the old phrase need updating to type the path instead.

If your CI or teardown scripts depended on the old behaviour, the equivalent is:

```bash
creek purge vault \
    --vault "$VAULT" \
    --confirm-text "I understand this is irreversible" \
    --force-non-interactive
```

The `WARNING` log entry written when `--force-non-interactive` is used will surface in `<vault>/00-Creek-Meta/audit/` going forward, giving you a record of every bypass.

---

## Audit trail

Every purge writes **two** JSONL lines to `<vault>/00-Creek-Meta/audit/purge.jsonl`: an `intent` line *before* the first destructive op, then an `outcome` line *after* the body completes (or after an exception aborts it). Both lines share a UUID4 `operation_id` so a recovery tool can pair them, and both extend the `prev_hash` sha256 chain so a tampered or truncated log can be detected via the verification API:

```json
{
  "operation": "vault",
  "criteria": {"scope": "entire vault"},
  "operator": "sgsg",
  "timestamp": "2026-04-28T18:01:23Z",
  "phase": "intent",
  "operation_id": "9f1c…",
  "dry_run": false,
  "prev_hash": "0000…"
}
{
  "operation": "vault",
  "criteria": {"scope": "entire vault"},
  "affected_fragments": ["frag-…", "frag-…"],
  "operator": "sgsg",
  "timestamp": "2026-04-28T18:01:24Z",
  "phase": "outcome",
  "operation_id": "9f1c…",
  "status": "complete",
  "fragments_deleted": 47,
  "references_scrubbed": 312,
  "embeddings_removed": 47,
  "dry_run": false,
  "prev_hash": "abcd…"
}
```

`fragments_deleted` and `affected_fragments` are deliberately asymmetric — for every purge operation, not just `vault`. `fragments_deleted` counts **every** `.md` file the wipe touches, including one with no `id` and one whose YAML will not parse: the wipe destroys those too, and an erasure record that under-counts destruction is the worse error. `affected_fragments` lists only the subset that declared a string `id`, because naming an id nobody recorded would be a fabrication in a compliance record. On a vault with hand-edited or malformed fragments the roster is therefore a genuine *subset* of the count — `len(affected_fragments) < fragments_deleted` is expected, not corruption.

If the process is killed *between* the two writes (SIGKILL, power loss, OOM kill), the intent line is on disk and the outcome line is not. An operator inspecting the log knows that vault `<id>` was being attempted at `<timestamp>` and can reconcile against the filesystem. If the body raises a Python exception, the engine writes an outcome line with `status="partial"` and a `failure_reason` field naming only the exception type (e.g. `OSError`), never its message — the audit trail is not purgeable (see below), so a message quoting vault-derived content would outlive the very right-to-be-forgotten request that produced it; the original exception, with the full message, still propagates to the caller.

`creek purge` is **not** transactional — there is no staging-directory rename pattern, so a crash partway through `_wipe_folder_contents` can still leave the filesystem half-deleted. The intent + outcome pair is the recovery contract: it tells you *what was attempted* and *how far it got*, but does not roll back. Pre-GAP-002 entries (no `phase` field) read back as `phase="outcome"` with `operation_id=""` and `status=null` for backward compatibility.

For `creek purge vault`, that recovery contract extends to the fragment count itself. The census of what the wipe is about to destroy has to run *before* it — the files are about to stop existing — but its numbers are committed to the result only *after* the destructive section completes. If the wipe raises partway through, the `status="partial"` outcome line reports `fragments_deleted: 0` and an empty `affected_fragments`, rather than certifying an erasure of files that, at that point, were still on disk.

The outcome line's `embeddings_removed` is the real number of rows dropped from
`<vault>/00-Creek-Meta/embeddings.parquet` in that call (GAP-001):

- Zero when the embeddings cache has not been built yet (no `creek
  link` run has materialised the parquet).
- The exact row delta when the cache exists — *not* mirrored from
  `fragments_deleted`. Purging a fragment that was never embedded
  reports `embeddings_removed: 0` even though `fragments_deleted: 1`.
- For `creek purge vault`, this counts every row that was in the
  cache file the engine just deleted outright.

The outcome line also carries `intimate_stubs_removed` (GAP-012): the
number of intimate-body stub files under
`10-Liminal/Compost/intimate-stubs/` that the engine deleted because a
purged note pointed at them via `saved_from.intimate_body_pointer`. The
sweep is scoped to that directory: a pointer resolving anywhere else in
the vault is refused and its target left untouched, so the pointer can
never be used to steer a delete at an arbitrary vault file. Zero for
notes that carry no pointer, and the counter is not incremented for a
refused pointer either — in a dry run or a real one. A dry-run
otherwise reports what *would* be removed without touching disk.

It also carries `praxis_pages_removed` (#2122): the number of
`04-Praxis/` pages deleted because the purged fragment was their only
`derived_from` source. The classify post-pass titles such a page with that
fragment's first sentence, so the page is a copy of erased content rather
than a reference to it, and the id scrub alone would leave the sentence
behind. A page that names other sources too keeps the ordinary id scrub.

It also carries `pair_notes_erased` (#2366): the number of paradox and
synchronicity notes erased because they were written from the purged
fragment and one other. A note kept for what the owner wrote in it counts
too, since everything else in it is gone.

It also carries `report_mentions` (#2631): each kept report that names an
erased note, as its vault path and line numbers, and `reports_unread`, the
reports that could not be read in full. Neither holds a word of a report. A
`redact-report` pair names the report and the lines in `criteria`.

It also carries `voice_artifacts_removed` (#1211): the number of
derived `07-Voice/` notes deleted because they held the purged
fragment's own content — its `Register-Samples` file copy, the
`<register>-profile.md` quoting its body, and the `Lexicon` notes
quoting its sentences. Zero when no voice report has ever run. The
sweep is scoped to those declared locations and every candidate is
resolved and re-checked for containment inside `07-Voice/` before the
counter moves, so a register folder symlinked out of the vault is
logged and refused rather than followed — and a dry run never previews
a deletion the real run would decline to make. When a purged fragment's
body cannot be decoded as strict UTF-8, the content-keyed profile pass
is skipped for it and the entry is written with `status="partial"` and
`failure_reason="UnicodeDecodeError"` — the audit trail records an
incomplete erasure as incomplete.

`fragment_count` on a thread or eddy is decremented by **splicing the one integer**, not by reserialising the header (#949). The previous load-and-dump round trip went through PyYAML, which drops comments, alphabetises keys, normalises quoting and strips trailing whitespace — so purging a single fragment quietly reformatted metadata on every thread and eddy it touched, and could not run at all on a file whose body is not valid UTF-8, leaving the count wrong there. The splice reads the header only, replaces the digits in place, and writes the file back with every other byte — invalid sequences included — untouched. One fallback remains and is logged when it fires: a header whose `fragment_count` is absent or is not a plain integer cannot be spliced, and is reserialised as before, which is also what wrote it that way.

A dry run's counters now agree with what the same call would apply, exactly, across `intimate_stubs_removed`, `pair_notes_erased`, `provenance_scrubbed`, `voice_artifacts_removed`, and `wikilinks_removed` (#1340). They used to diverge for two independent reasons: a counted-only deletion left the artifact on disk for a later pass in the same run to find and count again, and a counted-only rewrite left the *old* bytes on disk so a later pass matched references the real run had already scrubbed. Both are closed by a per-operation dry-run ledger that records what an apply run would have deleted and written; the engine populates it on every run but consults it only under `dry_run`, so nothing the ledger holds can change what a real purge deletes or rewrites.

`creek redact --apply` writes alongside it at `<vault>/00-Creek-Meta/audit/redact.jsonl`, using its own three-phase schema — `phase` (`intent` / `file` / `outcome`), `operation_id`, `status`, `failure_reason` and `files`, on top of the per-file `source_path` / `pattern_names` / `match_counts` fields. It is documented in full, including what an `intent` line without an `outcome` line does and does not prove, at [redaction.md → The audit trail](redaction.md#the-audit-trail); the table above describes `purge.jsonl` only. Note that `creek redact --apply` never rewrites `00-Creek-Meta/audit/` or the legacy `Processing-Log/purge-log.json`, so redaction cannot launder records into the purge chain via the legacy-migration path. Privacy-tier overrides (e.g. `creek mine --include-tier intimate`) write to `<vault>/00-Creek-Meta/audit/privacy.jsonl`. Operational provenance from ingestion is written to `<vault>/00-Creek-Meta/Processing-Log/provenance.jsonl`, which is explicitly **not** compliance-grade and allowed to be lossy — and that is precisely why `creek purge vault` now destroys it (#1453). Each line records a written fragment's absolute path, and `_compute_base_name` builds that path out of the fragment's **title**, so the file holds cleartext titles for every fragment the vault ever contained. A record that is permitted to lose entries cannot be the reason an erasure request is refused.

A pre-Batch-C `Processing-Log/purge-log.json` from older installs is migrated automatically on first read or write — every legacy entry is replayed into the new chain, a `purge.audit.migration` marker is recorded, and the old file is removed. Migration only runs while the new log is still **empty**; once `audit/purge.jsonl` has any content the migration logs a warning and skips, leaving both files in place for an operator to reconcile by hand. Because that half-migrated state is the norm rather than the exception in a vault that has purged before, `purge-log.json` is on the vault-purge keep-list (#1453): sweeping it would destroy erasure records that had never reached the new chain.

The audit trail itself is **not purgeable** by `creek` — it's the system's compliance record. You can `git rm` it manually, but that's outside the tool.

That retention point sharpens now that `creek purge vault` names every fragment it destroys (#1340): the roster written to `purge.jsonl` after a whole-vault purge is the complete list of ids that vault held under `01-Fragments/`. A fragment id is a truncated SHA-256 over source, timestamp, and content — not reversible, and it confirms membership only to someone who already holds the exact original — but it is a durable record of *what existed*, and it outlives the erasure that produced it. When auditing what a purge leaves behind, the question to ask of each surviving artifact is whether it names **a fragment id, a source path, a title, a content hash, or raw content**. The first two are the obvious ones and they are not the worst: `provenance.jsonl` leaked a cleartext title and `State/latest.md` leaked eddy, thread and praxis titles verbatim, and a filter written around ids and paths alone would have cleared both. An operator who needs that roster gone has to remove the log out of band, by the same `git rm` above. At 35k fragments the roster is roughly 700 KB on a single JSONL line; the hash chain is unaffected, because verification hashes the stored line bytes, not anything derived from them.

The roster used not to be the only thing that survives, and it was not the most identifying: `purge_vault` preserved `00-Creek-Meta/` apart from the Adepthood staging roots and the embeddings cache, so the ingest ledger under `00-Creek-Meta/State/ingest/` outlived a whole-vault purge — mapping each fragment id to the **source path** that produced it and to a full unsalted SHA-256 of its body, neither of which the roster holds. #1453 settled that: the ledger is destroyed, along with everything else under `00-Creek-Meta/` that is not in the keep table above. What survives is now an explicit, tested list rather than "whatever nobody thought to sweep".

Scoped purges close the same hole on the path an actual erasure request takes. `creek purge fragment`, `source`, `source-path` and `daterange` erase every ledger row naming a purged id — and every row naming a source unit one of those ids came from, because the ledger is append-only and a superseded row still carries the source path and an earlier draft's content hash. The rows are physically removed and a ledger file left with no rows is unlinked; tombstoning was rejected because a row whose `content_hash` is blanked is rejected by the loader, and so becomes invisible to every reader while still spelling the fragment id on disk. `creek purge classifications` deliberately touches no rows: it deletes nothing, and wiping its rows would make the next ingest re-mint an id for every unchanged file in the vault.

## Recovery

`creek purge` works at the filesystem level — fragments are deleted from `01-Fragments/`. If you ran the wrong purge:

- **If you have a clean git working tree**: `git status` will show the deletions; `git checkout -- 01-Fragments/` restores them. Re-run `creek link` to rebuild references.
- **If you've already committed**: `git revert` or `git restore --source HEAD~1`.
- **If you haven't been committing** (don't): the only recovery is to re-ingest from the original sources.

This is one of several reasons the top-level repo is git-tracked.
