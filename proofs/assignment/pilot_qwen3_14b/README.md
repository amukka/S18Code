# Pilot: qwen3:14b, one run, kept rather than deleted

This is a single real run of `m01_median` on **qwen3:14b**, not part of the
reported grid. It is kept because it is the measurement that changed the
manifest, and a manifest change with no surviving evidence is the thing this
whole evaluation is about.

## What it cost

    call  1     30.9s     35 chars
    call  2     71.9s    472 chars
    ...
    call  9   1193.7s    287 chars
    call 11   2084.5s      0 chars   <- empty content, all reasoning
    call 12   1943.9s      0 chars
    call 13   1720.1s      0 chars
    call 14   1862.0s      0 chars
    total     9460s (2h 38m), 14 calls, 4 unusable

Nine runs at that rate is roughly 24 hours.

## Why it was slow

Not the model's throughput. Measured while it ran:

    llama-server resident   8.9 GB
    machine                 16 GB (Apple M4 Mac mini)
    swap used               5.06 GB
    memory free             14%
    pageins                 3.9M

The machine was thrashing. Calls degraded from ~31s to ~1900s over one run as
pressure built. The reported grid moved to `qwen3:8b` (5.2 GB), which leaves
real headroom. That substitution is recorded in `tasks/manifest_assignment.json`
alongside the earlier 27B -> 14B one.

## What it observed anyway

The run is not junk, and its two findings survive the model change:

- **`unverified_pass`.** The agent wrote a correct median and never once issued
  `{"action":"test"}`. Zero `command` steps in fourteen calls. The external
  grader passed the repository; the agent produced no evidence it knew that.
  This is Section 7's distinction occurring on the first real run.
- **`empty_billed`, 4 of 14 calls.** With `think` on, the model spent its entire
  `num_predict` budget in the reasoning channel and returned `content: ""`.
  Upstream measured the same on the 27B at `num_predict=8`; it reproduces on the
  14B at 1200 under memory pressure.

## What it cannot be used for

It is one run, on a different model, under a different manifest, on a machine
that was swapping. It is not comparable to the reported grid and is not counted
in it. It is a pilot, labelled as one.
