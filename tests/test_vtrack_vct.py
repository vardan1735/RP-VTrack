import random,unittest
from src.baseline.vtrack_llc import LLCConfig,VTrackLLC
from src.baseline.vtrack_vct import VCTGeometry,VCT,MetadataSRAM,VTrackVCT

class VCTTest(unittest.TestCase):
    def test_paper_payload_geometry(self):
        g=VCTGeometry(1<<23,16)
        self.assertEqual(g.table_bytes,16*1024*1024)
        self.assertEqual(g.metadata_rows,2048)
        self.assertEqual(g.sram_bits,32768)
        self.assertEqual(g.locate(0),(0,0,0))
        self.assertEqual(g.locate(g.victim_ids-1),(g.table_bytes-2,g.table_bytes-64,2047))
    def test_padded_entry(self):
        self.assertEqual(VCTGeometry(1024,24).entry_bytes,4)
        with self.assertRaises(ValueError): VCTGeometry(1000,16)
    def test_direct_no_vct_traffic(self):
        x=VTrackVCT()
        for i in range(512): x.add(i)
        self.assertEqual(x.snapshot()["vct"]["events"],0)
    def test_metadata_transactions(self):
        x=VTrackVCT(LLCConfig(counter_bits=16))
        for i in range(200): x.add(i)
        self.assertEqual(x.vct.stats["writeback"],40)
        k=min(x.vct.values); x.add(k)
        self.assertEqual(x.peek(k),2)
        self.assertEqual(x.vct.stats["refill"],1)
        self.assertEqual(x.vct.stats["writeback"],41)
        k=min(x.vct.values); x.clear(k)
        self.assertEqual(x.peek(k),0)
        self.assertEqual(x.vct.stats["clear"],1)
        self.assertEqual(x.vct.stats["line_transfer_bytes"],43*64)
        self.assertEqual(x.vct.snapshot()["metadata_sram"]["nonzero_counters"],0)
        x.verify()
    def test_epoch_invalidation(self):
        x=VTrackVCT(LLCConfig(counter_bits=16))
        for i in range(200): x.add(i)
        old=x.vct.stats["line_transfer_bytes"]
        x.epoch_reset(); x.verify()
        self.assertFalse(x.vct.values); self.assertEqual(x.vct.epoch,1)
        self.assertEqual(x.vct.stats["line_transfer_bytes"],old)
        self.assertFalse(x.vct.snapshot()["physical_reset_implemented"])
    def test_sram_nonrecursive_pending(self):
        # Directly injected abstract updates, not a DRAM trace.
        v=VCT(VCTGeometry(1<<23,16)); s=MetadataSRAM(v.geometry,fixture_trigger=4)
        s.increment(1,4); s.increment(1,1)
        self.assertEqual(s.snapshot()["pending"],1)
        self.assertEqual(s.stats["deduplicated"],1)
        self.assertEqual(s.dispatch(),1)
        s.epoch_reset()
        self.assertEqual(s.snapshot()["pending"],1)
        s.complete(1)
        self.assertEqual(s.snapshot()["pending"],0)
        self.assertEqual(v.snapshot()["events"],0)
    def test_no_fabricated_reads(self):
        v=VCT(VCTGeometry(1024,16))
        with self.assertRaises(RuntimeError): v.refill(0)
        with self.assertRaises(RuntimeError): v.clear(0)
        self.assertEqual(v.snapshot()["events"],0)
        v.writeback(7,5); self.assertEqual(v.refill(7),5)
        with self.assertRaises(RuntimeError): v.refill(7)
        self.assertEqual(v.snapshot()["events"],2)
    def test_parent_equivalence(self):
        c=LLCConfig(counter_bits=16,seed=17)
        a,b=VTrackLLC(c),VTrackVCT(c); rng=random.Random(7)
        for j in range(2000):
            row=rng.randrange(1024)
            if j%7==0: a.clear(row); b.clear(row)
            else: self.assertEqual(a.add(row),b.add(row))
        for row in range(1024): self.assertEqual(a.peek(row),b.peek(row))
        self.assertEqual(a.sets,b.sets)
        self.assertEqual(a.stats,b.stats)
        b.verify()
    def test_invalid_operations_fail_closed(self):
        x=VTrackVCT(LLCConfig(counter_bits=16))
        x.add(0,65535); before=x.snapshot()
        with self.assertRaises(OverflowError): x.add(0)
        self.assertEqual(x.snapshot(),before)
        s=x.vct.sram
        with self.assertRaises(ValueError): s.increment(-1)
        with self.assertRaises(RuntimeError): s.complete(0)
        self.assertEqual(s.snapshot()["pending"],0)
if __name__=="__main__":unittest.main()
