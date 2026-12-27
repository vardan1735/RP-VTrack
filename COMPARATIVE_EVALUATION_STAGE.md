# Comprehensive comparative evaluation

This is the final matched comparison of the previously validated synthetic
ordinary-workload architecture evidence. It requires no simulator reruns.
It uses immutable reviewed summary hashes and checks consistency with the
independent cross-layer command replay.

## Run at the RP-VTrack root

```sh
source .toolchain/vtrack-venv/bin/activate
python tests/test_comparative_evaluation.py
python scripts/comparative_evaluation.py
zip -r comparative_evaluation_review.zip results/generated/comparative_evaluation
```

Keep the previous generated result directories. If the reviewed summaries
have been archived instead, place the original five review ZIPs together
and pass their folder via `--review-dir`. The script rejects any changed
inputs or an existing output directory.

## Outputs

- `records.csv`: all 43 primary native runs, including controls.
- `pairwise.csv`: 33 matched contrasts in 11 stage-specific cases, each
  comparing unmitigated, VTrack and RP-VTrack.
- `reservation_ablation.csv`: ten same-policy comparisons of shared versus
  counterfactual unrestricted LLC capacity.
- `metadata_service_ablation.csv`: 12 same-policy zero versus assumed
  metadata-service timing comparisons from the 24 diagnostic runs.
- `macro_statistics.csv`: min/max/mean/median and valid count for each
  metric, separately by group and as an unweighted cross-group descriptive
  summary.
- `summary.json`: the full machine-readable result and limitations.

All percentage changes use the named baseline as denominator; negative
duration changes mean reduction. Undefined percentages are blank/null,
not zero. No final figure or thesis text is generated at this stage.

## Interpretation

Duration, ACT counts and execution latency are separate observables. The
guard can increase workload ACT counts while reducing row-open exposure.
An open interval at simulation end is right-censored; observed maxima and
summed exposure then include lower bounds rather than completed intervals.

The 43 primary runs and 24 service runs are separate diagnostic records;
they are not statistically independent replicates. Array and ordinary
request traces are not identical workloads across stages; only matched
within-case comparisons are pooled, unweighted. Timing and reservation
ablations are distinct counterfactuals, not additive overhead components.
Controller cycles include modeled maintenance/drain; application completion
cycles are separately available for cache traces.

No physical disturbance prediction, hardware safety claim, CPU IPC claim,
or exact original VTrack paper reproduction is established by these data.
