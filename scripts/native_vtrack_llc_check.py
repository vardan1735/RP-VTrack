#!/usr/bin/env python3
"""Finite counter-storage integration on prior ordinary Ramulator2 traces.

The new plugin uses finite LLC counters for decisions, with the ideal map as a
runtime audit oracle. It adds no timing cost yet. All workload traces and
controller settings are reused unchanged. No physical safety inference.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import native_row_open_guard_check as guard
import native_ordinary_benchmark as bench

ROOT=Path.cwd().resolve()
WORK=ROOT/"external/ramulator2-rpv-llc"
OUT=ROOT/"results/generated/native_vtrack_llc"
TIMED=guard.timed
PLUGIN="src/ramulator/controller/plugin/impl/vtrack_native_llc.cpp"
HEADER="src/ramulator/controller/plugin/impl/vtrack_llc_native.h"
PROJECT=ROOT/"src/ramulator_integration"
CASES=bench.CASES
POLICIES=("vtrack_timed","rp_vtrack_guard")
require=guard.require
sha=guard.sha
def read(path): return json.loads(path.read_text())
def dump(path,value): path.write_text(json.dumps(value,indent=2,allow_nan=False)+"\n")
def expected_files():
    files=guard.expected_files()
    files[TIMED.CMAKE]=TIMED.patch(files[TIMED.CMAKE],"  plugin/impl/row_open_guard.cpp",
        "  plugin/impl/row_open_guard.cpp\n  plugin/impl/vtrack_native_llc.cpp")
    files[PLUGIN]=(PROJECT/"vtrack_native_llc.cpp").read_bytes()
    files[HEADER]=(PROJECT/"vtrack_llc_native.h").read_bytes()
    return files
def verify():
    require(subprocess.check_output(["git","-C",str(WORK),"rev-parse","HEAD"],text=True).strip()==TIMED.PIN,
            "Wrong native LLC worktree commit")
    files=expected_files()
    for n,b in files.items(): require((WORK/n).read_bytes()==b,"Native LLC patch mismatch: "+n)
    return {n:sha(b) for n,b in files.items()}
def prepare():
    require(not WORK.exists(),"Native LLC worktree already exists; not overwriting")
    files=expected_files()
    subprocess.run(["git","-C",str(TIMED.UPSTREAM),"worktree","add","--detach",str(WORK),TIMED.PIN],check=True)
    for n in TIMED.HASHES:
        require((WORK/n).read_bytes().replace(b"\r\n",b"\n")==TIMED.pinned_source(n).replace(b"\r\n",b"\n"),
                "Unexpected checkout "+n)
    for n in (TIMED.PLUGIN,guard.PLUGIN,PLUGIN,HEADER):
        require(not (WORK/n).exists(),"Unexpected plugin/ header "+n)
    for n,b in files.items(): (WORK/n).write_bytes(b)
    verify()
    print("Prepared isolated native LLC worktree",WORK)
def build():
    verify(); TIMED.python_version()
    subprocess.run(["cmake","-S",str(WORK),"-B",str(WORK/"build"),"-DCMAKE_BUILD_TYPE=Release",
        "-DRAMULATOR_PYTHON_BINDINGS=ON","-DPython_EXECUTABLE="+sys.executable],check=True)
    subprocess.run(["cmake","--build",str(WORK/"build"),"--parallel","2"],check=True)
    verify(); print("Native LLC build complete")

def analyze(stats,old_stats,commands_same):
    """Accounting + equivalence checks independent from plugin C++ audit."""
    mc=stats["memory_system"]["controller"]; old=old_stats["memory_system"]["controller"]
    np=mc["controller_plugin"]; op=old["controller_plugin"]
    n,=[p for p in np if p["impl"]=="RPVTrackTimedLLC"]
    o,=[p for p in op if p["impl"]=="RPVTrackTimed"]
    g,=[p for p in np if p["impl"]=="RPVTrackOpenGuard"]
    og,=[p for p in op if p["impl"]=="RPVTrackOpenGuard"]
    checks={
      "identical_issued_commands":commands_same,
      "identical_frontend":stats["frontend"]==old_stats["frontend"],
      "identical_controller_metrics":{k:v for k,v in mc.items() if k!="controller_plugin"}
            =={k:v for k,v in old.items() if k!="controller_plugin"},
      "identical_timed_vtrack_metrics":all(n[k]==v for k,v in o.items() if k!="impl"),
      "identical_duration_guard":g==og,
      "resolved_DDR4_geometry":n["llc_victim_ids"]==1<<20 and n["llc_sets"]==1<<14
         and n["llc_rows_per_set"]==64 and n["llc_tag_bits"]==6 and n["llc_counter_bits"]==8
         and n["llc_direct_mode"]==1,
      "update_conservation":n["llc_updates"]==n["increments"]==n["llc_hits"]+n["llc_misses"],
      "miss_conservation":n["llc_misses"]==n["llc_cold"]+n["llc_vct_refills"],
      "clear_conservation":n["llc_clears"]==n["nonzero_resets"]<=n["llc_clear_requests"],
      "oracle_audit_conservation":n["llc_audit_checks"]==n["llc_updates"]+n["llc_clear_requests"],
      "logical_rw_conservation":n["llc_logical_rmw"]==n["llc_updates"]+n["llc_clears"]-n["llc_vct_clear_writes"],
      "direct_no_backing_traffic":all(n[k]==0 for k in ("llc_backed","llc_vct_refills","llc_vct_writebacks",
              "llc_vct_clear_writes","llc_vct_transfer_bytes")),
      "population_fits_reserved_capacity":n["llc_resident"]<=n["llc_reserved_ways"]*64,
      "reservation_capacity":0<=n["llc_reserved_ways"]<=n["llc_peak_reserved_ways"]<=8*n["llc_sets"],
      "drained":n["pending_actions"]==g["pending_guard"]==g["pending_recovery"]==0
          and n["requests"]==n["completed"],
    }
    return {"checks":checks,"passed":all(checks.values()),"cycles":mc["cycles"],
            "llc":{k:v for k,v in n.items() if k.startswith("llc_")},
            "timed":{k:v for k,v in n.items() if not k.startswith("llc_")},
            "guard":g,"physical_safety_certified":False,"metadata_timing_added":False,
            "application_llc_simulated":False}

def worker(case,policy):
    import ramulator as ram
    import ramulator._ramulator as native
    require(Path(native.__file__).resolve().is_relative_to(WORK/"python"),"Wrong native module")
    trace=bench.OUT/"traces"/(case+".trace")
    require(trace.read_bytes()==bench.trace_bytes(case),"Prior workload changed")
    prev=bench.OUT/"runs"/case/policy
    require(read(prev/"receipt.json")["passed"] is True,"Unverified previous case")
    old=read(prev/"stats.json")
    dst=OUT/"runs"/case/policy; dst.mkdir(parents=True)
    frontend=ram.frontend.LoadStoreTrace(clock_ratio=1,path=str(trace))
    dram=ram.dram.DDR4(org_preset="DDR4_8Gb_x8",timing_preset="DDR4_2400R",rank=1)
    target=bench.POLICIES[policy][1]
    plugins=[ram.controller_plugin.CmdTraceRecorder(path=str(dst/"commands.csv")),
             {"impl":"RPVTrackTimedLLC","fixture_once":False},
             {"impl":"RPVTrackOpenGuard","target_cycles":target}]
    ctrl=ram.controller.GenericDDR(dram=dram,scheduler=ram.scheduler.FRFCFS(),
        refresh_manager=ram.refresh_manager.AllBank(),row_policy=ram.row_policy.Open(),
        addr_mapper=ram.addr_mapper.RoBaRaCoCh(),controller_plugins=plugins)
    mem=ram.memory_system.GenericDRAM(clock_ratio=1,controllers=[ctrl],
        channel_mapper=ram.channel_mapper.CacheLineInterleave())
    sim=ram.Simulation(frontend,mem); sim.run(); stats=sim.stats; sim.finalize()
    dump(dst/"stats.json",stats)
    commands=(dst/"commands.csv.ch0").read_bytes()
    result=analyze(stats,old,commands==(prev/"commands.csv.ch0").read_bytes())
    result.update({"case":case,"policy":policy,"trace_sha256":sha(trace.read_bytes()),
        "command_sha256":sha(commands)})
    dump(dst/"receipt.json",result)
    require(result["passed"],f"Native LLC validation failed: {result['checks']}")

def run():
    TIMED.python_version(); sources=verify()
    previous=read(bench.OUT/"summary.json")
    require(previous["all_passed"] and len(previous["results"])==18
        and previous["manifest"]["patched_sources_sha256"]==guard.verify(),
        "Previous benchmark invalid or source changes")
    previous_library=guard.WORK/"libramulator.so"
    require(previous["manifest"]["native_library_sha256"]==sha(previous_library.read_bytes()),
        "Previous build differs from verified benchmark")
    require(not OUT.exists(),"Output exists; preserve/rename before rerun")
    library=WORK/"libramulator.so"
    require(library.is_file(),"Build native LLC simulator first")
    OUT.mkdir(parents=True); (OUT/"logs").mkdir()
    # Independent C++ test of finite direct/MM storage and overflow checking.
    executable=OUT/"llc_native_test"
    with (OUT/"native_store_test.log").open("w") as log:
        subprocess.run(["g++","-std=c++20","-Wall","-Wextra","-Werror","-I",str(PROJECT),
            str(ROOT/"tests/vtrack_llc_native_test.cpp"),"-o",str(executable)],
            check=True,stdout=log,stderr=subprocess.STDOUT)
        subprocess.run([str(executable)],check=True,stdout=log,stderr=subprocess.STDOUT)
    executable.unlink()
    env={**os.environ,"PYTHONPATH":str(WORK/"python")}
    results=[]
    for case in CASES:
        for policy in POLICIES:
            log=OUT/"logs"/f"{case}_{policy}.log"
            with log.open("w") as f:
                proc=subprocess.run([sys.executable,str(Path(__file__).resolve()),"worker",case,policy],
                    env=env,stdout=f,stderr=subprocess.STDOUT,timeout=180)
            require(proc.returncode==0,f"Inspect {log}")
            results.append(read(OUT/"runs"/case/policy/"receipt.json"))
            dump(OUT/"partial_results.json",results)
            print(f"{case} / {policy}: PASS",flush=True)
    dump(OUT/"summary.json",{"pin":TIMED.PIN,"scope":"native_finite_counter_store_equivalence_only",
      "native_library_sha256":sha(library.read_bytes()),"patched_sources_sha256":sources,
      "prior_benchmark_sha256":sha((bench.OUT/"summary.json").read_bytes()),
      "test_source_sha256":sha((ROOT/"tests/vtrack_llc_native_test.cpp").read_bytes()),
      "script_sha256":sha(Path(__file__).read_bytes()),
      "native_store_test_passed":True,"all_passed":True,"results":results,
      "metadata_timing_added":False,"application_llc_simulated":False,"physical_safety_certified":False})
    print("Native LLC diagnostics passed:",OUT)
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("prepare","build","run","worker"))
    p.add_argument("case",nargs="?",choices=CASES); p.add_argument("policy",nargs="?",choices=POLICIES)
    a=p.parse_args()
    if a.action=="worker":
        require(a.case and a.policy,"Worker requires case and policy"); worker(a.case,a.policy)
    else: {"prepare":prepare,"build":build,"run":run}[a.action]()
if __name__=="__main__": main()
