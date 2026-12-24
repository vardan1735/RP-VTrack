"""G05: run deterministic RP-VTrack software regressions from repository root.

  PYTHONPATH=. python experiments/run_rp_vtrack.py --demo
  PYTHONPATH=. python experiments/run_rp_vtrack.py --demo --trace fixture.csv

Without --demo, the scientific dependency gate must pass. Group F currently
exports cumulative endpoints, not a validated online model, so this is blocked.
The demo produces only fixture diagnostics, never security/performance results.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path

from src.proposed.disturbance_estimator import ScientificRunBlocked
from src.proposed.rp_vtrack import RPVTrack, scientific_gate
from src.traces.event_parser import read_events, write_events
from src.traces.trace_generator import generate_case

DEMO_CASES = (
    ("single_sided", 4, "reference"),
    ("single_sided", 4, "longer_open"),
    ("single_sided", 4, "longer_idle"),
    ("mixed", 4, "reference"),
    ("known_row_refresh", 4, "reference"),
    ("terminal_open", 4, "reference"),
    ("terminal_closed", 4, "reference"),
)


def dump_json(path: Path, data: dict) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, default=str)
        handle.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/rp_vtrack.yaml"))
    parser.add_argument("--artifact", type=Path)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--trace", type=Path)
    parser.add_argument("--output", type=Path, default=Path("results/generated/rp_vtrack/demo"))
    args = parser.parse_args()
    if not args.demo:
        try:
            scientific_gate(args.config, args.artifact)
        except ScientificRunBlocked as exc:
            parser.exit(2, f"SCIENTIFIC RUN BLOCKED: {exc}\n")
    if args.artifact is not None:
        parser.error("--demo never loads a calibration artifact")
    cases = ([read_events(args.trace)] if args.trace else
             [generate_case(name, count, variant) for name, count, variant in DEMO_CASES])
    # Validate and evaluate all inputs before creating result files.
    runs = [(events, RPVTrack(args.config, fixture_only=True).replay(events))
            for events in cases]
    args.output.mkdir(parents=True, exist_ok=False)
    summary = []
    columns = [
        "case_id", "scope", "act_events", "peak_fixture_score",
        "refresh_requests", "refresh_completions_observed", "queued_at_end",
        "inflight_at_end", "guard_requests", "observed_guard_overruns",
        "known_row_restorations", "unknown_refresh_completions",
    ]
    for i, (events, controller) in enumerate(runs):
        directory = args.output / f"case_{i:02d}"
        directory.mkdir()
        trace = write_events(directory / "events.csv", events)
        audit = controller.audit()
        audit["case_id"] = events[0].case_id
        audit["trace_sha256"] = hashlib.sha256(trace.read_bytes()).hexdigest()
        dump_json(directory / "audit.json", audit)
        s = controller.summary()
        summary.append({"case_id": events[0].case_id, **{k: s[k] for k in columns[1:]}})
    with (args.output / "fixture_summary.csv").open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(summary)
    dump_json(args.output / "manifest.json", {
        "scope": "nonphysical_software_fixture_only",
        "scientific_validation": False,
        "actual_mitigations_simulated": False,
        "case_count": len(runs),
        "config_sha256": hashlib.sha256(args.config.read_bytes()).hexdigest(),
        "limitations": [
            "Invented arithmetic, not Xyce-calibrated damage.",
            "Requests observed, not executed by a DRAM scheduler.",
            "No device bit-flip, latency, bandwidth or protection claim.",
        ],
    })
    print(f"Fixture diagnostics for {len(runs)} cases: {args.output}")


if __name__ == "__main__":
    main()
