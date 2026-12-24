#!/usr/bin/env python3
"""Isolated Ramulator2 finite ordinary-workload completion diagnostic.

Run from RP-VTrack root. prepare creates a separate patched worktree; build and
run require Python 3.11/3.12. No policy insertion, timing-model changes,
hardware interaction, or validated mitigation/performance claims.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

PIN = "7bead6cb7c4b03e095c6d4769ae3181a8e0bf6da"
SOURCE = Path("src/ramulator/frontend/impl/memory_trace/loadstore_trace.cpp")
ORIGINAL_SHA = "c12ea11ea8de7dd2b9c627185c934196d49047b970d2b6557c6e0a586074afa3"
ROOT = Path.cwd().resolve()
UPSTREAM = ROOT / "external/ramulator2"
WORK = ROOT / "external/ramulator2-rpv-drain"
OUT = ROOT / "results/generated/native_drain_check"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args]).strip()


def original_source():
    require(git(UPSTREAM, "rev-parse", "HEAD").decode() == PIN,
            "Original checkout is not at the reviewed commit")
    raw = subprocess.check_output(["git", "-C", str(UPSTREAM), "show", f"{PIN}:{SOURCE.as_posix()}"])
    require(sha(raw) == ORIGINAL_SHA, "Unexpected original frontend bytes")
    return raw


def patched_source(raw):
    # Preserve the exact original line-ending style. Every replacement is exact.
    require(sha(raw) == ORIGINAL_SHA, "Unexpected original frontend bytes")
    eol = "\r\n" if b"\r\n" in raw else "\n"
    src = raw.decode().replace("\r\n", "\n")

    def replace(old, new):
        nonlocal src
        require(src.count(old) == 1, "Patch anchor not unique: " + old[:55])
        src = src.replace(old, new, 1)

    replace("#include <iostream>", "#include <iostream>\n#include <stdexcept>\n#include <vector>")
    replace("  size_t m_trace_count = 0;",
            """  size_t m_trace_count = 0;
  size_t m_completed = 0;
  size_t m_completed_reads = 0;
  size_t m_completed_writes = 0;
  std::vector<bool> m_done;""")
    replace("    init_trace(m_trace_path);",
            """    init_trace(m_trace_path);
    if (m_trace_length == 0) {
      throw std::runtime_error("Empty finite trace");
    }
    m_done.assign(m_trace_length, false);
    m_stats.add("rpv_accepted", m_trace_count);
    m_stats.add("rpv_completed", m_completed);
    m_stats.add("rpv_completed_reads", m_completed_reads);
    m_stats.add("rpv_completed_writes", m_completed_writes);""")
    replace("""    const Trace& t = m_trace[m_curr_trace_idx];
    Request req(t.addr, t.is_write ? Request::Type::Write : Request::Type::Read);
    req.size_bytes = m_memory_system->get_tx_bytes();
    bool request_sent = m_memory_system->send(req);
    if (request_sent) {
      m_curr_trace_idx = (m_curr_trace_idx + 1) % m_trace_length;
      m_trace_count++;
    }""",
            """    // Stop submitting at EOF. Memory ticks continue until callbacks drain.
    if (m_trace_count == m_trace_length) return;
    const size_t token = m_curr_trace_idx;
    const Trace& t = m_trace[token];
    const bool write = t.is_write;
    Request req(t.addr, write ? Request::Type::Write : Request::Type::Read);
    req.size_bytes = m_memory_system->get_tx_bytes();
    req.callback = [this, token, write](Request&) {
      // Coalesced writes may complete synchronously inside send().
      if (m_done.at(token)) throw std::runtime_error("Duplicate completion callback");
      m_done[token] = true;
      ++m_completed;
      if (write) ++m_completed_writes;
      else ++m_completed_reads;
    };
    if (m_memory_system->send(req)) {
      ++m_curr_trace_idx;
      ++m_trace_count;
    } else if (m_done.at(token)) {
      throw std::runtime_error("Rejected request unexpectedly completed");
    }""")
    replace("  // The trace replays cyclically.",
            "  // Each finite trace entry is submitted exactly once.")
    replace("    return m_trace_count >= m_trace_length;",
            "    return m_trace_count == m_trace_length && m_completed == m_trace_length;")
    return src.replace("\n", eol).encode()


def verify_tree():
    expected = patched_source(original_source())
    require(git(WORK, "rev-parse", "HEAD").decode() == PIN, "Unexpected worktree commit")
    require((WORK / SOURCE).read_bytes() == expected, "Patched frontend differs")
    return sha(expected)


def prepare():
    expected = patched_source(original_source())
    require(not WORK.exists(), f"Worktree already exists: {WORK}; no overwrite")
    subprocess.run(["git", "-C", str(UPSTREAM), "worktree", "add", "--detach",
                    str(WORK), PIN], check=True)
    # Verify checkout bytes before writing, accepting only EOL normalization.
    src = WORK / SOURCE
    require(src.read_bytes().replace(b"\r\n", b"\n") ==
            original_source().replace(b"\r\n", b"\n"), "Unexpected checkout source")
    src.write_bytes(expected)
    print("Prepared isolated worktree:", WORK)
    print("Patched frontend SHA256:", verify_tree())
    print("Original source unchanged by this operation.")


def check_python():
    require(sys.version_info[:2] in {(3, 11), (3, 12)},
            "Run build/run with Python 3.11 or 3.12.")


def build():
    verify_tree()
    check_python()
    subprocess.run(["cmake", "-S", str(WORK), "-B", str(WORK / "build"),
                    "-DCMAKE_BUILD_TYPE=Release", "-DRAMULATOR_PYTHON_BINDINGS=ON",
                    "-DPython_EXECUTABLE=" + sys.executable], check=True)
    subprocess.run(["cmake", "--build", str(WORK / "build"), "--parallel", "2"], check=True)
    verify_tree()
    print("Build finished. Run this script with the run subcommand.")


def ordinary_cases():
    return {
        "single_read": [("LD", 0)],
        "single_write": [("ST", 0)],
        "sequential_read": [("LD", i * 64) for i in range(2000)],
        "mixed_sequential": [("ST" if i % 3 == 0 else "LD", i * 64)
                             for i in range(2000)],
    }


def worker(case):
    import ramulator as ram
    import ramulator._ramulator as native
    require(Path(native.__file__).resolve().is_relative_to(WORK / "python"),
            "Wrong native Python module imported")
    rows = ordinary_cases()[case]
    directory = OUT / case
    directory.mkdir()
    trace = directory / "requests.trace"
    trace.write_text("".join(f"{op} 0x{addr:x}\n" for op, addr in rows), encoding="ascii")
    frontend = ram.frontend.LoadStoreTrace(clock_ratio=1, path=str(trace))
    dram = ram.dram.DDR4(org_preset="DDR4_8Gb_x8", timing_preset="DDR4_2400R", rank=1)
    recorder = ram.controller_plugin.CmdTraceRecorder(path=str(directory / "commands.csv"))
    ctrl = ram.controller.GenericDDR(
        dram=dram, scheduler=ram.scheduler.FRFCFS(),
        refresh_manager=ram.refresh_manager.AllBank(), row_policy=ram.row_policy.Open(),
        addr_mapper=ram.addr_mapper.RoBaRaCoCh(), controller_plugins=[recorder])
    mem = ram.memory_system.GenericDRAM(
        clock_ratio=1, controllers=[ctrl],
        channel_mapper=ram.channel_mapper.CacheLineInterleave())
    sim = ram.Simulation(frontend, mem)
    sim.run()
    raw = sim.stats
    sim.finalize()
    (directory / "stats.json").write_text(json.dumps(raw, indent=2, allow_nan=False) + "\n")
    fe, mc = raw["frontend"], raw["memory_system"]["controller"]
    reads = sum(op == "LD" for op, _ in rows)
    writes = len(rows) - reads
    completed = fe["rpv_completed"]
    checks = {
        "all_accepted": fe["rpv_accepted"] == len(rows),
        "all_callbacks": completed == len(rows),
        "read_callbacks": fe["rpv_completed_reads"] == reads,
        "write_callbacks": fe["rpv_completed_writes"] == writes,
        "accepted_reads_conservation": mc["num_read_reqs"] == reads,
        "accepted_writes_conservation": mc["num_write_reqs"] == writes,
        "issued_or_forwarded_reads": mc["num_read_reqs_served"] + mc["num_read_reqs_forwarded"] == reads,
        "issued_or_coalesced_writes": mc["num_write_reqs_served"] + mc["num_write_reqs_coalesced"] == writes,
    }
    command_path = directory / "commands.csv.ch0"
    previous = -1
    command_count = 0
    with command_path.open(newline="") as file:
        reader = csv.DictReader(file)
        require(reader.fieldnames == ["clock", "command", "Channel", "Rank", "BankGroup",
                                     "Bank", "Row", "Column", "type", "source"],
                f"Unexpected trace schema: {reader.fieldnames}")
        for row in reader:
            clk = int(row["clock"])
            require(clk >= previous, "Command cycles out of order")
            previous = clk
            command_count += 1
    checks["native_command_trace_present"] = command_count > 0
    receipt = {
        "case": case, "requests": len(rows), "accepted": fe["rpv_accepted"],
        "completed": completed, "read_callbacks": fe["rpv_completed_reads"],
        "write_callbacks": fe["rpv_completed_writes"],
        "commands_recorded": command_count, "checks": checks,
        "passed": all(checks.values()), "scientific_performance_eligible": False,
        "note": "Writes complete at upstream controller callback, not physical write recovery; maintenance drain not certified."
    }
    (directory / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    require(receipt["passed"], f"Completion check failed: {checks}")


def run():
    digest = verify_tree()
    check_python()
    require((WORK / "libramulator.so").is_file(), "Build the worktree first")
    require(not OUT.exists(), "Output already exists: preserve or rename it before rerunning")
    OUT.mkdir(parents=True)
    env = {**os.environ, "PYTHONPATH": str(WORK / "python")}
    receipts = []
    for case in ordinary_cases():
        with (OUT / f"{case}.log").open("w") as log:
            try:
                result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "worker", case],
                                        env=env, stdout=log, stderr=subprocess.STDOUT, timeout=120)
                require(result.returncode == 0, f"{case} failed; inspect {log.name}")
                receipts.append(json.loads((OUT / case / "receipt.json").read_text()))
                print(case, "PASS", flush=True)
            except Exception:
                print(f"Stopped; inspect {OUT}", file=sys.stderr)
                raise
    summary = {"upstream_commit": PIN, "patched_frontend_sha256": digest,
               "native_library_sha256": sha((WORK / "libramulator.so").read_bytes()),
               "python": sys.version, "scope": "ordinary_request_callback_drain_only",
               "scientific_performance_eligible": False, "cases": receipts}
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print("All four completion checks passed. Results:", OUT)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["prepare", "build", "run", "worker"])
    p.add_argument("case", nargs="?", choices=list(ordinary_cases()))
    args = p.parse_args()
    if args.action == "worker":
        require(args.case is not None, "Missing worker case")
        worker(args.case)
    else:
        {"prepare": prepare, "build": build, "run": run}[args.action]()


if __name__ == "__main__":
    main()
