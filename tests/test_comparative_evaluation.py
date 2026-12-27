import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from comparative_evaluation import pct,describe,matched

class TestComparativeEvaluation(unittest.TestCase):
    def test_percent_change_is_directional(self):
        self.assertAlmostEqual(pct(110,100),10)
        self.assertAlmostEqual(pct(100,110),-100/11)
        self.assertIsNone(pct(1,0))
        self.assertIsNone(pct(None,1))
    def test_missing_data_is_not_zero(self):
        self.assertEqual(describe([None,2,4]),{"n":2,"min":2,"max":4,"mean":3,"median":3})
        self.assertEqual(describe([None]),{"n":0,"min":None,"max":None,"mean":None,"median":None})
    def test_matching_contract(self):
        x={"trace_sha256":"a","accesses":4,"tck_ps":833}
        matched(x,x.copy())
        for k,v in [("trace_sha256","b"),("accesses",5),("tck_ps",834)]:
            with self.assertRaises(RuntimeError):matched(x,{**x,k:v})
if __name__=="__main__":unittest.main()
