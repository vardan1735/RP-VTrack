import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from native_macro_bridge import PROFILES,schedule,end_time,expected_states,transitions,check_pulses

class TestBridge(unittest.TestCase):
    def test_candidate_time(self):
        self.assertEqual(PROFILES["native_macro_candidate"],(32.487,13.328))
        plan=schedule("native_macro_candidate","read_scan")
        self.assertAlmostEqual(plan[1][0]-plan[0][0],45.815)
        self.assertAlmostEqual(end_time("native_macro_candidate","read_scan"),635.445)
    def test_state_history(self):
        x=expected_states("mixed_scan")
        self.assertEqual(x[0],"0101"*5)
        self.assertEqual(x[-1],"0101"+"1010"+"0101"+"1010"+"0101")
    def test_pulse_audit(self):
        data=b"4.97e-7 0\n4.98e-7 2.5\n5.23e-7 2.5\n5.24e-7 0\n"
        p=transitions(data,2.5)
        check_pulses(p,[(498,523)],"WL")
        with self.assertRaises(RuntimeError):check_pulses(p,[(498,524)],"WL")
if __name__=="__main__":unittest.main()
