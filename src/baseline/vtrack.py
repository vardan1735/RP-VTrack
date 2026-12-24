"""RP-VTrack D01: original VTrack logical baseline.

Implements paper-scaled victim accounting and half-threshold mitigation,
not the LLC-backed VTrack/VTrack-MM hardware implementation. Epoch resets
are tracking resets, not evidence of DRAM restoration. The timed variant is
an adapter-facing policy: without explicit ACT/restoration completions, it
does not pretend to execute a targeted refresh or produce timing results.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Iterable

import yaml

from src.traces.event_parser import Event, BankKey, RowKey
from .spatial_model import SpatialModel, Neighborhood, SyntheticNeighborhood, positive_int
from .mitigation import MitigationQueue, MitigationRequest

PAPER_DOI = "10.1109/HOST68814.2026.11604817"
IMMEDIATE = "abstract_immediate"
TIMED = "explicit_queue_and_completion"


@dataclass(frozen=True, slots=True)
class VTrackConfig:
    model: SpatialModel
    tracker_epoch_ns: int = 64_000_000
    mitigation_timing: str = IMMEDIATE
    profile: str = "paper_functional"
    max_immediate_actions_per_event: int = 4096

    def __post_init__(self) -> None:
        positive_int(self.tracker_epoch_ns, "tracker_epoch_ns")
        positive_int(self.max_immediate_actions_per_event, "max_immediate_actions_per_event")
        if self.mitigation_timing not in (IMMEDIATE, TIMED):
            raise ValueError("unknown mitigation timing mode")

    @classmethod
    def from_yaml(cls, path: str | Path, *, profile: str | None = None,
                  trh: int | None = None, blast_radius: int | None = None) -> VTrackConfig:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        if data.get("schema_version") != 1 or data.get("config_type") != "vtrack":
            raise ValueError("unsupported VTrack configuration")
        if data.get("reference", {}).get("doi") != PAPER_DOI:
            raise ValueError("unexpected VTrack source DOI")
        name = profile or data["default_profile"]
        if name not in ("paper_functional", "paper_timed_comparison"):
            raise ValueError("unsupported baseline profile")
        base = dict(data["profiles"]["paper_functional"])
        if name == "paper_timed_comparison":
            child = dict(data["profiles"][name])
            if child.pop("inherits", None) != "paper_functional":
                raise ValueError("timed profile inheritance changed")
            base.update(child)
        expected = {
            "implementation": "ideal_sparse_victim_counters",
            "charge_loss_unit": "adjacent_victim_loss_per_reference_activation",
            "threshold_mode": "paper_unsynchronized_half_threshold",
            "threshold_comparison": "greater_or_equal",
            "integer_scaling": "decay_factor_power_blast_radius_minus_one",
            "increment": "decay_factor_power_blast_radius_minus_distance",
            "threshold": "scale_times_TRH",
            "trigger_threshold": "floor_scaled_threshold_divided_by_two",
            "on_targeted_refresh": "treat_as_ACT_for_neighbor_disturbance",
            "on_tracker_epoch": "clear_all_counters",
            "on_periodic_REF_without_row_identity": "no_inferred_row_reset",
            "counter_overflow": "use_unbounded_integer_for_reference",
            "recursion_handling": "iterative_queue",
            "boundary": "no_wraparound_in_synthetic_bank",
            "on_ACT": ("reset_activated_row_then_update_neighbor_counters"
                       if name == "paper_functional"
                       else "update_neighbor_counters_then_schedule_own_restoration"),
            "mitigation_timing": IMMEDIATE if name == "paper_functional" else TIMED,
        }
        if name == "paper_timed_comparison":
            expected.update(reset_on="refresh_completion",
                            activation_restore="resolved_restore_completion",
                            report_threshold_overshoot=True)
        for key, value in expected.items():
            if base.get(key) != value:
                raise ValueError(f"unsupported baseline setting {key}: {base.get(key)!r}")
        # Command-line overrides are restricted to the configured paper sweep.
        if trh is not None and trh not in data["sweeps"]["paper_TRH_values"]:
            raise ValueError("TRH override is not a configured paper sweep value")
        if blast_radius is not None and blast_radius not in data["sweeps"]["paper_blast_radius_values"]:
            raise ValueError("blast radius override is not a configured paper sweep value")
        model = SpatialModel(base["TRH"] if trh is None else trh,
                             base["blast_radius"] if blast_radius is None else blast_radius,
                             base["decay_factor"])
        return cls(model, base["tracker_epoch_ns"], base["mitigation_timing"], name)


@dataclass(frozen=True, slots=True)
class CounterUpdate:
    source_event_id: int
    timestamp_ns: Decimal
    epoch: int
    operation: str
    source_row: RowKey | None
    victim: RowKey | None
    distance: int | None
    old_scaled: int | None
    new_scaled: int | None
    reason: str
    action_id: str | None = None
    cleared_rows: int | None = None
    epochs_advanced: int | None = None


class VTrack:
    """Sparse functional implementation with auditable event and action logs.

    The caller supplies validated canonical events. A real adapter must supply
    a verified Neighborhood rather than infer real physical row adjacency.
    """
    def __init__(self, config: VTrackConfig, neighborhood: Neighborhood):
        self.config = config
        self.model = config.model
        self.neighborhood = neighborhood
        self.counters: dict[RowKey, int] = {}
        self.queue = MitigationQueue()
        self.updates: list[CounterUpdate] = []
        self.epoch = 0
        self.now = Decimal(0)
        self.last_event: Event | None = None
        self.ended = False
        self.failed = False
        self._active: dict[BankKey, Event] = {}
        self._restored: set[int] = set()
        self._started_actions: set[str] = set()
        self.external_acts = 0
        self.mitigation_acts = 0
        self.counter_increments = 0
        self.nonzero_restorations = 0
        self.explicit_periodic_rows_restored = 0
        self.unknown_refresh_completions = 0
        self.missing_activation_restorations = 0
        self.epoch_resets = 0
        self.trigger_crossings = 0
        self.full_threshold_crossings = 0
        self.peak_counter_scaled = 0
        self.peak_active_rows = 0
        self.peak_pending = 0
        self.max_trigger_overshoot_scaled = 0

    @property
    def immediate(self) -> bool:
        return self.config.mitigation_timing == IMMEDIATE

    def counter(self, row: RowKey) -> int:
        self.neighborhood.validate_row(row)
        return self.counters.get(row, 0)

    def _check_live(self) -> None:
        if self.ended or self.failed:
            raise RuntimeError("tracker is ended or failed; start a new run")

    def _advance(self, timestamp: Decimal, source_event_id: int) -> None:
        if not isinstance(timestamp, Decimal) or not timestamp.is_finite() or timestamp < self.now:
            raise ValueError("tracking time must be finite and nondecreasing")
        next_epoch = int(timestamp // Decimal(self.config.tracker_epoch_ns))
        if next_epoch > self.epoch:
            # Collapse empty elapsed epochs in one log entry; the first
            # crossed boundary is the instant current counters were cleared.
            old_epoch = self.epoch
            boundary = Decimal((old_epoch + 1) * self.config.tracker_epoch_ns)
            cleared = len(self.counters)
            self.counters.clear()
            self.epoch_resets += next_epoch - old_epoch
            self.epoch = next_epoch
            self.updates.append(CounterUpdate(
                source_event_id, boundary, old_epoch + 1, "epoch_reset", None, None,
                None, None, None, "tracking_state_only_not_physical_refresh",
                cleared_rows=cleared, epochs_advanced=next_epoch - old_epoch,
            ))
        self.now = timestamp

    def _reset(self, row: RowKey, source_event_id: int, reason: str,
               action_id: str | None = None) -> None:
        self.neighborhood.validate_row(row)
        old = self.counters.pop(row, 0)
        self.nonzero_restorations += int(old > 0)
        self.updates.append(CounterUpdate(
            source_event_id, self.now, self.epoch, "restore", row, row, 0,
            old, 0, reason, action_id,
        ))

    def _disturb(self, aggressor: RowKey, source_event_id: int, reason: str,
                 action_id: str | None = None) -> None:
        trigger = self.model.trigger_threshold
        full = self.model.scaled_threshold
        for c in self.model.contributions(aggressor, self.neighborhood):
            old = self.counters.get(c.victim, 0)
            new = old + c.increment_scaled
            self.counters[c.victim] = new
            self.counter_increments += 1
            self.peak_counter_scaled = max(self.peak_counter_scaled, new)
            self.peak_active_rows = max(self.peak_active_rows, len(self.counters))
            self.trigger_crossings += int(old < trigger <= new)
            self.full_threshold_crossings += int(old < full <= new)
            self.max_trigger_overshoot_scaled = max(
                self.max_trigger_overshoot_scaled, new - trigger)
            self.updates.append(CounterUpdate(
                source_event_id, self.now, self.epoch, "increment", aggressor,
                c.victim, c.distance, old, new, reason, action_id,
            ))
            if new >= trigger:
                self.queue.request(c.victim, source_event_id, self.now, self.epoch,
                                   new, parent_action_id=action_id)
                self.peak_pending = max(self.peak_pending, self.queue.pending_count)

    def _drain_immediate(self, source_event_id: int) -> None:
        """Logical refreshes at current timestamp, in deterministic FIFO order.

        The request is completed before its own neighbor updates. Recursive
        cascades are represented by the queue; pathological loops abort rather
        than silently dropping an action. These are NOT bus commands.
        """
        done = 0
        while self.queue.queued_count:
            if done >= self.config.max_immediate_actions_per_event:
                raise RuntimeError("abstract mitigation cascade exceeded safety bound")
            req = self.queue.dispatch_next(self.now, source_event_id)
            assert req is not None
            self.queue.complete(req.action_id, req.victim, self.now, source_event_id)
            self._reset(req.victim, source_event_id, "abstract_targeted_refresh", req.action_id)
            self.mitigation_acts += 1
            self._disturb(req.victim, source_event_id, "mitigation_activation", req.action_id)
            done += 1

    def dispatch_next(self, timestamp_ns: Decimal, observed_by_event_id: int
                      ) -> MitigationRequest | None:
        """Timed controller hook. Select a request; do not restore the row."""
        self._check_live()
        if self.immediate:
            raise RuntimeError("logical immediate mode drains its own queue")
        self._advance(timestamp_ns, observed_by_event_id)
        return self.queue.dispatch_next(self.now, observed_by_event_id)

    def _close(self, bank: BankKey) -> None:
        act = self._active.pop(bank, None)
        if act is not None:
            if not self.immediate and act.event_id not in self._restored:
                self.missing_activation_restorations += 1
            self._restored.discard(act.event_id)

    def consume(self, event: Event) -> None:
        """Consume one normalized event. Exceptions invalidate this tracker."""
        self._check_live()
        try:
            self._consume(event)
        except Exception:
            self.failed = True
            raise

    def _consume(self, event: Event) -> None:
        event.check_shape()
        if self.last_event is not None:
            if (event.run_id, event.case_id) != (self.last_event.run_id, self.last_event.case_id):
                raise ValueError("one tracker instance is required per run/case")
            if event.event_id <= self.last_event.event_id:
                raise ValueError("event_id must advance monotonically")
        if isinstance(self.neighborhood, SyntheticNeighborhood):
            # A toy neighborhood has no place in a native physical-address run.
            # Timed mitigation echo events are allowed only as synthetic adapter
            # tests, explicitly labeled by the same synthetic case.
            if event.origin != "synthetic_fixture" and (
                    event.origin != "mitigation" or self.last_event is None or
                    self.last_event.origin not in ("synthetic_fixture", "mitigation")):
                raise ValueError("synthetic neighborhood requires synthetic fixture events")
        self._advance(event.timestamp_ns, event.event_id)
        cmd = event.command
        if cmd == "ACT":
            row = event.row_key
            self.neighborhood.validate_row(row)
            if event.bank_key in self._active:
                raise ValueError("ACT while bank remains open")
            if event.origin == "mitigation":
                if self.immediate:
                    raise ValueError("external mitigation ACT would double-count immediate mitigation")
                req = self.queue.require_inflight(event.action_id, row, self.now)
                if req.action_id in self._started_actions:
                    raise ValueError("duplicate mitigation ACT")
                self._started_actions.add(req.action_id)
                self.mitigation_acts += 1
            else:
                self.external_acts += 1
            self._active[event.bank_key] = event
            if self.immediate:
                self._reset(row, event.event_id, "paper_ACT_restores_own_row")
            self._disturb(row, event.event_id,
                          "mitigation_activation" if event.origin == "mitigation"
                          else "external_activation",
                          event.action_id if event.origin == "mitigation" else None)
        elif cmd == "RESTORE_COMPLETE":
            act = self._active.get(event.bank_key)
            if (act is None or act.row != event.row or act.event_id != event.parent_event_id
                    or act.event_id in self._restored or event.origin != act.origin
                    or event.action_id != act.action_id):
                raise ValueError("restoration does not identify a unique matching ACT")
            self._restored.add(act.event_id)
            if not self.immediate:
                if event.origin == "mitigation":
                    req = self.queue.complete(event.action_id, event.row_key,
                                              self.now, event.event_id)
                    self._started_actions.remove(req.action_id)
                self._reset(event.row_key, event.event_id,
                            "explicit_mitigation_completion" if event.origin == "mitigation"
                            else "explicit_ACT_restoration", event.action_id)
            # Immediate baseline already restored own row at ACT; no second reset.
        elif cmd == "PRE":
            self._close(event.bank_key)
        elif cmd == "PREA":
            for bank in sorted(self._active):
                if bank[:2] == event.rank_key:
                    self._close(bank)
        elif cmd == "REF":
            if event.origin == "mitigation":
                raise ValueError("rank REF is not a targeted victim activation")
            # Rank refresh issue carries no evidence of restored rows.
        elif cmd == "REF_COMPLETE":
            if event.origin == "mitigation":
                raise ValueError("targeted completion requires matched RESTORE_COMPLETE")
            if not event.affected_rows:
                self.unknown_refresh_completions += 1
            else:
                # This is explicit restoration evidence, not a claim that the
                # paper can observe internal REF addresses or activation order.
                for row in event.affected_rows:
                    self._reset(row, event.event_id, "externally_known_periodic_restoration")
                    self.explicit_periodic_rows_restored += 1
        elif cmd in ("RDA", "WRA"):
            raise ValueError("effective auto-precharge semantics not resolved")
        elif cmd == "END":
            if not self.immediate:
                self.missing_activation_restorations += sum(
                    act.event_id not in self._restored for act in self._active.values())
            self.ended = True
        elif cmd not in ("RD", "WR"):
            raise ValueError(f"unsupported event {cmd}")
        if self.immediate:
            self._drain_immediate(event.event_id)
        self.last_event = event

    def replay(self, events: Iterable[Event]) -> dict:
        for e in events:
            self.consume(e)
        if not self.ended:
            raise ValueError("missing END; replay is incomplete")
        return self.summary()

    def summary(self) -> dict:
        transitions = self.queue.transitions
        completed = [x for x in transitions if x.status == "completed"]
        return {
            "profile": self.config.profile,
            "mitigation_timing": self.config.mitigation_timing,
            "implementation": "ideal_sparse_victim_counters",
            "TRH": self.model.trh,
            "blast_radius": self.model.blast_radius,
            "decay_factor": self.model.decay_factor,
            "scale": self.model.scale,
            "scaled_threshold": self.model.scaled_threshold,
            "trigger_threshold": self.model.trigger_threshold,
            "epoch_resets": self.epoch_resets,
            "external_ACT_count": self.external_acts,
            "mitigation_ACT_count": self.mitigation_acts,
            "mitigation_requests": sum(x.status == "requested" for x in transitions),
            "mitigation_completed": len(completed),
            "mitigation_pending": self.queue.pending_count,
            "mitigation_deduplicated": self.queue.deduplicated,
            "max_request_to_completion_ns": (
                str(max(x.delay_from_request_ns for x in completed)) if completed else None
            ),
            "counter_increments": self.counter_increments,
            "nonzero_restorations": self.nonzero_restorations,
            "explicit_periodic_rows_restored": self.explicit_periodic_rows_restored,
            "unknown_refresh_completions": self.unknown_refresh_completions,
            "missing_activation_restorations": self.missing_activation_restorations,
            "trigger_crossings": self.trigger_crossings,
            "full_threshold_crossings": self.full_threshold_crossings,
            "max_trigger_overshoot_scaled": self.max_trigger_overshoot_scaled,
            "peak_counter_scaled": self.peak_counter_scaled,
            "peak_active_rows": self.peak_active_rows,
            "peak_pending_requests": self.peak_pending,
            "final_active_rows": len(self.counters),
            "scaled_threshold_bits_reference_only": self.model.scaled_threshold_bits,
            "run_complete": self.ended and not self.failed,
            "mitigation_quiescent": self.queue.pending_count == 0,
            "physical_bitflip_validation": False,
            "cache_capacity_latency_energy_modelled": False,
            "native_DRAM_timing_modelled": False,
        }
