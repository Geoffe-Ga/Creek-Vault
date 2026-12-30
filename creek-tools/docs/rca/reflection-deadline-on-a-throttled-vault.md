# RCA: a reflection ran past its 30 seconds on a throttled vault

## Problem statement

`POST /v1/reflections` on a managed vault answered `503 temporarily_unavailable`
after 30,018 ms, the request deadline. Nothing crashed. Over the same half
minute the machine's CPU balance went from about 6 seconds to zero and steal
rose to 93%. An earlier fix (#2368) removed a real waste, reading every fragment
per reflection, and the failure came back.

## Root cause

A managed vault is a Fly `shared-cpu-1x`: 6.25% of a core sustained, plus a
balance it saves up when it uses less. A reflection waits for a model for most
of its time, so it only fits in 30 seconds if the vault's own work around it is
small or there is balance to pay for it. Neither held:

1. **There was no balance.** Adepthood's recovery loop read
   `GET /v1/access-log` every 20 to 30 seconds. `read_rows` decoded and hashed
   every row of the log each time, whatever `after` was, and the handshake
   before each read appended a row. The polling alone used the whole 6.25%.
2. **The first reflection of a process was about 20 times dearer than the
   next.** The image held no compiled bytecode: the base image ships the
   standard library without it, `uv sync` was not asked for it, and
   `PYTHONDONTWRITEBYTECODE` with a read-only runtime keeps it from being saved.
   The first reflection therefore compiled the vendor SDK, about 1,300 modules,
   from source.
3. **The reflection started its own competitor.** The first read of the index
   in a process starts a check of every file in the vault. It ran beside the
   reflection it was meant to stay out of the way of.

## Evidence

Measured on a synthetic vault of 13,000 fragments and an 80,000-row access log,
with the model stood in for. CPU seconds on a cloud core, which is faster than
the vault's.

| Work | Before | After |
|---|---|---|
| Imports at start | 1.8 to 2.0 s | 0.7 to 1.0 s |
| First reflection of a process | 1.6 s | 0.6 s |
| Later reflections | 0.08 s | 0.08 s |
| One caught-up access-log read | 0.28 s | under 0.001 s |

A vault woken with 5 seconds of balance, on a machine modelled at 2.5 times
slower (chosen so that a start takes as long as the real one's), then asked for
two reflections:

| | Before | After |
|---|---|---|
| Ready to answer | 40 s | 4 s |
| First reflection | timed out at 30 s | 7.5 s |
| Second reflection | timed out at 30 s | 14 s |

With the polling switched off and no balance, the old image's first reflection
still timed out. Stopping the polling was therefore not enough.

### Ruled out

- **A crash or a restart during the reflection:** the process answered.
- **A refused or truncated model reply, or a rejected key:** each answers in
  seconds with its own refusal line. This one ended at the deadline.
- **Memory:** a starved vault was sent 24 access-log reads that were abandoned
  at the deadline. It grew by 1.6 MB. Two earlier machine stops, with no
  memory available, are **not explained** by this and stay open.

## Impact

Every reflection that was the first after a start, or that met an empty
balance. Once an idle vault stops as designed, that is most of them.

## Contributing factors

- CPU cost was never measured on a fresh process, only on a warm one.
- Tests with counts covered what a reflection reads, not what the server does
  beside it.
- The image contract checked which packages ship, not whether they are compiled.

## Fix

- `read_rows` reads back from the end of the log to the row the caller holds,
  checking each link. If the chain after that row is not whole, it falls back
  to one full pass, so a break is still served as it stands.
- The image compiles the standard library, the dependencies and Creek.
- `IndexWarmer.answering()` holds index upkeep until no reflection is waiting.
- `alert_on_tampering` read the whole log while the app was being built: 0.46 s
  for 80,000 rows. A start now only marks where the log ends, and the rows up to
  that mark are checked a minute later, or when the vault stops if that comes
  first (#2389).

The polling itself is fixed in Adepthood.

## What stays

- A vault with no balance at all is still slow on its first reflection: on the
  slowest machine modelled (four times slower) it still timed out, and the
  second one answered in 28 seconds.
- The access-log check still costs about the same CPU once per start. It
  is only spent later, so a reflection asked for a minute after a start can meet
  it.

## Prevention

- `test_a_caught_up_read_costs_the_same_however_long_the_log_is` counts decoded
  rows for a short and a long log.
- `test_building_and_starting_the_app_reads_no_row_of_the_log` counts the rows a
  start decodes.
- `test_index_upkeep_starts_only_once_the_reflection_is_answered` pins the order.
- `scripts/container-contract.sh` checks the bytecode in the built image.
