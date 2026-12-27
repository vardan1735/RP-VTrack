# Native macro timing and circuit state diagnostic

First step toward a stateful simulation interface using the existing 1x
measurement-calibrated SSRN model. The native timing values come from the
previously reviewed DDR4 Ramulator2 configuration; the circuit uses the
existing validated Xyce image, plugin, mean parameter set and Array API.

## Execute from the RP-VTrack repository root

Keep the prior `results/generated/matched_read_control/read` directory
(including its compiled dram_bundle.so) and the prior
`results/generated/native_ordinary_benchmark/summary.json`.

```sh
source .toolchain/vtrack-venv/bin/activate
python tests/test_native_macro_bridge.py
python scripts/native_macro_bridge.py run
zip -r native_macro_bridge_review.zip results/generated/native_macro_bridge -x '*.so' '*/__pycache__/*'
```

The verified Docker image is reused; no new plugin compilation is needed.
The archive includes raw PWL and Xyce waveform output, not binary plugins.
The runner refuses to overwrite old results. If a run fails, preserve the
partial folder and send the relevant case log. Do not silently change parameters.

## Design

Two macro timing profiles:
- Upstream defaults: 30 ns read/write, 18 ns precharge.
- Native candidate convention: 32.487 ns read/write, 13.328 ns precharge
  (native tCK/nRAS/nRP converted to ns).

The native-derived numbers are **input macro durations for this diagnostic**,
not validated physical wordline dwell times. The original Array API generates
its own ramps, wordline/SA/WE pulses and equalization. The measured plateau
is therefore shorter than the macro.

The ordinary test sequences are a read scan, matched idle scan, and mixed
read/write scan. All use the same initialized 5x4 array, mean parameters, and
300 K temperature. There are 6 primary runs and 3 tighter-tolerance repeats
of the native candidate. The checks validate source provenance, PWL pulse
durations, netlist topology, initialized and final storage-state sanity at
every operation boundary, and matched read/idle endpoint differences. The
tighter run provides a numerical sensitivity measurement, not a proof of
universal convergence.

No physical equivalence of ACT/PRE events to electrical waveforms is claimed.
Neither a multiple-column operation within an open row, actual write recovery,
refresh scheduling, independent device variation nor arbitrary command
history is validated yet. No threshold or physical mitigation efficiency is
inferred. This step validates whether a candidate macro convention is a
functionally usable input to the calibrated circuit, not whether it matches
real hardware.
