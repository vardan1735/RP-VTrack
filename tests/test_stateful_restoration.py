import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from stateful_restoration import evaluate,plan,schedule,HISTORIES,FOLLOWUPS,TOLS,D,P

class TestRestoration(unittest.TestCase):
    def test_fixed_timing(self):
        for h in HISTORIES:
            for f in FOLLOWUPS:
                x=plan(h,f)
                self.assertEqual(len(x),8)
                self.assertEqual([r for _,r in x[3:]],list(range(5)))
                self.assertAlmostEqual(schedule(h,f)[1][0]-schedule(h,f)[0][0],D+P)
    def test_paired_aggregation_fixture(self):
        # Invented voltage bookkeeping fixture only, not a physical model.
        payload={}
        ref=[0.1,1.1]*10
        for tol in TOLS:
            for h in HISTORIES:
                for f in FOLLOWUPS:
                    data=[]
                    for k in range(9):
                        data.append([v+(0.000010 if h=="scan" and k>=3 and
                                        not(f=="readback" and k>=4+i//4) else 0)
                                     for i,v in enumerate(ref)])
                    payload[h,f,tol]=data
        out=evaluate(payload)
        for r in out:
            self.assertAlmostEqual(r["histories"][0]["mean_read_minus_idle_distance_change_uV"],-10)
            self.assertAlmostEqual(r["histories"][1]["mean_read_minus_idle_distance_change_uV"],0)
            self.assertAlmostEqual(r["final_followup_history_interaction_mean_abs_uV"],10)
        payload["scan","readback","1e-6"][0][0]+=0.01
        with self.assertRaises(RuntimeError):evaluate(payload)
if __name__=="__main__":unittest.main()
