# Cross-layer evidence validation

This is an executable **interface compatibility audit**, not a bit-flip
predictor or a physical security evaluation. It combines the previously
reviewed matched ordinary-read electrical simulations with the previously
reviewed native ordinary workload, data-cache, and capacity-pressure results.

## Run from the RP-VTrack root

Keep all previous generated result directories. Extract this ZIP at the
repository root, activate the previous Python environment, and run:

```sh
source .toolchain/vtrack-venv/bin/activate
python tests/test_cross_layer_validation.py
python scripts/cross_layer_validation.py
zip -r cross_layer_validation_review.zip results/generated/cross_layer_validation
```

No Docker runs, new simulator build, or new DRAM request traces are needed.
If earlier artifacts have been removed from the repository, place the four
original review ZIPs in a local folder and pass its path using
`--review-dir`. The evidence hash lock rejects changed input files.

## What it verifies

- 10 Xyce simulations (5 paired read/idle conditions) are reanalyzed from
  the raw waveform, netlist and input hashes, including the held-out and
  tighter-tolerance condition.
- 43 native ordinary workloads are independently replayed from their raw
  issued command logs. Reconstructed counts, guard totals and cycle
  accounting must match the native stats.
- 11 matched VTrack versus RP-VTrack workload comparisons record ACT counts,
  closed row-open maxima, right-censored observations and duration exposure
  per application access, alongside controller completion cycles.
- Numerical time-range overlap is computed separately for the electrical
  read-duration and wordline-high-plateau domains, classified by logical
  interval column-command count. No row identifiers are emitted.

Numerical overlap is **not a semantic or physical mapping**. Even a single-read
logical interval in either numeric range is not eligible for physical scoring.
The field `physically_eligible_intervals=0` means no interval has established
eligibility, not that no intervals could ever be physically compatible.

## Outputs

`results/generated/cross_layer_validation/summary.json` contains the verified
electrical replay, 43 logical exposure records, 11 comparisons, and an
explicit physical-integration readiness gate. `comparisons.csv` is a compact
table for later analysis. `partial_results.json` tracks progress.

Independent raw device data, a validated controller-to-circuit timing
mapping, incremental state evolution including recovery, and physical
adjacency are still missing. The audit cannot produce a safe duration,
failure threshold, aggregate charge-loss prediction, or measured security
improvement. Right-censored observations represent lower bounds only.
