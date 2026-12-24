"""RP-VTrack F05: fit, validate and export the cumulative temporal model.

From repository root:
    python -m experiments.develop_model --demo --output results/generated/model/demo
    python -m experiments.develop_model --analysis-dir <Group-E-analysis-directory> \
        --output results/generated/model/first-fit

Actual scientific fitting requires the Group E metrics and analysis manifest,
the locked upstream source and image identities, and disjoint preassigned
calibration/validation conditions. Optional reviewed rhrp exports are fitted
as a separate secondary candidate and compared with the same independent
Xyce holdout. No original raw DRAMBender refitting is claimed.

The exported cumulative model is NOT ready for online RP-VTrack decisions:
per-event state transitions, ongoing row-open damage, normalization, command
legality and mitigation timing must be independently established.
"""
from __future__ import annotations

import argparse
import csv
import json
import platform
import re
import subprocess
from dataclasses import asdict, replace
from pathlib import Path

from src.electrical.circuit_adapter import HybridAdapter, ElectricalBlocked, hash_file, safe_child
from src.model.analytical_model import Condition, Target, LookupModel
from src.model.parameter_fitting import (Dataset, Sample, load_dataset, fit_lookup,
                                         assert_disjoint, digest, MOCK_SCOPE)
from src.model.model_validation import (AcceptanceCriteria, evaluate, load_criteria,
                                        load_failure_limits)
from src.model.sensitivity_analysis import observed_axis_contrasts, leave_one_draw_stability

ROOT = Path(__file__).resolve().parents[1]


def _write_json(path: Path, data: object) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True, allow_nan=False)
        handle.write("\n")


def _write_csv(path: Path, rows: list[dict]) -> None:
    columns = list(dict.fromkeys(k for row in rows for k in row))
    with path.open("x", newline="", encoding="utf-8") as handle:
        if not columns:
            return
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v, separators=(",", ":")) if isinstance(v, (dict, list, tuple))
                             else v for k, v in row.items()})


def _git_identity(root: Path) -> dict:
    try:
        commit = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                         stderr=subprocess.DEVNULL, text=True, timeout=5).strip()
        dirty = bool(subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"],
                                             stderr=subprocess.DEVNULL, text=True, timeout=5).strip())
    except (OSError, subprocess.SubprocessError):
        commit, dirty = None, None
    return {"git_commit": commit, "git_dirty": dirty}


def mock_dataset() -> Dataset:
    """Invented arithmetic fixture; not based on DRAM, Xyce or rhrp."""
    samples = []
    ids = []
    pattern = "software_fixture_not_DRAM"
    for n in (2, 6):
        for on in (2.0, 6.0):
            condition = Condition(pattern, 1, 1, 0.0, n, on, 1.0, 50.0)
            for i, perturbation in enumerate((-0.001, 0.001)):
                family = f"mock_train_{n}_{on}"
                draw = f"mock_train_draw_{i}"
                run = f"mock_train_run_{n}_{on}_{i}"
                case = family
                samples.append(Sample(condition, 0.01*n + 0.02*on + perturbation,
                                      case, family, draw, "mock_sample", "mock_cell", run,
                                      "calibration", "mock", "missing", None, None))
                ids.extend((("family", family, "calibration"), ("draw", draw, "calibration"),
                            ("run", run, "calibration"), ("case", case, "calibration")))
    base = Condition(pattern, 1, 1, 0.0, 4, 4.0, 1.0, 50.0)
    for i, condition in enumerate((base, replace(base, distance=2))):
        label = f"mock_holdout_{i}"
        samples.append(Sample(condition, 0.12, label, label, label, "mock_sample",
                              "mock_cell", label, "validation", "mock", "missing", None, None))
        ids.extend((category, label, "validation") for category in ("family", "draw", "run", "case"))
    assert_disjoint(ids)
    return Dataset(tuple(samples), "mock", MOCK_SCOPE,
                   {"note": "invented arithmetic fixture, not electrical data"}, {},
                   len(samples), tuple(ids))


def _verify_xyce_provenance(adapter: HybridAdapter, dataset: Dataset, directory: Path) -> str:
    """Tie Group E analysis to the actual source lock and run receipts."""
    adapter.verify_source()
    if (dataset.provenance["source_commit"] != adapter.commit
            or dataset.provenance["image"] != adapter.image):
        raise ElectricalBlocked("analysis source or image differs from project tool lock")
    fit_hash = hash_file(safe_child(adapter.source, adapter.lock["hybrid_model"]["calibrated_fit"]))
    manifest = json.loads((directory / "analysis_manifest.json").read_text(encoding="utf-8"))
    run_ids = manifest.get("run_ids")
    if not isinstance(run_ids, list) or not run_ids:
        raise ElectricalBlocked("Group E analysis lacks run receipt identities")
    runtime_root = safe_child(adapter.root, adapter.electrical["execution"]["output_root"])
    receipts = {}
    for run_id in run_ids:
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", run_id):
            raise ValueError("invalid run identity")
        receipt = json.loads(safe_child(runtime_root, run_id + "/run_manifest.json")
                             .read_text(encoding="utf-8"))
        if (receipt.get("status") != "executed_outputs_present"
                or receipt.get("source_commit") != adapter.commit
                or receipt.get("image") != adapter.image
                or receipt.get("fit_sha256") != fit_hash):
            raise ElectricalBlocked("invalid source/fit provenance in Group E run")
        receipts[run_id] = receipt
        # Snapshot lineage remains checked even when the current plugin differs.
        workspace = safe_child(runtime_root, run_id + "/model")
        for path, key in (("config.py", "executed_config_sha256"),
                          (adapter.lock["hybrid_model"]["calibrated_fit"], "fit_sha256"),
                          ("dram_bundle.so", "plugin_sha256")):
            if hash_file(safe_child(workspace, path)) != receipt.get(key):
                raise ElectricalBlocked("Group E run snapshot checksum changed")
    if not {s.source_run_id for s in dataset.samples} <= set(run_ids):
        raise ElectricalBlocked("cell metric references an unrecorded source run")
    for sample in dataset.samples:
        receipt = receipts[sample.source_run_id]
        if (receipt.get("partition") != sample.partition or
                receipt.get("case_id") not in (None, sample.case_id) or
                receipt.get("condition_family_id") not in (None, sample.condition_family_id)):
            raise ElectricalBlocked("cell partition/case/family does not match source run receipt")
    return fit_hash


def _artifact(model: LookupModel, validation: dict, dataset: Dataset, *,
              limits: dict, fit_hash: str | None, mock: bool) -> dict:
    return {
        **model.to_dict(),
        "status": "synthetic_unit_test_only" if mock else (
            "offline_candidate_accepted" if validation["offline_accepted"]
            else "offline_candidate_unaccepted"),
        "held_out_validation_performed": True,
        "held_out_validation_passed": validation["offline_accepted"],
        "online_state_transition_ready": False,
        "online_policy_ready": False,
        "normalized_failure_limits_reviewed": bool(limits),
        "failure_limits": [asdict(x) for x in limits.values()],
        "blocking_requirements": [
            "Cumulative observation-window outcomes are not incremental per-event damage.",
            "Independent observed partial-open and history/restore transition data required.",
            "Validated failure normalization and conservative scheduling budget required.",
            "Native DRAM command legality and actual mitigation timing remain unresolved.",
        ],
        "provenance": {**dataset.provenance, "shipped_calibrated_fit_sha256": fit_hash},
        "not_a_physical_security_guarantee": True,
    }


def fit_and_report(dataset: Dataset, validation_data: Dataset, target: Target, output: Path,
                   *, criteria=None, limits=None, fit_hash: str | None = None,
                   mock: bool = False, prefix: str = "") -> tuple[dict, LookupModel]:
    # Check identities including excluded observations across data sources.
    assert_disjoint((*dataset.partition_identities, *validation_data.partition_identities))
    if not dataset.calibration or not validation_data.validation:
        raise ValueError("both eligible calibration and held-out validation observations required")
    model = fit_lookup(dataset.calibration, target, backend=dataset.backend, scope=dataset.scope)
    excluded = sum(n for k, n in validation_data.excluded_counts.items() if k.startswith("validation:"))
    validation, rows = evaluate(model, validation_data.validation,
                                excluded_validation_records=excluded, limits=limits,
                                criteria=criteria, allow_mock=mock)
    contrasts = observed_axis_contrasts(model)
    stability = leave_one_draw_stability(dataset.calibration, backend=dataset.backend)
    artifact = _artifact(model, validation, dataset, limits=limits or {}, fit_hash=fit_hash, mock=mock)
    # A round-trip check avoids exporting an unreadable estimator.
    loaded = LookupModel.from_dict(artifact)
    if loaded.to_dict() != model.to_dict():
        raise RuntimeError("model serialization round-trip failed")
    artifact_name = "mock_estimator.json" if mock else "temporal_estimator.json"
    _write_json(output / (prefix + artifact_name), artifact)
    _write_json(output / (prefix + "validation_summary.json"), validation)
    _write_csv(output / (prefix + "held_out_predictions.csv"), rows)
    _write_csv(output / (prefix + "observed_sensitivity.csv"), contrasts)
    _write_csv(output / (prefix + "draw_stability.csv"), stability)
    _write_json(output / (prefix + "fit_summary.json"), {
        "target_metric": target.metric, "target_unit": target.unit,
        "backend": dataset.backend, "scope": dataset.scope,
        "calibration_rows": len(dataset.calibration), "grid_nodes": len(model.nodes),
        "excluded_records": dataset.excluded_counts,
        "validation_excluded_records": validation_data.excluded_counts,
        "provenance": dataset.provenance,
        "validation_provenance": validation_data.provenance,
        "method": "median_of_parameter_draw_medians_then_local_complete_grid_interpolation",
        "sensitivity_contrasts": len(contrasts),
        "fit_used_validation_labels": False,
        "model_selected_using_validation_labels": False,
    })
    return validation, model


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true")
    source.add_argument("--analysis-dir", type=Path)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--metric", default=Target().metric)
    parser.add_argument("--emulator-dir", type=Path,
                        help="separately reviewed same-schema emulator calibration export")
    parser.add_argument("--criteria", type=Path, help="predeclared reviewed offline acceptance criteria")
    parser.add_argument("--failure-limits", type=Path, help="reviewed circuit-metric failure criteria")
    args = parser.parse_args()
    target = Target(args.metric)
    fit_hash = None
    secondary = None
    limits = {}
    criteria = None
    if args.demo:
        if args.emulator_dir or args.criteria or args.failure_limits or target != Target():
            raise ValueError("mock demo uses a fixed arithmetic fixture, no scientific inputs")
        if args.output.name == "calibration" or args.output.resolve().is_relative_to(
                args.root.resolve() / "data/calibration"):
            raise ValueError("mock data cannot be exported to policy calibration path")
        dataset = mock_dataset()
        criteria = AcceptanceCriteria(1e-9, 1e-9, 0.5, 1, 1, False, None, 1,
                                      "invented software regression tolerance only")
    else:
        dataset = load_dataset(args.analysis_dir, target)
        adapter = HybridAdapter.load(args.root)
        fit_hash = _verify_xyce_provenance(adapter, dataset, args.analysis_dir)
        if args.criteria:
            criteria = load_criteria(args.criteria, target)
        if args.failure_limits:
            limits = load_failure_limits(args.failure_limits, target, adapter.commit)
        if args.emulator_dir:
            secondary = load_dataset(args.emulator_dir, target, emulator=True)
            if (secondary.provenance["source_commit"] != adapter.commit
                    or secondary.provenance["fit_sha256"] != fit_hash):
                raise ElectricalBlocked("reviewed emulator export uses a different source/calibration")
            assert_disjoint((*secondary.partition_identities, *dataset.partition_identities))
    args.output.mkdir(parents=True, exist_ok=False)
    if not args.demo and args.criteria is None:
        _write_json(args.output / "offline_acceptance.template.json", {
            "schema_version": 1, "reviewed": False, "selected_without_validation_labels": False,
            "target_metric": target.metric, "target_unit": target.unit,
            "criteria": {"max_mae": None, "max_absolute_error": None,
                         "min_declared_validation_coverage": None,
                         "min_validation_families": None, "min_validation_draws": None,
                         "require_readout_classification": None,
                         "max_false_negative_fraction": None, "min_classified_each_class": None,
                         "review_note": None},
            "note": "Predeclare acceptance on a fresh untouched holdout; do not tune on these results.",
        })
    if not args.demo and args.failure_limits is None:
        _write_json(args.output / "failure_limits.template.json", {
            "schema_version": 1, "reviewed": False, "selected_without_validation_labels": False,
            "source_commit": dataset.provenance["source_commit"],
            "target_metric": target.metric, "target_unit": target.unit, "limits": [],
            "limit_contract": {"stratum": ["pattern", "distance", "initial_state",
                                            "temperature_C", "off_time_observed_bool"],
                               "limit": None, "evidence": None},
            "note": "No threshold is assumed; use formally reviewed upstream readout evidence only.",
        })
    verdict, primary = fit_and_report(dataset, dataset, target, args.output,
                                    criteria=criteria, limits=limits, fit_hash=fit_hash, mock=args.demo)
    secondary_verdict = None
    if secondary is not None:
        secondary_verdict, _ = fit_and_report(secondary, dataset, target, args.output,
                                              criteria=criteria, limits=limits, fit_hash=fit_hash,
                                              prefix="rhrp_secondary_")
    _write_json(args.output / "workflow_manifest.json", {
        "schema_version": 1, "scope": dataset.scope, "software_demo": args.demo,
        "target_metric": target.metric, "target_unit": target.unit,
        "primary_grid_nodes": len(primary.nodes),
        "primary_offline_accepted": verdict["offline_accepted"],
        "secondary_emulator_evaluated": secondary_verdict is not None,
        "secondary_offline_accepted": secondary_verdict["offline_accepted"] if secondary_verdict else None,
        "primary_training_backend_predeclared": dataset.backend,
        "emulator_api_execution_performed": False,
        "independent_validation_backend": "mock" if args.demo else "xyce",
        "online_policy_ready": False, "physical_measurement": False,
        "original_raw_measurement_fit_reproduced": False,
        "criteria_sha256": digest(args.criteria) if args.criteria else None,
        "failure_limits_sha256": digest(args.failure_limits) if args.failure_limits else None,
        "python_version": platform.python_version(),
        **_git_identity(args.root.resolve()),
    })
    print(json.dumps({"output": str(args.output), "grid_nodes": len(primary.nodes),
                      "supported_validation_rows": verdict["supported_rows"],
                      "offline_accepted": verdict["offline_accepted"],
                      "online_policy_ready": False, "mock": args.demo}, indent=2))


if __name__ == "__main__":
    main()
