#!/usr/bin/env python3
"""Fixed ordinary array working-set sweep using the validated native cache build.

No DRAM row selection, disturbance traces, threshold search, or physical safety
claims. The workload size is defined only by LLC capacity.
"""
from pathlib import Path
import argparse
import os
import subprocess
import sys
import native_data_cache_check as base

ROOT=Path.cwd().resolve()
OUT=ROOT/"results/generated/native_cache_pressure"
PRIOR=base.OUT
MODES=base.MODES
CASES={"full_mixed":(16,True),"over_capacity_read":(18,False)}
LINE=64
CACHE_LINES=16*1024*1024//LINE
require=base.require
sha=base.sha
read=base.read
dump=base.dump
original_analyze=base.analyze

def workload(case):
    mib,mixed=CASES[case]
    n=mib*1024*1024//LINE
    return [("ST" if mixed and (i+p)%3==0 else "LD",i*LINE)
            for p in range(2) for i in range(n)]

def trace_bytes(case):
    return "".join(f"{op} 0x{addr:x}\n" for op,addr in workload(case)).encode()

def control_expected(case):
    mib,mixed=CASES[case]
    n=mib*1024*1024//LINE
    # Uniform set occupancy, sequential full-array scan, deterministic LRU.
    hits=n if n<=CACHE_LINES else 0
    misses=2*n-hits
    dirty=sum(i%3 in (0,2) for i in range(n)) if mixed else 0
    return {"hits":hits,"misses":misses,"replacements":max(0,misses-CACHE_LINES),
            "writebacks_completed":dirty,"reserved_evictions":0,"replacement_dirty":0,
            "flush_dirty":dirty}

def analyze(case,mode,stats,rows):
    # Reuse prior source's command/guard replay and conservation checks.
    # Replace only the earlier 8,192-access control hit-count assertion.
    r=original_analyze(case,mode,stats,rows)
    f=r["cache"]
    checks=r["checks"]
    if not MODES[mode][2]:
        expected=control_expected(case)
        checks["control_hit_count"]=f["hits"]==expected["hits"]
        checks["control_capacity_oracle"]=all(f[k]==v for k,v in expected.items())
    checks["read_only_no_dirty"]=CASES[case][1] or f["dirty_episodes"]==f["writebacks_completed"]==0
    checks["reservation_displacement_bound"]=f["reserved_evictions"]<=f["fills_completed"]
    r["passed"]=all(checks.values())
    r["working_set_mib"]=CASES[case][0]
    r["passes"]=2
    return r

def configure_base():
    base.OUT=OUT
    base.workload=workload
    base.trace_bytes=trace_bytes
    base.analyze=analyze

def load_result(case,mode):
    d=OUT/"runs"/case/mode
    # Reconstruct receipts rather than trusting a cached success flag.
    require((d/"receipt.json").is_file(),"Missing receipt")
    result=analyze(case,mode,read(d/"stats.json"),base.guard.read_commands(d/"commands.csv.ch0"))
    require(result["passed"] and result==read(d/"receipt.json"),"Receipt mismatch: "+case+"/"+mode)
    return result

def run():
    base.TIMED.python_version()
    src=base.verify()
    prior=read(PRIOR/"summary.json")
    lib=base.WORK/"libramulator.so"
    require(prior["all_passed"] and len(prior["results"])==15
            and prior["patched_sources_sha256"]==src
            and prior["native_library_sha256"]==sha(lib.read_bytes())
            and prior["script_sha256"]==sha(Path(base.__file__).read_bytes()),
            "Prior data-cache build or source changed; preserve the validated build")
    oracle=ROOT/"tests/native_cache_pressure_oracle_test.cpp"
    manifest={"pin":base.TIMED.PIN,"oracle_sha256":sha(oracle.read_bytes()),"patched_sources_sha256":src,
              "native_library_sha256":prior["native_library_sha256"],
              "prior_summary_sha256":sha((PRIOR/"summary.json").read_bytes()),
              "script_sha256":sha(Path(__file__).read_bytes()),
              "trace_hashes":{c:sha(trace_bytes(c)) for c in CASES},
              "modes":{m:list(v) for m,v in MODES.items()},
              "cases":{c:list(v) for c,v in CASES.items()}}
    if OUT.exists():
        require((OUT/"manifest.json").is_file() and read(OUT/"manifest.json")==manifest,
                "Existing output belongs to a different experiment; preserve or rename it")
        require(not (OUT/"summary.json").exists(),"Experiment is already complete")
    else:
        OUT.mkdir(parents=True)
        (OUT/"logs").mkdir()
        (OUT/"traces").mkdir()
        dump(OUT/"manifest.json",manifest)
    exe=OUT/"capacity_oracle"
    with (OUT/"capacity_oracle.log").open("w") as log:
        subprocess.run(["g++","-std=c++20","-O2","-Wall","-Wextra","-Werror",
            "-I",str(base.PROJECT),str(oracle),"-o",str(exe)],
            check=True,stdout=log,stderr=subprocess.STDOUT)
        subprocess.run([str(exe)],check=True,stdout=log,stderr=subprocess.STDOUT)
    exe.unlink()
    for case in CASES:
        p=OUT/"traces"/(case+".trace")
        if not p.exists():p.write_bytes(trace_bytes(case))
        require(sha(p.read_bytes())==manifest["trace_hashes"][case],"Trace mismatch: "+case)
    results=[]
    env={**os.environ,"PYTHONPATH":str(base.WORK/"python")}
    for case in CASES:
        for mode in MODES:
            dst=OUT/"runs"/case/mode
            log=OUT/"logs"/f"{case}_{mode}.log"
            if (dst/"receipt.json").exists():
                result=load_result(case,mode)
                print(case,mode,"PASS (verified existing run)",flush=True)
            else:
                # Preserve any interrupted worker's files rather than overwrite.
                if dst.exists():
                    n=0
                    while dst.with_name(dst.name+f".interrupted{n}").exists():n+=1
                    dst.rename(dst.with_name(dst.name+f".interrupted{n}"))
                with log.open("a") as f:
                    p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"worker",case,mode],
                        env=env,stdout=f,stderr=subprocess.STDOUT,timeout=1200)
                require(p.returncode==0,f"Worker failed: inspect {log}")
                result=load_result(case,mode)
                print(case,mode,"PASS",flush=True)
            results.append(result)
            dump(OUT/"partial_results.json",results)
    ix={(r["case"],r["mode"]):r for r in results}
    comparison=[]
    for case in CASES:
        for policy in ("vtrack","rp"):
            a,b=(ix[case,policy+"_"+m] for m in ("control","shared"))
            f,g=a["cache"],b["cache"]
            comparison.append({"case":case,"policy":policy,
                "working_set_mib":a["working_set_mib"],
                "control_cycles":a["controller_cycles"],"shared_cycles":b["controller_cycles"],
                "controller_cycle_change_pct":100*(b["controller_cycles"]/a["controller_cycles"]-1),
                "control_app_cycles":f["app_done_cycle"],"shared_app_cycles":g["app_done_cycle"],
                "control_misses":f["misses"],"shared_misses":g["misses"],
                "extra_misses":g["misses"]-f["misses"],
                "control_writebacks":f["writebacks_completed"],"shared_writebacks":g["writebacks_completed"],
                "reserved_evictions":g["reserved_evictions"],"reserved_dirty":g["reserved_dirty"],
                "replacement_evictions":g["replacements"],"reserved_ways":b["native_llc"]["llc_peak_reserved_ways"]})
    dump(OUT/"summary.json",{**manifest,"scope":"ordinary_array_capacity_pressure",
        "all_passed":True,"standalone_oracle_passed":True,"results":results,"comparison":comparison,
        "reservation_effect_observed":any(r["extra_misses"]!=0 or r["reserved_evictions"] for r in comparison),
        "physical_safety_certified":False,"cpu_ipc_modeled":False})
    print("Capacity-pressure evaluation passed:",OUT)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("run","worker"))
    p.add_argument("case",nargs="?",choices=CASES)
    p.add_argument("mode",nargs="?",choices=MODES)
    a=p.parse_args()
    configure_base()
    if a.action=="worker":
        require(a.case and a.mode,"Worker requires case and mode")
        base.worker(a.case,a.mode)
    else:run()

if __name__=="__main__":main()
