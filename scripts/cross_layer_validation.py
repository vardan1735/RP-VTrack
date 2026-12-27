#!/usr/bin/env python3
"""Cross-layer evidence and interface-compatibility audit; no physical predictions."""
import argparse
from contextlib import ExitStack
import csv
import hashlib
import io
import json
from pathlib import Path
from zipfile import ZipFile
from cross_layer_circuit_replay import analyze_with_reader

ROOT=Path.cwd().resolve()
HERE=Path(__file__).resolve().parent
OUT=ROOT/"results/generated/cross_layer_validation"
CONFIG=HERE.parent/"config/cross_layer_evidence.json"
ARCHIVES={"ordinary_read_duration":"ordinary_read_duration_review.zip",
          "native_ordinary_benchmark":"native_ordinary_benchmark_review.zip",
          "native_data_cache":"native_data_cache_review.zip",
          "native_cache_pressure":"native_cache_pressure_review.zip"}
EXPECTED_RUNS={"native_ordinary_benchmark":18,"native_data_cache":15,"native_cache_pressure":10}
HEADER=["clock","command","Channel","Rank","BankGroup","Bank","Row","Column","type","source"]
CLASSES=("no_column","single_read","multiple_reads","write_only","mixed_read_write")
BINS=("below","within","above")
def require(ok,message):
    if not ok:raise RuntimeError(message)
def sha(b):return hashlib.sha256(b).hexdigest()
def dump(p,obj):p.write_text(json.dumps(obj,indent=2,allow_nan=False)+"\n")
def classify(rd,wr):
    if wr:return "mixed_read_write" if rd else "write_only"
    return "no_column" if rd==0 else ("single_read" if rd==1 else "multiple_reads")
def duration_bin(ps,bounds):
    return "below" if ps<bounds[0] else ("above" if ps>bounds[1] else "within")
def blank_bins():return {x:0 for x in BINS}

class Evidence:
    def __init__(self,name,stack,archive_dir):
        self.root=ROOT/"results/generated"/name
        self.prefix=f"results/generated/{name}/"
        self.zip=stack.enter_context(ZipFile(archive_dir/ARCHIVES[name])) if archive_dir else None
    def open(self,path):
        return self.zip.open(self.prefix+path) if self.zip else (self.root/path).open("rb")
    def read(self,path):
        with self.open(path) as f:return f.read()
    def digest(self,path):
        with self.open(path) as f:
            h=hashlib.sha256()
            for b in iter(lambda:f.read(1024*1024),b""):h.update(b)
            return h.hexdigest()

def replay(rows,controller,guard,domains):
    """Issued-command reconstruction: no row identifiers retained in output."""
    end=controller["cycles"]; tck=guard["tck_ps"]
    live={}; last_pre={}; previous=0; nras=guard["nRAS"]; nrp=guard["nRP"]
    counts={x:0 for x in CLASSES}
    numerical_overlap={d:{c:blank_bins() for c in CLASSES} for d in domains}
    closed=total_closed=max_closed=closed_over=work=internal=guard_count=redundant=rd_commands=wr_commands=0
    last_guard=None
    def close(bank,t):
        nonlocal closed,total_closed,max_closed,closed_over
        data=live.pop(bank,None);last_pre[bank]=t
        if data is None:return
        row,start,is_internal,rd,wr=data
        age=t-start;require(age>=nras,"PRE violates nRAS")
        if is_internal:return
        closed+=1;total_closed+=age;max_closed=max(max_closed,age)
        closed_over+=int(bool(guard["target_cycles"]) and age>guard["target_cycles"])
        typ=classify(rd,wr);counts[typ]+=1
        for d,bounds in domains.items():
            numerical_overlap[d][typ][duration_bin(age*tck,bounds)]+=1
    for line in rows:
        require(len(line)==10,"Unexpected command row length")
        clock,cmd,ch,rank,bg,bank,row,col,typ,src=line
        t=int(clock); ty=int(typ);source=int(src); r=int(row)
        b=(ch,rank,bg,bank)
        require(previous<t<=end,"Nonmonotonic command time");previous=t
        if source==-3:
            require(cmd=="PREpb" and ty==-1,"Invalid guard command")
            guard_count+=1;redundant+=int(b not in live);last_guard=t
            if b in live:require(not live[b][2] and guard["target_cycles"] and t-live[b][1]>=guard["target_cycles"],"Guard before diagnostic target")
        if cmd=="ACT":
            require(b not in live and t-last_pre.get(b,-nrp)>=nrp,"Invalid ACT")
            inter=ty==-1;live[b]=[r,t,inter,0,0]
            if inter:internal+=1
            else:work+=1
        elif cmd=="PREpb":close(b,t)
        elif cmd=="PREab":
            for g in range(4):
                for k in range(4):close((ch,rank,str(g),str(k)),t)
        elif cmd=="REFab":
            require(not any(k[:2]==b[:2] for k in live),"Refresh with open bank")
        elif cmd in ("RD","WR"):
            require(b in live and live[b][0]==r,"Column without matching row")
            if cmd=="RD":rd_commands+=1;live[b][3]+=1
            else:wr_commands+=1;live[b][4]+=1
        else:raise RuntimeError("Unexpected command "+cmd)
    if last_guard is not None:require(end-last_guard>=nrp,"Guard recovery not drained")
    censored=[end-x[1] for x in live.values() if not x[2]]
    audit={"workload_acts":work,"internal_acts":internal,"closed_workload_intervals":closed,
        "censored_workload_intervals":len(censored),"sum_closed_workload_cycles":total_closed,
        "max_closed_workload_cycles":max_closed,"closed_over_target":closed_over,
        "max_censored_workload_cycles":max(censored,default=0),"guard_issued":guard_count,"guard_redundant":redundant}
    require(all(guard[k]==v for k,v in audit.items()),"Guard totals do not match reconstruction")
    require(rd_commands==controller["num_read_reqs_served"] and wr_commands==controller["num_write_reqs_served"],"Column accounting mismatch")
    require(work==closed+len(censored) and sum(counts.values())==closed,"Interval conservation")
    require(all(sum(numerical_overlap[d][c].values())==counts[c] for d in domains for c in CLASSES),"Domain bin conservation")
    return {"timing_ps_per_cycle":tck,"controller_cycles":end,**audit,
            "closed_interval_classes":counts,"numerical_duration_overlap_only":numerical_overlap,
            "sum_observed_row_open_cycles":total_closed+sum(censored),
            "max_observed_row_open_cycles":max(max_closed,max(censored,default=0)),
            "censored_intervals_are_lower_bounds":True,
            "physical_mapping_validated":False,"physically_eligible_intervals":0}

def compare(results):
    ix={(r["stage"],r["case"],r["policy"]):r for r in results}
    out=[]
    for stage in EXPECTED_RUNS:
        cases=sorted({r["case"] for r in results if r["stage"]==stage})
        policies=("vtrack_timed","rp_vtrack_guard") if stage=="native_ordinary_benchmark" else ("vtrack_shared","rp_shared")
        for case in cases:
            a,b=(ix[stage,case,p] for p in policies)
            require(a["trace_sha256"]==b["trace_sha256"] and a["app_accesses"]==b["app_accesses"],"Unmatched policy pair")
            t=a["timing_ps_per_cycle"];require(t==b["timing_ps_per_cycle"],"Timing mismatch")
            out.append({"stage":stage,"case":case,"app_accesses":a["app_accesses"],
                 "vtrack_closed_max_ns":a["max_closed_workload_cycles"]*t/1000,
                 "rp_closed_max_ns":b["max_closed_workload_cycles"]*t/1000,
                 "vtrack_observed_max_ns":a["max_observed_row_open_cycles"]*t/1000,
                 "rp_observed_max_ns":b["max_observed_row_open_cycles"]*t/1000,
                 "vtrack_observed_open_ns_per_access":a["sum_observed_row_open_cycles"]*t/1000/a["app_accesses"],
                 "rp_observed_open_ns_per_access":b["sum_observed_row_open_cycles"]*t/1000/b["app_accesses"],
                 "vtrack_controller_cycles":a["controller_cycles"],"rp_controller_cycles":b["controller_cycles"],
                 "rp_cycle_change_pct":100*(b["controller_cycles"]/a["controller_cycles"]-1),
                 "vtrack_acts":a["workload_acts"],"rp_acts":b["workload_acts"],
                 "vtrack_censored":a["censored_workload_intervals"],"rp_censored":b["censored_workload_intervals"],
                 "rp_guard_precharges":b["guard_issued"],"physical_disturbance_prediction":None})
    return out

def run(archive_dir,out):
    require(not out.exists(),"Output already exists; preserve or rename before rerun")
    lock=json.loads(CONFIG.read_text())
    require(lock["schema"]==1 and set(lock["sources"])==set(ARCHIVES),"Evidence lock mismatch")
    out.mkdir(parents=True)
    with ExitStack() as stack:
        evidence={n:Evidence(n,stack,archive_dir) for n in ARCHIVES}
        for n,files in lock["sources"].items():
            for name,expected in files.items():
                require(evidence[n].digest(name)==expected,"Previously reviewed evidence changed: "+n+"/"+name)
        print("Evidence hashes verified",flush=True)
        cir=evidence["ordinary_read_duration"]
        circuit=analyze_with_reader(cir.read)
        require(circuit==json.loads(cir.read("summary.json")) and circuit["all_input_checks_passed"],"Circuit replay mismatch")
        require(not circuit["online_state_transition_ready"] and not circuit["scientific_security_eligible"],"Unvalidated circuit state")
        primary=[x for x in circuit["pairs"] if x["reltol"]=="1e-6"]
        domains={"circuit_read_duration_ps":(round(min(x["read_duration_ns"] for x in primary)*1000),round(max(x["read_duration_ns"] for x in primary)*1000)),
                 "circuit_wordline_plateau_ps":(round(min(x["wl_high_plateau_ns"] for x in primary)*1000),round(max(x["wl_high_plateau_ns"] for x in primary)*1000))}
        print("Circuit waveform pairs independently replayed",flush=True)
        results=[]
        for stage,count in EXPECTED_RUNS.items():
            ev=evidence[stage]; prior=json.loads(ev.read("summary.json"))
            require(prior["all_passed"] and len(prior["results"])==count,"Incomplete prior stage")
            for r in prior["results"]:
                case=r["case"];policy=r.get("policy",r.get("mode"))
                path=f"runs/{case}/{policy}/"
                stats=json.loads(ev.read(path+"stats.json"));controller=stats["memory_system"]["controller"]
                guard,=[g for g in controller["controller_plugin"] if g["impl"]=="RPVTrackOpenGuard"]
                # Only the already reviewed single-channel, one-rank DDR4 input is accepted.
                require(r["passed"] and guard["tck_ps"]==833 and guard["nRAS"]==39 and guard["nRP"]==16,"Unexpected native timing")
                with ev.open(path+"commands.csv.ch0") as raw:
                    rows=csv.reader(io.TextIOWrapper(raw,encoding="ascii",newline=""))
                    require(next(rows)==HEADER,"Command schema mismatch")
                    rec=replay(rows,controller,guard,domains)
                rec.update({"stage":stage,"case":case,"policy":policy,"trace_sha256":r["trace_sha256"],
                    "app_accesses":r["requests"] if "requests" in r else r["cache"]["app_completed"]})
                results.append(rec);print(stage,case,policy,"PASS",flush=True)
                dump(out/"partial_results.json",results)
    table=compare(results)
    require(len(table)==11 and len(results)==43,"Incomplete cross-layer workload set")
    report={"scope":"cross_layer_evidence_and_interface_compatibility_only",
            "evidence_lock_sha256":sha(CONFIG.read_bytes()),"circuit_replay":circuit,
            "numerical_domains_ps":domains,"results":results,"comparisons":table,
            "analysis_passed":True,"physical_model_integration_ready":False,
            "blockers":["ACT-to-PRE time has no validated mapping to circuit wordline-high or read duration.",
                        "Circuit endpoint is not an incremental state transition; multi-command history and restoration are unvalidated.",
                        "Independent measured device variability and failure criteria are unavailable.",
                        "Logical adjacency is not independently mapped to physical adjacency."],
            "physical_disturbance_prediction":None,"physical_safety_certified":False}
    dump(out/"summary.json",report)
    # A small portable comparison table, no per-row or address information.
    with (out/"comparisons.csv").open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(table[0]));w.writeheader();w.writerows(table)
    print("Cross-layer audit passed; physical integration remains blocked:",out,flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--review-dir",type=Path,help="Optional previously reviewed ZIP inputs")
    p.add_argument("--out",type=Path,default=OUT)
    a=p.parse_args();run(a.review_dir,a.out)
if __name__=="__main__":main()
