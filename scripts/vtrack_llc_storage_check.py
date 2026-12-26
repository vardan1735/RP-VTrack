#!/usr/bin/env python3
"""Run isolated LLC storage diagnostics and write a review artifact."""
from pathlib import Path
import hashlib,io,json,sys,unittest
ROOT=Path.cwd().resolve()
sys.path.insert(0,str(ROOT))
from src.baseline.vtrack_llc import LLCConfig,VTrackLLC
OUT=ROOT/"results/generated/vtrack_llc_storage"

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def snapshot(bits):
    model=VTrackLLC(LLCConfig(counter_bits=bits))
    # Abstract metadata insertion fixture: no DRAM address trace or timings.
    limit=512 if bits<=8 else 200
    for i in range(limit): model.add(i,1)
    filled=model.snapshot()
    if bits>8:
        i=min(model.sets[0].backing)
        model.add(i,1)
        assert model.peek(i)==2
    refill=model.snapshot()
    model.epoch_reset()
    assert model.snapshot()["resident_nonzero_counters"]==0
    assert model.snapshot()["backed_nonzero_counters"]==0
    return {"counter_bits":bits,"geometry":{"sets":model.cfg.sets,"ways":model.cfg.ways,
        "line_bytes":model.cfg.line_bytes,"victim_ids":model.cfg.victim_ids,
        "tag_bits":model.cfg.tag_bits,"rows_per_set":model.cfg.rows_per_set,
        "s1_capacity":model.cfg.s1_capacity,"s2_capacity_per_way":model.cfg.s2_capacity_per_way},
        "filled":filled,"after_refill":refill,"after_epoch_reset":model.snapshot()}

def main():
    if OUT.exists(): raise RuntimeError("Output exists; preserve or rename before rerun")
    OUT.mkdir(parents=True)
    log=io.StringIO()
    suite=unittest.defaultTestLoader.discover(str(ROOT/"tests"),pattern="test_vtrack_llc_storage.py")
    result=unittest.TextTestRunner(stream=log,verbosity=2).run(suite)
    (OUT/"tests.log").write_text(log.getvalue())
    print(log.getvalue(),end="")
    report={"scope":"functional_cache_and_metadata_unit_diagnostics",
        "tests_run":result.testsRun,"failures":len(result.failures),"errors":len(result.errors),
        "passed":result.wasSuccessful() and result.testsRun==9,
        "source_sha256":{p:sha(ROOT/p) for p in ("src/baseline/vtrack_llc.py",
             "tests/test_vtrack_llc_storage.py","scripts/vtrack_llc_storage_check.py")},
        "cycle_accurate":False,"ramulator_integrated":False,"physical_safety_certified":False,
        "limitations":["Abstract backing membership and epoch invalidation",
          "No separate VCT SRAM protection or backing access scheduling",
          "No cache latency, CPU IPC, physical row mapping or online tracker integration"]}
    if report["passed"]:
        report["cases"]=[snapshot(bits) for bits in (7,8,16)]
    (OUT/"summary.json").write_text(json.dumps(report,indent=2)+"\n")
    if not report["passed"]: raise RuntimeError("LLC storage tests failed")
    print("LLC storage check passed:",OUT)
if __name__=="__main__": main()
