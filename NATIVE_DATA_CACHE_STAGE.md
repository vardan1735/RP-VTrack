# Native data-cache integration (diagnostic)
Run in RP-VTrack root after the native LLC service stage passes. Preserve its
worktree and generated results. Extract this archive at the repository root.
With the same Python 3.11/3.12 environment:
```sh
python scripts/native_data_cache_check.py prepare
python scripts/native_data_cache_check.py build
python scripts/native_data_cache_check.py run
zip -r native_data_cache_review.zip results/generated/native_data_cache
```
The new worktree is external/ramulator2-rpv-data-cache. Existing source and
results are not overwritten. The runner verifies the previous service stage,
tests the cache separately, and records raw issued commands, stats and receipts.

The native frontend blocks on one outstanding 64-byte DRAM transaction. Each
application access checks a 16 MiB, 16-way, 16384-set write-allocate LRU cache.
A demand miss sends a line read. Dirty replacement, reservation displacement,
and end-of-trace flush emit writes; clean evictions do not. Live reservations
are queried from the native metadata store after each revision. The model
assumes physical ways 0 through r-1 are revoked, even if unreserved ways are
free, and models no relocation of displaced data. Epoch invalidation releases
reserved capacity but does not restore displaced lines.

The three fixed ordinary array traces run in five modes: bare, VTrack with
assumed service and reservation sharing off/on, and RP-VTrack with assumed
service and reservation sharing off/on. Sharing-off modes are counterfactual
controls, not deployable defenses. The native guard uses the previously tested
diagnostic setting (not a measured or safe physical threshold). No architecture
or workload tuning is performed.

This is a blocking functional cache with a trace-time model, not a CPU,
SRRIP, coherence, physical cell validation, or full paper reproduction. The
end-of-trace dirty flush is included in total controller cycles; application
completion time is recorded separately. Write callbacks indicate native
controller completion, not physical write recovery. A lack of reservation
displacements on these ordinary traces is a valid outcome, not a failed test.
