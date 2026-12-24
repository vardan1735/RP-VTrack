"""I02: coverage and offline model robustness diagnostics.

Consumes Group I observer metrics and, optionally, Group F held-out summary.
Does not sweep physical parameters, infer unsupported conditions, or equate
cumulative model accuracy with actual mitigation effectiveness.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from pathlib import Path

from src.analysis.metrics import (
    FIXTURE_SCOPE, classification_counts, count, digest, fraction,
    nonnegative, read_json, write_json,
)


def model_diagnostics(directory: Path | None) -> dict:
    if directory is None:
        return {"status": "not_supplied", "online_policy_validated": False}
    manifest_path = directory / "workflow_manifest.json"
    validation_path = directory / "validation_summary.json"
    predictions_path = directory / "held_out_predictions.csv"
    manifest, summary = read_json(manifest_path), read_json(validation_path)
    demo = manifest.get("software_demo")
    scope = manifest.get("scope")
    backend = manifest.get("independent_validation_backend")
    if ((demo is True and (scope, backend) != ("synthetic_unit_test_only", "mock"))
            or (demo is False and (scope, backend) != ("reviewed_circuit_model_output", "xyce"))
            or type(demo) is not bool or manifest.get("online_policy_ready") is not False
            or summary.get("online_policy_ready") is not False or summary.get("validation_backend") != backend):
        raise ValueError("unsupported or inconsistent Group F evidence scope")
    artifact_path = directory / ("mock_estimator.json" if demo else "temporal_estimator.json")
    artifact = read_json(artifact_path)
    if (artifact.get("model_kind") != "cumulative_supported_grid_v1"
            or artifact.get("online_state_transition_ready") is not False
            or artifact.get("online_policy_ready") is not False):
        raise ValueError("expected Group F offline cumulative model")
    eligible = count(summary["eligible_validation_rows"], "eligible")
    excluded = count(summary["excluded_validation_rows"], "excluded")
    declared = count(summary["declared_validation_rows"], "declared")
    supported = count(summary["supported_rows"], "supported")
    unsupported = count(summary["unsupported_eligible_rows"], "unsupported")
    if eligible + excluded != declared or supported + unsupported != eligible:
        raise ValueError("inconsistent held-out coverage")
    with predictions_path.open(newline="", encoding="utf-8") as f:
        predictions = list(csv.DictReader(f))
    if len(predictions) != eligible or any(r.get("truth_backend") != backend for r in predictions):
        raise ValueError("held-out predictions not consistent with summary")
    if any(r.get("support") not in ("exact_grid", "local_multilinear", "unsupported")
           for r in predictions):
        raise ValueError("unknown Group F support label")
    observed_supported = sum(r["support"] != "unsupported" for r in predictions)
    if observed_supported != supported:
        raise ValueError("held-out prediction support-count mismatch")
    counts = classification_counts(summary["readout_classification"])
    observed_counts = Counter(r["classification"] for r in predictions if r.get("classification"))
    if any(observed_counts.get(k, 0) != counts[k] for k in ("tp", "tn", "fp", "fn")) or (
        set(observed_counts) - {"tp", "tn", "fp", "fn"}
    ):
        raise ValueError("classification totals differ from predictions")
    unavailable = count(summary["readout_classification"]["unavailable_eligible_rows"], "unavailable")
    if counts["classified_positives"] + counts["classified_negatives"] + unavailable != eligible:
        raise ValueError("classification coverage does not reconcile")
    errors = {}
    for name in ("MAE", "RMSE", "max_absolute_error", "family_macro_MAE"):
        value = summary[name]
        errors[name] = None if value is None else str(nonnegative(value, name))
    reported = summary.get("offline_accepted")
    if (type(reported) is not bool or manifest.get("primary_offline_accepted") is not reported
            or artifact.get("held_out_validation_passed") is not reported):
        raise ValueError("offline acceptance records disagree")
    if demo and reported:
        raise ValueError("mock cannot be accepted for science")
    return {
        "status": "mock_offline_diagnostics" if demo else "supplied_offline_circuit_model_diagnostics",
        "scope": scope, "truth_backend": backend,
        "target_metric": summary["target_metric"], "target_unit": summary["target_unit"],
        "declared_rows": declared, "supported_rows": supported,
        "unsupported_eligible_rows": unsupported, "excluded_rows": excluded,
        "declared_coverage": fraction(supported, declared),
        "eligible_coverage": fraction(supported, eligible),
        "classification_unavailable_eligible_rows": unavailable,
        "classification": counts, "errors_in_target_unit": errors,
        "reported_offline_acceptance": summary.get("offline_accepted") is True and not demo,
        "online_policy_validated": False,
        "independently_revalidated_here": False,
        "source_sha256": {p.name: digest(p) for p in (manifest_path, validation_path, predictions_path, artifact_path)},
        "note": "Offline endpoint assessment only; not an online transition or security evaluation.",
    }


def evaluate_robustness(security: dict, model_dir: Path | None = None) -> dict:
    if (security.get("scope") != FIXTURE_SCOPE or
            security.get("scientific_security_eligible") is not False):
        raise ValueError("fixture security evaluation required")
    cases = security["cases"]
    if len(cases) != count(security["case_count"], "fixture count"):
        raise ValueError("fixture count mismatch")
    counts = Counter(str(row["pattern"]) for row in cases)
    with_guards = sum(count(r["guard_requests"], "guard requests") > 0 for r in cases)
    with_pending = sum(count(r["pending_refreshes"], "pending refreshes") > 0 for r in cases)
    with_censoring = sum(count(r["censored_open_count"], "censored opens") > 0 for r in cases)
    return {
        "schema_version": 1, "scope": FIXTURE_SCOPE,
        "fixture_coverage": {"cases": len(cases), "by_pattern_label": dict(counts),
                             "cases_with_close_requests": with_guards,
                             "cases_with_pending_refreshes": with_pending,
                             "cases_with_censored_open_state": with_censoring},
        "model_diagnostics": model_diagnostics(model_dir),
        "scientific_robustness_eligible": False,
        "unsupported_scientific_axes": [
            "validated temperature and device variability",
            "held-out mixed temporal histories and restoration transitions",
            "native scheduler timing and queue delay",
        ],
        "note": "Fixture coverage is test coverage, not coverage of physical operating conditions.",
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--security", type=Path, required=True)
    p.add_argument("--model-dir", type=Path)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    report = evaluate_robustness(read_json(args.security), args.model_dir)
    args.output.mkdir(parents=True, exist_ok=False)
    write_json(args.output / "robustness_evaluation.json", report)
    print("Robustness coverage diagnostics saved; no physical robustness inferred")


if __name__ == "__main__":
    main()
