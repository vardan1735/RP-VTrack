#!/usr/bin/env python3
"""Prepare, build, exercise the timed VTrack proxy on ordinary workloads.

The original and shadow Ramulator2 worktrees remain untouched. The additional
drain predicate waits for this plugin's pending actions, not all physical
DRAM refresh or write recovery. Explicit fixture requests are not RH evidence.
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

ROOT = Path.cwd().resolve()
UPSTREAM = ROOT / "external/ramulator2"
WORK = ROOT / "external/ramulator2-rpv-timed"
BASE = ROOT / "results/generated/native_drain_check"
OUT = ROOT / "results/generated/native_vtrack_timed"
PIN = "7bead6cb7c4b03e095c6d4769ae3181a8e0bf6da"
PLUGIN = "src/ramulator/controller/plugin/impl/vtrack_native_timed.cpp"
PROJECT = ROOT / "src/ramulator_integration/vtrack_native_timed.cpp"
CMAKE = "src/ramulator/controller/CMakeLists.txt"
FRONTEND = "src/ramulator/frontend/impl/memory_trace/loadstore_trace.cpp"
HASHES = {
    "src/ramulator/controller/plugin/i_controller_plugin.h": "af66114e7e962615b93cbaa47fdb6bec2a91812486f053ecf03ea07251841847",
    "src/ramulator/controller/i_controller.h": "73708188ade74f78a2f4070f6cc021ef0011ff76a130422f9085deb03fa946c3",
    "src/ramulator/controller/controller_base.h": "02487131cc78d18ab35732ca4496f6a3d502a8ca817e694b6619be3130846537",
    "src/ramulator/memory_system/i_memory_system.h": "76c099f2730df09b34d9952f2ff4c34318194d50beabd3b167aa27972b07537f",
    "src/ramulator/memory_system/impl/generic_dram_system.cpp": "666f1b015e928dece628377c0f95fdd6f48ff3b57a4a989ece61dff9b4bdf368",
    CMAKE: "b68c5898d025480658515cab1650981f531537b95c15a3e409491c5a8e54d31e",
    FRONTEND: "c12ea11ea8de7dd2b9c627185c934196d49047b970d2b6557c6e0a586074afa3",
}
CASES = {
    "mixed_policy": ("mixed_sequential", False),
    "single_read_fixture": ("single_read", True),
    "single_write_fixture": ("single_write", True),
    "mixed_fixture": ("mixed_sequential", True),
}


def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def patch(data, old, new):
    eol = "\r\n" if b"\r\n" in data else "\n"
    src = data.decode().replace("\r\n", "\n")
    require(src.count(old)==1, "Nonunique patch anchor: "+old[:55])
    return src.replace(old,new,1).replace("\n",eol).encode()


def patched_files(source, plugin):
    from native_drain_check import patched_source
    raw = {name:source(name) for name in HASHES}
    for name, expected in HASHES.items():
        require(sha(raw[name])==expected, "Unexpected pinned source: "+name)
    output = dict(raw)
    f = "src/ramulator/controller/plugin/i_controller_plugin.h"
    output[f] = patch(raw[f], "  virtual void pre_schedule() {",
                      "  // RP-VTrack native maintenance drain predicate.\n  virtual bool rpvt_pending() const { return false; }\n  virtual void pre_schedule() {")
    f = "src/ramulator/controller/i_controller.h"
    output[f] = patch(raw[f], "  virtual bool send(Request& req) = 0;",
                      "  virtual bool rpvt_pending() const { return false; }\n  virtual bool send(Request& req) = 0;")
    f = "src/ramulator/controller/controller_base.h"
    output[f] = patch(raw[f], "  bool send(Request& req) override;",
                      """  bool rpvt_pending() const override {
    for (const auto* plug : m_plugins) if (plug->rpvt_pending()) return true;
    return false;
  }
  bool send(Request& req) override;""")
    f = "src/ramulator/memory_system/i_memory_system.h"
    output[f] = patch(raw[f], "  virtual bool send(Request& req) = 0;",
                      "  virtual bool rpvt_pending() const { return false; }\n  virtual bool send(Request& req) = 0;")
    f = "src/ramulator/memory_system/impl/generic_dram_system.cpp"
    output[f] = patch(raw[f], "  bool send(Request& req) override {",
                      """  bool rpvt_pending() const override {
    for (const auto* controller : m_controllers) if (controller->rpvt_pending()) return true;
    return false;
  }
  bool send(Request& req) override {""")
    output[FRONTEND] = patch(patched_source(raw[FRONTEND]),
                             "    return m_trace_count == m_trace_length && m_completed == m_trace_length;",
                             "    return m_trace_count == m_trace_length && m_completed == m_trace_length\n        && !m_memory_system->rpvt_pending();")
    output[CMAKE] = patch(raw[CMAKE], "  plugin/impl/cmd_trace_recorder.cpp",
                          "  plugin/impl/cmd_trace_recorder.cpp\n  plugin/impl/vtrack_native_timed.cpp")
    output[PLUGIN]=plugin
    return output


def pinned_source(name):
    return subprocess.check_output(["git","-C",str(UPSTREAM),"show",f"{PIN}:{name}"])


def expected_files():
    require(subprocess.check_output(["git","-C",str(UPSTREAM),"rev-parse","HEAD"],
                                    text=True).strip()==PIN, "Wrong upstream commit")
    return patched_files(pinned_source,PROJECT.read_bytes())


def prepare():
    require(not WORK.exists(), "Timed worktree already exists; not overwriting")
    files=expected_files()
    subprocess.run(["git","-C",str(UPSTREAM),"worktree","add","--detach",str(WORK),PIN],check=True)
    for name in HASHES:
        require((WORK/name).read_bytes().replace(b"\r\n",b"\n")
                == pinned_source(name).replace(b"\r\n",b"\n"),
                "Unexpected checkout content: "+name)
    for name,data in files.items():
        require(name!=PLUGIN or not (WORK/name).exists(),"Unexpected plugin file")
        (WORK/name).write_bytes(data)
    verify()
    print("Prepared isolated timed worktree:",WORK)


def verify():
    require(subprocess.check_output(["git","-C",str(WORK),"rev-parse","HEAD"],
                                    text=True).strip()==PIN, "Wrong timed worktree commit")
    expected=expected_files()
    for name,data in expected.items():
        require((WORK/name).read_bytes()==data, "Timed patch mismatch: "+name)
    return {name:sha(data) for name,data in expected.items()}


def python_version():
    require(sys.version_info[:2] in ((3,11),(3,12)), "Use Python 3.11 or 3.12")


def build():
    verify()
    python_version()
    subprocess.run(["cmake","-S",str(WORK),"-B",str(WORK/"build"),
                    "-DCMAKE_BUILD_TYPE=Release","-DRAMULATOR_PYTHON_BINDINGS=ON",
                    "-DPython_EXECUTABLE="+sys.executable],check=True)
    subprocess.run(["cmake","--build",str(WORK/"build"),"--parallel","2"],check=True)
    verify()
    print("Timed simulator build complete.")


def worker(case):
    import ramulator as ram
    import ramulator._ramulator as extension
    require(Path(extension.__file__).resolve().is_relative_to(WORK/"python"),
            "Wrong native module")
    baseline_name,fixture=CASES[case]
    base=BASE/baseline_name
    prior=json.loads((base/"stats.json").read_text())
    receipt=json.loads((base/"receipt.json").read_text())
    require(receipt["passed"] is True,"Unverified baseline case")
    out=OUT/case; out.mkdir()
    trace=out/"requests.trace"; trace.write_bytes((base/"requests.trace").read_bytes())
    frontend=ram.frontend.LoadStoreTrace(clock_ratio=1,path=str(trace))
    dram=ram.dram.DDR4(org_preset="DDR4_8Gb_x8",timing_preset="DDR4_2400R",rank=1)
    recorder=ram.controller_plugin.CmdTraceRecorder(path=str(out/"commands.csv"))
    plugin={"impl":"RPVTrackTimed","fixture_once":fixture}
    ctrl=ram.controller.GenericDDR(dram=dram,scheduler=ram.scheduler.FRFCFS(),
        refresh_manager=ram.refresh_manager.AllBank(),row_policy=ram.row_policy.Open(),
        addr_mapper=ram.addr_mapper.RoBaRaCoCh(),controller_plugins=[recorder,plugin])
    mem=ram.memory_system.GenericDRAM(clock_ratio=1,controllers=[ctrl],
        channel_mapper=ram.channel_mapper.CacheLineInterleave())
    sim=ram.Simulation(frontend,mem); sim.run(); stats=sim.stats; sim.finalize()
    (out/"stats.json").write_text(json.dumps(stats,indent=2,allow_nan=False)+"\n")
    mc=stats["memory_system"]["controller"]; fe=stats["frontend"]
    p,=[x for x in mc["controller_plugin"] if x["impl"]=="RPVTrackTimed"]
    commands=out/"commands.csv.ch0"
    with commands.open(newline="") as file:
        reader=csv.DictReader(file)
        require(reader.fieldnames==["clock","command","Channel","Rank","BankGroup","Bank","Row","Column","type","source"],"Unexpected command schema")
        rows=list(reader)
    internal=[r for r in rows if r["source"]=="-2"]
    end=mc["cycles"]; old_cycles=prior["memory_system"]["controller"]["cycles"]
    checks={
        "ordinary_callbacks_complete": fe["rpv_accepted"]==fe["rpv_completed"]==receipt["requests"],
        "same_read_write_callback_counts": fe["rpv_completed_reads"]==prior["frontend"]["rpv_completed_reads"]
            and fe["rpv_completed_writes"]==prior["frontend"]["rpv_completed_writes"],
        "command_order": all(int(a["clock"])<int(b["clock"]) for a,b in zip(rows,rows[1:]))
            and all(0<int(x["clock"])<=end for x in rows),
        "policy_maintenance_drained": p["requests"]==p["completed"]==p["actions_dispatched"]
            and p["pending_actions"]==0,
        "maintenance_commands_conserved": p["submitted_maintenance_commands"]==p["issued_maintenance_commands"]
            ==len(internal)==3*p["completed"],
        "native_ACT_accounting": sum(r["command"]=="ACT" for r in rows)
            ==p["workload_acts"]+p["maintenance_acts"],
        "fixture_injection_count": p["fixture_requests"]==int(fixture),
        "no_unexpected_threshold_crossing": p["threshold_crossings"]==0,
    }
    if fixture:
        checks["one_completed_fixture"]=p["completed"]==1 and p["maintenance_acts"]==1
        if len(internal)==3:
            fields=("Channel","Rank","BankGroup","Bank","Row")
            same=all(tuple(r[k] for k in fields)==tuple(internal[0][k] for k in fields) for r in internal)
            times=[int(r["clock"]) for r in internal]
            checks["compound_command_identity"]=same and all(r["type"]=="-1" for r in internal)
            checks["compound_sequence"]= [r["command"] for r in internal]==["PREpb","ACT","PREpb"]
            checks["timing_and_drain"]=times[1]-times[0]>=p["nRP"] and times[2]-times[1]>=p["nRAS"] and end-times[2]>=p["nRP"]
        else:
            checks["compound_sequence"]=False
    else:
        checks["no_extra_maintenance"]=not internal and p["completed"]==0
        checks["unchanged_command_stream"]=commands.read_bytes()==(base/"commands.csv.ch0").read_bytes()
        checks["unchanged_cycles"]=end==old_cycles
    result={"case":case,"baseline":baseline_name,"fixture":fixture,"checks":checks,
        "passed":all(checks.values()),"baseline_cycles":old_cycles,"timed_cycles":end,
        "cycle_difference":end-old_cycles,"metrics":p,
        "physical_restoration_certified":False,"scientific_performance_eligible":False}
    (out/"receipt.json").write_text(json.dumps(result,indent=2)+"\n")
    require(result["passed"],f"Timed proxy check failed: {checks}")


def run():
    python_version()
    hashes=verify()
    require((WORK/"libramulator.so").is_file(),"Build first")
    require(not OUT.exists(),"Output already exists; preserve/rename before rerun")
    OUT.mkdir(parents=True)
    environment={**os.environ,"PYTHONPATH":str(WORK/"python")}
    results=[]
    for case in CASES:
        with (OUT/(case+".log")).open("w") as log:
            proc=subprocess.run([sys.executable,str(Path(__file__).resolve()),"worker",case],
                stdout=log,stderr=subprocess.STDOUT,env=environment,timeout=180)
        require(proc.returncode==0,f"Check {OUT/(case+'.log')}")
        receipt=json.loads((OUT/case/"receipt.json").read_text())
        results.append(receipt)
        print(case+": PASS",flush=True)
    summary={"pin":PIN,"patched_sources_sha256":hashes,
        "native_library_sha256":sha((WORK/"libramulator.so").read_bytes()),
        "scope":"timed_DDR4_maintenance_proxy_ordinary_workloads",
        "cases":results,"physical_restoration_certified":False,
        "scientific_performance_eligible":False}
    (OUT/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")
    print("All timed proxy checks passed:",OUT)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("prepare","build","run","worker"))
    p.add_argument("case",nargs="?",choices=list(CASES))
    a=p.parse_args()
    if a.action=="worker":
        require(a.case is not None,"Missing case")
        worker(a.case)
    else: {"prepare":prepare,"build":build,"run":run}[a.action]()


if __name__=="__main__": main()
