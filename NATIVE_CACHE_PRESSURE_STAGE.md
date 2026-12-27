# Ordinary workload LLC capacity-pressure evaluation

Use the already-validated native data-cache worktree from the previous stage.
Extract at the RP-VTrack root. Use Python 3.11 or 3.12:
```sh
source .toolchain/vtrack-venv/bin/activate
python scripts/native_cache_pressure_check.py run
zip -r native_cache_pressure_review.zip results/generated/native_cache_pressure
```
No prepare or rebuild is necessary. The script verifies the pinned source,
prior successful summary, previous script, and native library hash. It
compiles and runs a standalone C++ functional oracle before simulations.

## Cases
- 16 MiB sequential mixed array, two passes: exact nominal LLC capacity.
  Unrestricted control: 262144 hits, 262144 misses, 174763 dirty writebacks.
- 18 MiB sequential read-only array, two passes: above nominal capacity.
  Unrestricted control: 0 hits, 589824 misses, 327680 replacements.

Each case runs five configurations: bare, VTrack reservation-disabled control
and shared cache, RP-VTrack reservation-disabled control and shared cache.
Control modes disable only the application cache's reservation coupling, not
the native counter policy or metadata timing. The existing diagnostic guard
setting and assumed metadata cost are unchanged. No new physical threshold
or workload tuning is introduced. Ordinary contiguous array addresses
are not selected using the DRAM mapping or disturbance patterns.

The worker logs and raw command CSVs are preserved, so the review ZIP can be
larger than the earlier one. The runner supports continuing an interrupted
batch with the same command, validating existing completed receipts; a run
with a failed receipt is deliberately not silently retried. A different
experiment manifest or already completed summary is rejected.

Results report application completion and controller drain cycles separately,
plus misses, writebacks, capacity and reservation evictions. The 18 MiB control
already has zero hits; marginal hit losses cannot be seen in that saturated
case. Neither no displacement nor zero additional misses constitutes proof
that reservation overhead is zero for realistic workloads. This is an
architecture-level single blocking trace model, not a full processor, benchmark
suite or physical safety certification.
