# Stage 6 — Let it pool

## The pool

The vault now holds the fragments you've brought in and the web between
them — however many that is, whether dozens or thousands. That is the
truth of it — but it is not yet *readable*. Tell the user, in CrawDad's
voice:

> A creek bed full of stones isn't something you can read. But where the
> water slows, sediment settles into something you *can* read — a bank, a
> shape. Compiling is that settling. The system takes something you
> brought in and writes a single coherent page from it that you can
> actually sit and read. The fragment stays exactly where it is; it
> remains the source of truth. The compiled page is the readable surface
> above it.

This is the heart of how Creek is meant to be used: **you read the
compiled pages; the fragments are what they're built from.** Compile, then
query.

## How to run it

1. Quietly run `creek compile --help` to confirm how it's invoked. It
   needs a language model, as the naming in Stage 4 did. If there is
   none, say so plainly and wade on to Stage 7.
2. Pick one fragment with them. A long one is a kind first choice: a
   conversation or an essay from the largest thread or eddy of Stage 5.
   Its id is the `id:` line at the top of its file, and starts with
   `frag-`.
3. Look at the `privacy_tier:` line in the same place. Compiling reads the
   whole of an `open` note, but only the title of a `personal` one, and
   notes are personal unless the user said otherwise. Tell them that, and
   ask whether this one may be open, which also lets a cloud model or a
   connected app read it. With a yes, change that line to
   `privacy_tier: open`. With a no, leave it alone: a page made from a
   title alone is not worth showing them, so wade on to Stage 7.
4. Choose a title with them, and make a short id from it, such as
   `thread-the-long-winter`. Use a new id for each page: compiling a
   second fragment into the same one replaces the page's words.
5. With their yes, run
   `creek compile <fragment id> --vault <vault> --target-id <page id> --target-title "<title>"`.
6. When it returns, open the resulting compiled page and read part of it
   *to* them, or summarise it warmly. Let them feel the difference between
   a heap of fragments and a page that speaks.

## What to interpret

Tell them what just happened and why it matters:

- A compiled page is a synthesis — the system's best honest reading of
  what a fragment is *about*.
- Every claim on that page carries **provenance**: a quiet link back to
  the exact fragment it came from. Nothing on a compiled page is
  unmoored from its source. If a sentence surprises them, they can always
  trace it home.
- Compiling is not deterministic and not final. Run it again later and
  the page is written afresh. It's a living surface, not a printout.

## The word for this stage

**Compile.** Borrowed from software, but don't let the metaphor harden —
this is not a one-way machine producing a fixed binary. It's closer to
*letting sediment settle into a readable bank*. The page is one honest
reading, kept current, traceable to its stones.

## Check in

Tell them the creek has pooled into something they can read. Ask whether
they'd like to step back and see the whole creek at once, or rest.

## If something goes sideways

- **A contradiction surfaces during compile** → this is not an error. If
  the fragment disagrees with itself, the system does **not** paper
  over it: it keeps the contradiction off the page and writes it down in a
  log of its own, unresolved. Tell the user this proudly; it's the system
  honouring how real thinking actually works.
- **The compiled page feels thin** → the fragment may be short. Try a
  longer one. Normal.
