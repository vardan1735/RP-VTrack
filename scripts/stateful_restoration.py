#!/usr/bin/env python3
"""Stateful, paired ordinary-operation restoration check at the SSRN 1x scale."""
import argparse
import json
import re
import shutil
import statistics
import subprocess
from pathlib import Path
from zipfile import ZipFile
import native_macro_bridge as p1

ROOT=Path.cwd().resolve()
OUT=ROOT/"results/generated/stateful_restoration"
PRIOR=ROOT/"results/generated/native_macro_bridge/summary.json"
PRIOR_SHA="d89d04521a16016a8c5b2eddbb9889d54a5a8ad306a1e199d7f571ae51a529d4"
P1_SCRIPT_SHA="e4a82508ca0d45ff27dddf4c18667e7a1b103202fffbb594d479377d8677510e"
require=p1.require
sha=p1.sha
PROFILE="native_macro_candidate"
D,P=p1.PROFILES[PROFILE]
START=p1.START
SCAN_ROWS=(0,2,4)
READBACK_ROWS=tuple(range(5))
HISTORIES=("scan","idle")
FOLLOWUPS=("readback","idle")
TOLS=("1e-6","1e-7")
RUNS=tuple((h,f,t) for t in TOLS for h in HISTORIES for f in FOLLOWUPS)
END=START+8*(D+P)
TEMPLATE_SHA={'scan_readback': 'fe587ee4e6e6c4e5da2856d062632d3d075878944dde0dee943bb08e488b25e9', 'scan_idle': 'ae526b0fff6c4ff922488ee157abf337f2f10aa76836f11fece03d84f1f60ca8', 'idle_readback': 'f2adc0c60eba75dd04b1851cfbf37091121126eb5d1d80060ad5146489cd4eb3', 'idle_idle': '088e402ebfc36a4d921fccbb0440a77a2395bd3902f577d58e082c90f21eaa83'}
BASE_BITS="0101"*5
# Only the eight predeclared ordinary slots; no arbitrary trace or parameter input.
def name(h,f,t):return f"{h}_{f}_{t}"
def plan(h,f):
    require(h in HISTORIES and f in FOLLOWUPS,"Unexpected predefined arm")
    return [("read" if h=="scan" else "idle",r) for r in SCAN_ROWS]+[("read" if f=="readback" else "idle",r) for r in READBACK_ROWS]
def schedule(h,f):
    return [(START+i*(D+P),op,row) for i,(op,row) in enumerate(plan(h,f))]
def template(data,h,f):
    require(sha(data)==p1.HASHES["main.py"],"Unreviewed prior template")
    anchor=b"    array.read(2)\n    array.precharge()\n"
    require(data.count(anchor)==1,"Unexpected template anchor")
    lines=[]
    for op,row in plan(h,f):
        lines.append(f"    array.read({row}, duration_ns={D!r})" if op=="read" else f"    array.wait({D!r})")
        lines.append(f"    array.precharge(duration_ns={P!r})")
    return data.replace(anchor,("\n".join(lines)+"\n").encode(),1)
def audit_pwl(read,h,f):
    ops=schedule(h,f)
    for row in range(5):
        n=f"WL_in0_{row}"
        p1.check_pulses(p1.transitions(read("defaultC/"+n+".pwl"),2.5),
                        [(t,t+D-5) for t,op,r in ops if op=="read" and r==row],n)
    p1.check_pulses(p1.transitions(read("defaultC/SAE.pwl"),1.2),
                    [(t+2,t+D-3) for t,op,r in ops if op=="read"],"SAE")
    p1.check_pulses(p1.transitions(read("defaultC/WE.pwl"),1.2),[],"WE")
    p1.check_pulses(p1.transitions(read("defaultC/Eq.pwl"),1.2),
                    [(t+D,t+D+P-3) for t,op,r in ops],"Eq")
def mean_abs(v):return statistics.mean(abs(x) for x in v)
def endpoint_distance(v,ref,inds):
    return statistics.mean(abs(v[i]-ref[i])*1e6 for i in inds)
def evaluate(payload):
    """Descriptive voltage changes; no additive state model or failure score."""
    result=[]
    for tol in TOLS:
        a=payload["scan","readback",tol]
        b=payload["scan","idle",tol]
        c=payload["idle","readback",tol]
        d=payload["idle","idle",tol]
        require(all(len(s)==9 and all(len(v)==20 for v in s) for s in (a,b,c,d)),"Wrong state checkpoints")
        initialized=max(abs(v-w) for q in (b,c,d) for v,w in zip(a[0],q[0]))*1e6
        require(initialized<1,"Common initialized state mismatch")
        # Prefix differences from independent adaptive integrations are reported,
        # not forced to zero. A 5 uV diagnostic tolerance is not a failure criterion.
        prefix=max(abs(x-y) for left,right in ((a,b),(c,d)) for j in range(4) for x,y in zip(left[j],right[j]))*1e6
        require(prefix<5,"Time-matched histories disagree before follow-up")
        histories=[]
        for h,readback,idle in (("scan",a,b),("idle",c,d)):
            own=[]
            for row in READBACK_ROWS:
                # Before/after boundaries of that row's own ordinary read slot.
                k=3+row;ind=range(4*row,4*row+4)
                rb0=endpoint_distance(readback[k],readback[0],ind)
                rb1=endpoint_distance(readback[k+1],readback[0],ind)
                id0=endpoint_distance(idle[k],idle[0],ind)
                id1=endpoint_distance(idle[k+1],idle[0],ind)
                own.append({"readback_slot":row+1,"readback_before_uV":rb0,"readback_after_uV":rb1,
                    "idle_before_uV":id0,"idle_after_uV":id1,
                    "read_minus_idle_distance_change_uV":(rb1-rb0)-(id1-id0)})
            allind=range(20)
            histories.append({"history":h,"own_row_readback":own,
                "readback_final_mean_abs_distance_uV":endpoint_distance(readback[-1],readback[0],allind),
                "idle_final_mean_abs_distance_uV":endpoint_distance(idle[-1],idle[0],allind),
                "mean_read_minus_idle_distance_change_uV":statistics.mean(r["read_minus_idle_distance_change_uV"] for r in own)})
        # Differences describe the complete circuit trajectories. They are not
        # guaranteed charge recovery and cannot be composed as state increments.
        read_effect=[(a[-1][i]-a[3][i])-(b[-1][i]-b[3][i]) for i in range(20)]
        idle_effect=[(c[-1][i]-c[3][i])-(d[-1][i]-d[3][i]) for i in range(20)]
        interaction=mean_abs([(x-y)*1e6 for x,y in zip(read_effect,idle_effect)])
        result.append({"reltol":tol,"initialized_max_difference_uV":initialized,
            "same_history_prefix_max_difference_uV":prefix,"histories":histories,
            "post_history_mean_abs_scan_minus_idle_uV":mean_abs([((a[3][i]-a[0][i])-(c[3][i]-c[0][i]))*1e6 for i in range(20)]),
            "final_followup_history_interaction_mean_abs_uV":interaction})
    return result

def analyze_with_reader(read):
    m=json.loads(read("manifest.json"))
    require(m["source_sha256"]==p1.HASHES and m["prior_summary_sha256"]==PRIOR_SHA
            and m["p1_script_sha256"]==P1_SCRIPT_SHA and m["plugin_sha256"]==p1.PLUGIN
            and m["image"]==p1.IMAGE and m["mapping_validated"] is False,"Unexpected manifest")
    require(m["macro_timing_ns"]==[D,P],"Unexpected macro convention")
    rindex={r["case"]:r for r in m["runs"]}
    require(len(rindex)==len(m["runs"])==len(RUNS),"Missing/duplicate restoration case")
    topology=None;records=[];payload={}
    expected={"main.py","config.py","dram_array.py","dram.lib","array_5_4.cir","array_5_4.cir.prn"}
    expected|={f"defaultC/WL_in0_{i}.pwl" for i in range(5)}
    expected|={f"defaultC/{n}_{i}.pwl" for n in ("W","WI") for i in range(4)}
    expected|={f"defaultC/{n}.pwl" for n in ("Eq","SAE","SAEd","WE")}
    for h,f,tol in RUNS:
        case=name(h,f,tol);r=rindex[case]
        require((r["history"],r["followup"],r["reltol"])==(h,f,tol),"Case identity mismatch")
        sub=lambda n:read(case+"/"+n)
        require(set(r["artifacts_sha256"])==expected,"Missing or extra circuit artifact")
        for fn,digest in r["artifacts_sha256"].items():require(sha(sub(fn))==digest,"Artifact hash mismatch")
        require(sha(sub("main.py"))==TEMPLATE_SHA[h+"_"+f],"Unexpected ordinary operation template")
        for fn in ("config.py","dram_array.py","dram.lib"):require(sha(sub(fn))==p1.HASHES[fn],"Calibrated source changed")
        cir=sub("array_5_4.cir")
        norm=re.sub(rb"(?m)^\*created on .*$|^\.TRAN .*?$|^\.OPTIONS TIMEINT .*?$",b"",cir)
        if topology is None:topology=norm
        require(norm==topology,"Circuit topology or parameters changed")
        mat=re.search(rb"\.TRAN 0n ([0-9.eE+-]+)n UIC",cir)
        require(mat and p1.close(float(mat.group(1)),END) and
                b".OPTIONS DEVICE TEMP=26.85" in cir and f"RELTOL={tol}".encode() in cir,"Wrong circuit timing/solver")
        audit_pwl(sub,h,f)
        times=[t-1 for t,*_ in schedule(h,f)]+[END]
        samples,n=p1.waveform(sub("array_5_4.cir.prn"),times,END)
        require(all(p1.state_ok(v,BASE_BITS) for v in samples),"Ordinary data-state sanity check failed: "+case)
        payload[h,f,tol]=samples
        records.append({"case":case,"history":h,"followup":f,"reltol":tol,
                        "checkpoint_count":len(samples),"waveform_samples":n,
                        "pwl_checks_passed":True,"state_checks_passed":True})
    results=evaluate(payload)
    solver=[]
    for i,h in enumerate(HISTORIES):
        a,b=(x["histories"][i] for x in results)
        solver.append({"history":h,"mean_distance_change_difference_uV":
            abs(a["mean_read_minus_idle_distance_change_uV"]-b["mean_read_minus_idle_distance_change_uV"]),
            "max_slot_difference_uV":max(abs(x["read_minus_idle_distance_change_uV"]-y["read_minus_idle_distance_change_uV"])
                for x,y in zip(a["own_row_readback"],b["own_row_readback"]))})
    return {"scope":"ordinary_continuous_stateful_restoration_diagnostic","all_passed":True,
            "macro_timing_ns":[D,P],"records":records,"matched_results":results,"solver_sensitivity":solver,
            "continuous_circuit_state":True,"physical_mapping_validated":False,
            "rank_refresh_equivalence_validated":False,"physical_mitigation_validated":False,
            "online_state_transition_ready":False,"independent_measurement_validation":False}
def analyze(path):
    if path.is_dir():return analyze_with_reader(lambda n:(path/n).read_bytes())
    with ZipFile(path) as z:
        manifests=[n for n in z.namelist() if n.endswith("/manifest.json") or n=="manifest.json"]
        require(len(manifests)==1,"Expected exactly one manifest")
        pre=manifests[0][:-len("manifest.json")]
        return analyze_with_reader(lambda n:z.read(pre+n))
def run():
    require(not OUT.exists(),"Output exists; preserve it before rerun")
    require(sha(Path(p1.__file__).read_bytes())==P1_SCRIPT_SHA,"Previous bridge source changed")
    require(sha(PRIOR.read_bytes())==PRIOR_SHA,"Prior timing result changed")
    prior=json.loads(PRIOR.read_bytes())
    require(prior["all_passed"] and not prior["physical_mapping_validated"],"Invalid prior scope")
    for fn,h in p1.HASHES.items():require(sha((p1.MODEL/fn).read_bytes())==h,"Unreviewed circuit file "+fn)
    require(sha((p1.MODEL/"dram_bundle.so").read_bytes())==p1.PLUGIN,"Unreviewed plugin")
    OUT.mkdir(parents=True)
    manifest={"image":p1.IMAGE,"source_sha256":p1.HASHES,"plugin_sha256":p1.PLUGIN,
             "p1_script_sha256":P1_SCRIPT_SHA,"prior_summary_sha256":PRIOR_SHA,"macro_timing_ns":[D,P],
             "mapping_validated":False,"runs":[]}
    def save(): (OUT/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
    save()
    for h,f,tol in RUNS:
        case=name(h,f,tol);dst=OUT/case;dst.mkdir()
        for fn in ("dram_array.py","config.py","dram.lib","dram_bundle.so"):shutil.copy2(p1.MODEL/fn,dst/fn)
        (dst/"main.py").write_bytes(template((p1.MODEL/"main.py").read_bytes(),h,f))
        cmd=["docker","run","--rm","--platform","linux/amd64","--cpus","2","--network","none",
            "--mount",f"type=bind,src={dst.resolve()},dst=/workspace","--workdir","/workspace","--entrypoint","/bin/bash",p1.IMAGE,
            "-ic",'set -e; export XYCE_PLUGIN_PATH=/workspace; python3 main.py; sed -i "s/RELTOL=0.0001/RELTOL=$1/" array_5_4.cir; Xyce -plugin /workspace/dram_bundle.so array_5_4.cir',"rpv",tol]
        with (dst/"run.log").open("w") as log:p=subprocess.run(cmd,stdout=log,stderr=subprocess.STDOUT,timeout=900)
        require(p.returncode==0 and (dst/"array_5_4.cir.prn").is_file(),"Inspect "+str(dst/"run.log"))
        files=["main.py","dram_array.py","config.py","dram.lib","array_5_4.cir","array_5_4.cir.prn",
               *[str(x.relative_to(dst)) for x in sorted((dst/"defaultC").glob("*.pwl"))]]
        manifest["runs"].append({"case":case,"history":h,"followup":f,"reltol":tol,
                                 "artifacts_sha256":{fn:sha((dst/fn).read_bytes()) for fn in files}})
        save();print(case,"COMPLETE",flush=True)
    result=analyze(OUT)
    (OUT/"summary.json").write_text(json.dumps(result,indent=2,allow_nan=False)+"\n")
    print("Stateful restoration diagnostic PASS; physical mapping remains conditional.")

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("action",choices=("run","analyze"));p.add_argument("path",nargs="?",type=Path)
    a=p.parse_args()
    if a.action=="run":run()
    else:print(json.dumps(analyze(a.path or OUT),indent=2,allow_nan=False))
if __name__=="__main__":main()
