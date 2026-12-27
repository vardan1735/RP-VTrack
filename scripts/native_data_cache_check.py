#!/usr/bin/env python3
"""Blocking trace-driven data LLC with optional live VTrack way reservations."""
import argparse,os,subprocess,sys
from pathlib import Path
import native_llc_service_check as service
TIMED=service.TIMED; llc=service.llc; guard=service.guard
ROOT=Path.cwd().resolve(); WORK=ROOT/"external/ramulator2-rpv-data-cache"
OUT=ROOT/"results/generated/native_data_cache"; PROJECT=ROOT/"src/ramulator_integration"
require=service.require; sha=service.sha; read=service.read; dump=service.dump
FE="src/ramulator/frontend/impl/memory_trace/vtrack_cache_trace.cpp"
HEADER="src/ramulator/frontend/impl/memory_trace/vtrack_data_cache.h"
FCMAKE="src/ramulator/frontend/CMakeLists.txt"
IFACES=[service.IFACE,"src/ramulator/controller/i_controller.h","src/ramulator/memory_system/i_memory_system.h"]
BASE="src/ramulator/controller/controller_base.h"
MEM="src/ramulator/memory_system/impl/generic_dram_system.cpp"
CASES=("reused_read","reused_mixed","stream_mixed")
MODES={"bare":(False,0,False),"vtrack_control":(True,0,False),"vtrack_shared":(True,0,True),
       "rp_control":(True,256,False),"rp_shared":(True,256,True)}
def expected_files():
    files=service.expected_files()
    def patch(n,a,b): files[n]=TIMED.patch(files[n],a,b)
    for n in IFACES:
        patch(n,"  virtual bool rpvt_pending() const { return false; }",
          """  virtual bool rpvt_pending() const { return false; }
  virtual int rpvt_reserved_ways(size_t) const { return 0; }
  virtual uint64_t rpvt_reservation_revision() const { return 0; }""")
    patch(BASE,"  bool rpvt_pending() const override {",
      """  int rpvt_reserved_ways(size_t set) const override {
    int n=0;
    for (const auto* p : m_plugins) {
      int r=p->rpvt_reserved_ways(set);
      if (r>n) n=r;
    }
    return n;
  }
  uint64_t rpvt_reservation_revision() const override {
    uint64_t n=0;
    for (const auto* p : m_plugins) n+=p->rpvt_reservation_revision();
    return n;
  }
  bool rpvt_pending() const override {""")
    patch(MEM,"  bool rpvt_pending() const override {",
      """  int rpvt_reserved_ways(size_t set) const override {
    if (m_controllers.size()!=1) throw std::runtime_error("Single channel reservation model required");
    return m_controllers[0]->rpvt_reserved_ways(set);
  }
  uint64_t rpvt_reservation_revision() const override {
    if (m_controllers.size()!=1) throw std::runtime_error("Single channel reservation model required");
    return m_controllers[0]->rpvt_reservation_revision();
  }
  bool rpvt_pending() const override {""")
    patch(llc.HEADER,"  U ids() const { return ids_; }",
      """  int reserved_for_set(U index) const {
    if (index>=sets_count_) throw std::runtime_error("Reservation set out of range");
    auto i=sets_.find(index);return i==sets_.end()?0:i->second.reserved;
  }
  U ids() const { return ids_; }""")
    patch(service.PLUGIN,"  bool rpvt_pending() const override {",
      """  int rpvt_reserved_ways(size_t set) const override { return c_.store.reserved_for_set(set); }
  uint64_t rpvt_reservation_revision() const override {
    const auto& s=c_.store.stats;return s.transition01+s.transition12+s.transition28+s.epochs;
  }
  bool rpvt_pending() const override {""")
    files[FCMAKE]=TIMED.pinned_source(FCMAKE)
    patch(FCMAKE,"  impl/memory_trace/readwrite_trace.cpp","  impl/memory_trace/readwrite_trace.cpp\n  impl/memory_trace/vtrack_cache_trace.cpp")
    files[FE]=(PROJECT/"vtrack_cache_trace.cpp").read_bytes()
    files[HEADER]=(PROJECT/"vtrack_data_cache.h").read_bytes()
    return files
def verify():
    require(subprocess.check_output(["git","-C",str(WORK),"rev-parse","HEAD"],text=True).strip()==TIMED.PIN,"Incorrect pin")
    files=expected_files()
    for n,b in files.items():require((WORK/n).read_bytes()==b,"Patch mismatch: "+n)
    return {n:sha(b) for n,b in files.items()}
def prepare():
    require(not WORK.exists(),"Worktree exists; not overwriting")
    files=expected_files()
    subprocess.run(["git","-C",str(TIMED.UPSTREAM),"worktree","add","--detach",str(WORK),TIMED.PIN],check=True)
    for n,b in files.items():
        p=WORK/n
        if p.exists():require(p.read_bytes().replace(b"\r\n",b"\n")==TIMED.pinned_source(n).replace(b"\r\n",b"\n"),"Unexpected source "+n)
        p.write_bytes(b)
    verify()
def build():
    verify();TIMED.python_version()
    subprocess.run(["cmake","-S",str(WORK),"-B",str(WORK/"build"),"-DCMAKE_BUILD_TYPE=Release",
        "-DRAMULATOR_PYTHON_BINDINGS=ON","-DPython_EXECUTABLE="+sys.executable],check=True)
    subprocess.run(["cmake","--build",str(WORK/"build"),"--parallel","2"],check=True)
    verify()
def workload(case):
    if case=="stream_mixed":return [("ST" if i%3==0 else "LD",i*64) for i in range(8192)]
    return [("ST" if case=="reused_mixed" and (i+p)%3==0 else "LD",i*64)
            for p in range(4) for i in range(2048)]
def trace_bytes(case):return "".join(f"{op} 0x{addr:x}\n" for op,addr in workload(case)).encode()
def analyze(case,mode,stats,rows):
    enabled,target,shared=MODES[mode]; f=stats["frontend"];m=stats["memory_system"];c=m["controller"]
    g,=[p for p in c["controller_plugin"] if p["impl"]=="RPVTrackOpenGuard"]
    vs=[p for p in c["controller_plugin"] if p["impl"]=="RPVTrackLLCService"]
    r=sum(op=="LD" for op,_ in workload(case));w=len(workload(case))-r
    fills=f["fills_completed"];wb=f["writebacks_completed"]
    replay=guard.replay(rows,c["cycles"],target,g["nRAS"],g["nRP"])
    checks={
       "policy":len(vs)==int(enabled) and f["shared_reservations"]==int(shared) and g["target_cycles"]==target,
       "application_conservation":f["app_completed"]==f["app_lookups"]==r+w==f["hits"]+f["misses"] and f["app_reads"]==r and f["app_writes"]==w,
       "fills":f["misses"]==fills==f["fills_issued"]==c["num_read_reqs"]==m["total_num_read_requests"],
       "writebacks":wb==f["writebacks_issued"]==c["num_write_reqs"]==m["total_num_write_requests"]==f["dirty_episodes"]==f["replacement_dirty"]+f["reserved_dirty"]+f["flush_dirty"],
       "dirty_bounds":f["reserved_dirty"]<=f["reserved_evictions"] and f["replacement_dirty"]<=f["replacements"],
       "no_shared_evictions_in_control":bool(shared) or f["reserved_evictions"]==0,
       "drain":fills==c["num_read_reqs_served"]+c["num_read_reqs_forwarded"] and wb==c["num_write_reqs_served"]+c["num_write_reqs_coalesced"] and g["pending_guard"]==g["pending_recovery"]==0,
       "column_commands":sum(x["command"]=="RD" for x in rows)==c["num_read_reqs_served"] and sum(x["command"]=="WR" for x in rows)==c["num_write_reqs_served"],
       "guard_replay":all(g[k]==v for k,v in replay.items()),
       "cycles":0<f["app_done_cycle"]<=f["frontend_cycles"] and c["cycles"]>0,
       "ordinary_only":not any(x["source"]=="-2" for x in rows) if not enabled else vs[0]["fixture_requests"]==0,
    }
    if vs:
        v=vs[0]
        checks["service_drain"]=v["service_remaining"]==0 and v["pending_actions"]==0 and v["completed"]==v["requests"]
        checks["counter_audit"]=v["llc_updates"]==v["increments"] and v["llc_audit_checks"]==v["llc_updates"]+v["llc_clear_requests"]
        checks["direct_only"]=v["llc_direct_mode"]==1 and v["llc_vct_transfer_bytes"]==0
    if not shared:
        checks["control_hit_count"]=f["hits"]==(0 if case=="stream_mixed" else 6144)
    return {"case":case,"mode":mode,"trace_sha256":sha(trace_bytes(case)),"checks":checks,
            "passed":all(checks.values()),"cache":f,"controller_cycles":c["cycles"],
            "guard_precharges":g["guard_issued"],"workload_acts":g["workload_acts"],
            "native_llc":{k:v for k,v in vs[0].items() if k.startswith("llc_")} if vs else {},
            "physical_safety_certified":False}
def worker(case,mode):
    import ramulator as ram
    import ramulator._ramulator as native
    require(Path(native.__file__).resolve().is_relative_to(WORK/"python"),"Wrong native module")
    enabled,target,shared=MODES[mode]
    dst=OUT/"runs"/case/mode;dst.mkdir(parents=True)
    tr=OUT/"traces"/(case+".trace")
    require(tr.read_bytes()==trace_bytes(case),"Trace changed")
    f={"impl":"RPVTrackCacheTrace","clock_ratio":1,"path":str(tr),"shared_reservations":shared}
    dram=ram.dram.DDR4(org_preset="DDR4_8Gb_x8",timing_preset="DDR4_2400R",rank=1)
    plugins=[ram.controller_plugin.CmdTraceRecorder(path=str(dst/"commands.csv"))]
    if enabled:plugins.append({"impl":"RPVTrackLLCService","fixture_once":False,"service_profile":1})
    plugins.append({"impl":"RPVTrackOpenGuard","target_cycles":target})
    ctrl=ram.controller.GenericDDR(dram=dram,scheduler=ram.scheduler.FRFCFS(),
        refresh_manager=ram.refresh_manager.AllBank(),row_policy=ram.row_policy.Open(),
        addr_mapper=ram.addr_mapper.RoBaRaCoCh(),controller_plugins=plugins)
    mem=ram.memory_system.GenericDRAM(clock_ratio=1,controllers=[ctrl],channel_mapper=ram.channel_mapper.CacheLineInterleave())
    sim=ram.Simulation(f,mem);sim.run();stats=sim.stats;sim.finalize()
    dump(dst/"stats.json",stats)
    res=analyze(case,mode,stats,guard.read_commands(dst/"commands.csv.ch0"))
    dump(dst/"receipt.json",res);require(res["passed"],str(res["checks"]))
def run():
    TIMED.python_version();src=verify()
    prior=read(service.OUT/"summary.json")
    require(prior["all_passed"] and len(prior["results"])==24 and prior["patched_sources_sha256"]==service.verify()
            and prior["native_library_sha256"]==sha((service.WORK/"libramulator.so").read_bytes()),"Prior service build not verified")
    lib=WORK/"libramulator.so";require(lib.is_file(),"Build first")
    require(not OUT.exists(),"Output exists; preserve/rename before rerun")
    OUT.mkdir(parents=True);(OUT/"logs").mkdir();(OUT/"traces").mkdir()
    exe=OUT/"cache_test"
    with (OUT/"cache_test.log").open("w") as log:
        subprocess.run(["g++","-std=c++20","-Wall","-Wextra","-Werror","-I",str(PROJECT),
            str(ROOT/"tests/vtrack_data_cache_test.cpp"),"-o",str(exe)],check=True,stdout=log,stderr=subprocess.STDOUT)
        subprocess.run([str(exe)],check=True,stdout=log,stderr=subprocess.STDOUT)
    exe.unlink()
    for case in CASES:(OUT/"traces"/(case+".trace")).write_bytes(trace_bytes(case))
    results=[];env={**os.environ,"PYTHONPATH":str(WORK/"python")}
    for case in CASES:
        for mode in MODES:
            log=OUT/"logs"/f"{case}_{mode}.log"
            with log.open("w") as f:
                p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"worker",case,mode],env=env,stdout=f,stderr=subprocess.STDOUT,timeout=240)
            require(p.returncode==0,f"Inspect {log}")
            results.append(read(OUT/"runs"/case/mode/"receipt.json"))
            dump(OUT/"partial_results.json",results);print(case,mode,"PASS",flush=True)
    ix={(r["case"],r["mode"]):r for r in results};comparison=[]
    for case in CASES:
        for policy in ("vtrack","rp"):
            a,b=(ix[case,policy+"_"+m] for m in ("control","shared"))
            comparison.append({"case":case,"policy":policy,"control_cycles":a["controller_cycles"],"shared_cycles":b["controller_cycles"],
               "cycle_change_pct":100*(b["controller_cycles"]/a["controller_cycles"]-1),
               "control_misses":a["cache"]["misses"],"shared_misses":b["cache"]["misses"],
               "reserved_evictions":b["cache"]["reserved_evictions"],"reserved_dirty":b["cache"]["reserved_dirty"]})
    dump(OUT/"summary.json",{"scope":"blocking_trace_data_LLC_with_live_reservations","pin":TIMED.PIN,
        "patched_sources_sha256":src,"native_library_sha256":sha(lib.read_bytes()),
        "prior_service_summary_sha256":sha((service.OUT/"summary.json").read_bytes()),"script_sha256":sha(Path(__file__).read_bytes()),
        "all_passed":True,"standalone_test_passed":True,"results":results,"comparison":comparison,
        "reservation_displacement_observed":any(r["reserved_evictions"] for r in comparison),
        "physical_safety_certified":False,"cpu_ipc_modeled":False})
    print("Data LLC diagnostics passed",OUT)
def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("action",choices=("prepare","build","run","worker"))
    p.add_argument("case",nargs="?",choices=CASES);p.add_argument("mode",nargs="?",choices=MODES)
    a=p.parse_args()
    if a.action=="worker":worker(a.case,a.mode)
    else:{"prepare":prepare,"build":build,"run":run}[a.action]()
if __name__=="__main__":main()
