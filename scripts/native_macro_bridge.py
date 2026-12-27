#!/usr/bin/env python3
"""Timing interface diagnostic using the pinned 1x SSRN circuit.

Only fixed ordinary array operations. Native-derived macro durations are a
candidate convention, not a validated device-level ACT/PRE mapping. No
disturbance threshold, attack trace, or physical safety claim.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import statistics
import subprocess
from zipfile import ZipFile

ROOT=Path.cwd().resolve()
MODEL=ROOT/"results/generated/matched_read_control/read"
OUT=ROOT/"results/generated/native_macro_bridge"
IMAGE="docker.io/eddemirel13/xyce@sha256:295107b427c4e9a96d80c8c2a3159aa45362c73849f9d702dc181c39019df0b5"
HASHES={"main.py":"0c8030e306d0eb07e60c3a3e39fb651688a28ecec8cdeea7da72b337cb2d2d54",
        "dram_array.py":"e3721ed47a5b394990bbab47725e628346e2e558aebc20d08d17b879e4efd6d8",
        "config.py":"b20108c224d143992cd96cc4a783b5151c1ba042ffb51e5551b9654c3497ecf7",
        "dram.lib":"f1acf45c0afda07f2890e356dc9986fa658d621d8688e3e577af8cee25618757"}
PLUGIN="b177257b5a89385c0f7ee34a5fcb1f5e50b8354d09c9b9b1bf1f001fff2e907e"
NATIVE_SUMMARY="089d0839a13681c5c2bbcd0de1617751936512b46454b0efb3c8cd7ff414c2ff"
TCK_PS=833
NRAS=39
NRP=16
PROFILES={"upstream_default":(30.0,18.0),"native_macro_candidate":(NRAS*TCK_PS/1000,NRP*TCK_PS/1000)}
SEQUENCES={"read_scan":(("read",0,None),("read",2,None),("read",4,None)),
           "idle_scan":(("idle",0,None),("idle",2,None),("idle",4,None)),
           "mixed_scan":(("read",0,None),("write",1,"1010"),("read",2,None),("write",3,"1010"),("read",4,None))}
RUNS=tuple((p,s,"1e-6") for p in PROFILES for s in SEQUENCES)+tuple(("native_macro_candidate",s,"1e-7") for s in SEQUENCES)
TEMPLATE_OUTPUT_SHA={'upstream_default_read_scan': '5edbdc6782f081e51e7f7216fcf3bc17747f66e8fc7c568ae2714fb3bd1d0e9b', 'upstream_default_idle_scan': '56586a4f70c01c6b693ec0802d5ffc1ac0fa1c7dc5d64358cce745ad6b7f2a35', 'upstream_default_mixed_scan': '8c96d4e6edd94b0490482213fb020e08d19ff76935a952ddb642ca8319829fc0', 'native_macro_candidate_read_scan': '5a5c4197204406be4b8a076adc0bc143275ff64ab1f7669f1bc91b8d1f288997', 'native_macro_candidate_idle_scan': '81ab5bb1c0dc5217d73df33095fa05791375eab6ef557065b4510b417b40a7f0', 'native_macro_candidate_mixed_scan': '5a5481b874198c4def2d4b5778514d7d6d2f8a77fae0c52899eab7a670f29a97'}
START=498.0
NODES=[f"V(SN_{r}_{c})" for r in range(5) for c in range(4)]
UNSELECTED=[i for i in range(20) if i//4 in (1,3)]
def require(ok,msg):
    if not ok:raise RuntimeError(msg)
def sha(b):return hashlib.sha256(b).hexdigest()
def close(a,b,tol=1e-5):return abs(a-b)<tol
def case_name(p,s,t):return f"{p}_{s}_{t}"
def template(data,profile,seq):
    require(sha(data)==HASHES["main.py"],"Unexpected matched-read template")
    anchor=b"    array.read(2)\n    array.precharge()\n"
    require(data.count(anchor)==1,"Unexpected main.py anchor")
    d,p=PROFILES[profile]
    lines=[]
    for op,row,pat in SEQUENCES[seq]:
        if op=="read":lines.append(f"    array.read({row}, duration_ns={d!r})")
        elif op=="write":lines.append(f"    array.write({row}, {pat!r}, duration_ns={d!r})")
        else:lines.append(f"    array.wait({d!r})")
        lines.append(f"    array.precharge(duration_ns={p!r})")
    return data.replace(anchor,("\n".join(lines)+"\n").encode(),1)
def schedule(profile,seq):
    d,p=PROFILES[profile]
    return [(START+i*(d+p),op,row,pat) for i,(op,row,pat) in enumerate(SEQUENCES[seq])]
def end_time(profile,seq):
    return START+len(SEQUENCES[seq])*sum(PROFILES[profile])
def points(data):
    r=[(float(t)*1e9,float(v)) for t,v in (line.split() for line in data.decode().splitlines() if line.strip())]
    require(r and all(math.isfinite(t) and math.isfinite(v) for t,v in r),"Malformed PWL")
    require(all(b[0]>=a[0]-1e-6 for a,b in zip(r,r[1:])),"Nonmonotonic PWL")
    return r
def transitions(data,high):
    """Find each full 0/high/high/0 voltage pulse after the initialization."""
    r=points(data); found=[]
    for a,b,c,d in zip(r,r[1:],r[2:],r[3:]):
        if a[0]>=START-1-1e-5 and [a[1],b[1],c[1],d[1]]==[0.,high,high,0.]:
            require(close(b[0]-a[0],1) and close(d[0]-c[0],1),"Unexpected PWL ramp")
            found.append((b[0],c[0]))
    return found
def check_pulses(actual,expected,name):
    require(len(actual)==len(expected),f"Pulse count mismatch: {name}: {actual} vs {expected}")
    require(all(close(a,c) and close(b,d) for (a,b),(c,d) in zip(actual,expected)),"Pulse time mismatch: "+name)
def audit_pwl(read,profile,seq):
    d,p=PROFILES[profile]; ops=schedule(profile,seq)
    expected={f"WL_in0_{r}":[] for r in range(5)}
    for t,op,row,pat in ops:
        if op=="read":expected[f"WL_in0_{row}"].append((t,t+d-5))
        if op=="write":expected[f"WL_in0_{row}"].append((t+2,t+d-3))
    for name,pulses in expected.items():
        check_pulses(transitions(read("defaultC/"+name+".pwl"),2.5),pulses,name)
    check_pulses(transitions(read("defaultC/SAE.pwl"),1.2),
        [(t+2,t+d-3) for t,op,row,pat in ops if op=="read"],"SAE")
    check_pulses(transitions(read("defaultC/WE.pwl"),1.2),
        [(t+2,t+d-3) for t,op,row,pat in ops if op=="write"],"WE")
    check_pulses(transitions(read("defaultC/Eq.pwl"),1.2),
        [(t+d,t+d+p-3) for t,op,row,pat in ops],"Eq")
    return {"read_write_macro_ns":d,"precharge_macro_ns":p,
            "wordline_high_plateau_ns":d-5,"equalization_high_plateau_ns":p-3,
            "pwl_checks_passed":True}
def waveform(data,times,expected_end):
    lines=data.decode("ascii").splitlines()
    require(lines[-1].strip()=="End of Xyce(TM) Simulation","Incomplete Xyce PRN")
    h=lines[0].split();require(h[:2]==["Index","TIME"] and all(n in h for n in NODES),"Wrong PRN schema")
    ix=[h.index(n) for n in NODES];out=[];prev=None;index=0;n=0
    for line in lines[1:-1]:
        vals=[float(x) for x in line.split()]
        require(len(vals)==len(h) and all(map(math.isfinite,vals)),"Bad PRN row")
        t=vals[1]*1e9;v=[vals[i] for i in ix]
        if prev is not None:
            require(t>prev[0],"Non-increasing Xyce time")
            while index<len(times) and prev[0]-1e-7<=times[index]<=t+1e-7:
                w=min(1,max(0,(times[index]-prev[0])/(t-prev[0])))
                out.append([a+w*(b-a) for a,b in zip(prev[1],v)]);index+=1
        prev=(t,v);n+=1
    require(prev is not None and close(prev[0],expected_end,1e-4) and len(out)==len(times),"Missing waveform checkpoint")
    return out,n
def state_ok(v,bits):
    return all(x<0.3 if bit=="0" else x>0.9 for x,bit in zip(v,bits))
def expected_states(seq):
    rows=["0101"]*5;states=["".join(rows)]
    for op,row,pat in SEQUENCES[seq]:
        if op=="write":rows[row]=pat
        states.append("".join(rows))
    return states
def analyze_with_reader(read):
    m=json.loads(read("manifest.json"))
    require(m["image"]==IMAGE and m["source_sha256"]==HASHES and m["plugin_sha256"]==PLUGIN
        and m["native_summary_sha256"]==NATIVE_SUMMARY,"Unreviewed provenance")
    require(m["profiles"]=={p:list(v) for p,v in PROFILES.items()} and m["mapping_validated"] is False,"Unexpected mapping")
    index={r["case"]:r for r in m["runs"]}
    require(len(index)==len(m["runs"])==len(RUNS),"Incomplete circuit run set")
    records=[];payload={};topology=None
    for profile,seq,tol in RUNS:
        name=case_name(profile,seq,tol);r=index[name]
        require((r["profile"],r["sequence"],r["reltol"])==(profile,seq,tol),"Run identity mismatch")
        sub=lambda n:read(name+"/"+n)
        expected={"main.py","config.py","dram_array.py","dram.lib","array_5_4.cir","array_5_4.cir.prn"}
        expected|={f"defaultC/WL_in0_{i}.pwl" for i in range(5)}
        expected|={f"defaultC/{n}_{i}.pwl" for n in ("W","WI") for i in range(4)}
        expected|={f"defaultC/{n}.pwl" for n in ("Eq","SAE","SAEd","WE")}
        require(set(r["artifacts_sha256"])==expected,"Missing or extra circuit artifact")
        for f,digest in r["artifacts_sha256"].items():require(sha(sub(f))==digest,"Artifact hash mismatch")
        require(sha(sub("main.py"))==TEMPLATE_OUTPUT_SHA[profile+"_"+seq],"Ordinary operation template changed")
        require(sha(sub("config.py"))==HASHES["config.py"] and sha(sub("dram_array.py"))==HASHES["dram_array.py"]
                and sha(sub("dram.lib"))==HASHES["dram.lib"],"Calibrated source changed")
        cir=sub("array_5_4.cir")
        norm=re.sub(rb"(?m)^\*created on .*$|^\.TRAN .*?$|^\.OPTIONS TIMEINT .*?$",b"",cir)
        if topology is None:topology=norm
        require(norm==topology,"Circuit topology/parameters changed")
        mat=re.search(rb"\.TRAN 0n ([0-9.eE+-]+)n UIC",cir)
        require(mat and close(float(mat.group(1)),end_time(profile,seq)) and
                b".OPTIONS DEVICE TEMP=26.85" in cir and f"RELTOL={tol}".encode() in cir,"Wrong solver or end time")
        timing=audit_pwl(sub,profile,seq)
        times=[t-1 for t,*_ in schedule(profile,seq)]+[end_time(profile,seq)]
        samples,n=waveform(sub("array_5_4.cir.prn"),times,end_time(profile,seq))
        checks=[state_ok(v,b) for v,b in zip(samples,expected_states(seq))]
        require(all(checks),"Ordinary storage state mismatch: "+name)
        payload[profile,seq,tol]=samples
        records.append({"case":name,"profile":profile,"sequence":seq,"reltol":tol,**timing,
                        "checkpoint_count":len(samples),"all_state_checks_passed":all(checks),"waveform_samples":n})
    matched=[]
    for profile,tol in [("upstream_default","1e-6"),("native_macro_candidate","1e-6"),("native_macro_candidate","1e-7")]:
        a,b=(payload[profile,s,tol] for s in ("read_scan","idle_scan"))
        require(max(abs(x-y) for x,y in zip(a[0],b[0]))<1e-6,"Matched initialized states differ")
        effects=[]
        for checkpoint in range(1,len(a)):
            delta=[((a[checkpoint][i]-a[0][i])-(b[checkpoint][i]-b[0][i]))*1e6 for i in UNSELECTED]
            effects.append({"checkpoint":checkpoint,"mean_abs_matched_change_uV":statistics.mean(map(abs,delta)),
                            "unselected_cell_count":len(delta)})
        matched.append({"profile":profile,"reltol":tol,"checkpoints":effects})
    a,b=(next(x for x in matched if x["profile"]=="native_macro_candidate" and x["reltol"]==t) for t in ("1e-6","1e-7"))
    solver=[abs(x["mean_abs_matched_change_uV"]-y["mean_abs_matched_change_uV"]) for x,y in zip(a["checkpoints"],b["checkpoints"])]
    return {"scope":"ordinary_stateful_macro_timing_diagnostic","all_passed":True,
            "records":records,"matched_read_idle":matched,"candidate_solver_difference_uV":solver,
            "source_timing":{"tck_ps":TCK_PS,"nRAS":NRAS,"nRP":NRP},
            "candidate_convention":"logical timing is used as a macro duration, not claimed to equal physical wordline-high time",
            "physical_mapping_validated":False,"physical_mitigation_validated":False,
            "independent_measurement_validation":False,"online_state_transition_ready":False}

def analyze(path):
    if path.is_dir():return analyze_with_reader(lambda name:(path/name).read_bytes())
    with ZipFile(path) as z:
        manifests=[n for n in z.namelist() if n.endswith("/manifest.json") or n=="manifest.json"]
        require(len(manifests)==1,"Expected one manifest")
        prefix=manifests[0][:-len("manifest.json")]
        return analyze_with_reader(lambda n:z.read(prefix+n))
def run():
    require(not OUT.exists(),"Output already exists; preserve or rename before rerun")
    for name,h in HASHES.items():require(sha((MODEL/name).read_bytes())==h,"Unreviewed model file "+name)
    require(sha((MODEL/"dram_bundle.so").read_bytes())==PLUGIN,"Unreviewed plugin")
    b=(ROOT/"results/generated/native_ordinary_benchmark/summary.json").read_bytes()
    require(sha(b)==NATIVE_SUMMARY,"Native timing evidence changed")
    summary=json.loads(b)
    require(summary["all_passed"] and all(r["timing"]=={"tck_ps":TCK_PS,"nRAS":NRAS,"nRP":NRP} for r in summary["results"]),"Native timing mismatch")
    OUT.mkdir(parents=True)
    manifest={"image":IMAGE,"source_sha256":HASHES,"native_summary_sha256":NATIVE_SUMMARY,
        "plugin_sha256":PLUGIN,"profiles":{p:list(v) for p,v in PROFILES.items()},"mapping_validated":False,"runs":[]}
    def save(): (OUT/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
    save()
    for profile,seq,tol in RUNS:
        name=case_name(profile,seq,tol);dst=OUT/name;dst.mkdir()
        for f in ("dram_array.py","config.py","dram.lib","dram_bundle.so"):shutil.copy2(MODEL/f,dst/f)
        (dst/"main.py").write_bytes(template((MODEL/"main.py").read_bytes(),profile,seq))
        cmd=["docker","run","--rm","--platform","linux/amd64","--cpus","2","--network","none",
             "--mount",f"type=bind,src={dst.resolve()},dst=/workspace","--workdir","/workspace",
             "--entrypoint","/bin/bash",IMAGE,"-ic",
             'set -e; export XYCE_PLUGIN_PATH=/workspace; python3 main.py; sed -i "s/RELTOL=0.0001/RELTOL=$1/" array_5_4.cir; Xyce -plugin /workspace/dram_bundle.so array_5_4.cir',
             "rpv",tol]
        with (dst/"run.log").open("w") as log:
            p=subprocess.run(cmd,stdout=log,stderr=subprocess.STDOUT,timeout=600)
        require(p.returncode==0 and (dst/"array_5_4.cir.prn").is_file(),"Inspect "+str(dst/"run.log"))
        artifact=["main.py","dram_array.py","config.py","dram.lib","array_5_4.cir","array_5_4.cir.prn",
                  *[str(x.relative_to(dst)) for x in sorted((dst/"defaultC").glob("*.pwl"))]]
        manifest["runs"].append({"case":name,"profile":profile,"sequence":seq,"reltol":tol,
                                 "artifacts_sha256":{n:sha((dst/n).read_bytes()) for n in artifact}})
        save(); print(name,"COMPLETE",flush=True)
    s=analyze(OUT);(OUT/"summary.json").write_text(json.dumps(s,indent=2,allow_nan=False)+"\n")
    print("Macro interface diagnostic PASS; candidate mapping remains conditional.")
def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("action",choices=("run","analyze"))
    p.add_argument("path",nargs="?",type=Path)
    a=p.parse_args()
    if a.action=="run":run()
    else:print(json.dumps(analyze(a.path or OUT),indent=2,allow_nan=False))
if __name__=="__main__":main()
