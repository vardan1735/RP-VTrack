"""H06: prepare workload smoke runs, launch pinned native baseline, report blockers.

Repository root examples:
  PYTHONPATH=. python experiments/performance_evaluation.py --demo
  PYTHONPATH=. python experiments/performance_evaluation.py --prepare-only
  PYTHONPATH=. python experiments/performance_evaluation.py --native

Only smoke diagnostics are supported. Scientific comparisons and actual
mitigation execution remain blocked rather than silently using no-op policies.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from src.ramulator.config_generator import POLICIES, make_smoke_plans, write_json
from src.ramulator.runner import run_native
from src.ramulator.stats_parser import parse_stats, command_counts


def demo(plan_path: Path) -> dict:
    """A deliberately invented parser record, not a simulation output."""
    folder = plan_path.parent
    raw = {"memory_system": {"controller": {
        "cycles": 123, "num_read_reqs": 7, "num_write_reqs": 3,
        "row_hits": 5, "row_misses": 2, "row_conflicts": 1,
        "avg_read_latency": 4.5,
    }}}
    write_json(folder / "fixture_stats.json", raw)
    counts_path = folder / "fixture_commands.csv"
    with counts_path.open("x", encoding="utf-8") as f:
        f.write("command,count\nACT,3\nPREpb,2\nRD,6\nWR,2\nREFab,0\n")
    stats = parse_stats(raw, command_counts(counts_path))
    stats["scope"] = "invented_parser_fixture_only"
    write_json(folder / "parsed_stats.json", stats)
    receipt = {"status": "mock_parser_only", "scientific_performance_eligible": False,
               "reason": "Invented numbers to exercise the parser; not workload results"}
    write_json(folder / "run_receipt.json", receipt)
    return receipt


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true")
    mode.add_argument("--prepare-only", action="store_true")
    mode.add_argument("--native", action="store_true")
    p.add_argument("--root", type=Path, default=Path("."))
    p.add_argument("--output", type=Path)
    p.add_argument("--timeout", type=int, default=180)
    args = p.parse_args()
    if not 1 <= args.timeout <= 1800:
        p.error("timeout must be 1..1800 seconds")
    root = args.root.resolve()
    label = "demo" if args.demo else "native_smoke" if args.native else "prepared"
    out = (args.output or root / "results/generated/performance" / label).resolve()
    plans = make_smoke_plans(root, out)
    rows = []
    for case in plans:
        plan = json.loads(case.read_text(encoding="utf-8"))
        if args.demo:
            result = demo(case)
        elif args.native:
            result = run_native(root, case, args.timeout)
        else:
            result = {"status": "prepared_not_executed", "reason": "Configuration and trace only"}
        rows.append({
            "case_id": plan["case_id"], "policy": "unprotected", "status": result["status"],
            "reason": result["reason"], "trace_sha256": plan["trace_sha256"],
            "requests_completed": None, "bandwidth_bytes_per_second": None,
            "scientific_performance_eligible": False,
        })
        for policy in POLICIES[1:]:
            reason = ("Native VTrack scheduler, restoration semantics and metadata cost not implemented"
                      if policy == "vtrack_paper_timed" else
                      "Validated timing cap, online transition model and native scheduler unavailable")
            rows.append({
                "case_id": plan["case_id"], "policy": policy, "status": "blocked",
                "reason": reason, "trace_sha256": plan["trace_sha256"],
                "requests_completed": None, "bandwidth_bytes_per_second": None,
                "scientific_performance_eligible": False,
            })
    with (out / "run_status.csv").open("x", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    write_json(out / "manifest.json", {
        "mode": label, "native_mitigation_execution": False,
        "scientific_performance_eligible": False, "workloads": len(plans), "runs": rows,
    })
    print(f"{label}: {len(plans)} workload plans; status table: {out / 'run_status.csv'}")
    if args.native and any(row["status"] in ("native_failed", "blocked")
                           for row in rows if row["policy"] == "unprotected"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
