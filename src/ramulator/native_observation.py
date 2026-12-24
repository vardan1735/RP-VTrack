#!/usr/bin/env python3
"""Read-only DDR4 controller observation for RP-VTrack's native diagnostic.

Reads CmdTraceRecorder output from the verified finite ordinary-workload
diagnostic. Uses the pinned simulator's logical command-issue semantics, not
electrical wordline timing, refresh completion, or inferred physical neighbors.
No controller commands are generated; no disturbance or mitigation is claimed.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import hashlib
import io
import json
from pathlib import Path
from zipfile import ZipFile

PIN = "7bead6cb7c4b03e095c6d4769ae3181a8e0bf6da"
PATCH_SHA = "66f84353c57e4f0e5b5f0282b4bcd968b4bef45fc95766b63d5cdcd6869b8340"
HEADER = ["clock", "command", "Channel", "Rank", "BankGroup", "Bank",
          "Row", "Column", "type", "source"]
CASES = ("single_read", "single_write", "sequential_read", "mixed_sequential")
COUNTS = {"single_read": (1, 0), "single_write": (0, 1),
          "sequential_read": (2000, 0), "mixed_sequential": (1333, 667)}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def integer(value, name):
    require(type(value) is int and value >= 0, f"Invalid {name}: {value!r}")
    return value


def sha(data):
    return hashlib.sha256(data).hexdigest()


def observe_commands(data: bytes, end_cycle: int) -> dict:
    """Reconstruct logical open-bank state for one DDR4 channel, open policy.

    PREpb/PREab close logical state at issue, as in this revision's DDR4
    command actions. Auto-precharge is intentionally unsupported here.
    An open row at simulation end is censored, never treated as a PRE.
    """
    integer(end_cycle, "end cycle")
    reader = csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""))
    require(reader.fieldnames == HEADER, "Unexpected native trace header")
    active = {}
    counts = Counter()
    last_cycle = 0
    closed = 0
    closed_cycles = 0
    observed_cycles = 0
    ref_issue = 0
    for record in reader:
        require(None not in record and all(v is not None for v in record.values()),
                "Malformed command record")
        cycle = int(record["clock"])
        require(last_cycle < cycle <= end_cycle, "Non-increasing/out-of-range issue cycle")
        observed_cycles += (cycle - last_cycle) * len(active)
        last_cycle = cycle
        cmd = record["command"]
        fields = tuple(int(record[name]) for name in HEADER[2:8])
        channel, rank, group, bank, row, column = fields
        require(channel == 0 and rank == 0, "Outside reviewed single-channel/rank scope")
        bank_key = fields[:4]
        rank_key = fields[:2]
        if cmd in {"ACT", "PREpb", "RD", "WR"}:
            require(0 <= group < 4 and 0 <= bank < 4, "Invalid DDR4 bank identity")
        if cmd in {"ACT", "RD", "WR"}:
            require(row >= 0, "Missing row identity")
        if cmd == "ACT":
            require(bank_key not in active, "ACT while logical bank open")
            active[bank_key] = (row, cycle)
        elif cmd in {"RD", "WR"}:
            require(column >= 0 and bank_key in active and active[bank_key][0] == row,
                    "Data command without matching logical open row")
        elif cmd in {"PREpb", "PREab"}:
            targets = ([bank_key] if cmd == "PREpb" else
                       [key for key in active if key[:2] == rank_key])
            for key in targets:
                if key in active:
                    _, opened = active.pop(key)
                    closed += 1
                    closed_cycles += cycle - opened
        elif cmd == "REFab":
            require(not any(key[:2] == rank_key for key in active),
                    "Rank refresh issued with logical open bank")
            ref_issue += 1
        else:
            raise ValueError(f"Unsupported command {cmd!r}; not assigning closure semantics")
        counts[cmd] += 1
    require(sum(counts.values()) > 0, "Empty trace")
    observed_cycles += (end_cycle - last_cycle) * len(active)
    censored_cycles = sum(end_cycle - at for _, at in active.values())
    require(counts["ACT"] == closed + len(active), "Activation conservation failed")
    require(observed_cycles == closed_cycles + censored_cycles, "Interval conservation failed")
    return {
        "command_counts": dict(sorted(counts.items())),
        "commands_recorded": sum(counts.values()),
        "logical_activations": counts["ACT"],
        "logical_closures": closed,
        "end_censored_open_intervals": len(active),
        "logical_open_bank_cycles": observed_cycles,
        "closed_interval_bank_cycles": closed_cycles,
        "censored_interval_bank_cycles": censored_cycles,
        "rank_refresh_issues_unknown_row_identity": ref_issue,
        "controller_end_cycle": end_cycle,
        "last_issue_cycle": last_cycle,
        "command_trace_sha256": sha(data),
        "all_state_conservation_checks_passed": True,
    }


def load_diagnostic(read):
    summary = json.loads(read("summary.json"))
    require(summary["upstream_commit"] == PIN and summary["patched_frontend_sha256"] == PATCH_SHA,
            "Unexpected diagnostic provenance")
    require(summary["scope"] == "ordinary_request_callback_drain_only",
            "Unexpected diagnostic scope")
    indexed = {item["case"]: item for item in summary["cases"]}
    require(len(indexed) == len(summary["cases"]) and set(indexed) == set(CASES),
            "Unexpected diagnostic case set")
    output = {}
    for case in CASES:
        receipt = json.loads(read(f"{case}/receipt.json"))
        require(receipt == indexed[case] and receipt["passed"] is True
                and all(value is True for value in receipt["checks"].values()),
                f"Failed or inconsistent receipt: {case}")
        stats = json.loads(read(f"{case}/stats.json"))
        fe, mc = stats["frontend"], stats["memory_system"]["controller"]
        reads, writes = COUNTS[case]
        n = reads + writes
        require(receipt["requests"] == receipt["accepted"] == receipt["completed"] ==
                fe["rpv_accepted"] == fe["rpv_completed"] == n, "Completion count mismatch")
        require(fe["rpv_completed_reads"] == mc["num_read_reqs"] == reads
                and fe["rpv_completed_writes"] == mc["num_write_reqs"] == writes,
                "Request type counts mismatch")
        issued_reads = integer(mc["num_read_reqs_served"], "read service")
        issued_writes = integer(mc["num_write_reqs_served"], "write service")
        require(issued_reads + integer(mc["num_read_reqs_forwarded"], "forwarded reads") == reads
                and issued_writes + integer(mc["num_write_reqs_coalesced"], "coalesced writes") == writes,
                "Controller request conservation mismatch")
        commands = observe_commands(read(f"{case}/commands.csv.ch0"), integer(mc["cycles"], "cycles"))
        require(commands["commands_recorded"] == receipt["commands_recorded"], "Command count mismatch")
        require(commands["command_counts"].get("RD", 0) == issued_reads
                and commands["command_counts"].get("WR", 0) == issued_writes,
                "Data command / controller service mismatch")
        output[case] = {**commands, "accepted_requests": n, "completed_callbacks": n}
    return {
        "upstream_commit": PIN, "patched_frontend_sha256": PATCH_SHA,
        "native_library_sha256_reported": summary["native_library_sha256"],
        "scope": "readonly_logical_controller_observation_ordinary_workloads",
        "cases": output,
        "all_passed": True, "physical_closure_certified": False,
        "refresh_completion_certified": False,
        "scientific_performance_eligible": False, "mitigation_validated": False,
        "limitations": [
            "ACT/PRE intervals represent logical state at command issue, not physical wordline voltage.",
            "The open-row policy trace excludes auto-precharge; unsupported commands are rejected.",
            "Rank refresh issue does not identify restored physical rows or completion.",
            "End-open intervals are censored, not completed.",
            "This is offline replay of an actual native recorder, not online mitigation."
        ]
    }


def analyze(path):
    if path.is_dir():
        return load_diagnostic(lambda name: (path / name).read_bytes())
    with ZipFile(path) as archive:
        candidates = [name for name in archive.namelist()
                      if name == "summary.json" or name.endswith("/summary.json")]
        require(len(candidates) == 1, "Expected one native diagnostic summary")
        prefix = candidates[0][:-len("summary.json")]
        require(len(set(archive.namelist())) == len(archive.namelist()), "Duplicate archive members")
        return load_diagnostic(lambda name: archive.read(prefix + name))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("diagnostic", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = analyze(args.diagnostic)
    encoded = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(encoded)
    print(encoded, end="")


if __name__ == "__main__":
    main()
