#!/usr/bin/env python3
"""Assumed metadata-service backpressure on the validated native LLC path.

Zero cost control must preserve prior command stream. Nonzero profile is an
illustrative service budget, not paper timing or actual processor LLC latency.
No direct VCT DRAM transactions are modeled here.
"""
from __future__ import annotations
import argparse,copy,hashlib,json,os,subprocess,sys
from pathlib import Path
import native_vtrack_llc_check as llc

ROOT=Path.cwd().resolve()
WORK=ROOT/"external/ramulator2-rpv-llc-service"
OUT=ROOT/"results/generated/native_llc_service"
PROJECT=ROOT/"src/ramulator_integration"
TIMED=llc.TIMED; guard=llc.guard; bench=llc.bench
CASES=llc.CASES; POLICIES=llc.POLICIES; PROFILES={"zero":0,"assumed":1}
PLUGIN="src/ramulator/controller/plugin/impl/vtrack_llc_service.cpp"
HEADER="src/ramulator/controller/plugin/impl/llc_metadata_timing.h"
IFACE="src/ramulator/controller/plugin/i_controller_plugin.h"
CTRL="src/ramulator/controller/impl/generic_ddr_controller.cpp"
CTRL_HASH="d0e93c8e4c9dd84c5e3b710258ff0c1253113435d9efae1b8b2090efe5151205"
require=llc.require; sha=llc.sha; read=llc.read; dump=llc.dump

def append_patch(files,ctrl,plugin,header):
    require(sha(ctrl)==CTRL_HASH,"Unexpected pinned GenericDDR source")
    files[CTRL]=TIMED.patch(ctrl,
        "  if (!cand.valid) {\n    cand = pick_rw_if();\n  }",
        """  if (!cand.valid) {
    // Optional metadata service backpressure affects only ordinary NEW work.
    // Active requests, refresh and priority maintenance keep original service.
    bool allow_new_rw = true;
    for (auto* p : m_plugins) {
      if (!p->rpvt_allow_new_rw()) allow_new_rw = false;
    }
    if (allow_new_rw) cand = pick_rw_if();
  }""")
    files[IFACE]=TIMED.patch(files[IFACE],"  virtual bool rpvt_pending() const { return false; }",
        "  virtual bool rpvt_pending() const { return false; }\n  virtual bool rpvt_allow_new_rw() { return true; }")
    files[TIMED.CMAKE]=TIMED.patch(files[TIMED.CMAKE],"  plugin/impl/vtrack_native_llc.cpp",
        "  plugin/impl/vtrack_native_llc.cpp\n  plugin/impl/vtrack_llc_service.cpp")
    files[PLUGIN]=plugin; files[HEADER]=header
    return files
def expected_files():
    return append_patch(llc.expected_files(),TIMED.pinned_source(CTRL),
        (PROJECT/"vtrack_llc_service.cpp").read_bytes(),(PROJECT/"llc_metadata_timing.h").read_bytes())
def verify():
    require(subprocess.check_output(["git","-C",str(WORK),"rev-parse","HEAD"],text=True).strip()==TIMED.PIN,
            "Wrong LLC service worktree commit")
    files=expected_files()
    for n,b in files.items(): require((WORK/n).read_bytes()==b,"Service patch mismatch: "+n)
    return {n:sha(b) for n,b in files.items()}
def prepare():
    require(not WORK.exists(),"Native service worktree already exists; not overwriting")
    files=expected_files()
    subprocess.run(["git","-C",str(TIMED.UPSTREAM),"worktree","add","--detach",str(WORK),TIMED.PIN],check=True)
    for n in (*TIMED.HASHES,CTRL):
        require((WORK/n).read_bytes().replace(b"\r\n",b"\n")==TIMED.pinned_source(n).replace(b"\r\n",b"\n"),
                "Unexpected pinned checkout: "+n)
    for n in (TIMED.PLUGIN,guard.PLUGIN,llc.PLUGIN,llc.HEADER,PLUGIN,HEADER):
        require(not (WORK/n).exists(),"Unexpected plugin/header "+n)
    for n,b in files.items(): (WORK/n).write_bytes(b)
    verify(); print("Prepared isolated LLC service worktree",WORK)
def build():
    verify(); TIMED.python_version()
    subprocess.run(["cmake","-S",str(WORK),"-B",str(WORK/"build"),"-DCMAKE_BUILD_TYPE=Release",
        "-DRAMULATOR_PYTHON_BINDINGS=ON","-DPython_EXECUTABLE="+sys.executable],check=True)
    subprocess.run(["cmake","--build",str(WORK/"build"),"--parallel","2"],check=True)
    verify(); print("Native LLC service build complete")

def plugin(stats):
    p,=[p for p in stats["memory_system"]["controller"]["controller_plugin"] if p["impl"]=="RPVTrackLLCService"]
    return p

def equivalent_view(stats,name):
    # Do not alter native stats on disk. Normalize plugin identifier solely
    # to reuse the independently validated previous comparison functions.
    d=copy.deepcopy(stats); p=plugin(d)
    for k in list(p):
        if k.startswith("service_"): p.pop(k)
    p["impl"]=name
    return d

def analyze(case,policy,profile,stats,rows,old,commands_same):
    p=plugin(stats); mc=stats["memory_system"]["controller"]
    base=bench.analyze(case,policy,equivalent_view(stats,"RPVTrackTimed"),rows)
    require(base["passed"],f"Benchmark checks failed: {base['checks']}")
    expected_costs=(0,0,0,0) if profile=="zero" else (1,2,1,2)
    lookups=p["llc_updates"]+p["llc_clear_requests"]
    reservations=p["llc_transitions_01"]+p["llc_transitions_12"]+6*p["llc_transitions_28"]
    units=(lookups,p["llc_logical_rmw"],p["llc_remapped_entries"],reservations)
    total=sum(a*b for a,b in zip(units,expected_costs))
    checks={
        "cost_profile":p["service_profile"]==PROFILES[profile]
          and tuple(p[k] for k in ("service_lookup_cost","service_rmw_cost","service_remap_cost","service_reserve_cost"))==expected_costs,
        "service_work_units":tuple(p[k] for k in ("service_lookups","service_rmws","service_remapped","service_reserved_additions"))==units,
        "service_cycle_accounting":p["service_cycles"]==total,
        "service_drained":p["service_remaining"]==0 and p["service_finish_cycle"]<=mc["cycles"],
        "service_bounds":0<=p["service_max_backlog"]<=total
          and 0<=p["service_blocked_rw_checks"]<=mc["cycles"],
        "counter_audit":p["llc_audit_checks"]==p["llc_updates"]+p["llc_clear_requests"]
           and p["llc_updates"]==p["increments"]==p["llc_hits"]+p["llc_misses"]
           and p["llc_misses"]==p["llc_cold"] and p["llc_clears"]==p["nonzero_resets"],
        "direct_only":p["llc_direct_mode"]==1 and p["llc_vct_transfer_bytes"]==0 and p["llc_backed"]==0,
    }
    if profile=="zero":
        checks["zero_delay_exact_equivalence"]=commands_same and equivalent_view(stats,"RPVTrackTimedLLC")==old
        checks["zero_delay_no_work"]=total==p["service_blocked_rw_checks"]==p["service_charge_events"]==0
    else:
        checks["positive_budget_when_operations_exist"]=not any(units) or (total>0 and p["service_charge_events"]>0)
    return {"case":case,"policy":policy,"profile":profile,"checks":checks,
        "benchmark_checks":base["checks"],"passed":all(checks.values()) and base["passed"],
        "metrics":base["metrics"],"trace_sha256":base["trace_sha256"],
        "llc":{k:v for k,v in p.items() if k.startswith("llc_")},
        "service":{k:v for k,v in p.items() if k.startswith("service_")},
        "physical_safety_certified":False,"true_application_cache_simulated":False,
        "measured_llc_latency":False}

def worker(case,policy,profile):
    import ramulator as ram
    import ramulator._ramulator as native
    require(Path(native.__file__).resolve().is_relative_to(WORK/"python"),"Wrong native module")
    trace=bench.OUT/"traces"/(case+".trace")
    require(trace.read_bytes()==bench.trace_bytes(case),"Prior workload changed")
    prev=llc.OUT/"runs"/case/policy
    require(read(prev/"receipt.json")["passed"] is True,"Unverified prior native LLC case")
    old=read(prev/"stats.json")
    dst=OUT/"runs"/case/policy/profile; dst.mkdir(parents=True)
    f=ram.frontend.LoadStoreTrace(clock_ratio=1,path=str(trace))
    dram=ram.dram.DDR4(org_preset="DDR4_8Gb_x8",timing_preset="DDR4_2400R",rank=1)
    plugins=[ram.controller_plugin.CmdTraceRecorder(path=str(dst/"commands.csv")),
        {"impl":"RPVTrackLLCService","fixture_once":False,"service_profile":PROFILES[profile]},
        {"impl":"RPVTrackOpenGuard","target_cycles":bench.POLICIES[policy][1]}]
    ctrl=ram.controller.GenericDDR(dram=dram,scheduler=ram.scheduler.FRFCFS(),
        refresh_manager=ram.refresh_manager.AllBank(),row_policy=ram.row_policy.Open(),
        addr_mapper=ram.addr_mapper.RoBaRaCoCh(),controller_plugins=plugins)
    mem=ram.memory_system.GenericDRAM(clock_ratio=1,controllers=[ctrl],
        channel_mapper=ram.channel_mapper.CacheLineInterleave())
    sim=ram.Simulation(f,mem); sim.run(); stats=sim.stats; sim.finalize()
    dump(dst/"stats.json",stats)
    cmd=dst/"commands.csv.ch0"
    result=analyze(case,policy,profile,stats,guard.read_commands(cmd),old,
        cmd.read_bytes()==(prev/"commands.csv.ch0").read_bytes())
    dump(dst/"receipt.json",result); require(result["passed"],f"Timing diagnostic failed: {result['checks']}")

def comparison(results):
    index={(r["case"],r["policy"],r["profile"]):r for r in results}
    require(len(index)==len(results)==len(CASES)*len(POLICIES)*2,"Missing service run")
    table=[]
    for case in CASES:
        for policy in POLICIES:
            a,b=[index[case,policy,p] for p in PROFILES]
            require(a["passed"] and b["passed"] and a["trace_sha256"]==b["trace_sha256"],"Invalid comparison")
            old,new=a["metrics"],b["metrics"]
            row={"case":case,"policy":policy,"zero_cycles":old["cycles"],"assumed_cycles":new["cycles"],
                "cycle_change_pct":100*(new["cycles"]/old["cycles"]-1),
                "service_cycles":b["service"]["service_cycles"],
                "blocked_rw_checks":b["service"]["service_blocked_rw_checks"]}
            for k in ("callback_throughput_MBps","avg_read_latency_cycles"):
                av,bv=old[k],new[k]
                row[k+"_change_pct"]=None if av is None or bv is None or not av else 100*(bv/av-1)
            table.append(row)
    return table
def run():
    TIMED.python_version(); src=verify()
    prior=read(llc.OUT/"summary.json")
    require(prior["all_passed"] and len(prior["results"])==12
        and prior["patched_sources_sha256"]==llc.verify()
        and prior["native_library_sha256"]==sha((llc.WORK/"libramulator.so").read_bytes()),
        "Previous native LLC result/build is not the validated one")
    library=WORK/"libramulator.so"; require(library.is_file(),"Build first")
    require(not OUT.exists(),"Output exists; preserve/rename before rerun")
    OUT.mkdir(parents=True); (OUT/"logs").mkdir()
    exe=OUT/"metadata_test"
    with (OUT/"metadata_test.log").open("w") as log:
        subprocess.run(["g++","-std=c++20","-Wall","-Wextra","-Werror","-I",str(PROJECT),
            str(ROOT/"tests/llc_metadata_timing_test.cpp"),"-o",str(exe)],
            check=True,stdout=log,stderr=subprocess.STDOUT)
        subprocess.run([str(exe)],check=True,stdout=log,stderr=subprocess.STDOUT)
    exe.unlink()
    env={**os.environ,"PYTHONPATH":str(WORK/"python")}
    results=[]
    for case in CASES:
        for policy in POLICIES:
            for profile in PROFILES:
                log=OUT/"logs"/f"{case}_{policy}_{profile}.log"
                with log.open("w") as f:
                    proc=subprocess.run([sys.executable,str(Path(__file__).resolve()),"worker",case,policy,profile],
                        env=env,stdout=f,stderr=subprocess.STDOUT,timeout=180)
                require(proc.returncode==0,f"Inspect {log}")
                results.append(read(OUT/"runs"/case/policy/profile/"receipt.json"))
                dump(OUT/"partial_results.json",results)
                print(case,policy,profile,"PASS",flush=True)
    table=comparison(results)
    require(sum(r["blocked_rw_checks"] for r in table)>0,"No active service backpressure")
    dump(OUT/"summary.json",{"scope":"assumed_metadata_service_overhead_only","pin":TIMED.PIN,
        "patched_sources_sha256":src,"native_library_sha256":sha(library.read_bytes()),
        "prior_native_llc_summary_sha256":sha((llc.OUT/"summary.json").read_bytes()),
        "script_sha256":sha(Path(__file__).read_bytes()),
        "standalone_test_sha256":sha((ROOT/"tests/llc_metadata_timing_test.cpp").read_bytes()),
        "standalone_test_passed":True,"all_passed":True,"results":results,"comparison":table,
        "physical_safety_certified":False,"measured_llc_latency":False})
    print("Metadata-service diagnostics passed",OUT)
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("prepare","build","run","worker"))
    p.add_argument("case",nargs="?",choices=CASES)
    p.add_argument("policy",nargs="?",choices=POLICIES)
    p.add_argument("profile",nargs="?",choices=PROFILES)
    a=p.parse_args()
    if a.action=="worker":
        require(a.case and a.policy and a.profile,"Worker needs case, policy and profile")
        worker(a.case,a.policy,a.profile)
    else: {"prepare":prepare,"build":build,"run":run}[a.action]()
if __name__=="__main__":main()
