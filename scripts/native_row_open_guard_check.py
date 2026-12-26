#!/usr/bin/env python3
"""Isolated native VTrack + experimental row-open duration guard.

Same ordinary traces as prior diagnostics; no attack traces, physical threshold,
or safety/efficacy assertion. Target selection is a software exercise only.
"""
from __future__ import annotations
import argparse
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import native_vtrack_timed_check as timed

ROOT=Path.cwd().resolve()
WORK=ROOT/"external/ramulator2-rpv-guard"
OUT=ROOT/"results/generated/native_row_open_guard"
PLUGIN="src/ramulator/controller/plugin/impl/row_open_guard.cpp"
PROJECT=ROOT/"src/ramulator_integration/row_open_guard.cpp"
TIMED_OUT=ROOT/"results/generated/native_vtrack_timed"
# Arbitrary diagnostic setting, not derived from circuit results or bit flips.
CASES={
    "mixed_observe": ("mixed_sequential",0,False,"mixed_policy"),
    "mixed_guard": ("mixed_sequential",256,False,"mixed_policy"),
    "mixed_guard_fixture": ("mixed_sequential",256,True,"mixed_fixture"),
    "single_read_guard": ("single_read",256,False,None),
}
require=timed.require
sha=timed.sha

def expected_files():
    files=timed.expected_files()
    files[timed.CMAKE]=timed.patch(files[timed.CMAKE],
        "  plugin/impl/vtrack_native_timed.cpp",
        "  plugin/impl/vtrack_native_timed.cpp\n  plugin/impl/row_open_guard.cpp")
    files[PLUGIN]=PROJECT.read_bytes()
    return files

def verify():
    require(subprocess.check_output(["git","-C",str(WORK),"rev-parse","HEAD"],
        text=True).strip()==timed.PIN,"Wrong guard worktree commit")
    files=expected_files()
    for name,data in files.items():
        require((WORK/name).read_bytes()==data,"Guard patch mismatch: "+name)
    return {name:sha(data) for name,data in files.items()}

def prepare():
    require(not WORK.exists(),"Guard worktree already exists; not overwriting")
    files=expected_files()
    subprocess.run(["git","-C",str(timed.UPSTREAM),"worktree","add","--detach",
                    str(WORK),timed.PIN],check=True)
    for name in timed.HASHES:
        require((WORK/name).read_bytes().replace(b"\r\n",b"\n")
                ==timed.pinned_source(name).replace(b"\r\n",b"\n"),
                "Unexpected checkout: "+name)
    for name in (timed.PLUGIN,PLUGIN):
        require(not (WORK/name).exists(),"Unexpected plugin file: "+name)
    for name,data in files.items():
        (WORK/name).write_bytes(data)
    verify()
    print("Prepared isolated guard worktree:",WORK)

def build():
    verify(); timed.python_version()
    subprocess.run(["cmake","-S",str(WORK),"-B",str(WORK/"build"),
        "-DCMAKE_BUILD_TYPE=Release","-DRAMULATOR_PYTHON_BINDINGS=ON",
        "-DPython_EXECUTABLE="+sys.executable],check=True)
    subprocess.run(["cmake","--build",str(WORK/"build"),"--parallel","2"],check=True)
    verify()
    print("Guard simulator build complete.")

def read_commands(path):
    with path.open(newline="") as f:
        reader=csv.DictReader(f)
        require(reader.fieldnames==["clock","command","Channel","Rank","BankGroup",
          "Bank","Row","Column","type","source"],"Unexpected command schema")
        return list(reader)

def replay(rows,end,target,nras,nrp):
    """Independent issued-command reconstruction, not a physical disturbance model."""
    live={}; last_pre={}; closed=[]; work=internal=guard=redundant=0
    last_guard=None; previous=0
    def close(b,at):
        val=live.pop(b,None)
        last_pre[b]=at
        if val is None: return
        r,start,is_internal=val
        require(at-start>=nras,"Replay: PRE violates nRAS")
        if not is_internal: closed.append(at-start)
    for x in rows:
        t=int(x["clock"]); cmd=x["command"]; src=int(x["source"]); typ=int(x["type"])
        require(previous<t<=end,"Replay: nonmonotonic command clock")
        previous=t
        b=tuple(int(x[k]) for k in ("Channel","Rank","BankGroup","Bank"))
        r=int(x["Row"])
        if src==-3:
            require(cmd=="PREpb" and typ==-1,"Replay: guard not internal PREpb")
            guard+=1; redundant+=int(b not in live); last_guard=t
            if b in live:
                require(not live[b][2] and target and t-live[b][1]>=target,
                        "Replay: guard closes an unrelated or under-target row")
        if cmd=="ACT":
            require(b not in live and t-last_pre.get(b,-nrp)>=nrp,
                    "Replay: ACT with open bank or before nRP")
            live[b]=(r,t,typ==-1)
            if typ==-1: internal+=1
            else: work+=1
        elif cmd=="PREpb": close(b,t)
        elif cmd=="PREab":
            # Single-channel, one rank DDR4_8Gb_x8 (4 BG x 4 banks).
            for k in [(b[0],b[1],g,i) for g in range(4) for i in range(4)]:
                close(k,t)
        elif cmd=="REFab":
            require(not any(k[:2]==b[:2] for k in live),"Replay: rank REF with open row")
        elif cmd in ("RD","WR"):
            require(b in live and live[b][0]==r,"Replay: column without matching row")
        else: raise RuntimeError("Unexpected command: "+cmd)
    if last_guard is not None:
        require(end-last_guard>=nrp,"Guard PRE recovery not drained")
    censored=[end-at for r,at,inter in live.values() if not inter]
    return {
        "guard_issued":guard,"guard_redundant":redundant,
        "workload_acts":work,"internal_acts":internal,
        "closed_workload_intervals":len(closed),
        "sum_closed_workload_cycles":sum(closed),
        "max_closed_workload_cycles":max(closed,default=0),
        "closed_over_target":sum(bool(target) and a>target for a in closed),
        "censored_workload_intervals":len(censored),
        "max_censored_workload_cycles":max(censored,default=0),
    }

def worker(case):
    import ramulator as ram
    import ramulator._ramulator as extension
    require(Path(extension.__file__).resolve().is_relative_to(WORK/"python"),
            "Wrong native module")
    base_name,target,fixture,prior_name=CASES[case]
    base=timed.BASE/base_name
    baseline=json.loads((base/"receipt.json").read_text())
    bs=json.loads((base/"stats.json").read_text())
    require(baseline["passed"] is True,"Unverified ordinary trace")
    old=TIMED_OUT/prior_name if prior_name else base
    require(json.loads((old/"receipt.json").read_text())["passed"] is True,
            "Unverified comparison")
    old_stats=json.loads((old/"stats.json").read_text())
    old_mc=old_stats["memory_system"]["controller"]
    out=OUT/case; out.mkdir()
    trace=out/"requests.trace"; trace.write_bytes((base/"requests.trace").read_bytes())
    require(trace.read_bytes()==(old/"requests.trace").read_bytes(),"Comparison trace differs")
    frontend=ram.frontend.LoadStoreTrace(clock_ratio=1,path=str(trace))
    dram=ram.dram.DDR4(org_preset="DDR4_8Gb_x8",timing_preset="DDR4_2400R",rank=1)
    recorder=ram.controller_plugin.CmdTraceRecorder(path=str(out/"commands.csv"))
    plugins=[recorder,{"impl":"RPVTrackTimed","fixture_once":fixture},
             {"impl":"RPVTrackOpenGuard","target_cycles":target}]
    ctrl=ram.controller.GenericDDR(dram=dram,scheduler=ram.scheduler.FRFCFS(),
        refresh_manager=ram.refresh_manager.AllBank(),row_policy=ram.row_policy.Open(),
        addr_mapper=ram.addr_mapper.RoBaRaCoCh(),controller_plugins=plugins)
    mem=ram.memory_system.GenericDRAM(clock_ratio=1,controllers=[ctrl],
        channel_mapper=ram.channel_mapper.CacheLineInterleave())
    sim=ram.Simulation(frontend,mem); sim.run(); stats=sim.stats; sim.finalize()
    (out/"stats.json").write_text(json.dumps(stats,indent=2,allow_nan=False)+"\n")
    mc=stats["memory_system"]["controller"]; fe=stats["frontend"]
    v,=[p for p in mc["controller_plugin"] if p["impl"]=="RPVTrackTimed"]
    g,=[p for p in mc["controller_plugin"] if p["impl"]=="RPVTrackOpenGuard"]
    commands=out/"commands.csv.ch0"
    rows=read_commands(commands); end=mc["cycles"]
    replayed=replay(rows,end,target,g["nRAS"],g["nRP"])
    # Baseline is replayed against the same target only for descriptive comparison.
    comparison=replay(read_commands(old/"commands.csv.ch0"),old_mc["cycles"],
                      target,g["nRAS"],g["nRP"])
    internal=[x for x in rows if x["source"]=="-2"]
    checks={
      "same_callbacks": fe["rpv_accepted"]==fe["rpv_completed"]==baseline["requests"]
          and all(fe[k]==bs["frontend"][k] for k in ("rpv_completed_reads","rpv_completed_writes")),
      "timed_policy_drained": v["requests"]==v["completed"]==v["actions_dispatched"]
          and v["pending_actions"]==0,
      "timed_command_conservation": v["submitted_maintenance_commands"]
          ==v["issued_maintenance_commands"]==len(internal)==3*v["completed"],
      "expected_fixture":v["fixture_requests"]==int(fixture),
      "guard_target_and_timing":g["target_cycles"]==target
          and all(g[k]==v[k] for k in ("nRAS","nRP","tck_ps")),
      "guard_drained":g["guard_submitted"]==g["guard_issued"]
          and g["pending_guard"]==0 and g["pending_recovery"]==0,
      "replay_matches_native":all(g[k]==x for k,x in replayed.items()),
      "ACT_accounting":g["workload_acts"]==v["workload_acts"]
          and g["internal_acts"]==v["maintenance_acts"],
      "interval_accounting":g["workload_acts"]==g["closed_workload_intervals"]
          +g["censored_workload_intervals"],
    }
    if not target or case=="single_read_guard":
        checks["no_guard_commands"]=g["guard_issued"]==0
        checks["unchanged_command_stream"]=commands.read_bytes()==(old/"commands.csv.ch0").read_bytes()
        checks["unchanged_cycles"]=end==old_mc["cycles"]
    else:
        checks["guard_active"]=g["guard_issued"]>0
    perf_keys=("cycles","row_hits","row_misses","row_conflicts","avg_read_latency",
               "total_throughput_MBps","num_maintenance_reqs_served")
    result={"case":case,"target_cycles":target,"target_ns":target*g["tck_ps"]/1000,
            "checks":checks,"passed":all(checks.values()),"guard":g,"timed":v,
            "replayed":replayed,"comparison_replayed":comparison,
            "comparison":{k:old_mc[k] for k in perf_keys},
            "observed":{k:mc[k] for k in perf_keys},
            "cycle_difference_pct":100*(end/old_mc["cycles"]-1),
            "hard_deadline_certified":False,"physical_safety_certified":False,
            "scientific_performance_eligible":False}
    (out/"receipt.json").write_text(json.dumps(result,indent=2)+"\n")
    require(result["passed"],f"Guard validation failed: {checks}")

def run():
    timed.python_version(); hashes=verify()
    require((WORK/"libramulator.so").is_file(),"Build first")
    require(not OUT.exists(),"Output exists; preserve/rename before rerun")
    OUT.mkdir(parents=True)
    env={**os.environ,"PYTHONPATH":str(WORK/"python")}
    results=[]
    for case in CASES:
        with (OUT/(case+".log")).open("w") as log:
            proc=subprocess.run([sys.executable,str(Path(__file__).resolve()),"worker",case],
                stdout=log,stderr=subprocess.STDOUT,env=env,timeout=180)
        require(proc.returncode==0,f"Check {OUT/(case+'.log')}")
        receipt=json.loads((OUT/case/"receipt.json").read_text())
        results.append(receipt)
        print(case+": PASS",flush=True)
    summary={"pin":timed.PIN,"patched_sources_sha256":hashes,
             "native_library_sha256":sha((WORK/"libramulator.so").read_bytes()),
             "scope":"ordinary_workload_soft_duration_guard",
             "cases":results,"hard_deadline_certified":False,
             "physical_safety_certified":False,"scientific_performance_eligible":False}
    (OUT/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")
    print("All guard diagnostics passed:",OUT)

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
