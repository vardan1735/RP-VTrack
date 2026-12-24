"""J05: RP-VTrack observer causality, request conservation, and fail-closed gates.

All scores and time values are Group G software fixtures, not DRAM data.
"""
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from src.proposed.disturbance_estimator import ScientificRunBlocked, checked_increment
from src.proposed.rp_vtrack import RPVTrack, scientific_gate
from src.traces.trace_generator import _FixtureBuilder, generate_case

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/rp_vtrack.yaml"
D = Decimal
VICTIM = (0,0,0,0,7)


def run(events, **kwargs):
    return RPVTrack(CONFIG, fixture_only=True).replay(events, **kwargs)


class RPTests(unittest.TestCase):
    def test_disjoint_activation_and_time_accounting(self):
        tracker = run(generate_case())
        self.assertEqual(tracker.score[VICTIM], D(".8"))
        updates = [u for u in tracker.updates if u["row"] == VICTIM]
        self.assertEqual(sum(u["increment"] for u in updates), D(".8"))
        per_act = {}
        for u in updates:
            if u["kind"] == "open_interval":
                per_act.setdefault(u["source_activation_id"], []).append(u)
        for intervals in per_act.values():
            self.assertTrue(all(a["end_ns"] == b["start_ns"]
                                for a, b in zip(intervals, intervals[1:])))

    def test_guard_checkpoint_and_dedup(self):
        t = run(generate_case("single_sided", 4, "longer_open"))
        self.assertEqual(len(t.policy.requests), 2)
        self.assertEqual(len(t.policy.pending), 2)
        self.assertEqual(len(t.policy.closes), 4)
        for c in t.policy.closes.values():
            self.assertEqual(c.requested_ns, c.deadline_ns)
            self.assertTrue(c.overdue)

    def test_guard_close_exactly_at_fixture_deadline(self):
        b = _FixtureBuilder("cap","cap","single_sided")
        a = b.emit("ACT",0,row=6)
        b.emit("RESTORE_COMPLETE",4,row=6,parent=a.event_id)
        b.emit("PRE",6); b.emit("END",9)
        t = run(b.events)
        self.assertEqual(len(t.policy.closes),1)
        self.assertFalse(next(iter(t.policy.closes.values())).overdue)

    def test_same_row_off_time_observed_at_next_act(self):
        regular = run(generate_case())
        idle = run(generate_case("single_sided",4,"longer_idle"))
        self.assertEqual([x["observed_off_ns"] for x in regular.activations],
                         [None,D(3),D(3),D(3)])
        self.assertEqual([x["observed_off_ns"] for x in idle.activations],
                         [None,D(6),D(6),D(6)])

    def test_known_refresh_and_unknown_refresh(self):
        events = generate_case("known_row_refresh")
        unknown = [replace(e, affected_rows=()) if e.command == "REF_COMPLETE" else e for e in events]
        self.assertEqual(run(events).score[VICTIM],0)
        u = run(unknown)
        self.assertEqual(u.score[VICTIM],D(".2"))
        self.assertEqual(u.unknown_refresh_completions,1)

    def test_terminal_open_does_not_invent_pre(self):
        t = run(generate_case("terminal_open"))
        self.assertEqual(t.score[VICTIM],D(".175"))
        self.assertEqual(len(t.clock.censored_open_rows()),1)

    def test_phase_change_not_physical_reset(self):
        rows = [replace(e,phase="warmup" if e.event_id<3 else "measurement")
                for e in generate_case()]
        self.assertEqual(run(rows).score[VICTIM],D(".8"))

    def test_matching_refresh_completion_and_feedback(self):
        # Explicitly authored command fixture, NOT a live scheduler.
        b = _FixtureBuilder("queue-test","queue-test","single_sided")
        for t in (0,7,14):
            act=b.emit("ACT",t,row=6)
            b.emit("RESTORE_COMPLETE",t+4,row=6,parent=act.event_id)
            b.emit("PRE",t+4)
        a=b.emit("ACT",21,row=5,action_id="fixture-refresh-1")
        b.emit("RESTORE_COMPLETE",25,row=5,parent=a.event_id,action_id=a.action_id)
        b.emit("PRE",25); b.emit("END",28)
        def dispatch(controller,event):
            if event.command=="ACT" and event.timestamp_ns==D(14):
                request=controller.policy.dispatch_next()
                self.assertEqual(request.victim,(0,0,0,0,5))
                self.assertEqual(len(controller.policy.completed),0)
                self.assertGreater(controller.score[request.victim],0)
        t=run(b.events,after_event=dispatch)
        self.assertEqual(t.score[(0,0,0,0,5)],0)
        self.assertEqual(len(t.policy.completed),1)
        self.assertEqual(len(t.policy.pending),1)
        self.assertTrue(any(x["action_id"]==a.action_id and x["kind"]=="activation" for x in t.updates))

    def test_invalid_timing_not_consumed(self):
        controller = RPVTrack(CONFIG, fixture_only=True)
        with self.assertRaises(ValueError):
            controller.replay(generate_case("precharge_before_minimum_active_time"))
        self.assertEqual(controller.updates, [])

    def test_cannot_reuse_completed_controller(self):
        t=run(generate_case())
        with self.assertRaises(ValueError):
            t.replay(generate_case())

    def test_negative_nonfinite_increment_rejected(self):
        for bad in (D(-1), D("NaN"), D("Infinity"), 0):
            with self.subTest():
                with self.assertRaises(ValueError):
                    checked_increment(bad)

    def test_missing_calibrated_artifact_blocks(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaises(ScientificRunBlocked):
                scientific_gate(CONFIG,Path(tmp)/"missing.json")

    def test_offline_endpoint_never_used_as_increment(self):
        with TemporaryDirectory() as tmp:
            p=Path(tmp)/"offline.json"
            p.write_text(json.dumps({"model_kind":"cumulative_supported_grid_v1",
                                     "held_out_validation_passed":True,
                                     "online_policy_ready":False}))
            with self.assertRaisesRegex(ScientificRunBlocked,"not incremental"):
                scientific_gate(CONFIG,p)

    def test_unreviewed_model_flags_do_not_enable_science(self):
        with TemporaryDirectory() as tmp:
            p=Path(tmp)/"unreviewed.json"
            p.write_text(json.dumps({"model_kind":"unreviewed",
                                     "online_state_transition_ready":True,
                                     "online_policy_ready":True}))
            with self.assertRaises(ScientificRunBlocked):
                scientific_gate(CONFIG,p)


if __name__ == "__main__":
    unittest.main()
