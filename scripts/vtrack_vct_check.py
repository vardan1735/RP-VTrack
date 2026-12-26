#!/usr/bin/env python3
"""Validate metadata-table adapter and separate SRAM payload/accounting."""
from dataclasses import asdict
from pathlib import Path
import csv,hashlib,io,json,sys,unittest
ROOT=Path.cwd().resolve(); sys.path.insert(0,str(ROOT))
from src.baseline.vtrack_llc import LLCConfig
from src.baseline.vtrack_vct import VTrackVCT,VCTGeometry,MetadataSRAM
OUT=ROOT/"results/generated/vtrack_vct"
FILES=("src/baseline/vtrack_llc.py","src/baseline/vtrack_vct.py",
       "tests/test_vtrack_vct.py","scripts/vtrack_vct_check.py")
def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()
def main():
    if OUT.exists(): raise RuntimeError("Output exists; preserve or rename before rerun")
    OUT.mkdir(parents=True)
    log=io.StringIO()
    suite=unittest.defaultTestLoader.discover(str(ROOT/"tests"),pattern="test_vtrack_vct.py")
    r=unittest.TextTestRunner(stream=log,verbosity=2).run(suite)
    (OUT/"tests.log").write_text(log.getvalue()); print(log.getvalue(),end="")
    report={"scope":"functional_metadata_table_and_sram_fixture",
        "tests_run":r.testsRun,"failures":len(r.failures),"errors":len(r.errors),
        "passed":r.wasSuccessful() and r.testsRun==9,
        "source_sha256":{p:sha(ROOT/p) for p in FILES},
        "ramulator_integrated":False,"cycle_accurate":False,"physical_safety_certified":False}
    if report["passed"]:
        # Isolated table-management transactions; not a DRAM request stream.
        m=VTrackVCT(LLCConfig(counter_bits=16))
        for i in range(200): m.add(i)
        fill=m.snapshot()
        i=min(m.vct.values); m.add(i)
        j=min(m.vct.values); m.clear(j)
        before_reset=m.snapshot()
        with (OUT/"metadata_events.csv").open("w",newline="") as f:
            fields=list(asdict(m.vct.events[0]))
            w=csv.DictWriter(f,fieldnames=fields); w.writeheader()
            w.writerows(asdict(e) for e in m.vct.events)
        traffic_before=m.vct.stats["line_transfer_bytes"]
        m.epoch_reset()
        assert m.vct.stats["line_transfer_bytes"]==traffic_before
        report["table_geometry"]=m.vct.geometry.snapshot()
        report["after_fill"]=fill
        report["after_refill_and_clear"]=before_reset
        report["after_epoch_reset"]=m.snapshot()
        s=MetadataSRAM(VCTGeometry(1<<23,16),fixture_trigger=4)
        s.increment(1,4); s.increment(1,1); pending=s.snapshot()
        row=s.dispatch(); s.complete(row)
        report["separate_sram_fixture"]={"before_service":pending,"after_service":s.snapshot(),
          "logical_vct_events_generated":0}
        report["limitations"]=["Abstract membership and functional ownership; no physical placement",
          "One masked cache-line transfer per backing transaction; no write RMW or bus coalescing",
          "SRAM consumes explicit abstract update events; no inferred physical neighbor mapping",
          "No real command scheduling, VCT epoch clearing implementation or physical safety result"]
    (OUT/"summary.json").write_text(json.dumps(report,indent=2)+"\n")
    if not report["passed"]: raise RuntimeError("VCT test failure")
    print("VCT diagnostics passed:",OUT)
if __name__=="__main__": main()
