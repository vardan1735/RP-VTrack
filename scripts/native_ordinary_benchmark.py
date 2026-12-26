#!/usr/bin/env python3
"""Paired ordinary-workload performance diagnostics of the same native build.

This is a synthetic finite-trace memory-controller benchmark, not a CPU/app
performance model or physical RowPress safety evaluation. Uses the already
validated experimental setting; no threshold search and no disturbance model.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import random
import subprocess
import sys
import native_row_open_guard_check as guard

ROOT=Path.cwd().resolve()
OUT=ROOT/"results/generated/native_ordinary_benchmark"
N=8192
TARGET=256  # previously tested software setting, NOT a safe physical threshold
LINE=64
# One fixed setting across every ordinary trace, no tuning to the results.
POLICIES={"unmitigated_observe":(False,0),"vtrack_timed":(True,0),
          "rp_vtrack_guard":(True,TARGET)}
CASES=("stream_read","stream_write","stream_mixed",
       "two_stream_rw","shuffled_mixed_1735","shuffled_mixed_2026")
require=guard.require

def dump(path,value):
    path.write_text(json.dumps(value,indent=2,allow_nan=False)+"\n")

def read(path):
    return json.loads(path.read_text())

def sha(data):
    return hashlib.sha256(data).hexdigest()

def workload(case):
    """Each request addresses a distinct cache line; no mapped row targeting."""
    ids=list(range(N))
    if case=="stream_read": return [("LD",i*LINE) for i in ids]
    if case=="stream_write": return [("ST",i*LINE) for i in ids]
    if case=="stream_mixed": return [("ST" if i%3==0 else "LD",i*LINE) for i in ids]
    if case=="two_stream_rw":
        return [item for i in range(N//2) for item in
                [("LD",i*LINE),("ST",(N+i)*LINE)]]
    if case.startswith("shuffled_mixed_"):
        # Fixed random permutation of a generic array, exactly one visit per line.
        # Operation labels are assigned independently of physical mapping.
        random.Random(int(case.rsplit("_",1)[1])).shuffle(ids)
        return [("ST" if j%3==0 else "LD",i*LINE) for j,i in enumerate(ids)]
    raise ValueError(case)

def trace_bytes(case):
    rows=workload(case)
    require(len(rows)==N and len({a for _,a in rows})==N,
            "Workload must have unique cache-line addresses")
    return "".join(f"{op} 0x{a:x}\n" for op,a in rows).encode("ascii")

def check_metrics(mc,fe,expected_reads,expected_writes):
    return {
        "callbacks":fe["rpv_accepted"]==fe["rpv_completed"]==expected_reads+expected_writes,
        "read_callbacks":fe["rpv_completed_reads"]==expected_reads,
        "write_callbacks":fe["rpv_completed_writes"]==expected_writes,
        "controller_acceptance":mc["num_read_reqs"]==expected_reads
            and mc["num_write_reqs"]==expected_writes,
        "controller_completion":mc["num_read_reqs_served"]+mc["num_read_reqs_forwarded"]
            ==expected_reads and mc["num_write_reqs_served"]+mc["num_write_reqs_coalesced"]
            ==expected_writes,
        "valid_duration":mc["cycles"]>0,
    }

def analyze(case,policy,stats,rows):
    """Recompute summary from native stats and the issued-command stream."""
    enabled,target=POLICIES[policy]
    mc=stats["memory_system"]["controller"]
    fe=stats["frontend"]
    g,=[p for p in mc["controller_plugin"] if p["impl"]=="RPVTrackOpenGuard"]
    v=[p for p in mc["controller_plugin"] if p["impl"]=="RPVTrackTimed"]
    require(len(v)==int(enabled),"Unexpected VTrack plugin presence")
    v=v[0] if enabled else None
    rd=sum(op=="LD" for op,_ in workload(case)); wr=N-rd
    checks=check_metrics(mc,fe,rd,wr)
    end=mc["cycles"]; tck=g["tck_ps"]
    require(tck>0 and g["nRAS"]>0 and g["nRP"]>0,"Invalid resolved timing")
    replayed=guard.replay(rows,end,target,g["nRAS"],g["nRP"])
    # A common descriptive target allows a like-for-like exposure comparison.
    # Do not interpret this as a bit-flip threshold or a deadline guarantee.
    common=guard.replay(rows,end,TARGET,g["nRAS"],g["nRP"])
    for k in ("guard_issued","guard_redundant","closed_workload_intervals",
              "censored_workload_intervals","workload_acts","internal_acts"):
        require(common[k]==replayed[k],"Replay mismatch")
    internal=[x for x in rows if x["source"]=="-2"]
    guards=[x for x in rows if x["source"]=="-3"]
    checks.update({
        "native_replay_agrees":all(g[k]==x for k,x in replayed.items()),
        "guard_setting":g["target_cycles"]==target,
        "guard_drain":g["pending_guard"]==g["pending_recovery"]==0,
        "guard_commands":g["guard_submitted"]==g["guard_issued"]==len(guards),
        "guard_disabled_no_PRES":bool(target) or not guards,
        "interval_conservation":g["workload_acts"]==g["closed_workload_intervals"]
            +g["censored_workload_intervals"],
        "issued_column_commands":sum(x["command"]=="RD" for x in rows)
            ==mc["num_read_reqs_served"] and sum(x["command"]=="WR" for x in rows)
            ==mc["num_write_reqs_served"],
    })
    # Frontend drain only promises callbacks plus internal policy drain.
    # AllBank can enqueue a refresh that is not yet finished when the
    # frontend exits. Record it separately; do not require REF queue drain.
    # REF may have a prerequisite PREab. Compare only terminal maintenance
    # requests, and permit an outstanding refresh at the finite horizon.
    refresh=sum(x["command"]=="REFab" for x in rows)
    checks["maintenance_terminal_count"]=refresh+len(guards)+len(internal)==mc["num_maintenance_reqs_served"]
    checks["maintenance_acceptance_nondecreasing"]=mc["num_maintenance_reqs"]>=mc["num_maintenance_reqs_served"]
    if v is not None:
        checks.update({
            "vtrack_drained":v["requests"]==v["completed"]==v["actions_dispatched"]
                and v["pending_actions"]==0,
            "vtrack_maintenance":v["issued_maintenance_commands"]==v["submitted_maintenance_commands"]
                ==len(internal)==3*v["completed"],
            "no_injected_fixture":v["fixture_requests"]==0,
            "vtrack_ACT_accounting":v["workload_acts"]==g["workload_acts"]
                and v["maintenance_acts"]==g["internal_acts"],
        })
    else:
        checks["no_vtrack_commands"]=not internal and g["internal_acts"]==0
    # MB/s uses decimal MB; ps -> seconds. Callback throughput is not CPU IPC.
    metrics={
        "cycles":end,"completion_time_ns":end*tck/1000,
        "callback_throughput_MBps":N*LINE*1e6/(end*tck),
        "native_throughput_MBps":mc["total_throughput_MBps"],
        "avg_read_latency_cycles":mc["avg_read_latency"] if rd else None,
        "row_hits":mc["row_hits"],"row_misses":mc["row_misses"],"row_conflicts":mc["row_conflicts"],
        "workload_acts":g["workload_acts"],"guard_precharges":g["guard_issued"],
        "vtrack_maintenance_actions":v["completed"] if v else 0,
        "vtrack_maintenance_commands":len(internal),"rank_refresh_commands":refresh,
        "outstanding_native_maintenance":mc["num_maintenance_reqs"]-mc["num_maintenance_reqs_served"],
        "closed_workload_intervals":common["closed_workload_intervals"],
        "max_closed_workload_cycles":common["max_closed_workload_cycles"],
        "sum_closed_workload_cycles":common["sum_closed_workload_cycles"],
        "closed_over_reference_target":common["closed_over_target"],
        "censored_workload_intervals":common["censored_workload_intervals"],
        "max_censored_workload_cycles":common["max_censored_workload_cycles"],
    }
    checks["finite_metrics"]=all(x is None or math.isfinite(x) for x in metrics.values())
    return {"case":case,"policy":policy,"requests":N,"reads":rd,"writes":wr,
         "trace_sha256":sha(trace_bytes(case)),"timing":{k:g[k] for k in ("tck_ps","nRAS","nRP")},
         "active_target_cycles":target,"reference_target_cycles":TARGET,
         "checks":checks,"passed":all(checks.values()),"metrics":metrics,
         "hard_deadline_certified":False,"physical_safety_certified":False}

def worker(case,policy):
    import ramulator as ram
    import ramulator._ramulator as native
    require(Path(native.__file__).resolve().is_relative_to(guard.WORK/"python"),"Wrong native module")
    enabled,target=POLICIES[policy]
    trace=OUT/"traces"/(case+".trace")
    require(trace.read_bytes()==trace_bytes(case),"Workload mismatch")
    dst=OUT/"runs"/case/policy
    dst.mkdir(parents=True)
    f=ram.frontend.LoadStoreTrace(clock_ratio=1,path=str(trace))
    dram=ram.dram.DDR4(org_preset="DDR4_8Gb_x8",timing_preset="DDR4_2400R",rank=1)
    plugins=[ram.controller_plugin.CmdTraceRecorder(path=str(dst/"commands.csv"))]
    if enabled: plugins.append({"impl":"RPVTrackTimed","fixture_once":False})
    plugins.append({"impl":"RPVTrackOpenGuard","target_cycles":target})
    ctrl=ram.controller.GenericDDR(dram=dram,scheduler=ram.scheduler.FRFCFS(),
        refresh_manager=ram.refresh_manager.AllBank(),row_policy=ram.row_policy.Open(),
        addr_mapper=ram.addr_mapper.RoBaRaCoCh(),controller_plugins=plugins)
    mem=ram.memory_system.GenericDRAM(clock_ratio=1,controllers=[ctrl],
        channel_mapper=ram.channel_mapper.CacheLineInterleave())
    sim=ram.Simulation(f,mem); sim.run(); stats=sim.stats; sim.finalize()
    dump(dst/"stats.json",stats)
    result=analyze(case,policy,stats,guard.read_commands(dst/"commands.csv.ch0"))
    dump(dst/"receipt.json",result)
    require(result["passed"],f"Validation failed: {result['checks']}")

def comparison(results):
    index={(r["case"],r["policy"]):r for r in results}
    require(len(results)==len(index)==len(CASES)*len(POLICIES),"Incomplete benchmark")
    table=[]
    for case in CASES:
        bare,v,rp=(index[(case,x)] for x in POLICIES)
        require(all(r["passed"] and r["trace_sha256"]==bare["trace_sha256"]
                    and r["timing"]==bare["timing"] for r in (bare,v,rp)),
                    "Invalid paired comparison")
        row={"case":case,"requests":N}
        for label,a,b in (("vtrack_vs_unmitigated",v,bare),("rp_vs_vtrack",rp,v)):
            am,bm=a["metrics"],b["metrics"]
            for k in ("cycles","callback_throughput_MBps","avg_read_latency_cycles"):
                av,bv=am[k],bm[k]
                row[label+"_"+k+"_pct"]=None if av is None or bv is None or not bv else 100*(av/bv-1)
        for label,entry in (("unmitigated",bare),("vtrack",v),("rp",rp)):
            for k in ("cycles","callback_throughput_MBps","avg_read_latency_cycles","guard_precharges",
                      "workload_acts","vtrack_maintenance_actions","max_closed_workload_cycles",
                      "max_censored_workload_cycles","closed_over_reference_target"):
                row[label+"_"+k]=entry["metrics"][k]
        table.append(row)
    return table

def run():
    guard.timed.python_version()
    source_hashes=guard.verify()
    library=guard.WORK/"libramulator.so"
    require(library.is_file(),"Build the validated guard worktree first")
    digest=sha(library.read_bytes())
    verified=read(guard.OUT/"summary.json")
    require(verified["patched_sources_sha256"]==source_hashes
            and verified["native_library_sha256"]==digest
            and len(verified["cases"])==4 and all(x["passed"] for x in verified["cases"]),
            "Guard build does not match the validated diagnostic; rerun that first")
    require(not OUT.exists(),"Output already exists; preserve/rename before rerun")
    OUT.mkdir(parents=True); (OUT/"traces").mkdir(); (OUT/"logs").mkdir()
    for case in CASES:
        (OUT/"traces"/(case+".trace")).write_bytes(trace_bytes(case))
    manifest={"pin":guard.timed.PIN,"patched_sources_sha256":source_hashes,
        "native_library_sha256":digest,"benchmark_script_sha256":sha(Path(__file__).read_bytes()),
        "prior_diagnostics_sha256":sha((guard.OUT/"summary.json").read_bytes()),
        "python":sys.version,"scope":"synthetic_ordinary_memory_workloads",
        "policies":POLICIES,"requests_per_case":N,"cache_line_bytes":LINE,
        "configuration":{"dram":"DDR4_8Gb_x8","timing":"DDR4_2400R","ranks":1,"channels":1,
                         "scheduler":"FRFCFS","refresh":"AllBank","row_policy":"Open",
                         "address_mapper":"RoBaRaCoCh","clock_ratio":1},
        "traces":{c:sha(trace_bytes(c)) for c in CASES},
        "physical_safety_certified":False,"scientific_performance_eligible":False}
    dump(OUT/"manifest.json",manifest)
    env={**os.environ,"PYTHONPATH":str(guard.WORK/"python")}
    results=[]
    for case in CASES:
        for policy in POLICIES:
            log=OUT/"logs"/f"{case}_{policy}.log"
            with log.open("w") as file:
                proc=subprocess.run([sys.executable,str(Path(__file__).resolve()),"worker",case,policy],
                    env=env,stdout=file,stderr=subprocess.STDOUT,timeout=180)
            require(proc.returncode==0,f"Benchmark failed: inspect {log}")
            results.append(read(OUT/"runs"/case/policy/"receipt.json"))
            dump(OUT/"partial_results.json",results)
            print(f"{case} / {policy}: PASS",flush=True)
    table=comparison(results)
    with (OUT/"comparison.csv").open("w",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=list(table[0])); writer.writeheader(); writer.writerows(table)
    dump(OUT/"summary.json",{"manifest":manifest,"results":results,"comparison":table,
         "all_passed":True,"physical_safety_certified":False,"scientific_performance_eligible":False})
    print("Benchmark complete:",OUT)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("run","worker"))
    p.add_argument("case",nargs="?",choices=CASES)
    p.add_argument("policy",nargs="?",choices=POLICIES)
    a=p.parse_args()
    if a.action=="run": run()
    else:
        require(a.case and a.policy,"Worker requires case and policy")
        worker(a.case,a.policy)

if __name__=="__main__": main()
