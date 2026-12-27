# P2 — Continuous circuit state and ordinary readback restoration

Prerequisite: the P1 native macro bridge was committed and passed. Keep the
original matched-read circuit directory (including its compiled plugin)
and the previous native macro bridge results. The new stage imports the
existing bridge's waveform parser and pulse verification methods.

## Run from RP-VTrack root

```sh
source .toolchain/vtrack-venv/bin/activate
python tests/test_stateful_restoration.py
python scripts/stateful_restoration.py run
zip -r stateful_restoration_review.zip results/generated/stateful_restoration -x '*.so' '*/__pycache__/*'
```

No new plugin build is needed. The runner uses the same pinned Xyce image,
1x calibrated SSRN model mean parameters and conditional macro timing.
The result folder includes full traces and may be larger than prior ZIPs.
If a case fails, preserve the partial folder and send the relevant log.

## Experiment

Four paired histories at each of two solver tolerances:
- ordinary read scan, followed by ordinary full-array readback
- ordinary read scan, followed by matched idle
- matched idle, followed by ordinary full-array readback
- matched idle, followed by matched idle

Each continuous Xyce trajectory has eight ordinary operation slots and
nine state-observation checkpoints. All cases share the same initialized
5x4 array, 300 K, native candidate macro timing, and fixed time horizon.
The scan and readback are fixed ordinary operations, not a search or
targeted physical disturbance workload. The waveform checks verify the
original SSRN-generated WL, SAE, WE and Eq signals.

Voltage-state sanity is evaluated at every checkpoint. The analysis compares
distance from each cell's initialized voltage before and after its own
readback slot with the time-matched idle case. A negative read-minus-idle
distance-change value means a smaller distance to initialization under that
comparison; it does not mean perfect charge restoration. The history interaction
compares the two matched follow-up effects, without adding per-command losses.

These are deterministic model outputs, not independent measurements. A readback
macro is not equivalent to native rank refresh, and data-state sanity is not
a calibrated failure criterion. All history is integrated within one solve;
no externally inferred incremental state update or physical mitigation
threshold is used. Solver sensitivity is recorded separately. No physical
mapping validation or protection guarantee is asserted.
