# Stage 4 — Name the currents

## The pool

The fragments are in, plain and unsorted. Now the system reads each one
and notices things about it. Tell the user, in CrawDad's voice:

> Every fragment moves at a certain frequency, sits at a certain point in
> a cycle, carries a certain stance. The system reads each one and offers
> a quiet guess at those things. I want to be honest with you here: these
> are *guesses*, and some will be wrong. That's allowed. A single fragment
> guessed slightly wrong is just one stone; it's the pattern across many
> that tells the truth.

## How to run it

1. Quietly run `creek classify --help` to confirm flags.
   Treat what it reports as authoritative over any flag written
   below — flags can drift; the help output cannot.
2. A language model does all of the naming. There is no version of this
   step without one, so say the honest trade-off first: the model reads
   every fragment, one after another, so it takes a while, and a small
   local model will be less reliable than a capable one. Unless they have
   chosen otherwise, it is a model on their own computer (Ollama) and
   nothing leaves it. If they have set up a cloud model, tell them that
   their fragments' words will be sent there, and ask before you go on.
3. With their yes, run `creek classify --vault <vault>`. If no model
   answers, the command stops, says so, and names nothing. That is fine:
   say it plainly, and see "If something goes sideways" below.
4. If they're curious how trustworthy the guesses are, and the
   `creek classify --help` output shows a `--calibrate` option, mention
   it: `creek classify --vault <vault> --calibrate` measures the model's
   agreement against a hand-checked set, and touches nothing in the
   vault. Offer it; don't insist. If the option isn't present, simply
   don't raise it.
5. Now look at the proportion that came back `unclassified`. A few
   unnamed fragments are nothing to worry about — `unclassified` is a
   real and honoured answer. But if **more than roughly a quarter** of
   the fragments the model read came back unnamed (the
   working rule is >25%; treat this as a starting heuristic to revisit,
   not a law), that's often a signal about *grain*, not about the
   classifier.

   Check the `creek classify --help` output you already have for a
   `--reatomize` flag. If it isn't there, don't mention it — honour the
   `unclassified` fragments as they are and move on to interpretation.
   If it is there, offer re-atomization gently, in CrawDad's voice:

   > A lot came back unnamed. That isn't the classifier failing. More
   > often it means the fragment is the wrong **grain** to read in one
   > breath: too wide to hold a single current. The system can
   > re-atomize: split the pieces that are too wide into smaller ones,
   > then read those. May I let it try?

   Tell them two things before you take the yes. It reads every fragment
   again, so it takes several times as long as the first reading. And it
   replaces the names already there, including any they have corrected by
   hand, so it belongs here, before they have corrected anything. If they
   already have, leave the unnamed as they are.

   With a clear yes, run
   `creek classify --vault <vault> --reatomize --force`. Without `--force`
   it passes over every fragment the model has already read, which by now
   is all of them. When it returns, look at what changed and say it in
   plain creek terms: which fragments now have smaller parts beside them,
   and how many of those parts found a name. Frame it as the creek finding
   the right width for the water, not as the system correcting a mistake.

## What to interpret

Translate the dimensions, once, simply — and do not lecture:

- **Frequency** — which of ten developmental textures the content sits in
  (survival, belonging, power, structure, achievement, empathy, systems,
  true-self listening, unity, emptiness). Many fragments touch more than one.
- **Phase** — where on a rising-and-falling cycle it sits: rising,
  peaking, withdrawal, diminishing, bottoming-out, restoration. This is
  the wavelength — the heartbeat of the whole vault.
- **Mode** — the stance the writer was taking: inhabiting, expressing,
  collaborating, integrating, absorbing, or simply being.

Then say the most important thing of this stage: **`unclassified` is a
real and honoured answer.** If a fragment refuses to be named, the system
leaves it unnamed. That is not a failure. The uncategorisable is often the
most alive material in the vault.

## The word for this stage

**Wavelength.** Not a mood tracker — a cycle-recogniser. It assumes your
creativity, energy, and attention rise and fall in waves, and it tries to
notice where you are in the wave. It never tells you where you *should*
be.

## Check in

Tell them the currents have names now, however provisional. Ask if they'd
like to see the system connect the fragments to each other, or rest.

## If something goes sideways

- **No model answers** → don't push. Nothing was named and nothing was
  harmed: the fragments wait, unnamed, until there is a model. Offer to
  help set one up, or carry on. The next pool, weaving, works without
  names. Compiling and drafting (Stages 6 and 10) need a model too, so
  say that now rather than letting them find out there.
- **They worry the guesses are wrong** → agree, warmly. Tell them about
  the review step, where they can correct anything:
  `creek review --vault <vault> --list` shows you what is waiting, and you
  can go through it with them. A correction stays. Naming again leaves it
  alone unless `--force` is given.
- **A lot came back `unclassified`** → this is not a failure of the
  classifier; it's often an invitation to re-atomize. If
  `creek classify --help` shows `--reatomize`, offer it (see step 5) and
  let the system find the right grain. If it doesn't, honour the unnamed
  fragments as they are — the uncategorisable belongs in the vault too.
