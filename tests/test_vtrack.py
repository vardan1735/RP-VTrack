"""J02: paper-reference arithmetic and explicitly timed fixture queue tests."""
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import unittest

from experiments.reproduce_vtrack import check_reference_vectors, regression_checks, run_case
from src.baseline.mitigation import MitigationQueue
from src.baseline.spatial_model import SyntheticNeighborhood, SpatialModel
from src.baseline.vtrack import VTrackConfig
from src.traces.timing_validator import fixture_profile
from src.traces.trace_generator import generate_case

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/vtrack.yaml"
D = Decimal


class VTrackTests(unittest.TestCase):
    def test_reference_vectors(self):
        self.assertEqual(len(check_reference_vectors(CONFIG)), 3)

    def test_previous_regression_contract(self):
        self.assertTrue(regression_checks())

    def test_exact_normalized_counter(self):
        model = SpatialModel(64, 4, 2)
        self.assertEqual(model.scale, 8)
        self.assertEqual(model.increment(1), 8)
        self.assertEqual(model.increment(4), 1)
        self.assertEqual(model.relative_loss(1), Fraction(1, 8))
        self.assertEqual(model.normalized_counter(8), Fraction(1, 64))

    def test_invalid_distance(self):
        model = SpatialModel(64, 1, 2)
        for d in (0, 2, True):
            with self.subTest(distance=d):
                with self.assertRaises(ValueError):
                    model.increment(d)

    def test_boundary_does_not_wrap_or_cross_bank(self):
        n = SyntheticNeighborhood.from_geometry(fixture_profile().geometry)
        row = (0, 0, 0, 0, 0)
        self.assertEqual(list(n.neighbors(row, 2)), [((0,0,0,0,1),1), ((0,0,0,0,2),2)])

    def test_reference_counter_not_physical(self):
        tracker = run_case(generate_case(), VTrackConfig.from_yaml(CONFIG))
        self.assertFalse(tracker.summary()["physical_bitflip_validation"])
        self.assertFalse(tracker.summary()["native_DRAM_timing_modelled"])

    def test_queue_dedup_and_completion(self):
        queue = MitigationQueue()
        row, other = (0,0,0,0,1), (0,0,0,0,2)
        a = queue.request(row, 1, D(1), 0, 1)
        self.assertIsNone(queue.request(row, 2, D(2), 0, 1))
        b = queue.request(other, 3, D(3), 0, 1)
        self.assertEqual(queue.dispatch_next(D(4), 4), a)
        self.assertEqual(queue.pending_count, 2)
        self.assertEqual(queue.inflight_count, 1)
        self.assertEqual(queue.complete(a.action_id, row, D(5), 5), a)
        self.assertEqual(queue.pending_count, 1)
        self.assertEqual(queue.dispatch_next(D(6), 6), b)

    def test_queue_rejects_unmatched_and_premature_completion(self):
        q = MitigationQueue()
        row = (0,0,0,0,1)
        req = q.request(row, 1, D(1), 0, 1)
        with self.assertRaises(ValueError):
            q.complete(req.action_id, row, D(2), 2)
        q.dispatch_next(D(3), 3)
        with self.assertRaises(ValueError):
            q.complete(req.action_id, row, D(2), 4)
        with self.assertRaises(ValueError):
            q.complete(req.action_id, (0,0,0,0,2), D(4), 4)
        self.assertEqual(q.pending_count, 1)

    def test_unknown_refresh_does_not_infer_row_reset(self):
        config = VTrackConfig.from_yaml(CONFIG, profile="paper_timed_comparison")
        known = generate_case("known_row_refresh")
        unknown = [replace(e, affected_rows=()) if e.command == "REF_COMPLETE" else e for e in known]
        victim = (0,0,0,0,7)
        self.assertEqual(run_case(known, config).counter(victim), 0)
        self.assertEqual(run_case(unknown, config).counter(victim), 1)

    def test_invalid_timing_rejected(self):
        with self.assertRaises(ValueError):
            run_case(generate_case("precharge_before_minimum_active_time"),
                     VTrackConfig.from_yaml(CONFIG))


if __name__ == "__main__":
    unittest.main()
