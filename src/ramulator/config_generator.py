"""H01: deterministic request-only smoke plans for Ramulator2 2.1.

The output JSON is our execution manifest, not an upstream YAML configuration.
Only ordinary flat-address simulated workload traffic is generated. Canonical
command CSVs from Group C cannot be replayed through LoadStoreTrace.
"""
from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Any

import yaml

PROFILE = "ddr4_ramulator"
POLICIES = ("unprotected", "vtrack_paper_timed",
            "conservative_threshold_and_cap", "rp_vtrack_calibrated")
SUPPORTED_GENERATORS = ("sequential", "uniform_random", "locality_mixed")
MAX_SMOKE_REQUESTS = 2000


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, obj: Any) -> None:
    with path.open("x", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True, allow_nan=False)
        f.write("\n")


def load_config(path: Path, config_type: str) -> dict:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if (not isinstance(value, dict) or value.get("schema_version") != 1
            or value.get("config_type") != config_type):
        raise ValueError(f"{path}: expected {config_type} schema 1")
    return value


def integer(value: object, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name}: expected integer in [{low}, {high}]")
    return value


def unit_fraction(value: object, label: str) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError(f"{label}: expected finite fraction in [0, 1]")
    return float(value)


def make_smoke_plans(root: Path, output: Path) -> list[Path]:
    dram_path, workload_path = root / "config/dram.yaml", root / "config/workloads.yaml"
    cfg = load_config(dram_path, "dram")["profiles"][PROFILE]["ramulator"]
    workloads = load_config(workload_path, "workloads")
    suite = workloads["suites"]["smoke"]
    if suite["warmup_requests"] != 0 or suite["source"] != "internally_generated_synthetic_memory_requests":
        raise ValueError("Only the no-warmup synthetic smoke suite is implemented")
    expected = {
        "standard": "DDR4", "organization_preset": "DDR4_8Gb_x8",
        "timing_preset": "DDR4_2400R", "channels": 1, "ranks_per_channel": 1,
        "channel_width_bits": 64, "cache_line_bytes": 64,
        "scheduler": "FRFCFS", "refresh_manager": "AllBank", "row_policy": "Open",
        "address_mapper": "RoBaRaCoCh", "channel_mapper": "CacheLineInterleave",
    }
    if any(cfg.get(k) != v for k, v in expected.items()):
        raise ValueError("Unsupported DRAM configuration; native adapter review required")
    reqs = integer(suite["requests_per_workload"], "requests", 1, MAX_SMOKE_REQUESTS)
    line = integer(suite["request_size_bytes"], "line bytes", 64, 64)
    size = integer(suite["working_set_bytes"], "working set", line, 1048576)
    if size % line:
        raise ValueError("working set must contain whole cache lines")
    seed = integer(workloads["seed"], "seed", 0, 2**32-1)
    if len(suite["workloads"]) > 8:
        raise ValueError("smoke suite is bounded to eight workloads")
    output.mkdir(parents=True, exist_ok=False)
    plans = []
    for item in suite["workloads"]:
        wid, generator = item["id"], item["generator"]
        if (not isinstance(wid, str) or not wid.isascii() or not wid.replace("_", "").isalnum()
                or generator not in SUPPORTED_GENERATORS):
            raise ValueError("unsupported workload ID or generator")
        read_fraction = unit_fraction(item["read_fraction"], "read_fraction")
        rng = random.Random(seed)
        lines = size // line
        hot_lines = max(1, int(lines * unit_fraction(item.get("hot_fraction_of_addresses", 1), "hot fraction")))
        hot_prob = unit_fraction(item.get("hot_access_probability", 0), "hot probability")
        case = output / wid
        case.mkdir()
        trace = case / "requests.trace"
        read_count = 0
        with trace.open("x", encoding="ascii") as f:
            for i in range(reqs):
                if generator == "sequential":
                    index = i % lines
                elif generator == "uniform_random":
                    index = rng.randrange(lines)
                else:
                    index = rng.randrange(hot_lines if rng.random() < hot_prob else lines)
                read = rng.random() < read_fraction
                read_count += int(read)
                f.write(f"{'LD' if read else 'ST'} 0x{index * line:x}\n")
        plan = {
            "schema_version": 1, "scope": "request_only_smoke_not_scientific",
            "adapter": "ramulator-2.1-python", "policy": "unprotected",
            "case_id": wid, "seed": seed, "dram": expected,
            "trace": trace.name, "trace_sha256": sha256(trace),
            "trace_format": "LoadStoreTrace_flat_address", "requests_in_trace": reqs,
            "reads_in_trace": read_count, "writes_in_trace": reqs-read_count,
            "working_set_bytes": size, "request_size_bytes": line,
            "warmup_requests": 0, "clock_ratio_frontend": 1, "clock_ratio_memory": 1,
            "source_config_sha256": {"dram": sha256(dram_path), "workloads": sha256(workload_path)},
            "completion_certified": False, "timing_profile_certified": False,
        }
        plan_path = case / "run_plan.json"
        write_json(plan_path, plan)
        plans.append(plan_path)
    return plans
