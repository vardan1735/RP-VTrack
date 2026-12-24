"""J03: electrical adapter and parser tests using authored arithmetic tables.

No Docker/Xyce execution or physical DRAM measurement is asserted here.
"""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import ast
import shutil
import unittest

import numpy as np
import yaml

from src.electrical.circuit_adapter import (
    ElectricalBlocked, HybridAdapter, patch_mc_config, safe_child,
)
from src.electrical.circuit_runner import discover_outputs
from src.electrical.waveform_parser import (
    WaveformError, WaveformSpec, parse_waveform, read_variation_table,
)
from src.electrical.disturbance_metrics import CellContext, Readout, quantify, summarize_readouts

ROOT = Path(__file__).resolve().parents[1]


class ElectricalTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.spec = WaveformSpec.from_dict({
            "format": "csv", "time_column": "time", "time_unit": "ps",
            "time_evidence": "invented unit conversion fixture",
            "signals": {
                "cell": {"column": "v", "quantity": "voltage", "unit": "mV", "evidence": "fixture"},
                "component": {"column": "i", "quantity": "current", "unit": "nA", "evidence": "fixture"},
            },
        })
        self.context = CellContext("fixture", "family", "draw", "validation",
                                   "sample", "cell", 1, 0.0, 0.0, 2.0)

    def wave(self, name="fixture.csv", values=(1000, 900, 800)):
        p = self.path / name
        p.write_text("time,v,i\n" + "".join(f"{t},{v},2\n" for t, v in zip((0,1000,2000),values)))
        return parse_waveform(p, self.spec)

    def test_waveform_explicit_units(self):
        w = self.wave()
        np.testing.assert_allclose(w.time_ns, [0, 1, 2])
        np.testing.assert_allclose(w.signal("cell", "voltage"), [1, .9, .8])
        np.testing.assert_allclose(w.signal("component", "current"), [2e-9]*3)
        self.assertFalse(w.time_ns.flags.writeable)

    def test_duplicate_or_nonfinite_time_rejected(self):
        for text in ("time,v,i\n0,1000,2\n0,900,2\n",
                     "time,v,i\n0,1000,2\n1000,nan,2\n",
                     "time,v\n0,1000\n1000,900\n"):
            with self.subTest(table=text):
                p = self.path / "bad.csv"
                p.write_text(text)
                with self.assertRaises(WaveformError):
                    parse_waveform(p, self.spec)

    def test_prn_table_footer(self):
        path = self.path / "mock.prn"
        path.write_text("time v i\n0 1000 2\n1000 900 2\nEnd of Xyce(TM) Simulation\n")
        w = parse_waveform(path, replace(self.spec, format="xyce_prn"))
        self.assertEqual(len(w.time_ns), 2)

    def test_no_readout_inferred_from_voltage(self):
        result = quantify(self.context, self.wave(), "cell")
        self.assertAlmostEqual(result["signed_total_voltage_degradation_V"], .2)
        self.assertEqual(result["readout_status"], "missing")
        self.assertIsNone(result["hcfirst"])
        self.assertIsNone(result["signed_excess_voltage_degradation_V"])

    def test_matched_retention_and_component_units(self):
        control = self.wave("control.csv", (1000, 975, 950))
        result = quantify(self.context, self.wave(), "cell", control=control,
                          control_context=replace(self.context, case_id="retention"),
                          capacitance_F=2e-15, capacitance_evidence="invented capacitor",
                          current_signal="component", charge_degradation_sign=1,
                          current_evidence="invented component polarity")
        self.assertAlmostEqual(result["signed_excess_voltage_degradation_V"], .15)
        self.assertAlmostEqual(result["signed_total_capacitor_degradation_C"] / 1e-15, .4)
        self.assertAlmostEqual(result["signed_component_current_integral_C"] / 1e-18, 4)

    def test_mismatched_retention_rejected(self):
        with self.assertRaises(ValueError):
            quantify(self.context, self.wave(), "cell", control=self.wave("control.csv"),
                     control_context=replace(self.context, parameter_draw_id="other"))

    def test_waveform_window_outside_data_rejected(self):
        with self.assertRaises(WaveformError):
            quantify(replace(self.context, end_ns=3), self.wave(), "cell")

    def test_censor_nonflip_and_missing_not_counted_as_nonflip(self):
        wave = self.wave()
        a = quantify(self.context, wave, "cell", readout=Readout("nonflip", 2, None),
                     readout_evidence="invented readout")
        b = quantify(replace(self.context, cell_id="other"), wave, "cell")
        summary = summarize_readouts([a,b])
        self.assertTrue(a["hcfirst_right_censored"])
        self.assertEqual(a["hcfirst_censor_count"], 2)
        self.assertEqual(summary["valid_observed_cells"], 1)
        self.assertEqual(summary["missing_cells"], 1)
        self.assertIsNone(summarize_readouts([b])["ber_among_valid_observed_cells"])

    def test_duplicate_cell_rejected(self):
        a = quantify(self.context, self.wave(), "cell")
        with self.assertRaises(ValueError):
            summarize_readouts([a,a])

    def test_config_patch_preserves_calibration_ast(self):
        source = 'MONTE_CARLO_CONFIG = {"samples": 2, "name": "mock"}\nVARIATION_CONFIG = {"x": {"mean": 1.0}}\n'
        updated = patch_mc_config(source, {"samples": 4})
        before, after = ast.parse(source), ast.parse(updated)
        self.assertEqual(ast.dump(before.body[1]), ast.dump(after.body[1]))
        self.assertEqual(ast.literal_eval(after.body[0].value)["samples"], 4)
        with self.assertRaises(ElectricalBlocked):
            patch_mc_config(source, {"unknown": 1})
        with self.assertRaises(ElectricalBlocked):
            patch_mc_config(source, {"samples": True})

    def test_no_path_escape_or_symlink(self):
        with self.assertRaises(ValueError):
            safe_child(self.path, "../outside")
        link = self.path / "alias"
        target = self.path / "target"
        target.write_text("fixture")
        link.symlink_to(target)
        with self.assertRaises(ValueError):
            safe_child(self.path, "alias")

    def test_unresolved_upstream_and_image_blocked(self):
        (self.path / "config").mkdir()
        shutil.copyfile(ROOT / "config/electrical.yaml", self.path / "config/electrical.yaml")
        cfg = yaml.safe_load((ROOT / "tools.lock.yaml").read_text())
        cfg["sources"]["hybrid"]["commit"] = None
        cfg["docker"]["digest"] = None
        (self.path / "tools.lock.yaml").write_text(yaml.safe_dump(cfg))
        adapter = HybridAdapter.load(self.path)
        with self.assertRaises(ElectricalBlocked):
            _ = adapter.commit
        with self.assertRaises(ElectricalBlocked):
            _ = adapter.image
        with self.assertRaises(ElectricalBlocked):
            adapter.verify_plugin()

    def test_documented_output_discovery_and_ambiguity(self):
        cfg = yaml.safe_load((ROOT / "config/electrical.yaml").read_text())
        folder = self.path / "MC_fixture"
        (folder / "waveforms").mkdir(parents=True)
        table = folder / "varation_table.csv"
        table.write_text("sample,value\na,3\n")
        (folder / "waveforms/mock.csv").write_text("time,v\n0,1\n1,0\n")
        self.assertEqual(read_variation_table(table), [{"sample": "a", "value": "3"}])
        outputs = discover_outputs(self.path, cfg)
        self.assertEqual(len(outputs), 1)
        self.assertEqual(len(outputs[0]["waveforms"]), 1)
        (folder / "variation_table.csv").write_text("sample,value\na,3\n")
        with self.assertRaises(RuntimeError):
            discover_outputs(self.path, cfg)


if __name__ == "__main__":
    unittest.main()
