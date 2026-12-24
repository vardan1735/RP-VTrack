"""RP-VTrack C01: deterministic, small simulated command fixtures.

Only abstract software-regression fixtures are generated here. No hardware
access, device address mapping, physical threshold search or native request
trace conversion is performed. Group H will supply the native adapter.

Usage from the repository root:
  python -m src.traces.trace_generator --output results/generated/traces/single.csv
  python -m src.traces.trace_generator --case double_sided --count 4 --output out.csv
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import yaml

from .event_parser import Event, write_events
from .timing_validator import fixture_profile, validate

PATTERNS = ("single_sided", "double_sided", "many_sided", "mixed")
COUNTS = (1, 2, 4, 16)
VARIANTS = ("reference", "longer_open", "longer_idle")
INVALID = (
    "precharge_before_minimum_active_time", "activate_before_precharge_recovery",
    "exceed_four_activate_window", "access_closed_bank", "missing_effective_auto_precharge",
)
SPECIAL = ("known_row_refresh", "terminal_open", "terminal_closed")
ALL_CASES = PATTERNS + INVALID + SPECIAL

# Small, arbitrary toy identities only; never interpreted as real physical
# rows or mapped to process virtual/physical addresses.
TOY_ROWS = {
    "single_sided": (6,),
    "double_sided": (6, 8),
    "many_sided": (5, 6, 8, 9),
    "mixed": (6, 8, 6, 9),
}


def check_config(path: str | Path) -> dict:
    with Path(path).open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if config.get("schema_version") != 1 or config.get("config_type") != "disturbance":
        raise ValueError("unsupported disturbance config")
    if config.get("scope") != "synthetic_simulation_only":
        raise ValueError("Group C generator accepts synthetic simulation only")
    functional = config["functional"]
    if tuple(functional["activation_counts"]) != COUNTS:
        raise ValueError("functional counts changed; review small-fixture limits")
    if tuple(functional["patterns"]) != PATTERNS:
        raise ValueError("Group B patterns differ from the fixture contract")
    if set(functional["invalid_timing_fixtures"]) != set(INVALID):
        raise ValueError("Group B invalid-fixture list differs from contract")
    return config


class _FixtureBuilder:
    def __init__(self, run_id: str, case_id: str, pattern: str):
        self.run_id, self.case_id, self.pattern = run_id, case_id, pattern
        self.profile = fixture_profile()
        self.events: list[Event] = []

    def emit(self, cmd: str, at: int, *, bg: int = 0, bank: int = 0,
             row: int | None = None, column: int | None = None,
             parent: int | None = None, affected=(), action_id=None) -> Event:
        if self.events and at < self.events[-1].cycle:
            raise ValueError("fixture source order error")
        if cmd == "END":
            address = (None,) * 5
            scope = "run"
        elif cmd in ("PREA", "REF", "REF_COMPLETE"):
            address = (0, 0, None, None, None)
            scope = "rank"
        elif cmd == "PRE":
            address = (0, 0, bg, bank, None)
            scope = "bank"
        else:
            address = (0, 0, bg, bank, row)
            scope = "row"
        event = Event(
            self.run_id, len(self.events), self.profile.ns(at), cmd, *address,
            "synthetic_fixture", self.pattern, self.case_id,
            cycle=at, column=column, action_id=action_id, parent_event_id=parent,
            scope=scope, affected_rows=tuple(affected), phase="measurement",
        )
        event.check_shape()
        self.events.append(event)
        return event


def generate_case(case: str = "single_sided", count: int = 4,
                  variant: str = "reference", run_id: str = "fixture") -> list[Event]:
    """Construct a bounded canonical trace using invented cycle timing.

    Counts are total ACTs, not per-row counts. Multi-row cases report actual
    same-row off-time later; the inter-command gap is not tAggOff.
    Variants illustrate distinct timing features, not electrical stress tests.
    """
    if case not in ALL_CASES or type(count) is not int or count not in COUNTS:
        raise ValueError("unknown case or unsupported functional count")
    if variant not in VARIANTS:
        raise ValueError("unknown fixture variant")
    if case not in PATTERNS and (count != 4 or variant != "reference"):
        raise ValueError("special/negative cases have a fixed fixture sequence")
    if case == "mixed" and variant != "reference":
        raise ValueError("mixed fixture already has heterogeneous durations")
    case_id = f"{case}-{count}-{variant}" if case in PATTERNS else case
    b = _FixtureBuilder(run_id, case_id, case)
    t = b.profile.timings_cycles
    end = 0

    if case in PATTERNS:
        rows = TOY_ROWS[case]
        now = 0
        for i in range(count):
            row = rows[i % len(rows)]
            active = t["tRAS"] * (2 if variant == "longer_open" or
                                   (case == "mixed" and i % 2) else 1)
            # Hold the precharge recovery gap unchanged when varying on-time.
            gap = max(t["tRP"], t["tRC"] - t["tRAS"])
            if variant == "longer_idle":
                gap *= 2
            act = b.emit("ACT", now, row=row)
            b.emit("RESTORE_COMPLETE", now + t["tRAS"], row=row, parent=act.event_id)
            b.emit("PRE", now + active)
            now += active + gap
        end = now
    elif case == "known_row_refresh":
        act = b.emit("ACT", 0, row=6)
        b.emit("RESTORE_COMPLETE", t["tRAS"], row=6, parent=act.event_id)
        b.emit("PRE", t["tRAS"])
        at = t["tRAS"] + t["tRP"]
        ref = b.emit("REF", at, action_id="toy-refresh")
        end = at + t["tRFC"]
        b.emit("REF_COMPLETE", end, parent=ref.event_id, action_id=ref.action_id,
               affected=((0, 0, 0, 0, 7),))
    elif case == "terminal_open":
        b.emit("ACT", 0, row=6)
        end = t["tRAS"] - 1
    elif case == "terminal_closed":
        act = b.emit("ACT", 0, row=6)
        b.emit("RESTORE_COMPLETE", t["tRAS"], row=6, parent=act.event_id)
        b.emit("PRE", t["tRAS"])
        end = t["tRAS"] + t["tRP"]
    elif case == "precharge_before_minimum_active_time":
        b.emit("ACT", 0, row=6)
        b.emit("PRE", t["tRAS"] - 1)
        end = t["tRAS"]
    elif case == "activate_before_precharge_recovery":
        b.emit("ACT", 0, row=6)
        b.emit("PRE", t["tRAS"])
        b.emit("ACT", t["tRAS"] + t["tRP"] - 1, row=8)
        end = t["tRAS"] + t["tRP"]
    elif case == "exceed_four_activate_window":
        # Distinct abstract banks: isolate the rolling-window checker.
        for i in range(5):
            b.emit("ACT", i * t["tRRD_S"], bg=i % 2, bank=i // 2, row=6)
        end = 5 * t["tRRD_S"]
    elif case == "access_closed_bank":
        b.emit("RD", 0, row=6, column=0)
        end = 1
    elif case == "missing_effective_auto_precharge":
        b.emit("ACT", 0, row=6)
        b.emit("RDA", t["tRCD"], row=6, column=0)
        end = t["tRAS"]

    b.emit("END", end)
    return b.events


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/disturbance.yaml"))
    parser.add_argument("--case", choices=ALL_CASES, default="single_sided")
    parser.add_argument("--count", choices=COUNTS, type=int, default=4)
    parser.add_argument("--variant", choices=VARIANTS, default="reference")
    parser.add_argument("--run-id", default="fixture")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    config = check_config(args.config)
    events = generate_case(args.case, args.count, args.variant, args.run_id)
    report = validate(events, fixture_profile())
    expected_valid = args.case not in INVALID
    if report.valid != expected_valid:
        raise RuntimeError(f"fixture expectation failed: {report.to_dict()}")
    meta = args.output.with_suffix(args.output.suffix + ".meta.json")
    if args.output.exists() or meta.exists():
        raise FileExistsError("fixture CSV or metadata already exists")
    path = write_events(args.output, events)
    manifest = {
        "schema_version": 1,
        "scope": "synthetic_regression_fixture_only",
        "case_id": events[0].case_id,
        "run_id": args.run_id,
        "seed": config["functional"]["seed"],
        "seed_used_for_randomness": False,
        "native_request_trace": False,
        "config_sha256": hashlib.sha256(args.config.read_bytes()).hexdigest(),
        "trace_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "expected_valid": expected_valid,
        "validation": report.to_dict(),
        "profile": fixture_profile().name,
    }
    with meta.open("x", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
        handle.write("\n")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
