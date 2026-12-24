"""G01: RP-VTrack candidate controller, currently fixture-only.

Combines causal ACT and open-time increments, victim-state tracking,
completion-aware refresh requests, and a row-open guard. The fixture replay
is an observer: it does not insert commands or claim prevention of errors.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterable

import yaml

from src.baseline.spatial_model import SyntheticNeighborhood
from src.traces.event_parser import Event, RowKey, checked_events
from src.traces.timing_validator import fixture_profile, validate
from .disturbance_estimator import (
    ActivationContext, FixtureEstimator, OpenIntervalContext,
    ScientificRunBlocked, checked_increment, require_scientific_estimator,
)
from .mitigation_policy import MitigationPolicy
from .temporal_tracker import OpenRow, TemporalTracker

ZERO = Decimal(0)
FIXTURE_CAP = Decimal(6)  # invented clock value, not a recommended DRAM cap
FIXTURE_STEP = Decimal(1)
MAX_FIXTURE_EVENTS = 1000
MAX_FIXTURE_CLOCK = Decimal(10000)


def read_config(path: str | Path) -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if (not isinstance(cfg, dict) or cfg.get("schema_version") != 1 or
            cfg.get("config_type") != "rp_vtrack"):
        raise ValueError("expected Group B RP-VTrack config v1")
    p = cfg["profiles"]["calibrated_temporal"]
    estimator = p["estimator"]
    tracking = p["tracking"]
    mitigation = p["mitigation"]
    expected = [
        (estimator["update_includes_activation_and_open_time"], True),
        (estimator["add_original_vtrack_increment"], False),
        (estimator["allow_extrapolation"], False),
        (estimator["on_time_accounting"], "incremental_nonoverlapping_intervals"),
        (tracking["key"], "full_bank_and_row_identity"),
        (tracking["reset_mode"], "known_restoration_completion"),
        (tracking["reset_on_periodic_REF_without_row_identity"], False),
        (tracking["epoch_reset_policy"], "no_unobserved_physical_reset"),
        (tracking["count_disturbance_from_mitigation"], True),
        (tracking["count_disturbance_from_metadata"], True),
        (mitigation["deduplicate_pending_victim"], True),
        (mitigation["reset_only_on_completion"], True),
        (mitigation["account_for_pending_damage"], True),
        (mitigation["row_open_guard"]["enabled"], True),
    ]
    if any(a != b or type(a) is not type(b) for a, b in expected):
        raise ValueError("Group B policy invariants changed; review G before use")
    return p


def scientific_gate(config: str | Path, artifact: str | Path | None = None) -> None:
    p = read_config(config)
    # Even an offline-accepted Group F file will deliberately fail here.
    require_scientific_estimator(artifact or p["estimator"]["artifact"])
    raise ScientificRunBlocked("Validated row-open limit and timing budget unavailable")


class RPVTrack:
    """Software test controller. No construction path accepts a real device."""

    def __init__(self, config: str | Path, *, fixture_only: bool = False):
        if fixture_only is not True:
            scientific_gate(config)
        p = read_config(config)
        # Fixed, deliberately invented values are separate from any
        # unresolved scientific timing limit in Group B.
        self.estimator = FixtureEstimator()
        self.profile = fixture_profile()
        self.neighborhood = SyntheticNeighborhood.from_geometry(self.profile.geometry)
        self.clock = TemporalTracker()
        self.policy = MitigationPolicy(
            Decimal(str(p["mitigation"]["trigger_fraction"])), FIXTURE_CAP
        )
        self.score: dict[RowKey, Decimal] = {}
        self.peak: dict[RowKey, Decimal] = {}
        self.updates: list[dict] = []
        self.restorations: list[dict] = []
        self.activations: list[dict] = []
        self.command_counts: Counter[str] = Counter()
        self.unknown_refresh_completions = 0
        self.ended = False
        self._used = False

    def _add(self, row: RowKey, increase: Decimal, active: OpenRow, kind: str,
             start_ns: Decimal, end_ns: Decimal) -> None:
        increase = checked_increment(increase)
        before = self.score.get(row, ZERO)
        after = before + increase
        if not after.is_finite():
            raise ValueError("non-finite accumulated fixture score")
        self.score[row] = after
        self.peak[row] = max(self.peak.get(row, ZERO), after)
        self.updates.append({
            "kind": kind, "row": row, "aggressor": active.row,
            "source_activation_id": active.activation_id,
            "origin": active.origin, "action_id": active.action_id,
            "start_ns": start_ns, "end_ns": end_ns,
            "before": before, "increment": increase, "after": after,
        })
        self.policy.observe_score(row, after, end_ns, active.activation_id)

    def _advance(self, target: Decimal) -> None:
        # A bounded fixture checkpoint runs even during a sparse command gap,
        # independent of the future PRE/END event's identity.
        while self.clock.now_ns < target:
            now = self.clock.now_ns
            if not self.clock.open_rows:
                self.clock.advance(target)
                break
            boundaries = [target, now + FIXTURE_STEP]
            boundaries.extend(a.opened_ns + self.policy.max_open_ns
                              for a in self.clock.open_rows.values()
                              if a.opened_ns + self.policy.max_open_ns > now)
            next_ns = min(boundaries)
            for part in self.clock.advance(next_ns):
                active = part.active
                for victim, distance in self.neighborhood.neighbors(active.row, 1):
                    delta = self.estimator.open_increment(OpenIntervalContext(
                        active.row, victim, distance, part.age_start_ns,
                        part.age_end_ns, active.observed_off_ns,
                        self.score.get(victim, ZERO),
                    ))
                    self._add(victim, delta, active, "open_interval",
                              part.start_ns, part.end_ns)
                self.policy.observe_open(active, next_ns)

    def _restore(self, row: RowKey, event: Event) -> None:
        self.neighborhood.validate_row(row)
        self.restorations.append({
            "row": row, "event_id": event.event_id, "timestamp_ns": event.timestamp_ns,
            "previous_score": self.score.get(row, ZERO), "origin": event.origin,
            "action_id": event.action_id,
        })
        self.score[row] = ZERO

    def _consume(self, event: Event) -> None:
        self._advance(event.timestamp_ns)
        cmd = event.command
        self.command_counts[cmd] += 1
        if cmd == "ACT":
            if event.action_id is not None:
                self.policy.mark_started(event.action_id, event.row_key,
                                         event.timestamp_ns, event.event_id)
            active = self.clock.activate(event)
            self.activations.append({
                "row": active.row, "event_id": active.activation_id,
                "timestamp_ns": active.opened_ns, "observed_off_ns": active.observed_off_ns,
                "origin": active.origin, "action_id": active.action_id,
            })
            for victim, distance in self.neighborhood.neighbors(active.row, 1):
                delta = self.estimator.activation_increment(ActivationContext(
                    active.row, victim, distance, active.observed_off_ns,
                    self.score.get(victim, ZERO),
                ))
                self._add(victim, delta, active, "activation",
                          event.timestamp_ns, event.timestamp_ns)
        elif cmd == "PRE":
            active = self.clock.close(event.bank_key)
            if active is not None:
                self.policy.observe_close(active, event.timestamp_ns)
        elif cmd == "PREA":
            for active in self.clock.close_rank(event.rank_key):
                self.policy.observe_close(active, event.timestamp_ns)
        elif cmd == "RESTORE_COMPLETE":
            active = self.clock.open_rows.get(event.bank_key)
            if active is None or active.activation_id != event.parent_event_id:
                raise ValueError("restoration does not match current activation")
            if active.action_id != event.action_id:
                raise ValueError("restoration action-ID mismatch")
            if event.action_id is not None:
                self.policy.complete(event.action_id, event.row_key, event.timestamp_ns,
                                     event.parent_event_id)
            self._restore(event.row_key, event)
        elif cmd == "REF_COMPLETE":
            if not event.affected_rows:
                self.unknown_refresh_completions += 1
            for row in event.affected_rows:
                self._restore(row, event)
        elif cmd == "REF":
            pass  # a REF request is not physical restoration
        elif cmd == "END":
            self.ended = True
        else:
            raise ValueError(f"unsupported fixture command: {cmd}")

    def replay(self, events: Iterable[Event], *,
               after_event: Callable[[RPVTrack, Event], None] | None = None) -> RPVTrack:
        """Validate before processing. Optional hook is for mock scheduler tests.

        A hook may dispatch a request but cannot replace the observed events.
        A future simulator integration needs a separate reviewed live adapter.
        """
        if self._used:
            raise ValueError("create a fresh controller for each replay")
        rows = list(checked_events(events))
        if len(rows) > MAX_FIXTURE_EVENTS or rows[-1].timestamp_ns > MAX_FIXTURE_CLOCK:
            raise ValueError("outside bounded software fixture scope")
        report = validate(rows, self.profile)
        if not report.valid:
            raise ValueError(f"Group C timing validation rejected input: {report.to_dict()}")
        self._used = True
        for event in rows:
            self._consume(event)
            if after_event is not None:
                after_event(self, event)
        return self

    def summary(self) -> dict:
        if not self.ended:
            raise ValueError("replay must reach END before reporting")
        closes = tuple(self.policy.closes.values())
        return {
            "scope": "nonphysical_software_fixture_only",
            "model_kind": self.estimator.model_kind,
            "scientific_validation": False,
            "actual_mitigations_simulated": False,
            "fixture_trigger": self.policy.trigger,
            "fixture_cap_clock_ns": self.policy.max_open_ns,
            "act_events": self.command_counts["ACT"],
            "command_counts": dict(self.command_counts),
            "score_updates": len(self.updates),
            "tracked_rows": len(self.score),
            "peak_fixture_score": max(self.peak.values(), default=ZERO),
            "peak_fixture_trigger_overshoot": max(
                ZERO, max(self.peak.values(), default=ZERO) - self.policy.trigger
            ),
            "refresh_requests": len(self.policy.requests),
            "refresh_completions_observed": len(self.policy.completed),
            "queued_at_end": len(self.policy.queued),
            "inflight_at_end": len(self.policy.inflight),
            "deduplicated_observations": self.policy.deduplicated,
            "guard_requests": len(closes),
            "observed_guard_overruns": sum(c.overdue for c in closes),
            "guard_requests_open_at_end": sum(c.closed_ns is None for c in closes),
            "known_row_restorations": len(self.restorations),
            "unknown_refresh_completions": self.unknown_refresh_completions,
            "censored_open_rows": self.clock.censored_open_rows(),
            "refresh_deadline_misses": None,
            "physical_failure_or_bitflip_count": None,
            "reason_unavailable": "no validated incremental model, timing budget or native scheduler",
        }

    def audit(self) -> dict:
        return {
            "summary": self.summary(), "activations": self.activations,
            "updates": self.updates, "restorations": self.restorations,
            "refresh_requests": [asdict(r) for r in self.policy.requests],
            "refresh_completions": self.policy.completed,
            "guard_requests": [asdict(c) for c in self.policy.closes.values()],
            "row_states": [{"row": row, "score": score, "peak": self.peak.get(row, ZERO)}
                           for row, score in sorted(self.score.items())],
        }
