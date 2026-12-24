"""I01: evaluate Group G's observer bookkeeping; block scientific security claims.

  PYTHONPATH=. python experiments/security_evaluation.py --input results/generated/rp_vtrack/demo
"""
from __future__ import annotations

import argparse
from pathlib import Path

from src.analysis.metrics import (
    FIXTURE_SCOPE, count, digest, fixture_metrics, read_json, trace_identity,
    write_csv, write_json,
)
from src.traces.event_parser import read_events
from src.traces.timing_validator import fixture_profile, validate


def evaluate_directory(directory: Path) -> dict:
    manifest_path = directory / "manifest.json"
    manifest = read_json(manifest_path)
    if (manifest.get("scope") != FIXTURE_SCOPE or manifest.get("scientific_validation") is not False
            or manifest.get("actual_mitigations_simulated") is not False):
        raise ValueError("Group G fixture manifest required")
    n = count(manifest["case_count"], "case count")
    if not 1 <= n <= 100:
        raise ValueError("case count outside supported fixture suite")
    expected = [directory / f"case_{i:02d}" for i in range(n)]
    if set(expected) != {p for p in directory.glob("case_*") if p.is_dir()}:
        raise ValueError("case inventory does not match manifest")
    rows = []
    seen = set()
    for case in expected:
        trace, audit_path = case / "events.csv", case / "audit.json"
        audit = read_json(audit_path)
        trace_hash = digest(trace)
        if trace_hash != audit.get("trace_sha256"):
            raise ValueError(f"{case}: trace SHA-256 mismatch")
        events = read_events(trace)
        report = validate(events, fixture_profile())
        if not report.valid:
            raise ValueError(f"{case}: invalid fixture timing: {report.to_dict()}")
        canonical = trace_identity(events)
        if canonical in seen or audit.get("case_id") != events[0].case_id:
            raise ValueError("duplicate trace or mismatched case ID")
        seen.add(canonical)
        rows.append({
            "case_id": events[0].case_id, "run_id": events[0].run_id,
            "pattern": events[0].pattern, "scope": FIXTURE_SCOPE,
            "canonical_trace_sha256": canonical, "trace_file_sha256": trace_hash,
            "audit_sha256": digest(audit_path), **fixture_metrics(audit, events),
        })
    return {
        "schema_version": 1, "analysis": "observer_bookkeeping_only",
        "scope": FIXTURE_SCOPE, "manifest_sha256": digest(manifest_path),
        "scientific_security_eligible": False, "case_count": len(rows),
        "cases": rows,
        "blocking_requirements": [
            "Independently validated online disturbance transitions and timing budget (Groups E/F/G).",
            "Actual legally issued mitigation commands and observed restoration (Group H).",
            "Independent held-out circuit outcomes for all compared policies on matched conditions.",
        ],
        "physical_security_conclusion": None,
    }


def save_evaluation(result: dict, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "security_evaluation.json", result)
    rows = result["cases"]
    write_csv(output / "fixture_observer_metrics.csv", rows, list(rows[0]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("results/generated/rp_vtrack/demo"))
    parser.add_argument("--output", type=Path, default=Path("results/generated/analysis/security"))
    parser.add_argument("--scientific", action="store_true")
    args = parser.parse_args()
    if args.scientific:
        parser.exit(2, "SCIENTIFIC EVALUATION BLOCKED: independent circuit outcomes and native policy execution unavailable\n")
    result = evaluate_directory(args.input)
    save_evaluation(result, args.output)
    print(f"Observer diagnostics: {result['case_count']} fixtures; physical security not evaluated")


if __name__ == "__main__":
    main()
