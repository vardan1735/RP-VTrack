"""Interface tests for logical duration reconstruction and fail-closed output."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from cross_layer_validation import classify,duration_bin,replay

class TestCrossLayer(unittest.TestCase):
    def test_classification(self):
        self.assertEqual([classify(0,0),classify(1,0),classify(2,0),classify(0,1),classify(1,1)],
                         ["no_column","single_read","multiple_reads","write_only","mixed_read_write"])
        self.assertEqual([duration_bin(t,(25,43)) for t in (24,25,43,44)],["below","within","within","above"])
    def test_replay_does_not_infer_physical_mapping(self):
        rows=[["1","ACT","0","0","0","0","0","-1","0","0"],
              ["2","RD","0","0","0","0","0","0","0","0"],
              ["40","PREpb","0","0","0","0","0","-1","-1","0"]]
        controller={"cycles":40,"num_read_reqs_served":1,"num_write_reqs_served":0}
        guard={"tck_ps":833,"nRAS":39,"nRP":16,"target_cycles":0,
               "workload_acts":1,"internal_acts":0,"closed_workload_intervals":1,
               "censored_workload_intervals":0,"sum_closed_workload_cycles":39,
               "max_closed_workload_cycles":39,"closed_over_target":0,
               "max_censored_workload_cycles":0,"guard_issued":0,"guard_redundant":0}
        r=replay(rows,controller,guard,{"plateau":(25000,43000)})
        self.assertEqual(r["numerical_duration_overlap_only"]["plateau"]["single_read"]["within"],1)
        self.assertFalse(r["physical_mapping_validated"])
        self.assertEqual(r["physically_eligible_intervals"],0)
        with self.assertRaises(RuntimeError):
            replay(rows,controller,{**guard,"workload_acts":2},{"plateau":(25000,43000)})
if __name__=="__main__":unittest.main()
