"""H02: isolated native baseline smoke runner for the pinned 2.1 Python API.

No hardware access, command replay, or unvalidated mitigation execution.
Run only from the project with an actual resolved Group A lock and build.
"""
from __future__ import annotations

import argparse
import importlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

import yaml

from .config_generator import sha256, write_json
from .stats_parser import command_counts, parse_stats


class NativeBlocked(RuntimeError):
    pass


def git(repo: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True, timeout=15).stdout.strip()
    except (subprocess.SubprocessError, OSError) as exc:
        raise NativeBlocked(f"Git source verification failed: {repo}") from exc


def source_identity(root: Path) -> dict:
    lock = root / "tools.lock.yaml"
    data = yaml.safe_load(lock.read_text(encoding="utf-8"))
    pin = data["sources"]["ramulator"]
    commit = pin.get("commit")
    if pin.get("build_profile") != "ramulator-2.1" or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise NativeBlocked("Resolve and build the Ramulator2 source using Group A first")
    repo = (root / pin["path"]).resolve()
    if not repo.is_relative_to((root / "external").resolve()):
        raise NativeBlocked("Unexpected source path")
    if not (repo / ".git").exists():
        raise NativeBlocked("Pinned checkout unavailable")
    if git(repo, "rev-parse", "HEAD") != commit:
        raise NativeBlocked("Checked-out commit does not match tools.lock.yaml")
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        raise NativeBlocked("Tracked upstream source is modified")
    lib = repo / "libramulator.so"
    if not lib.is_file() or not (repo / "python/ramulator").is_dir():
        raise NativeBlocked("Pinned checkout has no built 2.1 library/Python package")
    return {"upstream_commit": commit, "upstream_root": str(repo),
            "library_sha256": sha256(lib), "tool_lock_sha256": sha256(lock)}


def load_plan(path: Path) -> tuple[dict, Path]:
    plan = json.loads(path.read_text(encoding="utf-8"))
    if (plan.get("schema_version") != 1 or plan.get("adapter") != "ramulator-2.1-python"
            or plan.get("scope") != "request_only_smoke_not_scientific"
            or plan.get("policy") != "unprotected"
            or plan.get("trace_format") != "LoadStoreTrace_flat_address"):
        raise NativeBlocked("Only the unprotected Group H request-only smoke plan is supported")
    trace = path.parent / "requests.trace"
    if plan.get("trace") != trace.name or sha256(trace) != plan.get("trace_sha256"):
        raise NativeBlocked("Request trace hash/path mismatch")
    size = plan.get("working_set_bytes")
    if type(size) is not int or not 64 <= size <= 1048576 or size % 64:
        raise NativeBlocked("Invalid bounded request address space")
    if plan.get("request_size_bytes") != 64 or plan.get("warmup_requests") != 0:
        raise NativeBlocked("Unsupported request size or warmup")
    reads = writes = 0
    for row in trace.read_text(encoding="ascii").splitlines():
        items = row.split()
        if len(items) != 2 or items[0] not in ("LD", "ST") or not re.fullmatch(r"0x[0-9a-f]+", items[1]):
            raise NativeBlocked("Invalid flat-address request")
        address = int(items[1], 16)
        if address % 64 or not 0 <= address < size:
            raise NativeBlocked("Request outside declared simulated address space")
        reads += items[0] == "LD"
        writes += items[0] == "ST"
    if not 1 <= reads+writes <= 2000 or (reads, writes, reads+writes) != (
        plan.get("reads_in_trace"), plan.get("writes_in_trace"), plan.get("requests_in_trace")
    ):
        raise NativeBlocked("Request count mismatch or outside smoke limit")
    return plan, trace.resolve()


def json_safe(value):
    """Keep missing/nonfinite statistics explicit instead of writing NaN JSON."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (list, tuple)):
        return [json_safe(x) for x in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {k: json_safe(v) for k, v in value.items()}
    raise ValueError(f"Unsupported native stats/config value type: {type(value).__name__}")


def worker(root: Path, plan_path: Path) -> None:
    """Run inside a time-limited subprocess. Exceptions are not hidden."""
    identity = source_identity(root)
    plan, trace = load_plan(plan_path)
    ram = importlib.import_module("ramulator")
    imported = Path(ram.__file__).resolve()
    if not imported.is_relative_to(Path(identity["upstream_root"]) / "python"):
        raise NativeBlocked("Imported Ramulator package is not from the pinned source")
    out = plan_path.parent
    # Group B fixes these settings. Avoid silently accepting altered plans.
    from .config_generator import load_config, PROFILE
    cfg = load_config(root / "config/dram.yaml", "dram")["profiles"][PROFILE]["ramulator"]
    if plan["source_config_sha256"] != {
        "dram": sha256(root / "config/dram.yaml"),
        "workloads": sha256(root / "config/workloads.yaml"),
    }:
        raise NativeBlocked("Group B source configuration hashes changed")
    if any(cfg.get(key) != value for key, value in plan["dram"].items()):
        raise NativeBlocked("DRAM plan no longer matches Group B")
    if (cfg["standard"], cfg["channels"], cfg["ranks_per_channel"], cfg["row_policy"],
        cfg["scheduler"], cfg["refresh_manager"], cfg["address_mapper"], cfg["channel_mapper"],
        cfg["organization_preset"], cfg["timing_preset"]) != (
        "DDR4", 1, 1, "Open", "FRFCFS", "AllBank", "RoBaRaCoCh", "CacheLineInterleave",
        "DDR4_8Gb_x8", "DDR4_2400R"):
        raise NativeBlocked("Unsupported native baseline profile")
    if plan["clock_ratio_frontend"] != 1 or plan["clock_ratio_memory"] != 1:
        raise NativeBlocked("Unsupported clock ratio")
    # 2.1 API as documented upstream; exact constructor compatibility will
    # be checked by this run on the pinned source. No fallback to legacy YAML.
    frontend = ram.frontend.LoadStoreTrace(clock_ratio=1, path=str(trace))
    dram = ram.dram.DDR4(org_preset=cfg["organization_preset"],
                         timing_preset=cfg["timing_preset"], rank=1)
    org, timings = dram.resolve()
    write_json(out / "native_resolved_dram_raw.json", json_safe({
        "organization": org, "timings": timings,
        "source": "dram.resolve()", "scientific_timing_profile_certified": False,
        "note": "Raw simulator fields, not Group C resolved timing schema",
    }))
    counter = ram.controller_plugin.CommandCounter(
        commands_to_count=["ACT", "PREpb", "RD", "WR", "REFab"],
        path=str((out / "cmd_counts.csv").resolve()),
    )
    ctrl = ram.controller.GenericDDR(
        dram=dram, scheduler=ram.scheduler.FRFCFS(),
        refresh_manager=ram.refresh_manager.AllBank(), row_policy=ram.row_policy.Open(),
        addr_mapper=ram.addr_mapper.RoBaRaCoCh(), controller_plugins=[counter],
    )
    mem = ram.memory_system.GenericDRAM(clock_ratio=1, controllers=[ctrl],
                                       channel_mapper=ram.channel_mapper.CacheLineInterleave())
    sim = ram.Simulation(frontend, mem)
    sim.run()
    raw = json_safe(sim.stats)
    sim.finalize()
    write_json(out / "native_stats.json", raw)
    # Native path and CSV schema are deliberately checked, never invented.
    csv_path = out / "cmd_counts.csv"
    channel_path = out / "cmd_counts.csv.ch0"
    if csv_path.is_file() and channel_path.is_file():
        raise NativeBlocked("Ambiguous command-counter outputs")
    if not csv_path.is_file():
        csv_path = channel_path
    counts = command_counts(csv_path)
    parsed = parse_stats(raw, counts)
    write_json(out / "parsed_stats.json", parsed)
    write_json(out / "native_identity.json", {
        **identity, "import_path": str(imported),
        "runtime_version": str(getattr(ram, "__version__", None) or identity["upstream_commit"]),
        "plan_sha256": sha256(plan_path), "trace_sha256": plan["trace_sha256"],
        "raw_stats_sha256": sha256(out / "native_stats.json"),
        "raw_command_counts_sha256": sha256(csv_path),
        "native_resolved_dram_raw_sha256": sha256(out / "native_resolved_dram_raw.json"),
    })


def run_native(root: Path, plan_path: Path, timeout: int = 180) -> dict:
    root, plan_path = root.resolve(), plan_path.resolve()
    out = plan_path.parent
    if (out / "run_receipt.json").exists():
        raise ValueError("Use a fresh run directory")
    try:
        identity = source_identity(root)
        plan, _ = load_plan(plan_path)
    except (NativeBlocked, OSError, ValueError, KeyError) as exc:
        receipt = {"status": "blocked", "reason": str(exc), "scientific_performance_eligible": False}
        write_json(out / "run_receipt.json", receipt)
        return receipt
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(identity["upstream_root"]) / "python"), str(root)])}
    command = [sys.executable, "-m", "src.ramulator.runner", "--worker",
               "--root", str(root), "--plan", str(plan_path)]
    try:
        with (out / "stdout.log").open("x") as stdout, (out / "stderr.log").open("x") as stderr:
            proc = subprocess.run(command, cwd=out, env=env, stdout=stdout, stderr=stderr,
                                  timeout=timeout, check=False)
        if proc.returncode or not all((out / name).is_file() for name in (
            "parsed_stats.json", "native_identity.json", "native_stats.json"
        )):
            receipt = {"status": "native_failed", "returncode": proc.returncode,
                       "reason": "Inspect stderr.log and native outputs; no successful result inferred"}
        else:
            receipt = {"status": "native_smoke_unvalidated", "returncode": 0,
                       "reason": "Native run returned stats; completion/timing still unverified"}
    except (subprocess.TimeoutExpired, OSError) as exc:
        receipt = {"status": "native_failed", "reason": str(exc)}
    receipt.update({"scientific_performance_eligible": False, **identity,
                    "plan_sha256": sha256(plan_path), "trace_sha256": plan["trace_sha256"]})
    write_json(out / "run_receipt.json", receipt)
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true", required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()
    worker(args.root.resolve(), args.plan.resolve())


if __name__ == "__main__":
    main()
