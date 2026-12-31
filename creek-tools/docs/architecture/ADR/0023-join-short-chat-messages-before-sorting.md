# ADR-0023: Short chat messages are joined before they are sorted

- **Status**: Accepted. The owner decided on 2026-12-31: "yes, join short chat
  messages into one longer note before sorting."
- **Date**: 2026-12-31
- **Driving issue**: #1457. Follows ADR-0011, which retired the zoom-out
  aggregator and set three conditions for what comes after it.

## Context

A one-line chat message is a note of its own. The model is asked for a
frequency and a phase of "ok, tomorrow then", cannot tell, and says so. The
messages around it would have told. ADR-0011 asks any design that joins them to
keep the strictest privacy level, to change nothing when run again, and to look
at the whole corpus before it decides about one note.

## Decision

**A joined note replaces its messages.** It is not a parent above them, so the
vault holds each word once and there is no ladder to climb. `--reatomize` is not
involved, and its zoom-out direction stays retired.

**When.** At the start of a whole-corpus `run_classify`, under the content lock,
once a model is known to be there and before any note is read for it.
`creek process` sorts before it writes, so it joins what it is about to sort in
memory. Both ask one pure function. A pass that names its notes joins nothing.
`classification.join_short_chats` turns it off; it is on by default.

**What joins.** Two or more messages that follow each other in one conversation
(platform, conversation, channel) and agree on every line of `source`, on the
privacy level and on the calendar day of `created` and `authored_at`. Each has
at most 60 words, follows the one before within 60 minutes, and the whole has at
most 300 words. The day and the source have to agree so that an erasure by date
or by source goes on matching exactly what it matched. Anything else in between
ends the run: a longer message, a message by another author, a note that may not
be joined.

**What never joins.** A note that says anything beyond what an import writes:
one that is sorted, in a thread or an eddy, split or part of a split, flagged by
the secret scan, known to a ledger, of a level other than `document`, moved to
another folder, or joined already. A tag counts unless it is a `#word` of the
note's own text, which the import turns into one: a Discord note opens with
`# #garden`, so nearly all of them have the tag `garden`. The joined note keeps
every tag. Nor one whose header has a key Creek
does not know, whose file is more than two minutes newer than its import (so
somebody edited it), that has no date, that shares its moment with another by
the same author (so the order is a guess), or that a page outside `01-Fragments`
names. Where Creek cannot tell, the note stays as it is.

**Privacy.** Neighbours of different levels are not joined. The level is
computed all the same, as the strictest of the members, so a joined note can
never be filed below one of them. A message with no level is `personal`
(ADR-0021).

**The joined note.** The words verbatim, in time order, under one heading.
`joined_from` lists every message: its id, its time and the SHA-256 of its text.
`aliases` lists the file names, so a link to a message opens the note that holds
it. The id is a hash of the members' ids.

**Nothing is lost.** The joined note is written and read back, and only then are
the messages removed, each only if its file has not changed since it was read.
The ids of the notes being made are kept in
`Processing-Log/joining-chats.jsonl` until the pass has finished, vectors and
upload receipts included. A pass that finds the file finishes that work first.

**Importing again.** `FiledNotes` knows a member by its id and by its words, so
the same export, or a later one, files nothing twice. A better reading of an old
message (#2494) does not rewrite a joined note. A message edited at its source
has other words, so it is filed as a new note beside the old one, as an edited
chat message always was.

**Erasing.** Erasing a member by its id erases the joined note whole, because
its other words cannot be told apart from what the owner asked to erase, and the
dry run says so. The members' ids count as erased wherever an id is cited.

**Cost.** The sidecar index picks the candidates. Only those are opened, and
beside them the pages outside `01-Fragments`, once, to see what they name.
Joining 43,750 made-up messages of a 50,000-note vault into 6,250 notes took
114 s of one CPU (170 s in all) and 150 MB. The next pass, with nothing to join,
took 3 s. The lock is let go after about every 100 messages.

## How ADR-0011's conditions are met

| Condition | Here |
|---|---|
| Level is the maximum of the members | Computed by `max_source_tier`, tested with members of different levels |
| Running again changes nothing | A joined note never joins; the id depends on the members alone |
| Corpus-level batching | A pass over the index before the per-note loop |

## Consequences

- In a Claude or ChatGPT conversation the answer stands between two questions,
  so little joins there. This is for Discord and for questions left unanswered.
- A Discord note says its channel's name and not its server. In a data package
  the file tells two channels of one name apart. Messages that Creek's own bot
  captured have no file, so there two channels of one name read as one.
- Notes sorted before this change stay as they are.
- The numbers (60 words, 60 minutes, 300 words) are constants with one switch,
  not settings. They are a judgment and can be changed here.
- A link from one chat note to another is not looked for. It keeps working
  through `aliases`.
