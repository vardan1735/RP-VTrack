"""H03: conservative parsing of documented Ramulator2 2.1 smoke stats.

Never substitute submitted requests for completed requests, or RD/WR commands
for frontend completion. Do not use a hard-coded DDR clock period.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any


def number(value: object, *, integer: bool = False) -> int | float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    if integer:
        return int(value) if int(value) == value else None
    return value


def command_counts(path: Path) -> dict[str, int]:
    """Official CommandCounter CSV; reject unknown structure/duplicate rows."""
    with path.open(newline="", encoding="utf-8") as file:
        rows = list(csv.reader(file))
    if not rows:
        raise ValueError("empty CommandCounter CSV")
    has_header = [x.strip().lower() for x in rows[0]] == ["command", "count"]
    result: dict[str, int] = {}
    for row in (rows[1:] if has_header else rows):
        if len(row) != 2 or not row[0].strip() or not row[1].strip().isascii() or not row[1].strip().isdigit():
            raise ValueError("malformed command count row")
        key = row[0].strip()
        if key in result:
            raise ValueError(f"duplicate command counter: {key}")
        result[key] = int(row[1])
    if not has_header and set(result) != {"ACT", "PREpb", "RD", "WR", "REFab"}:
        raise ValueError("unknown headerless CommandCounter schema")
    return result


def parse_stats(raw: dict, commands: dict[str, int] | None = None) -> dict[str, Any]:
    """Support the documented single-channel nested dictionary only."""
    if not isinstance(raw, dict):
        raise ValueError("stats must be a dict")
    mem = raw.get("memory_system")
    ctrl = mem.get("controller") if isinstance(mem, dict) else None
    if not isinstance(ctrl, dict):
        raise ValueError("unknown controller stats layout; inspect raw output")
    counts = commands or {}
    out = {key: number(ctrl.get(key), integer=True)
           for key in ("cycles", "num_read_reqs", "num_write_reqs",
                       "row_hits", "row_misses", "row_conflicts")}
    out["avg_read_latency_cycles_reported"] = number(ctrl.get("avg_read_latency"))
    out["ACT_count"] = counts.get("ACT")
    out["PREpb_count"] = counts.get("PREpb")
    out["REFab_count"] = counts.get("REFab")
    out["RD_count"] = counts.get("RD")
    out["WR_count"] = counts.get("WR")
    out.update({
        "completion_certified": False,
        "requests_completed": None,
        "simulated_measurement_time_ns": None,
        "mean_read_latency_ns": None,
        "p95_read_latency_ns": None,
        "bandwidth_bytes_per_second": None,
        "periodic_refresh_commands": None,
        "targeted_victim_refresh_completed_count": None,
        "forced_precharges": None, "tracking_metadata_bits": None,
        "scientific_performance_eligible": False,
        "scope": "request_only_smoke_not_scientific",
        "limitations": [
            "Raw request counters are not independently verified completion counters.",
            "No verified queue drain, measurement duration, or native clock conversion.",
            "Command counters do not establish restoration or command provenance.",
        ],
    })
    return out
