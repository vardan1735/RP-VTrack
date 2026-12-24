"""J06: local integration checks across Groups A–I.

The default suite requires no upstream checkout, Docker, GPU, or device.
Native tests are NOT represented as passed. C++ tests compile only the standalone
observer cores. Run actual native validation separately after resolving tools.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import yaml

from experiments.security_evaluation import evaluate_directory
from experiments.robustness_evaluation import model_diagnostics
from src.analysis.comparison import compare, policy_status
from src.analysis.metrics import classification_counts, digest, fixture_metrics, fraction
from src.ramulator.config_generator import make_smoke_plans
from src.ramulator.runner import NativeBlocked, load_plan, run_native
from src.ramulator.stats_parser import command_counts, parse_stats
from src.traces.event_parser import read_events

ROOT = Path(__file__).resolve().parents[1]


class RamulatorAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)

    def test_deterministic_workload_plans(self):
        a = make_smoke_plans(ROOT, self.path/"first")
        b = make_smoke_plans(ROOT, self.path/"second")
        self.assertEqual(len(a),4)
        for x,y in zip(a,b):
            self.assertEqual(x.read_bytes(),y.read_bytes())
            self.assertEqual((x.parent/"requests.trace").read_bytes(),(y.parent/"requests.trace").read_bytes())
            self.assertEqual(load_plan(x)[0]["requests_in_trace"],2000)

    def test_tampered_request_trace_blocked(self):
        p = make_smoke_plans(ROOT,self.path/"plans")[0]
        with (p.parent/"requests.trace").open("a") as f:
            f.write("LD 0x0\n")
        with self.assertRaises(NativeBlocked):
            load_plan(p)

    def test_unresolved_native_runner_writes_blocked_receipt(self):
        root = self.path/"project"
        root.mkdir()
        lock = yaml.safe_load((ROOT/"tools.lock.yaml").read_text())
        lock["sources"]["ramulator"]["commit"] = None
        (root/"tools.lock.yaml").write_text(yaml.safe_dump(lock))
        plan = make_smoke_plans(ROOT,self.path/"plans")[0]
        result = run_native(root,plan)
        self.assertEqual(result["status"],"blocked")
        self.assertFalse(result["scientific_performance_eligible"])
        self.assertTrue((plan.parent/"run_receipt.json").is_file())

    def test_parser_does_not_substitute_submitted_for_completed(self):
        p = parse_stats({"memory_system":{"controller":{"cycles":100,
                         "num_read_reqs":50,"avg_read_latency":float("nan")}}})
        self.assertIsNone(p["requests_completed"])
        self.assertIsNone(p["bandwidth_bytes_per_second"])
        self.assertIsNone(p["avg_read_latency_cycles_reported"])
        self.assertFalse(p["scientific_performance_eligible"])

    def test_bad_counter_table(self):
        p = self.path/"bad.csv"
        p.write_text("command,count\nACT,1\nACT,2\n")
        with self.assertRaises(ValueError):
            command_counts(p)

    def test_standalone_cpp_observer_cores(self):
        compiler = shutil.which("g++")
        if compiler is None:
            self.skipTest("g++ unavailable: standalone observer tests NOT run")
        for name in ("vtrack_plugin","rp_vtrack_plugin"):
            with self.subTest(observer=name):
                source = ROOT/"src/ramulator_integration"/(name+".cpp")
                binary = self.path/name
                subprocess.run([compiler,"-std=c++17","-Wall","-Wextra","-Werror",
                                "-DRPVTRACK_SELF_TEST",str(source),"-o",str(binary)],
                               timeout=60,check=True,capture_output=True)
                subprocess.run([str(binary)],timeout=10,check=True,capture_output=True)


class IntegratedReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.output = Path(cls.directory.name)/"report"
        result = subprocess.run(
            [sys.executable,"-m","src.analysis.generate_report","--demo","--output",str(cls.output)],
            cwd=ROOT,env={**os.environ,"PYTHONPATH":str(ROOT)},timeout=180,
            capture_output=True,text=True)
        if result.returncode:
            raise RuntimeError(f"fixture report failed: {result.stdout}\n{result.stderr}")
        cls.inputs = cls.output/"fixture_inputs"
        cls.g = cls.inputs/"group_g"
        cls.d = cls.inputs/"group_d"
        cls.f = cls.inputs/"group_f"
        cls.h = cls.inputs/"group_h"
        cls.security = evaluate_directory(cls.g)

    def test_full_fixture_pipeline(self):
        self.assertEqual(self.security["case_count"],7)
        self.assertTrue((self.output/"evaluation_report.md").is_file())
        self.assertEqual(len(list((self.output/"figures").glob("*.png"))),3)
        manifest=json.loads((self.output/"manifest.json").read_text())
        self.assertTrue(all(digest(self.output/path)==value
                            for path,value in manifest["artifact_sha256"].items()))
        self.assertFalse(manifest["scientific_security_eligible"])
        self.assertFalse(manifest["scientific_performance_eligible"])

    def test_only_matched_fixture_pair(self):
        result=compare(self.security,self.d,self.h)
        self.assertEqual(result["matched_timed_fixture_pairs"],1)
        self.assertEqual(result["scientific_performance_pair_count"],0)
        self.assertEqual(result["scientific_security_pair_count"],0)
        self.assertIsNone(result["security_improvement_percent"])
        self.assertIsNone(result["performance_overhead_percent"])

    def test_all_mitigation_native_runs_are_blocked(self):
        result=policy_status(self.h)
        self.assertEqual(result["by_policy"]["unprotected"],{"mock_parser_only":4})
        for policy in ("vtrack_paper_timed","conservative_threshold_and_cap","rp_vtrack_calibrated"):
            self.assertEqual(result["by_policy"][policy],{"blocked":4})

    def test_reject_false_guard_completion(self):
        case=self.g/"case_01"
        a=json.loads((case/"audit.json").read_text())
        a["guard_requests"][0]["closed_ns"]="7"
        with self.assertRaises(ValueError):
            fixture_metrics(a,read_events(case/"events.csv"))

    def test_reject_edited_trace_hash(self):
        with TemporaryDirectory() as tmp:
            target=Path(tmp)/"copy"
            shutil.copytree(self.g,target)
            p=target/"case_00/events.csv"
            p.write_bytes(p.read_bytes()+b"\n")
            with self.assertRaises(ValueError):
                evaluate_directory(target)

    def test_model_coverage_is_not_security_evidence(self):
        result=model_diagnostics(self.f)
        self.assertEqual(result["declared_coverage"],.5)
        self.assertFalse(result["online_policy_validated"])

    def test_reject_edited_model_coverage(self):
        with TemporaryDirectory() as tmp:
            target=Path(tmp)/"copy"
            shutil.copytree(self.f,target)
            p=target/"validation_summary.json"
            result=json.loads(p.read_text())
            result["supported_rows"]=2
            p.write_text(json.dumps(result))
            with self.assertRaises(ValueError):
                model_diagnostics(target)

    def test_undefined_denominator_not_zero_risk(self):
        self.assertIsNone(fraction(0,0))
        m=classification_counts({"tp":3,"tn":4,"fp":1,"fn":2})
        self.assertEqual(m["false_negative_fraction"],.4)
        self.assertEqual(m["false_positive_fraction"],.2)
        self.assertTrue(all(row["actual_bitflips"] is None
                            for row in self.security["cases"]))


if __name__ == "__main__":
    unittest.main()
