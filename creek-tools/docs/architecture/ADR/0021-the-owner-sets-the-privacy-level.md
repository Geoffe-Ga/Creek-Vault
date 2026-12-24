# ADR-0021: The owner sets the privacy level, and every note is scanned on the way in

- **Status**: Accepted. The owner decided both halves on 2026-12-23.
- **Date**: 2026-12-23
- **Driving issues**: #1228 (uploads were never scanned), and the correction to
  #2291, #1752, #1742 and #1743 as merged in #2367.

## Context

Creek used to decide how private a note was. A journal source, a list of
recovery words or a voice the model read as confessional made a note
`intimate`; an essay or a named Discord channel made one `open`. A note with no
level read as `intimate` in some places and `personal` in others, and #2367 made
all of them `intimate`. Only `creek process` scanned for secrets, and it refused
the whole import when it found one.

The owner's words: "Stuff I upload should automatically be medium privacy,
unless I mark it as intimate or public either individually or as a whole. We
should also be scanning everything for secrets and pii though." On Creek raising
writing to `intimate` by itself: "stop raising it".

## Decision

**The level is the owner's.** An incoming note is `personal` unless it is marked.
A mark is `privacy_tier` in the file's own front matter, or a level declared for
the whole import (`creek ingest --tier`, the `tier` of `creek.journal` and
`creek.upload`). When both speak, the more private one holds.

**Nothing changes a level that is on record**: not a classify pass, not
`--force`, not an edit to the text. A pass fills in a missing level with
`personal` and does nothing else to it. Notes Creek had already raised stay
where they are, because the vault never recorded who set a level.

**A missing level reads as `personal` on a note only.** A compiled page or a
report with no level may quote an `intimate` note, so it still reads as
`intimate`. So does a level nobody can read, such as a typo. `creek compile`
writes the strictest level among a page's sources on it (#1282).

**Every note is scanned after it is parsed and before it is written.** Keys,
passwords, card numbers and Social Security numbers are masked in the note. Email
addresses, phone numbers, IP addresses and random-looking strings are ordinary in
a person's own writing, so they are named in its front matter and left. The
imported file is never changed.

## Consequences

- An unmarked journal is `personal`, so it may be sent to the cloud model the
  owner configured. Marking it `intimate` keeps it local, as before.
- Scanning the parsed text covers `.docx`, `.xlsx`, `.pptx` and `.pdf` without
  touching their containers. A staged upload keeps its original bytes until it
  is purged.
- `creek classify --retier` is gone. `retier` is still accepted on
  `creek.classify` and `POST /v1/classifications` and does nothing; `retiered`
  is always `0`. The published contract is unchanged.
