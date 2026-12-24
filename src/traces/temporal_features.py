"""RP-VTrack C04: causal activation-history features.

tAggOn becomes known at effective PRE (including PREA).
tAggOff and delta_A2A become known only at the next ACT to the *same row*.
END censors unfinished intervals; neither unknown time nor missing history
is represented as zero. No electrical damage or bit-flip prediction occurs.

The state tracker can consume already-validated events online. The batch
entry point validates the entire stream before extracting anything.
"""
from __future__ import annotations

import argparse
import csv
import json
from dataclasses import asdict, dataclass, fields
from decimal import Decimal
from pathlib import Path
from typing import Iterable

from .event_parser import Event, RowKey, BankKey, TraceFormatError, read_events
from .timing_validator import TimingProfile, fixture_profile, load_resolved_profile, validate


@dataclass(frozen=True, slots=True)
class ActivationFeature:
    run_id: str
    case_id: str
    pattern: str
    origin: str
    channel: int
    rank: int
    bank_group: int
    bank: int
    row: int
    activation_index: int
    act_event_id: int
    act_timestamp_ns: Decimal
    pre_event_id: int | None
    pre_timestamp_ns: Decimal | None
    next_act_event_id: int | None
    next_act_timestamp_ns: Decimal | None
    tAggOn_ns: Decimal | None
    tAggOff_ns: Decimal | None
    delta_A2A_ns: Decimal | None
    observed_open_age_ns: Decimal
    observed_off_lower_bound_ns: Decimal | None
    on_censored: bool
    off_censored: bool
    available_at_event_id: int
    available_at_timestamp_ns: Decimal
    phase: str | None


@dataclass(frozen=True, slots=True)
class Observation:
    """Causally available transition; never contains future off-time."""
    kind: str
    event_id: int
    timestamp_ns: Decimal
    row_key: RowKey | None
    act_event_id: int | None = None
    observed_duration_ns: Decimal | None = None
    affected_rows: tuple[RowKey, ...] = ()
    origin: str | None = None
    action_id: str | None = None
    parent_event_id: int | None = None
    phase: str | None = None


@dataclass(slots=True)
class _Interval:
    act: Event
    index: int
    pre: Event | None = None


class TemporalTracker:
    """Stateful tracker for *validated* command events, not a mitigation policy.

    Only one active interval per bank, last closed interval per row and a
    per-row activation count are required; off-time is never predicted.
    consume() returns observations plus newly finalized offline records.
    Upstream callers must enforce timing legality before consuming events.
    """
    def __init__(self, profile: TimingProfile):
        self.profile = profile
        self.open: dict[BankKey, _Interval] = {}
        self.closed: dict[RowKey, _Interval] = {}
        self.activation_counts: dict[RowKey, int] = {}
        self.last_event: Event | None = None
        self.ended = False

    def _time(self, event: Event) -> Decimal:
        # Use the authoritative cycle clock when provided to avoid subtracting
        # rounded CSV timestamps. Retain a decimal nanosecond representation.
        return self.profile.ns(event.cycle) if event.cycle is not None else event.timestamp_ns

    def _duration(self, later: Event, earlier: Event) -> Decimal:
        if later.cycle is not None and earlier.cycle is not None:
            return self.profile.ns(later.cycle - earlier.cycle)
        return self._time(later) - self._time(earlier)

    def open_ages(self, evaluation_cycle: int) -> dict[RowKey, Decimal]:
        """Age since ACT for rows still open at the caller's observation time.

        Caller must have consumed all events through this cycle. This method
        does not advance time, predict PRE or generate disturbance updates.
        """
        evaluation_time = self.profile.ns(evaluation_cycle)
        if self.ended:
            raise TraceFormatError("trace already ended")
        if self.last_event and evaluation_time < self._time(self.last_event):
            raise TraceFormatError("cannot query age before the latest observation")
        return {x.act.row_key:
                self.profile.ns(evaluation_cycle - x.act.cycle)
                if x.act.cycle is not None else evaluation_time - self._time(x.act)
                for x in self.open.values()}

    def _record(self, interval: _Interval, available: Event,
                next_act: Event | None = None) -> ActivationFeature:
        act, pre = interval.act, interval.pre
        open_age = self._duration(pre or available, act)
        off_duration = self._duration(next_act, pre) if pre and next_act else None
        observed_off = self._duration(available, pre) if pre else None
        return ActivationFeature(
            act.run_id, act.case_id, act.pattern, act.origin, *act.row_key, interval.index,
            act.event_id, self._time(act),
            pre.event_id if pre else None, self._time(pre) if pre else None,
            next_act.event_id if next_act else None, self._time(next_act) if next_act else None,
            open_age if pre else None, off_duration,
            self._duration(next_act, act) if next_act else None,
            open_age, observed_off, pre is None, next_act is None,
            available.event_id, self._time(available), act.phase,
        )

    def consume(self, event: Event) -> tuple[list[Observation], list[ActivationFeature]]:
        event.check_shape()
        if self.ended:
            raise TraceFormatError("event after END")
        if self.last_event:
            previous = self.last_event
            if (event.run_id, event.case_id) != (previous.run_id, previous.case_id):
                raise TraceFormatError("mixed run/case")
            if (event.event_id <= previous.event_id or
                    self._time(event) < self._time(previous)):
                raise TraceFormatError("out-of-order temporal event")
            if (event.cycle is None) != (previous.cycle is None):
                raise TraceFormatError("mixed cycle and timestamp-only events")
        obs: list[Observation] = []
        finalized: list[ActivationFeature] = []
        now = self._time(event)

        def observe(kind: str, key: RowKey | None, act_id: int | None = None,
                    duration: Decimal | None = None, affected=()) -> None:
            obs.append(Observation(kind, event.event_id, now, key, act_id, duration,
                                   tuple(affected), event.origin, event.action_id,
                                   event.parent_event_id, event.phase))

        def close(bank: BankKey) -> None:
            interval = self.open.pop(bank, None)
            if interval is None:
                return
            interval.pre = event
            row = interval.act.row_key
            if row in self.closed:
                raise TraceFormatError("previous activation remained unfinalized")
            self.closed[row] = interval
            observe("on_time_observed", row, interval.act.event_id,
                    self._duration(event, interval.act))

        cmd = event.command
        if cmd == "ACT":
            key = event.row_key
            if event.bank_key in self.open:
                raise TraceFormatError("ACT while bank remains open")
            previous = self.closed.pop(key, None)
            if previous is not None:
                record = self._record(previous, event, event)
                finalized.append(record)
                observe("off_time_observed", key, previous.act.event_id, record.tAggOff_ns)
            index = self.activation_counts.get(key, 0) + 1
            self.activation_counts[key] = index
            self.open[event.bank_key] = _Interval(event, index)
            observe("activation_started", key, event.event_id)
        elif cmd == "PRE":
            close(event.bank_key)
        elif cmd == "PREA":
            for bank in sorted(self.open):
                if bank[:2] == event.rank_key:
                    close(bank)
        elif cmd == "RESTORE_COMPLETE":
            interval = self.open.get(event.bank_key)
            if (interval is None or interval.act.row != event.row or
                    event.parent_event_id != interval.act.event_id):
                raise TraceFormatError("restoration not tied to open ACT")
            observe("known_row_restoration", event.row_key, event.parent_event_id)
        elif cmd == "REF_COMPLETE":
            # Empty affected_rows conveys unknown coverage, not whole-rank
            # restoration. Neither explicit nor unknown refresh invents PRE.
            observe("refresh_completed", None, affected=event.affected_rows)
        elif cmd in ("RDA", "WRA"):
            raise TraceFormatError("auto-precharge requires explicit effective close semantics")
        elif cmd == "END":
            for interval in sorted((*self.closed.values(), *self.open.values()),
                                   key=lambda x: x.act.event_id):
                finalized.append(self._record(interval, event))
            self.ended = True
            self.open.clear()
            self.closed.clear()
            observe("trace_ended", None)
        elif cmd not in ("RD", "WR", "REF"):
            raise TraceFormatError(f"unsupported temporal command {cmd}")

        self.last_event = event
        return obs, finalized


def extract_features(events: Iterable[Event], profile: TimingProfile, *,
                     allow_partial_resolved: bool = False
                     ) -> tuple[list[ActivationFeature], list[Observation]]:
    """Batch extraction; fail if the relevant timing/format checks reject it.

    Results from a resolved subset remain partial; they are not evidence of
    native DRAM legality. Use the CLI metadata to retain validation coverage.
    """
    events = list(events)
    report = validate(events, profile, allow_partial_resolved=allow_partial_resolved)
    if not report.valid:
        raise TraceFormatError(f"timing validation rejected trace: {report.to_dict()}")
    tracker = TemporalTracker(profile)
    records, observations = [], []
    for event in events:
        obs, done = tracker.consume(event)
        observations.extend(obs)
        records.extend(done)
    records.sort(key=lambda x: x.act_event_id)
    if len(records) != sum(e.command == "ACT" for e in events):
        raise RuntimeError("activation accounting invariant violated")
    return records, observations


def write_features(path: str | Path, records: Iterable[ActivationFeature]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=[f.name for f in fields(ActivationFeature)])
        writer.writeheader()
        for record in records:
            row = asdict(record)
            writer.writerow({k: "" if v is None else str(v) if isinstance(v, Decimal)
                             else v for k, v in row.items()})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", action="store_true")
    mode.add_argument("--resolved-profile", type=Path)
    parser.add_argument("--allow-partial-resolved", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    profile = fixture_profile() if args.fixture else load_resolved_profile(args.resolved_profile)
    events = read_events(args.trace)
    report = validate(events, profile, allow_partial_resolved=args.allow_partial_resolved)
    records, observations = extract_features(events, profile,
                                             allow_partial_resolved=args.allow_partial_resolved)
    meta = args.output.with_suffix(args.output.suffix + ".meta.json")
    transitions = args.output.with_suffix(args.output.suffix + ".observations.json")
    if any(p.exists() for p in (args.output, meta, transitions)):
        raise FileExistsError("feature artifact already exists")
    write_features(args.output, records)
    with transitions.open("x", encoding="utf-8") as handle:
        json.dump([asdict(x) for x in observations], handle, default=str, indent=2)
        handle.write("\n")
    manifest = {
        "trace": str(args.trace),
        "features": len(records),
        "observations": len(observations),
        "on_censored": sum(x.on_censored for x in records),
        "off_censored": sum(x.off_censored for x in records),
        "validation": report.to_dict(),
        "feature_scope": "observed_temporal_intervals_not_electrical_damage",
    }
    with meta.open("x", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
        handle.write("\n")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
