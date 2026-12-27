"""Read-only replay of the previously validated ordinary matched-read Xyce analysis."""
from __future__ import annotations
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
OUT=ROOT/"results/generated/ordinary_read_duration"
IMAGE="docker.io/eddemirel13/xyce@sha256:295107b427c4e9a96d80c8c2a3159aa45362c73849f9d702dc181c39019df0b5"
HASHES={
    "main.py":"0c8030e306d0eb07e60c3a3e39fb651688a28ecec8cdeea7da72b337cb2d2d54",
    "dram_array.py":"e3721ed47a5b394990bbab47725e628346e2e558aebc20d08d17b879e4efd6d8",
    "config.py":"b20108c224d143992cd96cc4a783b5151c1ba042ffb51e5551b9654c3497ecf7",
    "dram.lib":"f1acf45c0afda07f2890e356dc9986fa658d621d8688e3e577af8cee25618757",
}
TRAIN=(30,36,48)
HOLDOUT=42
RUNS=tuple((d,"1e-6") for d in sorted((*TRAIN,HOLDOUT)))+((HOLDOUT,"1e-7"),)
NODE_NAMES=[f"V(SN_{r}_{c})" for r in range(5) for c in range(4)]
UNSELECTED=[i for i in range(20) if i//4!=2]
BASE_NS=497.0


def require(ok,msg):
    if not ok: raise RuntimeError(msg)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def case_name(d,tol,mode):
    return f"d{d}_{tol}_{mode}"


def parse_waveform(data,expected_end):
    lines=data.decode("ascii").splitlines()
    require(lines[-1].strip()=="End of Xyce(TM) Simulation","Incomplete PRN")
    h=lines[0].split()
    require(h[:2]==["Index","TIME"] and all(n in h for n in NODE_NAMES),
            "Unexpected waveform columns")
    indices=[h.index(n) for n in NODE_NAMES]
    prev=None; initial=None; final=None; n=0
    for line in lines[1:-1]:
        vals=[float(x) for x in line.split()]
        require(len(vals)==len(h) and all(map(math.isfinite,vals)),"Malformed PRN row")
        t=vals[1]*1e9; v=[vals[i] for i in indices]
        if prev is not None:
            require(t>prev[0],"Non-increasing waveform times")
            if initial is None and prev[0]<=BASE_NS<=t:
                w=(BASE_NS-prev[0])/(t-prev[0])
                initial=[a+w*(b-a) for a,b in zip(prev[1],v)]
        prev=(t,v); final=v; n+=1
    require(initial is not None and final is not None and abs(prev[0]-expected_end)<1e-4,
            "Wrong observation interval")
    return initial,final,n


def wl_plateau(data):
    points=[tuple(float(x) for x in line.split()) for line in data.decode().splitlines() if line.strip()]
    require(len(points)>=4,"Missing WL transition")
    tail=[(t*1e9,v) for t,v in points[-4:]]
    require([v for _,v in tail]==[0.,2.5,2.5,0.] and abs(tail[0][0]-BASE_NS)<1e-4,
            "Unexpected final ordinary read wordline")
    return tail[2][0]-tail[1][0]


def normalized_circuit(data):
    return re.sub(rb"(?m)^\*created on .*$|^\.TRAN .*?$|^\.OPTIONS TIMEINT .*?$",b"",data)


def analyze_with_reader(read):
    manifest=json.loads(read("manifest.json"))
    require(manifest["image"]==IMAGE and manifest["template_sha256"]==HASHES
            and manifest["temperature_C"]==26.85 and manifest["train_durations_ns"]==list(TRAIN)
            and manifest["held_out_duration_ns"]==HOLDOUT,"Manifest scope mismatch")
    index={r["case"]:r for r in manifest["runs"]}
    require(len(index)==len(manifest["runs"])==2*len(RUNS),"Incomplete or duplicate run set")
    pairs=[]; topology=None
    for d,tol in RUNS:
        cases={}
        for mode in ("idle","read"):
            name=case_name(d,tol,mode); r=index[name]
            require((r["duration_ns"],r["reltol"],r["mode"])==(d,tol,mode),"Case description mismatch")
            cir=read(name+"/array_5_4.cir")
            prn=read(name+"/array_5_4.cir.prn")
            require(sha(cir)==r["netlist_sha256"] and sha(prn)==r["waveform_sha256"],"Output hash mismatch")
            require(b".OPTIONS DEVICE TEMP=26.85" in cir
                    and f"RELTOL={tol}".encode() in cir and f".TRAN 0n {516+d}n UIC".encode() in cir,
                    "Wrong circuit temperature, tolerance or duration")
            this_topology=normalized_circuit(cir)
            if topology is None: topology=this_topology
            require(this_topology==topology,"Circuit topology or cell parameters changed")
            for f,expected in r["pwl_sha256"].items():
                require(sha(read(name+"/defaultC/"+f))==expected,"PWL hash mismatch")
            ini,end,n=parse_waveform(prn,516+d)
            cases[mode]=(ini,end,n)
            # State sanity check only, not a physical calibrated bit-flip criterion.
            require(all((x<0.3 if i%2==0 else x>0.9) for i,x in enumerate(ini)),
                    "Unexpected initialized storage state")
            require(all((x<0.3 if i%2==0 else x>0.9) for i,x in enumerate(end)),
                    "Unexpected final ordinary storage state")
        ri,rf,rn=cases["read"]; ii,iff,inn=cases["idle"]
        require(max(abs(a-b) for a,b in zip(ri,ii))<1e-6,"Matched pre-read states differ")
        rd=case_name(d,tol,"read"); idle=case_name(d,tol,"idle")
        plateau=wl_plateau(read(rd+"/defaultC/WL_in0_2.pwl"))
        require(abs(plateau-(d-5))<1e-4,"Unexpected wordline plateau")
        for r in (0,1,3,4):
            require(read(rd+f"/defaultC/WL_in0_{r}.pwl")==read(idle+f"/defaultC/WL_in0_{r}.pwl"),
                    "Unselected row input changed")
        # Directional change towards the midpoint; subtract equal-duration idle.
        # Descriptive aggregate of a fixed deterministic array, not population risk.
        effects={s:[(1 if s==0 else -1)*((rf[i]-ri[i])-(iff[i]-ii[i]))*1e6
                    for i in UNSELECTED if i%2==s] for s in (0,1)}
        pairs.append({"read_duration_ns":d,"wl_high_plateau_ns":plateau,"reltol":tol,
            "partition":"held_out" if d==HOLDOUT else "calibration",
            "mean_signed_excess_change_uV_state0":statistics.mean(effects[0]),
            "mean_signed_excess_change_uV_state1":statistics.mean(effects[1]),
            "mean_abs_excess_change_uV":statistics.mean(abs(v) for values in effects.values() for v in values),
            "cell_count":len(UNSELECTED),"samples":{"read":rn,"idle":inn}})
    primary={p["read_duration_ns"]:p for p in pairs if p["reltol"]=="1e-6"}
    tighter=next(p for p in pairs if p["reltol"]=="1e-7")
    metrics=("mean_signed_excess_change_uV_state0","mean_signed_excess_change_uV_state1","mean_abs_excess_change_uV")
    heldout={}
    # Predeclared local interpolation between two calibration nodes. No fitting
    # to the held-out point, no extrapolation, no incremental transitions.
    for k in metrics:
        predicted=primary[36][k]+(HOLDOUT-36)/(48-36)*(primary[48][k]-primary[36][k])
        observed=primary[HOLDOUT][k]
        heldout[k]={"interpolated_uV":predicted,"observed_uV":observed,
                    "absolute_residual_uV":abs(predicted-observed),
                    "tighter_solver_difference_uV":abs(observed-tighter[k])}
    return {"scope":"ordinary_single_read_local_endpoint_only","pairs":pairs,
            "held_out_interpolation":heldout,"all_input_checks_passed":True,
            "independent_measurement_validation":False,
            "online_state_transition_ready":False,"physical_failure_threshold_validated":False,
            "scientific_security_eligible":False,
            "limitations":["One mean-parameter array at 300 K; no Monte Carlo population inference.",
                "Local read-duration interpolation only; not additive increments, physical loss or flip probability.",
                "Held-out condition is a simulator endpoint, not an independent DRAM measurement.",
                "Solver sensitivity is checked at the held-out duration, not a universal numerical bound."]}


