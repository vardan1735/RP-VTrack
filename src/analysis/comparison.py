"""I04: trace-matched diagnostic comparison and explicit evidence blockers.

The Group D scaled activation counters and Group G invented temporal scores
are not on a common physical scale. Matching command traces do not simulate
the changed scheduler behavior of a mitigation. No performance/security
improvement percentage is computed.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from pathlib import Path
import re

from .metrics import FIXTURE_SCOPE, count, digest, read_json, write_json, write_csv

PAIR_FIELDS = [
    "case_id", "canonical_trace_sha256", "baseline_experiment_case",
    "baseline_profile", "baseline_observer_requests", "baseline_observed_completions",
    "proposed_fixture_requests", "proposed_observed_completions",
    "scientific_pair_eligible", "interpretation",
]
POLICIES = ("unprotected", "vtrack_paper_timed", "conservative_threshold_and_cap",
            "rp_vtrack_calibrated")


def csv_count(value: str, label: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise ValueError(f"{label}: invalid CSV count")
    return count(int(value), label)


def policy_status(directory: Path | None) -> dict:
    if directory is None:
        return {"status": "not_supplied", "scientific_performance_eligible": False}
    manifest_path = directory / "manifest.json"
    csv_path = directory / "run_status.csv"
    m = read_json(manifest_path)
    if m.get("native_mitigation_execution") is not False or m.get("scientific_performance_eligible") is not False:
        raise ValueError("unknown Group H evidence; review native integration before ingesting")
    with csv_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    declared = m["runs"]
    if len(rows) != len(declared) or len(rows) != count(m["workloads"], "workload count") * len(POLICIES):
        raise ValueError("performance status inventory mismatch")
    observed = set()
    statuses = {policy: Counter() for policy in POLICIES}
    mode = m.get("mode")
    if mode not in ("demo", "prepared", "native_smoke"):
        raise ValueError("unsupported Group H mode")
    baseline_allowed = ({"mock_parser_only"} if mode == "demo" else
                        {"prepared_not_executed"} if mode == "prepared" else
                        {"native_smoke_unvalidated", "native_failed", "blocked"})
    for r, d in zip(rows, declared, strict=True):
        case, policy = r["case_id"], r["policy"]
        if (not isinstance(d, dict) or policy not in statuses or (case, policy) in observed
                or r["scientific_performance_eligible"] != "False"
                or d.get("scientific_performance_eligible") is not False
                or any(r.get(k) != d.get(k) for k in ("case_id", "policy", "status", "trace_sha256"))
                or not re.fullmatch(r"[0-9a-f]{64}", r["trace_sha256"])):
            raise ValueError("invalid/unmatched Group H status row")
        if (policy == "unprotected" and r["status"] not in baseline_allowed) or (
                policy != "unprotected" and r["status"] != "blocked"):
            raise ValueError("unexpected status for this Group H mode and policy")
        if any(r.get(k) not in ("", None) or d.get(k) is not None
               for k in ("requests_completed", "bandwidth_bytes_per_second")):
            raise ValueError("uncertified performance value supplied")
        observed.add((case, policy))
        statuses[policy][r["status"]] += 1
    by_case = {case: {r["trace_sha256"] for r in rows if r["case_id"] == case}
               for case, _ in observed}
    if any(len(v) != 1 for v in by_case.values()):
        raise ValueError("policies do not refer to identical workload trace")
    return {"status": "status_inventory_only", "mode": mode,
            "by_policy": {p: dict(s) for p, s in statuses.items()},
            "scientific_performance_eligible": False,
            "source_sha256": {manifest_path.name: digest(manifest_path), csv_path.name: digest(csv_path)}}


def compare(security: dict, baseline_dir: Path | None = None,
            performance_dir: Path | None = None) -> dict:
    if security.get("scope") != FIXTURE_SCOPE or security.get("scientific_security_eligible") is not False:
        raise ValueError("only Group I fixture evaluation is supported")
    cases = security["cases"]
    by_trace = {r["canonical_trace_sha256"]: r for r in cases}
    if len(by_trace) != len(cases):
        raise ValueError("duplicate proposed trace identity")
    pairs = []
    baseline_count = 0
    baseline_hashes = {}
    if baseline_dir is not None:
        meta_path, summary_path = baseline_dir / "metadata.json", baseline_dir / "summary.csv"
        meta = read_json(meta_path)
        if (meta.get("scope") != "abstract_functional_vtrack_reference_only"
                or meta.get("native_DRAM_timing_verified") is not False
                or meta.get("physical_damage_or_failure_measured") is not False):
            raise ValueError("unsupported baseline evidence")
        with summary_path.open(newline="", encoding="utf-8") as file:
            baseline = list(csv.DictReader(file))
        baseline_count = len(baseline)
        if baseline_count != count(meta["cases"], "baseline cases"):
            raise ValueError("baseline case count mismatch")
        seen = set()
        for b in baseline:
            if b["experiment_case"] in seen or not re.fullmatch(r"[0-9a-f]{64}", b["trace_sha256"]):
                raise ValueError("invalid baseline experiment identity")
            seen.add(b["experiment_case"])
            g = by_trace.get(b["trace_sha256"])
            if g is None or b["profile"] != "paper_timed_comparison":
                continue
            if (b["case_id"] != g["case_id"] or b["run_id"] != g["run_id"]
                    or b["run_complete"] != "True" or b["timing_coverage"] != "abstract_fixture"
                    or b["native_DRAM_timing_modelled"] != "False"
                    or b["physical_bitflip_validation"] != "False"
                    or csv_count(b["external_ACT_count"], "baseline ACTs") != g["act_events"]):
                raise ValueError("matched trace has incompatible evidence scope/count")
            pairs.append({
                "case_id": g["case_id"], "canonical_trace_sha256": b["trace_sha256"],
                "baseline_experiment_case": b["experiment_case"], "baseline_profile": b["profile"],
                "baseline_observer_requests": csv_count(b["mitigation_requests"], "baseline requests"),
                "baseline_observed_completions": csv_count(b["mitigation_completed"], "baseline completions"),
                "proposed_fixture_requests": g["refresh_requests"],
                "proposed_observed_completions": g["refresh_completions_observed"],
                "scientific_pair_eligible": False,
                "interpretation": "Matched trace; different nonphysical models/triggers; no benefit inference",
            })
        baseline_hashes = {meta_path.name: digest(meta_path), summary_path.name: digest(summary_path)}
    return {
        "schema_version": 1, "scope": "fixture_diagnostics_no_scientific_comparison",
        "baseline_records_supplied": baseline_count, "proposed_cases": len(cases),
        "matched_timed_fixture_pairs": len(pairs), "pairs": pairs,
        "proposed_cases_without_timed_match": len(cases) - len({p["canonical_trace_sha256"] for p in pairs}),
        "baseline_source_sha256": baseline_hashes,
        "performance_status": policy_status(performance_dir),
        "scientific_security_pair_count": 0, "scientific_performance_pair_count": 0,
        "security_improvement_percent": None, "performance_overhead_percent": None,
        "limitations": [
            "Group D and G counters and thresholds are not physically comparable.",
            "Observer requests are not native scheduled mitigation commands.",
            "Group H has no certified completion, timing, or full performance evidence.",
        ],
    }


def save_comparison(result: dict, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "comparison.json", result)
    write_csv(output / "matched_fixture_pairs.csv", result["pairs"], PAIR_FIELDS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--security", type=Path, required=True)
    parser.add_argument("--baseline-dir", type=Path)
    parser.add_argument("--performance-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = compare(read_json(args.security), args.baseline_dir, args.performance_dir)
    save_comparison(result, args.output)
    print(f"Matched fixture pairs: {len(result['pairs'])}; scientific comparisons: 0")


if __name__ == "__main__":
    main()
