# RP-VTrack — physical validation boundary and hardware-state estimate

## Research objective

Implement and assess a duration-aware extension of VTrack in simulation. The
hypothesis is that activation accounting combined with controller-managed
row-open duration can reduce duration exposure beyond activation-only
accounting. A reduction in logical exposure is not in itself a reduction in
measured physical errors.

## Evidence and what each result establishes

| Evidence | Status | Scope |
|---|---|---|
| Pinned DRAM_ReadDist_Sim 1× configuration, representative fit and analysis outputs | Reviewed | Uses upstream calibrated parameters; raw measurements not provided |
| Ordinary circuit read/write and matched read/idle diagnostic | Passed | Correct deterministic operation and a local duration-dependent voltage effect |
| Held-out circuit interpolation and tolerance check | Passed | Numerical/local-model consistency only |
| Native timed VTrack and controller duration guard | Tested | Idealized victim accounting plus legal-command scheduling in the reviewed DDR4 controller |
| Paired ordinary workload benchmark | Passed | Memory-controller completion and performance, 18 runs and 342 checked conditions |
| Independent physical model validation | **Blocked** | No independent device measurements, physical failure thresholds or validated incremental transition model |
| Full original VTrack replication | Incomplete | LLC/backing-store/cache timing model and original paper workload suite not implemented |

### Circuit evidence

Source: `ordinary_read_duration_review.zip`, summary of ten matched Xyce
simulations in a fixed mean-parameter 5×4 array at 300 K, with 16 unselected
cells. It is not a population experiment.

| Read duration (ns) | Wordline high plateau (ns) | Mean absolute matched excess change (µV) |
|---:|---:|---:|
| 30 | 25 | 27.791 |
| 36 | 31 | 29.269 |
| 42 | 37 | 30.452 |
| 48 | 43 | 31.427 |

The aggregate increases 13.08% across the tested duration domain. The held-out
42 ns endpoint has an interpolation residual of 0.344% of its observed mean
absolute excess change; tightening the solver tolerance changes that endpoint
by 0.00162%. The held-out endpoint is simulated, not measured on independent
hardware. No extrapolation, additive per-command charge-loss model, or physical
safe duration is inferred. Read duration, wordline-high time, and logical
controller ACT-to-PRE time are not interchangeable without an explicit
validated mapping; the controller setting also lies outside the tested local
circuit domain.

The upstream README identifies the raw DRAMBender file
`data/sasa1b_cells.csv` as not redistributed. The representative fit and
aggregate analysis files are available and were reviewed, but cannot substitute
for independent labelled observations. The existing Group G scientific
estimator gate must remain blocked; changing its readiness flags does not
establish a compatible incremental transition model.

### Architecture/performance evidence

Source: `native_ordinary_benchmark_review.zip`, same pinned DDR4 build and
six ordinary synthetic traces with 8,192 requests each, each run under three
controller configurations. The comparison below uses the timed VTrack model
as denominator. A single experimental duration setting is fixed for all
workloads. No optimization of that setting was performed.

| Workload | Execution-cycle change | Callback-throughput change |
|---|---:|---:|
| Sequential read | 10.11% | -9.18% |
| Sequential write | 16.87% | -14.44% |
| Sequential mixed | 15.68% | -13.55% |
| Two-stream read/write | 0.12% | -0.12% |
| Randomized mixed 1 | 0.04% | -0.04% |
| Randomized mixed 2 | 0.23% | -0.23% |
| Arithmetic mean across the six traces | +7.17% | −6.26% |

All 147,456 finite-trace request callbacks completed across the 18 runs. The
observed reduction of maximum closed logical row-open duration is a descriptive
result on these traces. The active guard can be delayed by scheduler/DRAM
constraints, so it does not establish a hard deadline or a safety guarantee.
Open intervals at simulation termination are right-censored. The controller
uses synthetic logical victim adjacency and an explicit maintenance proxy;
physical adjacency/restoration is not certified. Completion-time and
callback-throughput are memory-controller measurements, not CPU IPC or
application speedup.

## Prospective hardware-state estimate

Source geometry: reviewed pinned Ramulator2
`python/ramulator/dram/ddr4.py`, preset DDR4_8Gb_x8, one channel and rank,
four bank groups, four banks per group, 65,536 logical rows per bank.
Native diagnostic resolves nRP = 16 cycles. The current software uses C++
containers and full request IDs/timestamps; the following estimates a
**different prospective compact hardware representation**, not measured C++
memory use or actual RTL.

For a fixed bank-indexed slot with existing controller command-queue feedback:

| Field | Bits per bank |
|---|---:|
| Open-valid | 1 |
| Internal-command classification | 1 |
| Saturating row-age counter (0 through experimental target of 256) | 9 |
| Guard pending | 1 |
| Recovery countdown (0 through 16) | 5 |
| Total without duplicated row address | 17 |

The illustrative fixed-width age counter represents expiry only; it cannot
retain arbitrary overshoot for statistics. If required, an open-row address
and a pending-row address need 16 bits each for this geometry. The overhead
of a programmable target register would be additional (9 bits for this
illustrative maximum). Bank identity comes from the slot index.

| State accounting scenario | Bits per bank | Total bits (16 banks) | Byte equivalent |
|---|---:|---:|---:|
| Reuse baseline open-row address | 17 | 272 | 34 |
| Duplicate open-row address | 33 | 528 | 66 |
| Duplicate open and pending row addresses | 49 | 784 | 98 |

These are logical data-state budgets, not upper/lower bounds on all hardware
cost. A real design must establish stable association of pending requests with
bank/open-row state, queue capacity, stale-request handling, command
arbitration, timing closure, and safe reset. The budgets exclude additional
queue payload/control/tag overhead, timing logic, comparators, physical
register mapping, PPA, diagnostic counters, and the pre-existing VTrack
counter infrastructure; no existing row-address storage savings are claimed
unless reuse is verified. No RTL implementation, synthesis, or PPA
measurement is asserted. `scripts/guard_storage_budget.py` reproduces the
bit arithmetic and hypothetical bank-count scaling.

## Remaining research gates

1. Obtain an authorized independent measurement dataset (with clear device,
   condition, units, and provenance) or document the absence of one. Reusing
   the upstream fitted model is not independently revalidating it.
2. Establish model transfer validity across conditions, history/restoration,
   physical adjacency and variability; review a validated state transition
   before using it in online policy. Until then no physical error-rate,
   calibrated threshold, or guarantee follows from these experiments.
3. Separate paper-reference VTrack from this idealized timed functional
   implementation. A full paper-level performance comparison requires
   the missing cache/metadata model and matching workloads.
4. Report prototype performance and the conditional storage budget as
   simulation/engineering results. If data are unavailable, clearly label
   physical effectiveness as future work in the final report.

## Provenance

Hybrid source claim: `fde011b885b41b90b30dfe928ac0f3443d325a9e`.
Ramulator2 source claim: `7bead6cb7c4b03e095c6d4769ae3181a8e0bf6da`.
Source archives and result archives were supplied via the project review
workflow. Hashes identify the exact reviewed archives; they are not signed
attestations or independent experimental validation.

| Archive | SHA-256 |
|---|---|
| `hybrid_source_review.zip` | `246030bce2b26c8edd9bc3989b84c75dda3db2e4c53ecddb9b1dbaa7f2aab11c` |
| `calibration_reference_review.zip` | `89b0675a07b118acbf092de44f8834db329b69bb5397f9c31219f723c1bbc383` |
| `ordinary_read_duration_review.zip` | `4a8fae672cc96e7b0f34857708b4f3cd85e6cd3fbff58f9723b9ae3f0e072db5` |
| `native_row_open_guard_review.zip` | `187290b9af7798aa888fb00f5b99115e252da81e64d3591f844c6b696367521a` |
| `native_ordinary_benchmark_review.zip` | `3a6ca71c25d41133e62abe4f54330b897ad1aca7a2787a4f0f06573ccf30bf2b` |
| `ramulator_source_review.zip` | `dec5c838e90b281eac7b56ab11751416ba52ba56184fd922c5a25ef5cc34a6a5` |
