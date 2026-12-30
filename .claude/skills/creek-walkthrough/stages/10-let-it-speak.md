# Stage 10 — Let it speak

## The pool

This is the pool the whole creek has been flowing toward. Tell the user,
in CrawDad's voice:

> You picked a seed. Now the vault will draft it — and here is the thing
> that makes this different from asking any chatbot to write an essay: it
> drafts in *your* voice. Not a generic competent voice. Yours. It has
> read how you actually write — your metaphors, your rhythm, your comfort
> with paradox — and it writes from that. The draft is a starting point
> that already sounds like you, so your editing is editing, not
> translation.

## How to run it

1. Quietly run `creek draft --help` to confirm flags. Drafting needs a
   language model. If there is none, say so and let the seed keep.
2. Ask what the draft may read. Unless they have marked their notes
   otherwise, notes count as personal, and a draft sees only the titles of
   personal notes. If they are glad for it to read the notes themselves,
   run `creek mine --vault <vault> --include-tier personal` and find their
   seed in that list, since it can differ from the first one. Then add
   `--include-tier personal` to the command below as well. If their model
   is a cloud one, say that those words will be sent there.
3. Run `creek draft --vault <vault> --index <n>` for the user. `<n>` is the
   place of the seed they chose in the list, counting from 0, so the
   first is 0 and the third is 2.
4. When it returns, open the draft and read it *to* them, or share it in
   full. Then sit with it together.

## What to interpret

Explain, simply, what the system did to make the draft sound like them:

- It assembled a **skill stack** — the parts of your voice that fit this
  piece: the frequency it lives in, the phase you're in, the register it
  wants (confessional, analytical, playful, prophetic). It drafts through
  that stack, not through a blank generic voice.
- It pulled the **source fragments** the seed came from, so the draft is
  grounded in things you actually wrote, with provenance kept. A seed from
  an unexplored corner has no fragments behind it, so its draft is more
  invention than memory. Say so if that is the one they chose.
- The draft was saved into the vault as a draft — a real file, with a
  record of which seed and which skills made it. You can ask for it
  again later and watch how the same seed drafts differently as the vault
  grows.

Then say the most important sentence of the whole walkthrough:

> **You always have the final say. Always.** The vault mines, suggests,
> and drafts. What gets published, what gets changed, what goes quietly
> back to compost — that is entirely, only, yours.

Be honest, too: a first draft is a first draft. If it sounds slightly off,
that's expected and useful — the system gets truer as more of your writing
flows in and as you correct it. The draft is the beginning of a
conversation, not a verdict.

## The word for this stage

**Voice.** The reason the whole apparatus exists. Every earlier stage —
the fragments, the classifying, the linking, the compiling — was in
service of this: that when the vault writes, it writes as *you*, so the
last mile is yours to walk and not far.

## Check in

Ask them, gently, how the draft sat with them. If it sang, name that. If
it didn't, take their side and explain what would make it truer over time.
Then ask: would they like to meet CrawDad properly — the way you'll do all
of this day to day, in conversation — or rest here, with their draft?

## If something goes sideways

- **No voice skill tree yet** → drafting leans on a voice profile built
  from the user's own writing; if little of their writing is in the vault
  yet, the draft will be more generic. Say so honestly and frame it as a
  thing that deepens, not a thing that's broken.
- **The draft misses their voice** → don't defend it. Agree, and explain
  the two things that close the gap: more of their real writing ingested,
  and their corrections during review. Voice fidelity is earned over
  time, not switched on.
