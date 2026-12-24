"""J01: canonical event and causal feature regression (invented clock only)."""
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from src.traces.event_parser import (
    TraceFormatError, checked_events, read_events, write_events,
)
from src.traces.timing_validator import fixture_profile, validate
from src.traces.trace_generator import INVALID, PATTERNS, generate_case
from src.traces.temporal_features import TemporalTracker, extract_features

D = Decimal


class TraceTests(unittest.TestCase):
    def setUp(self):
        self.profile = fixture_profile()

    def test_valid_small_cases(self):
        for name in (*PATTERNS, "known_row_refresh", "terminal_open", "terminal_closed"):
            with self.subTest(case=name):
                report = validate(generate_case(name), self.profile)
                self.assertTrue(report.valid)
                self.assertFalse(report.full_dram_legality_certified)
                self.assertEqual(report.coverage, "abstract_fixture")

    def test_all_negative_fixtures(self):
        for name in INVALID:
            with self.subTest(case=name):
                report = validate(generate_case(name), self.profile)
                self.assertFalse(report.valid)
                self.assertTrue(report.violations)

    def test_csv_round_trip_and_no_overwrite(self):
        events = generate_case("known_row_refresh")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "events.csv"
            write_events(path, events)
            self.assertEqual(read_events(path), events)
            with self.assertRaises(FileExistsError):
                write_events(path, events)

    def test_missing_end_and_duplicate_events_rejected(self):
        events = generate_case()
        for bad in (events[:-1], [events[0], *events]):
            with self.subTest():
                with self.assertRaises(TraceFormatError):
                    list(checked_events(bad))

    def test_mixed_run_rejected(self):
        events = generate_case()
        events[1] = replace(events[1], run_id="other")
        with self.assertRaises(TraceFormatError):
            list(checked_events(events))

    def test_invalid_timestamp_and_scope(self):
        event = generate_case()[0]
        for bad in (replace(event, timestamp_ns=D("NaN")), replace(event, scope="rank"),
                    replace(event, row=None)):
            with self.subTest():
                with self.assertRaises(TraceFormatError):
                    bad.check_shape()

    def test_no_real_runtime_origin_in_fixture(self):
        events = [replace(e, origin="workload") for e in generate_case()]
        self.assertFalse(validate(events, self.profile).valid)

    def test_reference_feature_values(self):
        records, _ = extract_features(generate_case(), self.profile)
        self.assertEqual(len(records), 4)
        self.assertEqual([r.tAggOn_ns for r in records], [D(4)] * 4)
        self.assertEqual([r.tAggOff_ns for r in records], [D(3)] * 3 + [None])
        self.assertEqual([r.delta_A2A_ns for r in records], [D(7)] * 3 + [None])

    def test_same_row_off_time_not_next_bank_act(self):
        records, _ = extract_features(generate_case("double_sided"), self.profile)
        self.assertEqual([r.tAggOff_ns for r in records], [D(10), D(10), None, None])

    def test_open_terminal_is_right_censored(self):
        records, _ = extract_features(generate_case("terminal_open"), self.profile)
        row = records[0]
        self.assertTrue(row.on_censored)
        self.assertTrue(row.off_censored)
        self.assertIsNone(row.tAggOn_ns)
        self.assertIsNone(row.tAggOff_ns)
        self.assertEqual(row.observed_open_age_ns, D(3))

    def test_closed_terminal_does_not_invent_future_act(self):
        records, _ = extract_features(generate_case("terminal_closed"), self.profile)
        row = records[0]
        self.assertFalse(row.on_censored)
        self.assertTrue(row.off_censored)
        self.assertEqual(row.tAggOn_ns, D(4))
        self.assertEqual(row.observed_off_lower_bound_ns, D(3))
        self.assertIsNone(row.tAggOff_ns)

    def test_online_no_future_history(self):
        events = generate_case()
        tracker = TemporalTracker(self.profile)
        for e in events[:3]:
            observed, final = tracker.consume(e)
            self.assertFalse(any(x.kind == "off_time_observed" for x in observed))
            self.assertEqual(final, [])
        observed, final = tracker.consume(events[3])
        self.assertEqual([x.observed_duration_ns for x in observed
                          if x.kind == "off_time_observed"], [D(3)])
        self.assertEqual(final[0].available_at_event_id, events[3].event_id)


if __name__ == "__main__":
    unittest.main()
