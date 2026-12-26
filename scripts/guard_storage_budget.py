#!/usr/bin/env python3
"""Logical bit-count estimate for a prospective bank-indexed duration guard.

Not an implementation, synthesis, area, power, timing, or a safety estimate.
No physical threshold is derived. Assumes existing controller command queue
and verified issue feedback; omits any queue expansion and diagnostic stats.
"""
import argparse
import json
from pathlib import Path

PIN = "7bead6cb7c4b03e095c6d4769ae3181a8e0bf6da"
# DDR4_8Gb_x8 in pinned python/ramulator/dram/ddr4.py; single rank/channel.
BANKS = 4 * 4
ROWS = 1 << 16
TARGET = 256  # previously used diagnostic setting only
NRP = 16      # prior verified native DDR4_2400R timing

def budget(banks, rows, target, recovery):
    if min(banks, rows, target, recovery) <= 0:
        raise ValueError("All quantities must be positive")
    fields = {
        "open_valid": 1,
        "internal_origin": 1,
        "saturating_age_counter": target.bit_length(),
        "guard_pending": 1,
        "recovery_countdown": recovery.bit_length(),
    }
    row_bits = (rows - 1).bit_length()
    def entry(field_widths):
        per_bank = sum(field_widths.values())
        return {
            "fields_bits_per_bank": field_widths,
            "bits_per_bank": per_bank,
            "state_bits": banks * per_bank,
            "state_bytes_equivalent": banks * per_bank / 8,
            "packed_bytes_rounded_up": (banks * per_bank + 7) // 8,
        }
    return {
        "banks": banks,
        "rows_per_bank": rows,
        "assumed_age_counter_max_cycles": target,
        "assumed_recovery_max_cycles": recovery,
        "reuse_existing_open_row_address": entry(fields),
        "duplicate_open_row_address": entry({**fields, "open_row_address": row_bits}),
        "duplicate_open_and_pending_row_addresses": entry({
            **fields, "open_row_address": row_bits, "pending_row_address": row_bits
        }),
        "optional_global_programmable_target_bits": target.bit_length(),
    }

def self_test():
    r = budget(BANKS, ROWS, TARGET, NRP)
    assert r["reuse_existing_open_row_address"]["state_bits"] == 272
    assert r["duplicate_open_row_address"]["state_bits"] == 528
    assert r["duplicate_open_and_pending_row_addresses"]["state_bits"] == 784
    assert budget(32, ROWS, TARGET, NRP)["reuse_existing_open_row_address"]["state_bits"] == 544
    assert budget(1, 2, 1, 1)["reuse_existing_open_row_address"]["state_bits"] == 5
    try:
        budget(0, ROWS, TARGET, NRP)
    except ValueError:
        pass
    else:
        raise AssertionError("Invalid geometry accepted")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("results/generated/guard_storage_budget.json"))
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    self_test()
    if args.self_test:
        print("Storage arithmetic tests passed.")
        return
    document = {
        "kind": "architectural_state_bit_budget_not_synthesis",
        "pinned_ramulator_commit": PIN,
        "basis": "pinned DDR4_8Gb_x8 preset, validated native diagnostic timing",
        "target_is_physical_safety_threshold": False,
        "reference_geometry": budget(BANKS, ROWS, TARGET, NRP),
        "hypothetical_bank_count_scaling": [budget(b, ROWS, TARGET, NRP) for b in (16, 32, 64, 128)],
        "assumptions": [
            "Fixed bank-indexed slot per bank, one outstanding guard request for a bank.",
            "Age saturates at software diagnostic target; hardware overshoot statistics are omitted.",
            "Existing controller queue supplies bank identity and completion feedback; arbitration and stale-request handling still need design and verification.",
            "Existing row address may be reused, or explicitly budgeted as duplicated state.",
            "Per-bank recovery counter is budgeted conservatively; existing timing state may support reuse.",
            "No storage counted for VTrack baseline, queue expansion, routing, clocking, ECC, debug counters, synthesis mapping or control logic.",
        ],
        "ppa_validated": False,
        "rtl_implemented": False,
        "physical_safety_certified": False,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as f:
        json.dump(document, f, indent=2)
        f.write("\n")
    print("Storage estimate:", args.out)
    for key, item in document["reference_geometry"].items():
        if isinstance(item, dict):
            print(key, item["state_bits"], "bits,", item["state_bytes_equivalent"], "bytes equivalent")

if __name__ == "__main__":
    main()
