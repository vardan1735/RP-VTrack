"""RP-VTrack D04: reproducible functional baseline experiments.

Run from repository root:
    python -m experiments.reproduce_vtrack --output results/generated/vtrack/smoke

Only bounded Group C software fixtures are used. Outputs are paper-model
counter/refresh results, not commercial DRAM failure results, paper IPC
reproduction, or a native Ramulator2 performance simulation.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from typing import Iterable

import yaml

from src.traces.event_parser import Event, read_events
from src.traces.timing_validator import fixture_profile, validate
from src.traces.trace_generator import PATTERNS, generate_case, check_config
from src.baseline.spatial_model import SpatialModel, SyntheticNeighborhood
from src.baseline.vtrack import VTrackConfig, VTrack
from src.baseline.mitigation import MitigationTransition


ROOT = Path(__file__).resolve().parents[1]


def _fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _trace_hash(events: Iterable[Event]) -> str:
    return hashlib.sha256(json.dumps([e.to_record() for e in events],
                                     sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _git_commit() -> str | None:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                       stderr=subprocess.DEVNULL, text=True,
                                       timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _git_dirty() -> bool | None:
    try:
        return bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT,
                                            stderr=subprocess.DEVNULL, text=True, timeout=5).strip())
    except (OSError, subprocess.SubprocessError):
        return None


def _write_json(path: Path, value: object) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, default=str)
        handle.write("\n")


def _write_csv(path: Path, rows: list[dict], fieldnames: list[str] | None = None) -> None:
    columns = fieldnames or (list(rows[0]) if rows else [])
    with path.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                k: ("" if v is None else
                    json.dumps(v, separators=(",", ":")) if isinstance(v, (tuple, list, dict))
                    else str(v) if isinstance(v, Decimal) else v)
                for k, v in row.items()
            })


def run_case(events: list[Event], config: VTrackConfig) -> VTrack:
    profile = fixture_profile()
    report = validate(events, profile)
    if not report.valid:
        raise ValueError(f"Group C rejected this fixture: {report.to_dict()}")
    baseline = VTrack(config, SyntheticNeighborhood.from_geometry(profile.geometry))
    baseline.replay(events)
    return baseline


def check_reference_vectors(config_path: Path) -> list[dict]:
    """Check independently specified Group B paper reference vectors."""
    data = yaml.safe_load(config_path.read_text())
    result = []
    for vector in data["paper_reference_vectors"]:
        model = SpatialModel(vector["TRH"], vector["blast_radius"], 2)
        actual = {
            "scale": model.scale,
            "increments": [model.increment(d) for d in range(1, model.blast_radius + 1)],
            "scaled_threshold": model.scaled_threshold,
            "trigger_threshold": model.trigger_threshold,
        }
        expected = {k: vector[k] for k in actual}
        if actual != expected:
            raise AssertionError(f"paper reference vector failed: {actual} != {expected}")
        result.append({"TRH": model.trh, "blast_radius": model.blast_radius,
                       **actual, "status": "PASS"})
    if not result:
        raise AssertionError("paper reference vectors missing")
    return result


def regression_checks() -> list[dict]:
    """Small hand-checkable functional rules; no measured vulnerability data."""
    results = []
    def check(label: str, ok: bool) -> None:
        if not ok:
            raise AssertionError(label)
        results.append({"test": label, "status": "PASS"})

    topology = SyntheticNeighborhood.from_geometry(fixture_profile().geometry)
    model = SpatialModel(64, 4, 2)
    boundary = model.contributions((0, 0, 0, 0, 0), topology)
    check("bank_boundary_no_wrap", [(c.victim[-1], c.increment_scaled) for c in boundary]
          == [(1, 8), (2, 4), (3, 2), (4, 1)])

    cfg = VTrackConfig(SpatialModel(32, 1, 2))
    ev = generate_case("single_sided", 16)
    baseline = run_case(ev, cfg)
    # Each logical victim reaches the paper trigger in this small fixture;
    # refreshes then contribute to their respective neighbors.
    counts = dict(baseline.counters)
    expected = {(0, 0, 0, 0, 4): 1, (0, 0, 0, 0, 6): 2, (0, 0, 0, 0, 8): 1}
    check("paper_trigger_and_mitigation_feedback",
          baseline.summary()["mitigation_completed"] == 2 and counts == expected)
    check("logical_requests_completed_once",
          baseline.queue.pending_count == 0 and
          [x.status for x in baseline.queue.transitions].count("completed") == 2)

    # VTrack has no temporal weighting: holding ACT order fixed preserves
    # logical counts in these toy cases (no epoch boundary crossing).
    short = run_case(generate_case("single_sided", 4), cfg)
    long = run_case(generate_case("single_sided", 4, "longer_open"), cfg)
    check("activation_only_temporal_invariance", short.counters == long.counters)

    known = generate_case("known_row_refresh")
    restored = run_case(known, cfg)
    unknown_trace = [replace(e, affected_rows=()) if e.command == "REF_COMPLETE" else e
                     for e in known]
    unknown = run_case(unknown_trace, cfg)
    check("known_periodic_restoration_only",
          restored.counter((0, 0, 0, 0, 7)) == 0
          and unknown.counter((0, 0, 0, 0, 7)) == 1
          and unknown.unknown_refresh_completions == 1)

    many = run_case(generate_case("many_sided", 4), cfg)
    check("ACT_resets_own_nonzero_counter",
          any(x.reason == "paper_ACT_restores_own_row" and x.old_scaled
              for x in many.updates))

    # An isolated bookkeeping-unit check, not a refresh-cadence legality test.
    sequence = generate_case("terminal_closed")
    end = replace(sequence[-1], timestamp_ns=Decimal(cfg.tracker_epoch_ns),
                  cycle=cfg.tracker_epoch_ns)
    epoch = VTrack(cfg, topology)
    epoch.replay([*sequence[:-1], end])
    check("tracking_epoch_clears_counters_not_physical_refresh",
          epoch.epoch_resets == 1 and not epoch.counters and
          any(x.reason == "tracking_state_only_not_physical_refresh" for x in epoch.updates))

    # Timed policy may issue requests but cannot complete them without a
    # controller-provided action and matching known restoration.
    timed_cfg = VTrackConfig(cfg.model, mitigation_timing="explicit_queue_and_completion",
                             profile="paper_timed_comparison")
    timed = run_case(ev, timed_cfg)
    check("timed_missing_completion_is_pending_not_restored",
          timed.queue.pending_count == 2 and timed.summary()["mitigation_completed"] == 0
          and timed.counter((0, 0, 0, 0, 5)) == cfg.model.trigger_threshold)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config/vtrack.yaml")
    parser.add_argument("--disturbance-config", type=Path,
                        default=ROOT / "config/disturbance.yaml")
    parser.add_argument("--suite", choices=("smoke", "paper-sweep"), default="smoke")
    parser.add_argument("--profile", choices=("paper_functional", "paper_timed_comparison"))
    parser.add_argument("--trace", type=Path, help="optional Group C canonical fixture CSV")
    parser.add_argument("--output", type=Path, required=True, help="new output directory")
    args = parser.parse_args()

    disturbance = check_config(args.disturbance_config)
    config_data = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    reference_vectors = check_reference_vectors(args.config)
    regression = regression_checks()
    base = VTrackConfig.from_yaml(args.config, profile=args.profile)
    if args.trace is not None and args.suite != "smoke":
        raise ValueError("custom fixture trace requires smoke suite")

    if args.trace:
        cases = [read_events(args.trace)]
        parameters = [(base.model.trh, base.model.blast_radius)]
    else:
        cases = [generate_case(pattern, 16) for pattern in PATTERNS]
        if args.suite == "paper-sweep":
            parameters = [(trh, radius)
                          for trh in config_data["sweeps"]["paper_TRH_values"]
                          for radius in config_data["sweeps"]["paper_blast_radius_values"]]
        else:
            parameters = [(base.model.trh, base.model.blast_radius)]
    args.output.mkdir(parents=True, exist_ok=False)
    summaries, updates, actions, final_counters = [], [], [], []
    for trh, radius in parameters:
        cfg = VTrackConfig.from_yaml(args.config, profile=args.profile, trh=trh,
                                     blast_radius=radius)
        for events in cases:
            case_id = events[0].case_id
            label = f"{case_id}-TRH{trh}-BR{radius}-{cfg.profile}"
            tracker = run_case(events, cfg)
            identity = {"experiment_case": label, "run_id": events[0].run_id,
                        "case_id": case_id}
            summaries.append({**identity, "trace_sha256": _trace_hash(events),
                              "timing_coverage": "abstract_fixture",
                              **tracker.summary()})
            updates.extend({**identity, **asdict(row)} for row in tracker.updates)
            actions.extend({**identity, **asdict(row)} for row in tracker.queue.transitions)
            final_counters.extend({**identity, "victim": row, "scaled_count": value}
                                  for row, value in sorted(tracker.counters.items()))

    # Stable headers even when a small case has no threshold crossings.
    identity_fields = ["experiment_case", "run_id", "case_id"]
    _write_csv(args.output / "summary.csv", summaries)
    _write_csv(args.output / "counter_updates.csv", updates)
    _write_csv(args.output / "mitigation_actions.csv", actions,
               identity_fields + list(MitigationTransition.__dataclass_fields__))
    _write_csv(args.output / "final_counters.csv", final_counters,
               identity_fields + ["victim", "scaled_count"])
    _write_json(args.output / "reference_checks.json",
                {"paper_reference_vectors": reference_vectors, "regression": regression})
    lock = ROOT / "tools.lock.yaml"
    dram_config = ROOT / "config/dram.yaml"
    _write_json(args.output / "metadata.json", {
        "schema_version": 1,
        "suite": args.suite,
        "scope": "abstract_functional_vtrack_reference_only",
        "profile": base.profile,
        "paper_doi": config_data["reference"]["doi"],
        "git_commit": _git_commit(),
        "git_dirty": _git_dirty(),
        "config_sha256": _fingerprint(args.config),
        "disturbance_config_sha256": _fingerprint(args.disturbance_config),
        "dram_config_sha256": _fingerprint(dram_config) if dram_config.is_file() else None,
        "tool_lock_sha256": _fingerprint(lock) if lock.is_file() else None,
        "implementation_hashes": {
            str(p.relative_to(ROOT)): _fingerprint(p)
            for p in (
                ROOT / "src/baseline/vtrack.py", ROOT / "src/baseline/spatial_model.py",
                ROOT / "src/baseline/mitigation.py", ROOT / "experiments/reproduce_vtrack.py",
                ROOT / "src/traces/event_parser.py", ROOT / "src/traces/timing_validator.py",
                ROOT / "src/traces/trace_generator.py",
            )
        },
        "fixture_seed": disturbance["functional"]["seed"],
        "fixture_randomness": False,
        "cases": len(summaries),
        "native_DRAM_timing_verified": False,
        "paper_full_performance_reproduced": False,
        "physical_damage_or_failure_measured": False,
        "assumptions": [
            "Sparse ideal logical counters; LLC ways and VTrack-MM not implemented.",
            "Immediate mode executes abstract targeted refreshes in FIFO order.",
            "Timed mode reports pending requests until controller-confirmed completion.",
            "Explicit periodic coverage is external restoration evidence; unknown coverage is never inferred.",
            "Epoch resets concern tracking state only.",
            "No periodic refresh disturbance is reconstructed from unknown internal row order.",
            "No circuit calibration is used for the original activation-only baseline.",
        ],
    })
    print(json.dumps({"cases": len(summaries), "reference_vectors": len(reference_vectors),
                      "regression_checks": len(regression), "output": str(args.output),
                      "scope": "abstract_functional_vtrack_reference_only"}, indent=2))


if __name__ == "__main__":
    main()
