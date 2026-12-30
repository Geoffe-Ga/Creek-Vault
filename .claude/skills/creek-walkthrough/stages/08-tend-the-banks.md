# Stage 8 — Tend the banks

## The pool

A creek is tended, not managed. Tell the user, in CrawDad's voice:

> Every so often you walk the banks. You notice what's grown, what's gone
> quiet, what contradicts itself, what's been gathering in the corners.
> There's a single command that does this whole walk for you. It does
> not *fix* the creek — it *shows* you the creek, honestly. Some of what
> it shows you is meant to be left exactly as it is.

## How to run it

1. Quietly run `creek lint --help` to confirm flags and checks.
2. Run `creek lint --vault <vault> --since 1mo` for the user. Without
   `--since` it leaves out the paradoxes, the synchronicities and the
   unnamed.
3. When it returns, open the report it names and walk them through what
   the tending found.

## What to interpret

`creek lint` is one walk with several kinds of noticing. Translate each
gently, and be very clear about which are *housekeeping* and which are
*infrastructure for emergence* — not problems:

Housekeeping (genuinely worth tidying):
- **Broken links** — a wiki-link pointing nowhere. Worth mending.
- **Orphan compiled pages** — a synthesis page nothing points at.
- **Duplicate sources** — one file that came in twice, by two doors.

Emergence — **not problems, not chores** (say this plainly):
- **Paradoxes** — fragments where you genuinely contradict yourself. The
  system collects these and **never resolves them**. Holding two true
  things at once is not a bug in a person; the vault refuses to flatten
  it. A new vault shows none, because the walk only counts the ones
  already gathered. If they have a model and are curious, offer to look:
  `creek report --type paradox --vault <vault>`.
- **Compost** — ideas and threads you set down or let go. The vault keeps
  them, gently, because a let-go idea often fertilises a future one.
  Nothing is deleted; it decomposes.
- **The unnamed** — fragments that resisted every category, gathered so
  you can notice if *they* start to cluster into something the ontology
  doesn't yet have a word for.
- **The tag garden** — which of your own tags are growing, which might be
  becoming a real thread.

## The word for this stage

**The liminal.** The deliberately uncategorised part of the vault —
paradox, compost, the unnamed. It is not the failure of the system. It is
a room the system keeps *for* you, because the most important things often
arrive before they have a name.

## Check in

Tell them the banks are tended. Ask whether they'd like to find what wants
to be written, or rest.

## If something goes sideways

- **Lint surfaces a lot of paradoxes or compost** → this is richness, not
  debt. Make sure the user does not feel handed a chore list. The only
  things that ask for action are the housekeeping ones; the
  rest is the vault being alive.
- **They want to "clean up" the liminal** → gently hold the line. Explain
  that force-sorting the uncategorised is the one move the whole project
  is built to refuse.
