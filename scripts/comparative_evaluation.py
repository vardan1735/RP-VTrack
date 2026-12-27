#!/usr/bin/env python3
"""Reproducible comparison of previously validated ordinary workload evidence."""
import argparse
import csv
import hashlib
import json
import math
import statistics
from pathlib import Path
from zipfile import ZipFile

ROOT=Path.cwd().resolve()
CONFIG=Path(__file__).resolve().parents[1]/"config/comparative_evidence.json"
OUT=ROOT/"results/generated/comparative_evaluation"
STAGES={"native_ordinary_benchmark":18,"native_data_cache":15,"native_cache_pressure":10}
MAIN={"native_ordinary_benchmark":("unmitigated_observe","vtrack_timed","rp_vtrack_guard"),
      "native_data_cache":("bare","vtrack_shared","rp_shared"),
      "native_cache_pressure":("bare","vtrack_shared","rp_shared")}
LABELS=("unmitigated","vtrack","rp_vtrack")
def require(ok,msg):
    if not ok:raise RuntimeError(msg)
def sha(b):return hashlib.sha256(b).hexdigest()
def pct(current,reference):
    """Percent change; undefined if the baseline is absent or zero."""
    if current is None or reference is None or reference==0:return None
    return 100*(current/reference-1)
def describe(values):
    valid=[v for v in values if v is not None]
    return {"n":len(valid),"min":min(valid) if valid else None,
            "max":max(valid) if valid else None,
            "mean":statistics.mean(valid) if valid else None,
            "median":statistics.median(valid) if valid else None}
def csv_write(path,rows):
    require(bool(rows),"Empty output")
    keys=list(rows[0])
    require(all(list(r)==keys for r in rows),"Nonuniform table")
    with path.open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=keys);w.writeheader();w.writerows(rows)
def key(r):return r["case"],r.get("policy",r.get("mode"))
def read_inputs(archive_dir):
    lock=json.loads(CONFIG.read_text())
    require(lock["schema"]==1 and set(lock["summary_sha256"])==set(STAGES)|{"cross_layer_validation","native_llc_service"},"Bad evidence lock")
    inputs={}
    for stage,digest in lock["summary_sha256"].items():
        path=f"results/generated/{stage}/summary.json"
        if archive_dir:
            with ZipFile(archive_dir/(stage+"_review.zip")) as z:b=z.read(path)
        else:b=(ROOT/path).read_bytes()
        require(sha(b)==digest,"Prior reviewed summary changed: "+stage)
        inputs[stage]=json.loads(b)
    return inputs
def matched(a,b):
    require(a["trace_sha256"]==b["trace_sha256"] and a["accesses"]==b["accesses"]
            and a["tck_ps"]==b["tck_ps"],"Incomparable trace/timing")
def record(stage,x,r,label):
    metrics=r.get("metrics")
    cache=r.get("cache")
    cycles=metrics["cycles"] if metrics else r["controller_cycles"]
    acts=metrics["workload_acts"] if metrics else r["workload_acts"]
    guard=metrics["guard_precharges"] if metrics else r["guard_precharges"]
    n=r["requests"] if metrics else cache["app_completed"]
    require(r["passed"] and x["trace_sha256"]==r["trace_sha256"]
            and (x["controller_cycles"],x["workload_acts"],x["guard_issued"],x["app_accesses"])==(cycles,acts,guard,n),"Cross-layer/source disagreement")
    require(n>0 and cycles>0 and x["physically_eligible_intervals"]==0 and not x["physical_mapping_validated"],"Unexpected readiness or counts")
    t=x["timing_ps_per_cycle"]; ns=t/1000
    return {"stage":stage,"case":r["case"],"policy":label,"native_policy":key(r)[1],
        "trace_sha256":r["trace_sha256"],"accesses":n,"tck_ps":t,
        "controller_cycles":cycles,"app_done_cycle":cache["app_done_cycle"] if cache else None,
        "controller_time_ns_per_access":cycles*ns/n,
        "workload_acts":acts,"internal_acts":x["internal_acts"],
        "acts_per_1000_accesses":1000*acts/n,
        "total_acts_per_1000_accesses":1000*(acts+x["internal_acts"])/n,
        "max_closed_open_ns":x["max_closed_workload_cycles"]*ns,
        "max_observed_open_ns":x["max_observed_row_open_cycles"]*ns,
        "observed_open_ns_per_access":x["sum_observed_row_open_cycles"]*ns/n,
        "closed_intervals":x["closed_workload_intervals"],"censored_intervals":x["censored_workload_intervals"],
        "guard_precharges":guard,"guard_precharges_per_1000_accesses":1000*guard/n,
        "cache_hits":cache["hits"] if cache else None,"cache_misses":cache["misses"] if cache else None,
        "cache_hit_pct":100*cache["hits"]/n if cache else None,
        "writebacks":cache["writebacks_completed"] if cache else None,
        "reservation_evictions":cache["reserved_evictions"] if cache else None,
        "reservation_dirty_evictions":cache["reserved_dirty"] if cache else None,
        "peak_reserved_ways":r.get("native_llc",{}).get("llc_peak_reserved_ways",0) if cache else None,
        "physical_disturbance_prediction":None}

def contrast(a,b):
    matched(a,b)
    return {"stage":a["stage"],"case":a["case"],"baseline":a["policy"],"comparison":b["policy"],
        "accesses":a["accesses"],"controller_cycle_change_pct":pct(b["controller_cycles"],a["controller_cycles"]),
        "app_cycle_change_pct":pct(b["app_done_cycle"],a["app_done_cycle"]),
        "workload_act_change_pct":pct(b["workload_acts"],a["workload_acts"]),
        "workload_act_delta_per_1000_accesses":b["acts_per_1000_accesses"]-a["acts_per_1000_accesses"],
        "max_closed_duration_change_pct":pct(b["max_closed_open_ns"],a["max_closed_open_ns"]),
        "max_observed_duration_change_pct":pct(b["max_observed_open_ns"],a["max_observed_open_ns"]),
        "observed_open_per_access_change_pct":pct(b["observed_open_ns_per_access"],a["observed_open_ns_per_access"]),
        "censored_count_baseline":a["censored_intervals"],"censored_count_comparison":b["censored_intervals"],
        "cache_miss_delta":None if a["cache_misses"] is None else b["cache_misses"]-a["cache_misses"],
        "writeback_delta":None if a["writebacks"] is None else b["writebacks"]-a["writebacks"],
        "additional_guard_precharges":b["guard_precharges"]-a["guard_precharges"],
        "lower_max_closed_and_higher_acts":b["max_closed_open_ns"]<a["max_closed_open_ns"] and b["workload_acts"]>a["workload_acts"]}

def run(inputs):
    x=inputs["cross_layer_validation"]
    require(x["analysis_passed"] and not x["physical_model_integration_ready"] and not x["physical_safety_certified"],"Invalid cross-layer gate")
    require(len(x["results"])==43 and len(x["comparisons"])==11,"Incomplete cross-layer data")
    cross={(r["stage"],*key(r)):r for r in x["results"]}
    require(len(cross)==43,"Duplicate cross-layer rows")
    records=[];triads=[];reservation=[]
    for stage,nruns in STAGES.items():
        s=inputs[stage]
        require(s["all_passed"] and len(s["results"])==nruns,"Incomplete "+stage)
        source={key(r):r for r in s["results"]}
        require(len(source)==nruns,"Duplicate source rows")
        for (case,policy),r in source.items():
            label=LABELS[MAIN[stage].index(policy)] if policy in MAIN[stage] else policy
            records.append(record(stage,cross[stage,case,policy],r,label))
        ix={(r["case"],r["native_policy"]):r for r in records if r["stage"]==stage}
        for case in sorted({c for c,p in source}):
            a,b,c=(ix[case,p] for p in MAIN[stage])
            triads.extend((contrast(a,b),contrast(a,c),contrast(b,c)))
            if stage!="native_ordinary_benchmark":
                for policy,shared in (("vtrack",b),("rp",c)):
                    control=ix[case,policy+"_control"];matched(control,shared)
                    reservation.append({"stage":stage,"case":case,"policy":shared["policy"],
                        "control_cycles":control["controller_cycles"],"shared_cycles":shared["controller_cycles"],
                        "controller_cycle_change_pct":pct(shared["controller_cycles"],control["controller_cycles"]),
                        "app_cycle_change_pct":pct(shared["app_done_cycle"],control["app_done_cycle"]),
                        "extra_misses":shared["cache_misses"]-control["cache_misses"],
                        "extra_writebacks":shared["writebacks"]-control["writebacks"],
                        "reservation_evictions":shared["reservation_evictions"],
                        "reservation_dirty_evictions":shared["reservation_dirty_evictions"],
                        "peak_reserved_ways":shared["peak_reserved_ways"]})
    require(len(records)==43 and len(triads)==33 and len(reservation)==10,"Wrong primary comparison size")
    # Cross-check the independent cross-layer paired results.
    prior={(r["stage"],r["case"]):r for r in x["comparisons"]}
    rp=[r for r in triads if (r["baseline"],r["comparison"])==("vtrack","rp_vtrack")]
    for r in rp:
        p=prior[r["stage"],r["case"]]
        require(math.isclose(r["controller_cycle_change_pct"],p["rp_cycle_change_pct"],abs_tol=1e-12)
                and r["accesses"]==p["app_accesses"],"Cross-layer contrast mismatch")
    # Timing ablation is a separate, non-cache experiment. Never combine its
    # delay percentage with the cache-reservation percentage.
    service=inputs["native_llc_service"]
    require(service["all_passed"] and len(service["results"])==24 and not service["measured_llc_latency"],"Service stage invalid")
    ix={(r["case"],r["policy"],r["profile"]):r for r in service["results"]}
    require(len(ix)==24 and all(r["passed"] for r in ix.values()),"Incomplete service ablation")
    timing=[]
    for case,policy in sorted({(k[0],k[1]) for k in ix}):
        a,b=(ix[case,policy,p] for p in ("zero","assumed"))
        require(a["trace_sha256"]==b["trace_sha256"] and a["service"]["service_cycles"]==0,"Unmatched service ablation")
        timing.append({"case":case,"policy":policy,"zero_cycles":a["metrics"]["cycles"],
                       "assumed_cycles":b["metrics"]["cycles"],
                       "controller_cycle_change_pct":pct(b["metrics"]["cycles"],a["metrics"]["cycles"]),
                       "service_budget_cycles":b["service"]["service_cycles"],
                       "blocked_rw_checks":b["service"]["service_blocked_rw_checks"]})
    require(len(timing)==12,"Wrong service contrast count")
    measures=("controller_cycle_change_pct","app_cycle_change_pct","workload_act_change_pct",
              "workload_act_delta_per_1000_accesses","max_closed_duration_change_pct",
              "max_observed_duration_change_pct","observed_open_per_access_change_pct")
    macro=[]
    for stage in (*STAGES,"all_workloads_unweighted"):
        for baseline,comparison in (("unmitigated","vtrack"),("unmitigated","rp_vtrack"),("vtrack","rp_vtrack")):
            subset=[r for r in triads if (stage=="all_workloads_unweighted" or r["stage"]==stage)
                    and (r["baseline"],r["comparison"])==(baseline,comparison)]
            for metric in measures:
                macro.append({"stage":stage,"baseline":baseline,"comparison":comparison,"metric":metric,
                              **describe([r[metric] for r in subset])})
    return {"scope":"validated_ordinary_workload_comparison_only","analysis_passed":True,
            "primary_run_count":len(records),"service_ablation_run_count":len(service["results"]),
            "unique_matched_workloads":len(rp),"rp_lower_max_closed_and_higher_acts_count":sum(r["lower_max_closed_and_higher_acts"] for r in rp),
            "physical_safety_certified":False,"physical_disturbance_prediction":None,
            "physical_model_integration_ready":False,"records":records,"pairwise":triads,
            "reservation_ablation":reservation,"metadata_service_ablation":timing,"macro_statistics":macro,
            "limitations":["Controller completion includes maintenance and cache drain where modeled; application completion is separate.",
            "Synthetic workload groups differ; only matched within-workload percentage contrasts are pooled, unweighted.",
            "Open intervals at experiment end are right-censored; observed durations are not completed durations.",
            "Activation and row-open metrics are distinct logical proxies, not a physical risk score.",
            "Native VTrack is a simulation proxy, not a full reproduction of the paper.",
            "Assumed metadata timing and cache capacity coupling are separate ablations, not additive overhead components."]}
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--review-dir",type=Path)
    p.add_argument("--out",type=Path,default=OUT)
    a=p.parse_args()
    require(not a.out.exists(),"Output already exists; preserve or rename it")
    result=run(read_inputs(a.review_dir))
    a.out.mkdir(parents=True)
    result["evidence_lock_sha256"]=sha(CONFIG.read_bytes())
    (a.out/"summary.json").write_text(json.dumps(result,indent=2,allow_nan=False)+"\n")
    for name in ("records","pairwise","reservation_ablation","metadata_service_ablation","macro_statistics"):
        csv_write(a.out/(name+".csv"),result[name])
    print("PASS: 43 primary runs, 11 matched workloads, 33 contrasts, 10 reservation and 12 timing pairs.")
if __name__=="__main__":main()
