"""RP-VTrack E05: characterization orchestrator.

From repository root (after Group A and B):
  python -m experiments.characterize_disturbance inventory
  python -m experiments.characterize_disturbance reproduce --run-id upstream-original --execute

Inventory creates review templates, NOT approved schemas. A commit-specific
supported-conditions review is required before smoke/pilot/full overrides.
Analysis requires reviewed waveform and readout mappings to verified outputs.
No arbitrary parameter search, hardware measurement or fabricated cell labels.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
from pathlib import Path

from src.electrical.circuit_adapter import HybridAdapter, ElectricalBlocked, hash_file, safe_child
from src.electrical.circuit_runner import run_case, write_json
from src.electrical.waveform_parser import WaveformSpec, parse_waveform, read_variation_table
from src.electrical.disturbance_metrics import CellContext, Readout, quantify, summarize_readouts

ROOT = Path(__file__).resolve().parents[1]
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _fresh_directory(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=False)
    return path


def _run_path(adapter: HybridAdapter, run_id: str) -> Path:
    if not ID.fullmatch(run_id):
        raise ValueError("run ID must be a short alphanumeric/underscore/hyphen identifier")
    return safe_child(adapter.root, adapter.electrical["execution"]["output_root"] + "/" + run_id)


def _inventory(adapter: HybridAdapter, output: Path) -> dict:
    inventory = adapter.inventory()
    _fresh_directory(output)
    write_json(output / "source_inventory.json", inventory)
    # Leave fields deliberately unresolved: candidates alone do not prove
    # semantic role, units, output mapping, or supported condition.
    write_json(output / "supported_conditions.template.json", {
        "schema_version": 1, "reviewed": False,
        "source_commit": inventory["source_commit"], "config_sha256": inventory["config_sha256"],
        "review_note": None, "roles": {"sample_count": None, "seed": None},
        "approved_fields": {},
        "cases": [],
        "case_schema": {
            "case_id": "reviewed_case_identifier",
            "condition_family_id": "assigned_before_generation",
            "partition": "calibration_or_validation_or_reference",
            "condition_description": "source-supported simulation condition and units",
            "overrides": {},
        },
        "approved_field_schema": {
            "evidence_file": "tracked_source_path", "evidence_line": None,
            "evidence_sha256": None, "meaning_and_unit": None,
        },
        "instructions": "Review the actual pinned source semantics and source-supported operating points. "
                        "Copy to supported_conditions.json only after assigning verified roles, evidence "
                        "and cases. VARIATION_CONFIG is not editable.",
    })
    write_json(output / "analysis_schema.template.json", {
        "schema_version": 1, "reviewed": False, "source_commit": inventory["source_commit"],
        "review_note": None,
        "waveform_spec": {"format": None, "time_column": None, "time_unit": None,
                          "time_evidence": None, "signals": {}},
        "voltage_signal": None,
        "cells": [],
        "cell_contract": {
            "context": {"case_id": None, "condition_family_id": None,
                        "parameter_draw_id": None, "partition": None,
                        "sample_id": None, "cell_id": None, "initial_state": None,
                        "temperature_C": None, "start_ns": None, "end_ns": None},
            "source_run_id": None,
            "waveform": {"run_id": None, "path": None},
            "features": None,
            "control": None,
            "readout": None,
        },
        "optional_features_contract": {
            "pattern": None, "distance": None, "activation_count": None,
            "tAggOn_ns": None, "tAggOff_ns": None, "timing_evidence": None,
            "timing_feature_kind": "uniform_observed_or_history_only",
        },
        "optional_readout_contract": {
            "table": {"run_id": None, "path": None},
            "sample_id_column": None, "cell_id_column": None,
            "status_column": None, "observed_activations_column": None,
            "hcfirst_column": None, "status_map": {}, "evidence": None,
        },
        "optional_control_contract": {
            "context": "same CellContext schema; explicitly matched retention condition",
            "waveform": {"run_id": None, "path": None},
        },
        "note": "Review headers, units, cell/sample identity and readout semantics. "
                "No default bit-flip voltage criterion is supplied.",
    })
    return inventory


class OutputResolver:
    """Verify analysis inputs against checksummed run receipts."""
    def __init__(self, adapter: HybridAdapter):
        self.adapter = adapter
        self.receipts: dict[str, dict] = {}
        self.tables: dict[Path, list[dict]] = {}

    def receipt(self, run_id: str) -> dict:
        if run_id not in self.receipts:
            run = _run_path(self.adapter, run_id)
            receipt = json.loads((run / "run_manifest.json").read_text(encoding="utf-8"))
            if (receipt.get("schema_version") != 1
                    or receipt.get("status") != "executed_outputs_present"
                    or receipt.get("source_commit") != self.adapter.commit
                    or receipt.get("image") != self.adapter.image
                    or receipt.get("fit_sha256") != hash_file(safe_child(
                        self.adapter.source, self.adapter.lock["hybrid_model"]["calibrated_fit"]))):
                raise ElectricalBlocked(f"run {run_id} is failed, stale, or missing pinned provenance")
            model = run / "model"
            for name, field in (("config.py", "executed_config_sha256"),
                                (self.adapter.lock["hybrid_model"]["calibrated_fit"], "fit_sha256"),
                                ("dram_bundle.so", "plugin_sha256")):
                if hash_file(safe_child(model, name)) != receipt[field]:
                    raise ElectricalBlocked("run snapshot has changed")
            self.receipts[run_id] = receipt
        return self.receipts[run_id]

    def validate_context(self, run_id: str, context: CellContext) -> dict:
        receipt = self.receipt(run_id)
        if receipt.get("case_id") is not None and receipt["case_id"] != context.case_id:
            raise ElectricalBlocked("run case differs from reviewed cell context")
        if receipt.get("partition") != context.partition:
            raise ElectricalBlocked("run partition differs from reviewed cell context")
        if (receipt.get("condition_family_id") is not None
                and receipt["condition_family_id"] != context.condition_family_id):
            raise ElectricalBlocked("run condition family differs from cell context")
        return receipt

    def resolve(self, reference: dict, kind: str, context: CellContext) -> Path:
        run_id = reference["run_id"]
        receipt = self.validate_context(run_id, context)
        workspace = _run_path(self.adapter, run_id) / "model"
        path = safe_child(workspace, reference["path"])
        candidates = []
        for folder in receipt["outputs"]:
            candidates.extend(folder["waveforms"] if kind == "waveform"
                              else [folder["variation_table"]])
        match = [x for x in candidates if x["path"] == reference["path"]]
        if len(match) != 1 or not path.is_file() or hash_file(path) != match[0]["sha256"]:
            raise ElectricalBlocked("analysis artifact missing/ambiguous or checksum mismatch")
        return path

    def readout(self, mapping: dict, context: CellContext) -> Readout:
        path = self.resolve(mapping["table"], "table", context)
        if path not in self.tables:
            self.tables[path] = read_variation_table(path)
        table = self.tables[path]
        names = [mapping[k] for k in ("sample_id_column", "cell_id_column", "status_column",
                                      "observed_activations_column", "hcfirst_column")]
        if len(set(names)) != len(names) or not set(names) <= set(table[0]):
            raise ElectricalBlocked("reviewed variation table fields do not match output")
        sample_col, cell_col, status_col, count_col, hc_col = names
        matches = [r for r in table if r[sample_col] == context.sample_id and
                   r[cell_col] == context.cell_id]
        if len(matches) != 1:
            raise ElectricalBlocked("sample/cell identity missing or ambiguous in variation table")
        row = matches[0]
        if row[status_col] not in mapping["status_map"]:
            raise ElectricalBlocked("unmapped upstream readout code")
        status = mapping["status_map"][row[status_col]]
        def count(value: str) -> int | None:
            if value == "":
                return None
            if not value.isascii() or not value.isdecimal():
                raise ElectricalBlocked("readout count is not an explicit nonnegative integer")
            return int(value)
        return Readout(status, count(row[count_col]), count(row[hc_col]))


def validate_partitions(contexts: list[CellContext]) -> None:
    """No family or parameter draw may appear in both fitting and validation."""
    seen: dict[tuple[str, str], str] = {}
    identities = set()
    case_groups = {}
    for c in contexts:
        identity = (c.case_id, c.parameter_draw_id, c.sample_id, c.cell_id)
        if identity in identities:
            raise ValueError("duplicate analyzed cell identity")
        identities.add(identity)
        group = (c.condition_family_id, c.partition)
        if c.case_id in case_groups and case_groups[c.case_id] != group:
            raise ValueError("case mixes condition families or partitions")
        case_groups[c.case_id] = group
        if c.partition == "reference":
            continue
        for key in (("family", c.condition_family_id), ("draw", c.parameter_draw_id)):
            if key in seen and seen[key] != c.partition:
                raise ValueError("calibration/validation partition leakage")
            seen[key] = c.partition


def _features(item: dict, context: CellContext) -> dict:
    """Preserve reviewed observed features; never infer timing from names.

    History-only cases are not treated as uniform constant-duration samples.
    Full architectural command legality is still pending the native adapter.
    """
    f = item.get("features")
    if f is None:
        if context.partition != "reference":
            raise ElectricalBlocked("characterization cells require reviewed observed timing features")
        return {"feature_schema_verified": False, "native_command_legality_verified": False}
    required = {"pattern", "distance", "activation_count", "tAggOn_ns", "tAggOff_ns",
                "timing_evidence", "timing_feature_kind"}
    if set(f) != required or not isinstance(f["pattern"], str) or not f["pattern"].strip():
        raise ValueError("explicit timing feature contract required")
    if not isinstance(f["timing_evidence"], str) or not f["timing_evidence"].strip():
        raise ValueError("observed timing evidence required")
    if type(f["activation_count"]) is not int or f["activation_count"] < 0:
        raise ValueError("activation_count must be observed nonnegative integer")
    if f["distance"] is not None and (type(f["distance"]) is not int or f["distance"] < 1):
        raise ValueError("distance must be known positive integer or null")
    for key in ("tAggOn_ns", "tAggOff_ns"):
        value = f[key]
        if value is not None and (type(value) not in (int, float) or
                                  not math.isfinite(value) or value <= 0):
            raise ValueError("timing feature must be positive finite or unknown")
    if f["timing_feature_kind"] not in ("uniform_observed", "history_only"):
        raise ValueError("unsupported timing feature kind")
    if f["timing_feature_kind"] == "history_only" and (
            f["tAggOn_ns"] is not None or f["tAggOff_ns"] is not None):
        raise ValueError("mixed history must not be represented as uniform durations")
    if f["timing_feature_kind"] == "uniform_observed" and f["activation_count"] > 0 and (
            f["tAggOn_ns"] is None or f["distance"] is None):
        raise ValueError("uniform activated case requires observed active duration and distance")
    if f["activation_count"] == 0 and (f["tAggOn_ns"] is not None or f["tAggOff_ns"] is not None):
        raise ValueError("retention-only case cannot contain activation timing")
    if f["activation_count"] <= 1 and f["tAggOff_ns"] is not None:
        raise ValueError("off-time to next ACT is unobserved for at most one ACT")
    return {**f, "feature_schema_verified": True, "native_command_legality_verified": False}


def analyze(adapter: HybridAdapter, schema_path: Path, output: Path) -> dict:
    adapter.verify_source()
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    if (schema.get("schema_version") != 1 or schema.get("reviewed") is not True
            or schema.get("source_commit") != adapter.commit
            or not isinstance(schema.get("review_note"), str) or not schema["review_note"].strip()):
        raise ElectricalBlocked("commit-matched, reviewed output schema required")
    spec = WaveformSpec.from_dict(schema["waveform_spec"])
    voltage_signal = schema["voltage_signal"]
    cells = schema.get("cells")
    if not isinstance(cells, list) or not cells:
        raise ElectricalBlocked("no explicitly identified output cells")
    contexts = [CellContext(**entry["context"]) for entry in cells]
    validate_partitions(contexts)
    resolver = OutputResolver(adapter)
    results = []
    for item, context in zip(cells, contexts, strict=True):
        source_run_id = item.get("source_run_id")
        if not isinstance(source_run_id, str):
            raise ElectricalBlocked("every cell record must identify its source run")
        run_receipt = resolver.validate_context(source_run_id, context)
        feature_data = _features(item, context)
        readout_mapping = item.get("readout")
        if readout_mapping and readout_mapping["table"]["run_id"] != source_run_id:
            raise ElectricalBlocked("readout belongs to another run")
        readout = resolver.readout(readout_mapping, context) if readout_mapping else None
        proof = readout_mapping.get("evidence") if readout_mapping else None
        if readout is not None and (not isinstance(proof, str) or not proof.strip()):
            raise ElectricalBlocked("readout semantic evidence required")
        wave_ref = item.get("waveform")
        if wave_ref is not None and wave_ref["run_id"] != source_run_id:
            raise ElectricalBlocked("waveform belongs to another run")
        provenance = {"source_run_id": source_run_id, "configured_seed": run_receipt.get("seed"),
                      **feature_data}
        if wave_ref is None:
            # Missing voltage evidence does not change an explicitly observed
            # readout into a nonflip; preserve missing/failed records separately.
            result = {
                **item["context"], "elapsed_ns": context.elapsed_ns,
                "waveform_sha256": None, "waveform_status": "missing",
                "readout_status": readout.status if readout else "missing",
                "observed_activations": readout.observed_activations if readout else None,
                "hcfirst": readout.hcfirst if readout else None,
                "hcfirst_right_censored": readout.right_censored if readout else False,
                "hcfirst_censor_count": (readout.observed_activations
                                         if readout and readout.right_censored else None),
                "readout_evidence": proof, "matched_retention_control": False,
                "scope": "circuit_model_output_not_hardware_measurement",
            }
            if item.get("control") is not None or item.get("metric_options"):
                raise ValueError("voltage/current options require a waveform")
            result.update(provenance)
            results.append(result)
            continue
        wave = parse_waveform(resolver.resolve(wave_ref, "waveform", context), spec)
        ctrl = None
        ctrl_context = None
        if item.get("control") is not None:
            ctrl_context = CellContext(**item["control"]["context"])
            ctrl_ref = item["control"]["waveform"]
            if ctrl_ref == wave_ref:
                raise ValueError("disturbance/control waveform must be distinct")
            ctrl = parse_waveform(resolver.resolve(ctrl_ref, "waveform", ctrl_context), spec)
        options = item.get("metric_options", {})
        allowed = {"capacitance_F", "capacitance_evidence", "current_signal",
                   "charge_degradation_sign", "current_evidence", "control_voltage_signal"}
        if set(options) - allowed:
            raise ValueError("unrecognized metric option")
        result = quantify(context, wave, voltage_signal, control=ctrl, control_context=ctrl_context,
                          readout=readout, readout_evidence=proof, **options)
        result.update(waveform_status="parsed", waveform_run_id=wave_ref["run_id"],
                      readout_run_id=readout_mapping["table"]["run_id"] if readout_mapping else None)
        result.update(provenance)
        results.append(result)
    grouped = {}
    for row in results:
        grouped.setdefault(row["case_id"], []).append(row)
    summaries = [summarize_readouts(rows) for rows in grouped.values()]
    _fresh_directory(output)
    columns = list(dict.fromkeys(k for row in results for k in row))
    with (output / "cell_metrics.csv").open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(results)
    write_json(output / "readout_summary.json", summaries)
    receipt = {
        "schema_version": 1, "source_commit": adapter.commit, "image": adapter.image,
        "analysis_schema_sha256": hash_file(schema_path), "records": len(results),
        "matched_retention_records": sum(r.get("matched_retention_control", False) for r in results),
        "partitions": sorted({r["partition"] for r in results}),
        "both_calibration_and_validation_present": {"calibration", "validation"} <=
            {r["partition"] for r in results},
        "run_ids": sorted(resolver.receipts), "scope": "reviewed_circuit_model_output",
        "physical_measurement": False, "independent_original_measurement_fit_reproduced": False,
        "scientific_estimator_validated": False,
        "note": "Reviewer mappings are necessary assumptions. Model-based outcomes are not hardware measurements.",
    }
    write_json(output / "analysis_manifest.json", receipt)
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--config", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory")
    inv.add_argument("--output", type=Path)
    repro = sub.add_parser("reproduce")
    repro.add_argument("--run-id", required=True)
    repro.add_argument("--execute", action="store_true")
    reviewed = sub.add_parser("run-reviewed")
    reviewed.add_argument("--run-id", required=True)
    reviewed.add_argument("--manifest", type=Path, required=True)
    reviewed.add_argument("--case-id", required=True)
    reviewed.add_argument("--seed", type=int, required=True)
    reviewed.add_argument("--stage", choices=("smoke", "pilot", "full"), default="smoke")
    reviewed.add_argument("--execute", action="store_true")
    metrics = sub.add_parser("analyze")
    metrics.add_argument("--schema", type=Path, required=True)
    metrics.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    adapter = HybridAdapter.load(args.root, args.config)
    try:
        if args.command == "inventory":
            path = args.output or adapter.root / "results/generated/electrical/inventory"
            result = _inventory(adapter, path)
            print(json.dumps({"inventory": str(path), "source_commit": result["source_commit"],
                              "review_status": result["review_status"]}, indent=2))
        elif args.command == "reproduce":
            result = run_case(adapter, _run_path(adapter, args.run_id), execute=args.execute)
            print(json.dumps({"status": result["status"], "run_id": args.run_id}, indent=2))
        elif args.command == "run-reviewed":
            result = run_case(adapter, _run_path(adapter, args.run_id), execute=args.execute,
                              stage=args.stage, reviewed_manifest=args.manifest,
                              case_id=args.case_id, seed=args.seed)
            print(json.dumps({"status": result["status"], "run_id": args.run_id}, indent=2))
        else:
            result = analyze(adapter, args.schema, args.output)
            print(json.dumps(result, indent=2))
    except ElectricalBlocked as exc:
        parser.exit(2, f"BLOCKED: {exc}\n")


if __name__ == "__main__":
    main()
