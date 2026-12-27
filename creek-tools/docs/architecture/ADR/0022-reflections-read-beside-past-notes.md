# ADR-0022: Reflections find past notes by where the entry stands

- **Status**: Accepted. The owner asked for this on 2026-12-23: reflections
  should "draw on voice skills", never read every note, and find past fragments
  by "relationship to a cross section between frequency, phase and dosage", and
  approved the design the same day.
- **Date**: 2026-12-23
- **Settles**: #2288 (bounding a reflection's read), by its second option.

## Context

A reflection was grounded in the *titles* of the corpus fragments nearest the
entry by embedding. To rank them it parsed every fragment in the vault. On a
50,000-fragment vault that is about 11 s of computing before any model is
called, on a route with a 30 s deadline. A managed vault has no embedding model
in its image, so for a writer paying with their own key the read bought nothing
(#2368 stopped that case). And a title says little: the model could not remember
anything for the writer, because it never saw what they wrote.

Voice had the same gap. `creek.draft` and `creek.author` choose the owner's
frequency, phase and mode skills for the piece at hand; a reflection used one
generic style whatever the entry was about.

## Decision

1. **Position first.** The fragment index carries each fragment's frequency,
   phase, dosage, mode, orientation, register, threads and eddies. A past note
   is chosen from the owner's own placed writing by a few bounded index reads,
   in this order: the same frequency, phase and dosage; the same place at the
   other dosage (medicine beside toxic, toxic beside medicine); then the
   nearest by shared links and labels.
2. **At most three notes, as short passages.** Each is one passage of at most
   700 characters. At most six files are opened to find them.
3. **An unplaced entry is placed by the model**, with one short call at the
   entry's own routing tier, and only when the vault holds placed writing. If
   the model does not answer usefully, the reflection has no past notes. No
   keyword or rule stands in.
4. **The entry's position picks the voice skills**, the owner's where they
   exist and the shipped tone for that place where they do not.
5. **Nobody waits for the index.** A reflection reads an index that is already
   good. When there is none it answers without past notes, says so in
   `past_notes_unavailable`, and a background thread builds the index.
6. **What is said about the past is checked.** A reference to a past note is
   published only when the words it leans on are in that note's passage, and a
   margin note that puts words in quotation marks the writer never wrote is
   dropped.

## Privacy

A past note is admitted only at or below both the caller's ceiling and the
entry's own tier, so a public entry is read beside public notes only. The tier
is read again from the file just before the passage is used, never trusted from
the index. An `intimate` note is reachable only under a ceiling that already
forces local routing. The index holds labels and links, never a body.

Passages do leave the vault with the entry, to the provider that writes the
reflection. That is new: before, titles did. The owner approved it on
2026-12-23, for up to three passages, never from `intimate` notes.

## Consequences

- The cost of finding notes no longer depends on the size of the vault. The
  test pins it as a count of SQLite steps, at 2,000 and at 50,000 fragments.
- A vault that has not been classified has nothing to look up by position, and
  its reflections have no past notes until `creek classify` has run.
- Reflections stop using embeddings. A letter's related pages still do.
- Finding notes by meaning, on top of position, is a separate decision about
  where an embedding model would run.

## Rejected

- **A cap on the embedding read** (#2288, option 1). It bounds the cost by
  ignoring part of the vault, chosen by file order.
- **Bodies in the index.** It would save opening three files, and put every
  note's text in a second place that a purge must reach.

## Addendum, 2026-12-27: letters read beside past notes too

A letter remembers with its writer and names where they stand (#2530). So it uses
the same lookup, at the same bound and under the same tier rule. Four things
differ.

- **An entry is placed even when the vault holds no past writing.** A letter
  teaches the place itself, so the short call is worth it on its own.
- **A letter is kept, and a reflection is not.** So a letter records every past
  note it was shown, and erasing one of them erases the letter. It counts what
  was shown and not what was quoted, because telling the two apart would mean
  matching words. The caller is sent the same list (contract 0.67), so that it
  can delete the copy it keeps. A caller that cannot be told is shown no past
  note.
- **The two newest letters are shown as well**, cut to their openings, so that a
  new one does not repeat them. They do not count as sources.
- **An entry flagged for care is read beside nothing.** On such a page care comes
  before teaching.
