"""J04: Group F arithmetic, coverage, held-out partition and scope tests."""
from dataclasses import replace
import unittest

from experiments.develop_model import mock_dataset
from src.model.analytical_model import LookupModel, Target, UnsupportedCondition
from src.model.parameter_fitting import assert_disjoint, fit_lookup
from src.model.model_validation import evaluate
from src.model.sensitivity_analysis import observed_axis_contrasts, leave_one_draw_stability


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.data = mock_dataset()
        self.target = Target()
        self.model = fit_lookup(self.data.calibration, self.target, backend="mock",
                                scope=self.data.scope)

    def test_exact_grid(self):
        c = self.data.calibration[0].condition
        pred = self.model.predict(c)
        self.assertAlmostEqual(pred.value, .06)
        self.assertEqual(pred.mode, "exact_grid")
        self.assertEqual(pred.minimum_draw_count, 2)

    def test_complete_grid_interpolation(self):
        pred = self.model.predict(self.data.validation[0].condition)
        self.assertAlmostEqual(pred.value, .12)
        self.assertEqual(pred.mode, "local_multilinear")

    def test_unsupported_distance_and_temperature(self):
        c = self.data.validation[0].condition
        for alternate in (replace(c, distance=2), replace(c, temperature_C=10.0)):
            with self.subTest(condition=alternate):
                with self.assertRaises(UnsupportedCondition):
                    self.model.predict(alternate)

    def test_no_extrapolation(self):
        c = self.data.validation[0].condition
        with self.assertRaises(UnsupportedCondition):
            self.model.predict(replace(c, tAggOn_ns=7.0))

    def test_incomplete_interpolation_rejected(self):
        nodes = self.model.nodes[:-1]
        incomplete = LookupModel(self.target, nodes, training_backend="mock",
                                 training_scope=self.data.scope)
        with self.assertRaises(UnsupportedCondition):
            incomplete.predict(self.data.validation[0].condition)

    def test_roundtrip(self):
        serialized = self.model.to_dict()
        self.assertEqual(LookupModel.from_dict(serialized).to_dict(), serialized)

    def test_draw_weighting_not_cell_weighting(self):
        base = self.data.calibration[0]
        samples = [replace(base, target_value=0., cell_id=f"cell{i}") for i in range(3)]
        samples.append(replace(base, parameter_draw_id="independent_draw", target_value=10.))
        m = fit_lookup(samples, self.target, backend="mock", scope=self.data.scope)
        self.assertEqual(m.predict(base.condition).value, 5.)

    def test_partition_and_backend_mixing_rejected(self):
        for samples in ([*self.data.calibration, self.data.validation[0]],
                        [replace(self.data.calibration[0], backend="xyce")]):
            with self.subTest():
                with self.assertRaises(ValueError):
                    fit_lookup(samples, self.target, backend="mock", scope=self.data.scope)

    def test_partition_identity_overlap_rejected(self):
        for category in ("family", "draw", "run", "case"):
            with self.subTest(category=category):
                with self.assertRaises(ValueError):
                    assert_disjoint([(category,"same","calibration"),(category,"same","validation")])

    def test_duplicate_training_record_rejected(self):
        sample = self.data.calibration[0]
        with self.assertRaises(ValueError):
            fit_lookup([sample,sample], self.target, backend="mock", scope=self.data.scope)

    def test_holdout_coverage_and_unknown_classification(self):
        result, rows = evaluate(self.model, self.data.validation, allow_mock=True)
        self.assertEqual(len(rows), 2)
        self.assertEqual(result["supported_rows"], 1)
        self.assertEqual(result["declared_validation_coverage"], .5)
        self.assertIsNone(result["readout_classification"]["false_negative_fraction_among_classified_positives"])
        self.assertFalse(result["offline_accepted"])
        self.assertFalse(result["online_policy_ready"])

    def test_mock_not_scientific_validation(self):
        with self.assertRaises(ValueError):
            evaluate(self.model, self.data.validation)

    def test_sensitivity_not_physical_inference(self):
        self.assertTrue(observed_axis_contrasts(self.model))
        stable = leave_one_draw_stability(self.data.calibration, backend="mock")
        self.assertEqual(len(stable), len(self.model.nodes))
        self.assertTrue(all(record["draw_count"] == 2 for record in stable))


if __name__ == "__main__":
    unittest.main()
