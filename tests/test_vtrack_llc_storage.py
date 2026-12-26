"""Software metadata unit tests (no DRAM attack sequences)."""
import random
import unittest
from src.baseline.vtrack_llc import LLCConfig,VTrackLLC

class StorageTest(unittest.TestCase):
    def test_reference_geometry(self):
        c=LLCConfig()
        self.assertEqual((c.tag_bits,c.rows_per_set,c.s1_capacity),(9,512,32))
        self.assertEqual(c.s2_capacity_per_way,34)
        self.assertTrue(c.direct)
        self.assertFalse(LLCConfig(counter_bits=16).direct)
        self.assertEqual(VTrackLLC(c).split(512),(1,0))
    def test_reservations_remap_and_restore(self):
        m=VTrackLLC()
        for i in range(512): m.add(i,1+i%3)
        self.assertEqual(m.sets[0].reserved,8)
        self.assertEqual(m.snapshot()["resident_nonzero_counters"],512)
        for i in range(512): self.assertEqual(m.peek(i),1+i%3)
        self.assertEqual([m.stats[f"transition_{a}_to_{b}"] for a,b in ((0,1),(1,2),(2,8))],[1,1,1])
        for i in range(0,512,2): m.clear(i)
        m.verify()
        self.assertEqual(m.sets[0].reserved,8)
        m.epoch_reset()
        self.assertEqual(m.snapshot()["reserved_ways"],0)
        self.assertEqual(m.peek(1),0)
    def test_eight_bit_and_uneven_parity(self):
        c=LLCConfig(counter_bits=8)
        self.assertEqual((c.s1_capacity,c.s2_capacity_per_way),(30,32))
        self.assertTrue(c.direct)
        m=VTrackLLC(c)
        for i in range(33): m.add(2*i)
        self.assertEqual(m.sets[0].reserved,8)
        self.assertEqual(m.stats["transition_2_to_8"],1)
        self.assertEqual(m.peek(64),1)
        m.verify()
    def test_parity_remap(self):
        m=VTrackLLC()
        for i in range(33): m.add(i)
        self.assertEqual(m.sets[0].reserved,2)
        self.assertTrue(all(w==t%2 for t,(w,_) in m.sets[0].counters.items()))
        for i in range(33): self.assertEqual(m.peek(i),1)
    def test_dirty_displacement_and_lru(self):
        m=VTrackLLC()
        # Supply isolated data-cache line fixtures, not a physical trace.
        stride=m.cfg.sets*m.cfg.line_bytes
        self.assertFalse(m.data_access(0,True)); self.assertTrue(m.data_access(0))
        for i in range(1,16): m.data_access(i*stride,False)
        m.add(1)
        self.assertEqual(m.stats["reservation_data_evictions"],1)
        self.assertEqual(m.stats["reservation_dirty_writebacks"],1)
        self.assertFalse(m.data_access(0))
        self.assertEqual(m.stats["data_replacement_evictions"],1)
        m.epoch_reset(); m.verify()
        self.assertTrue(m.data_access(0))
    def test_mm_eviction_refill_reset(self):
        c=LLCConfig(counter_bits=16)
        m=VTrackLLC(c)
        for i in range(200): m.add(i,1+i%3)
        self.assertEqual(m.sets[0].reserved,8)
        self.assertEqual(m.snapshot()["resident_nonzero_counters"],160)
        self.assertEqual(m.snapshot()["backed_nonzero_counters"],40)
        self.assertEqual(m.stats["vct_writebacks"],40)
        x=min(m.sets[0].backing); old=m.peek(x)
        self.assertEqual(m.add(x,1),old+1); self.assertEqual(m.stats["vct_reads"],1)
        y=min(m.sets[0].backing); m.clear(y)
        self.assertEqual(m.peek(y),0); self.assertEqual(m.stats["vct_clear_writes"],1)
        m.verify(); m.epoch_reset(); self.assertEqual(m.peek(x),0)
    def test_mixed_metadata_oracle(self):
        for bits in (7,16):
            m=VTrackLLC(LLCConfig(counter_bits=bits))
            expected={}; rng=random.Random(5)
            for j in range(2500):
                i=rng.randrange(1024)
                if j%9==0:
                    m.clear(i); expected.pop(i,None)
                else:
                    expected[i]=expected.get(i,0)+1
                    self.assertEqual(m.add(i),expected[i])
            for i in range(1024): self.assertEqual(m.peek(i),expected.get(i,0))
            m.verify()
    def test_overflow_fail_closed(self):
        m=VTrackLLC()
        for x in (-1,1<<23):
            with self.assertRaises(ValueError): m.add(x)
        m.add(0,127); snap=m.snapshot()
        with self.assertRaises(OverflowError): m.add(0,1)
        self.assertEqual(m.snapshot(),snap)
    def test_mm_is_deterministic(self):
        a,b=(VTrackLLC(LLCConfig(counter_bits=16,seed=12)) for _ in range(2))
        for v in range(300): a.add(v); b.add(v)
        self.assertEqual(a.sets,b.sets); self.assertEqual(a.snapshot(),b.snapshot())

if __name__=="__main__": unittest.main()
