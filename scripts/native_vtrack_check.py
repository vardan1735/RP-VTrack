#!/usr/bin/env python3
"""Install and validate the native VTrack logical shadow in the isolated
request-drain worktree. No physical maintenance commands are issued.
Run from the RP-VTrack repository root.
"""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path.cwd().resolve()
WORK = ROOT / "external/ramulator2-rpv-drain"
PIN = "7bead6cb7c4b03e095c6d4769ae3181a8e0bf6da"
FRONTEND = WORK / "src/ramulator/frontend/impl/memory_trace/loadstore_trace.cpp"
FRONTEND_HASH = "66f84353c57e4f0e5b5f0282b4bcd968b4bef45fc95766b63d5cdcd6869b8340"
CMAKE = WORK / "src/ramulator/controller/CMakeLists.txt"
CMAKE_HASH = "b68c5898d025480658515cab1650981f531537b95c15a3e409491c5a8e54d31e"
PLUGIN = WORK / "src/ramulator/controller/plugin/impl/vtrack_native_shadow.cpp"
PROJECT_PLUGIN = ROOT / "src/ramulator_integration/vtrack_native_shadow.cpp"
BASE = ROOT / "results/generated/native_drain_check"
OUT = ROOT / "results/generated/native_vtrack_shadow"
CASES = ("single_read", "single_write", "sequential_read", "mixed_sequential")


def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def verify_worktree():
    require(subprocess.check_output(["git", "-C", str(WORK), "rev-parse", "HEAD"],
                                    text=True).strip() == PIN, "Wrong upstream commit")
    require(sha(FRONTEND.read_bytes()) == FRONTEND_HASH, "Wrong drain frontend revision")


def intended_cmake(original):
    require(sha(original) == CMAKE_HASH, "Unexpected controller CMake source")
    anchor = b"  plugin/impl/cmd_trace_recorder.cpp\n"
    require(original.count(anchor) == 1, "Unexpected CMake anchor")
    return original.replace(anchor, anchor + b"  plugin/impl/vtrack_native_shadow.cpp\n", 1)


def prepare():
    verify_worktree()
    require(PROJECT_PLUGIN.is_file(), "Upload the C++ plugin into src/ramulator_integration")
    expected = intended_cmake(CMAKE.read_bytes())
    require(not PLUGIN.exists(), "Plugin already exists; no overwrite")
    PLUGIN.write_bytes(PROJECT_PLUGIN.read_bytes())
    CMAKE.write_bytes(expected)
    print("Registered RPVTrackShadow in the isolated drain worktree.")
    print("Run native_drain_check.py build to rebuild that worktree.")


def verify_install():
    verify_worktree()
    source_cmake = subprocess.check_output(["git", "-C", str(WORK), "show",
                                           f"{PIN}:src/ramulator/controller/CMakeLists.txt"])
    require(CMAKE.read_bytes() == intended_cmake(source_cmake), "Unexpected CMake changes")
    require(PLUGIN.read_bytes() == PROJECT_PLUGIN.read_bytes(), "Plugin bytes differ")


def reference(csv_path, end_cycle, native, case):
    """Independent Group D ideal baseline on a synthetic projection of the
    ordinary native logical addresses. The projection is not physical adjacency."""
    from src.baseline.vtrack import VTrack, VTrackConfig
    from src.baseline.spatial_model import SyntheticNeighborhood
    from src.traces.event_parser import Event
    config = VTrackConfig.from_yaml(ROOT / "config/vtrack.yaml", profile="paper_functional")
    model = config.model
    require((model.trh, model.blast_radius, model.decay_factor, config.tracker_epoch_ns)
            == (64, 1, 2, 64000000), "Unexpected Group D baseline configuration")
    require((native["trh"], native["blast_radius"]) == (64, 1), "Native profile mismatch")
    n = SyntheticNeighborhood(1, native["ranks"], native["groups"], native["banks"], native["rows"])
    tracker = VTrack(config, n)
    tck = Decimal(native["tck_ps"]) / 1000
    idx = 0
    names = {"PREpb": "PRE", "PREab": "PREA", "REFab": "REF", "ACT": "ACT",
             "RD": "RD", "WR": "WR"}
    with csv_path.open(newline="") as file:
        for idx, row in enumerate(csv.DictReader(file), 1):
            cmd = names[row["command"]]
            cyc = int(row["clock"])
            values = [int(row[key]) for key in ("Channel", "Rank", "BankGroup", "Bank", "Row")]
            if cmd in ("PREA", "REF"):
                values[2:] = [None, None, None]
            elif cmd == "PRE":
                values[4] = None
            column = int(row["Column"]) if cmd in ("RD", "WR") else None
            tracker.consume(Event("native_shadow", idx, tck*cyc, cmd, *values,
                                  "synthetic_fixture", "ordinary_logical_projection", case,
                                  cycle=cyc, column=column))
    tracker.consume(Event("native_shadow", idx+1, tck*end_cycle, "END",
                          None, None, None, None, None, "synthetic_fixture",
                          "ordinary_logical_projection", case, cycle=end_cycle))
    return tracker.summary()


METRICS = (
    "external_ACT_count", "mitigation_ACT_count", "mitigation_deduplicated",
    "counter_increments", "nonzero_restorations", "epoch_resets",
    "trigger_crossings", "full_threshold_crossings", "max_trigger_overshoot_scaled",
    "peak_counter_scaled", "peak_active_rows", "peak_pending_requests", "final_active_rows",
)


def worker(case):
    import ramulator as ram
    import ramulator._ramulator as native_module
    from src.ramulator.native_observation import observe_commands
    require(Path(native_module.__file__).resolve().is_relative_to(WORK / "python"),
            "Incorrect native module")
    baseline_dir = BASE / case
    old_receipt = json.loads((baseline_dir / "receipt.json").read_text())
    require(old_receipt["passed"] is True, "Baseline case not verified")
    directory = OUT / case
    directory.mkdir()
    trace = directory / "requests.trace"
    trace.write_bytes((baseline_dir / "requests.trace").read_bytes())
    frontend = ram.frontend.LoadStoreTrace(clock_ratio=1, path=str(trace))
    dram = ram.dram.DDR4(org_preset="DDR4_8Gb_x8", timing_preset="DDR4_2400R", rank=1)
    recorder = ram.controller_plugin.CmdTraceRecorder(path=str(directory / "commands.csv"))
    plugin = {"impl":"RPVTrackShadow", "trh":64, "radius":1}
    ctrl = ram.controller.GenericDDR(
        dram=dram, scheduler=ram.scheduler.FRFCFS(),
        refresh_manager=ram.refresh_manager.AllBank(), row_policy=ram.row_policy.Open(),
        addr_mapper=ram.addr_mapper.RoBaRaCoCh(), controller_plugins=[recorder, plugin])
    mem = ram.memory_system.GenericDRAM(clock_ratio=1, controllers=[ctrl],
                                       channel_mapper=ram.channel_mapper.CacheLineInterleave())
    sim = ram.Simulation(frontend, mem)
    sim.run()
    raw = sim.stats
    sim.finalize()
    (directory / "stats.json").write_text(json.dumps(raw, indent=2, allow_nan=False)+"\n")
    mc = raw["memory_system"]["controller"]
    fe = raw["frontend"]
    plugins = mc["controller_plugin"]
    require(isinstance(plugins, list), "Expected both controller plugins")
    native, = [item for item in plugins if item["impl"] == "RPVTrackShadow"]
    commands = directory / "commands.csv.ch0"
    observed = observe_commands(commands.read_bytes(), mc["cycles"])
    ref = reference(commands, mc["cycles"], native, case)
    mismatches = {k: {"native":native[k], "reference":ref[k]} for k in METRICS
                  if native[k] != ref[k]}
    before = json.loads((baseline_dir / "stats.json").read_text())
    checks = {
        "native_group_d_agreement": not mismatches,
        "native_external_act_agreement": native["external_ACT_count"] == observed["logical_activations"],
        "ordinary_workload_command_trace_unchanged":
            commands.read_bytes() == (baseline_dir / "commands.csv.ch0").read_bytes(),
        "ordinary_workload_all_requests_completed":
            fe["rpv_accepted"] == fe["rpv_completed"] == old_receipt["requests"],
        "controller_cycles_unchanged": mc["cycles"] == before["memory_system"]["controller"]["cycles"],
    }
    result = {"case":case, "checks":checks, "passed":all(checks.values()),
              "metrics":{k:native[k] for k in METRICS}, "mismatches":mismatches,
              "scope":"native_shadow_abstract_only", "physical_mitigation_executed":False,
              "scientific_performance_eligible":False}
    (directory / "receipt.json").write_text(json.dumps(result, indent=2)+"\n")
    require(result["passed"], f"Shadow validation failed: {checks}; {mismatches}")


def run():
    verify_install()
    require(sys.version_info[:2] in ((3,11),(3,12)), "Use Python 3.11 or 3.12")
    require((WORK / "libramulator.so").is_file(), "Rebuild after prepare")
    require(not OUT.exists(), "Preserve or rename previous output before rerun")
    require((BASE / "summary.json").is_file(), "Native drain results needed")
    OUT.mkdir(parents=True)
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join([str(WORK / "python"), str(ROOT)])}
    results = []
    for case in CASES:
        with (OUT / f"{case}.log").open("w") as log:
            process = subprocess.run([sys.executable, str(Path(__file__).resolve()), "worker", case],
                                     env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=120)
        require(process.returncode == 0, f"Check {OUT / (case+'.log')}")
        results.append(json.loads((OUT / case / "receipt.json").read_text()))
        print(f"{case}: PASS", flush=True)
    summary = {"pin":PIN, "plugin_sha256":sha(PLUGIN.read_bytes()),
               "native_library_sha256":sha((WORK / "libramulator.so").read_bytes()),
               "scope":"native_shadow_abstract_only",
               "physical_adjacency_certified":False, "physical_mitigation_executed":False,
               "scientific_performance_eligible":False, "cases":results}
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2)+"\n")
    print("All shadow checks passed:", OUT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare","run","worker"))
    parser.add_argument("case", nargs="?", choices=CASES)
    args = parser.parse_args()
    if args.action == "worker":
        require(args.case is not None, "Missing case")
        worker(args.case)
    else:
        {"prepare":prepare, "run":run}[args.action]()


if __name__ == "__main__":
    main()
