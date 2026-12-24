"""RP-VTrack C02: fail-closed timing checks for canonical command fixtures.

Coverage: ACT/PRE/PREA, rank refresh and explicit completion events.
RD/WR and auto-precharge need a simulator-native command-timing adapter and
are deliberately rejected; this checker alone cannot certify DDR4 legality.
Refresh cadence, refresh credit and device-specific limits are not validated.
The built-in cycle profile is an invented unit-test fixture, not JEDEC.
For resolved profiles, accepted traces are explicitly marked subset-only.
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict, deque
from dataclasses import dataclass, asdict
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Iterable, Mapping

from .event_parser import Event, BankKey, BUS_COMMANDS, TraceFormatError, checked_events, read_events

GEOMETRY = ("channels", "ranks_per_channel", "bank_groups_per_rank",
            "banks_per_bank_group", "rows_per_bank", "columns_per_row", "cache_line_bytes")
TIMING = ("tRAS", "tRP", "tRC", "tRCD", "tRRD_S", "tRRD_L", "tFAW", "tRFC", "tREFI")
TIME_TOLERANCE_NS = Fraction(1, 10**9)


def _positive(value: object, field: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{field} needs a positive integer")
    return value


@dataclass(frozen=True, slots=True)
class TimingProfile:
    name: str
    source: str
    tck_ns: Fraction
    geometry: Mapping[str, int]
    timings_cycles: Mapping[str, int]
    fixture_only: bool
    source_commit: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tck_ns, Fraction) or self.tck_ns <= 0:
            raise ValueError("tck_ns must be a positive rational")
        for field in GEOMETRY:
            _positive(self.geometry.get(field), field)
        for field in TIMING:
            _positive(self.timings_cycles.get(field), field)
        if self.timings_cycles["tREFI"] <= self.timings_cycles["tRFC"]:
            raise ValueError("tREFI must exceed tRFC in the supported profile")
        if not self.fixture_only:
            commit = self.source_commit or ""
            if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
                raise ValueError("resolved profile requires pinned 40-character Git commit")

    def ns(self, cycles: int) -> Decimal:
        if type(cycles) is not int or cycles < 0:
            raise ValueError("cycles must be nonnegative integers")
        with localcontext() as ctx:
            ctx.prec = 40
            return Decimal(cycles * self.tck_ns.numerator) / Decimal(self.tck_ns.denominator)

    def check_address(self, event: Event) -> None:
        for value, field in zip(
            (event.channel, event.rank, event.bank_group, event.bank, event.row, event.column),
            GEOMETRY[:6], strict=True,
        ):
            if value is not None and value >= self.geometry[field]:
                raise ValueError(f"{field}: address outside configured geometry")
        for row in event.affected_rows:
            if any(x >= self.geometry[k] for x, k in zip(row, GEOMETRY[:5], strict=True)):
                raise ValueError("affected_rows contains an out-of-range row")


def fixture_profile() -> TimingProfile:
    """Abstract small cycle values, exclusively for software regression."""
    return TimingProfile(
        "abstract_fixture_v1", "project_invented_software_fixture", Fraction(1),
        dict(zip(GEOMETRY, (1, 1, 2, 4, 32, 16, 64), strict=True)),
        dict(zip(TIMING, (4, 3, 7, 2, 2, 3, 12, 8, 1000), strict=True)),
        True,
    )


def load_resolved_profile(path: str | Path) -> TimingProfile:
    """Adapter contract for Group H, not a native simulator configuration.

    JSON fields: schema_version=1, profile, source_commit, source,
    geometry={...}, tCK_ns={numerator,denominator}, timings_cycles={...}.
    All cycle constraints must be in the simulator's DRAM command clock.
    """
    with Path(path).open(encoding="utf-8") as handle:
        data = json.load(handle)
    if data.get("schema_version") != 1 or data.get("profile") != "ddr4_ramulator":
        raise ValueError("unsupported resolved profile schema/name")
    tck = data["tCK_ns"]
    if data.get("source") != "ramulator2_pinned_runtime":
        raise ValueError("resolved timings must identify the pinned simulator runtime")
    return TimingProfile(data["profile"], data["source"],
                         Fraction(_positive(tck["numerator"], "tCK numerator"),
                                  _positive(tck["denominator"], "tCK denominator")),
                         data["geometry"], data["timings_cycles"], False, data["source_commit"])


@dataclass(frozen=True, slots=True)
class Violation:
    event_id: int | None
    constraint: str
    detail: str


@dataclass(frozen=True, slots=True)
class ValidationReport:
    valid: bool
    coverage: str
    full_dram_legality_certified: bool
    profile: str
    events_checked: int
    violations: tuple[Violation, ...] = ()

    def to_dict(self) -> dict:
        return asdict(self)


class _ViolationError(Exception):
    def __init__(self, constraint: str, detail: str):
        self.constraint = constraint
        self.detail = detail


def _require(condition: bool, constraint: str, detail: str) -> None:
    if not condition:
        raise _ViolationError(constraint, detail)


def validate(events: Iterable[Event], profile: TimingProfile, *,
             allow_partial_resolved: bool = False) -> ValidationReport:
    """Check in source order. Stop on the first violation to avoid cascading errors.

    The resolved-profile subset cannot be mistaken for a scientific legality
    certificate: it is blocked by default and reports false for full legality.
    """
    coverage = "abstract_fixture" if profile.fixture_only else "resolved_subset_only"
    def report(ok: bool, count: int, issue: Violation | None = None) -> ValidationReport:
        return ValidationReport(ok, coverage, False, profile.name, count,
                                () if issue is None else (issue,))
    if not profile.fixture_only and not allow_partial_resolved:
        return report(False, 0, Violation(None, "native_timing_adapter_missing",
                                         "full command legality needs Group H integration"))

    t = profile.timings_cycles
    opened: dict[BankKey, Event] = {}
    last_act: dict[BankKey, int] = {}
    last_pre: dict[BankKey, int] = {}
    rank_acts: dict[tuple[int, int], deque[tuple[int, int]]] = defaultdict(deque)
    rank_last_act: dict[tuple[int, int], tuple[int, int]] = {}
    rank_group_last_act: dict[tuple[int, int, int], int] = {}
    # Store (REF event, earliest completion cycle) for explicit matching.
    refreshing: dict[tuple[int, int], tuple[Event, int]] = {}
    restored: set[int] = set()
    last_bus: dict[int, int] = {}
    event = None
    count = 0

    def cycle(e: Event) -> int:
        exact_cycles = Fraction(e.timestamp_ns) / profile.tck_ns
        if e.cycle is None:
            _require(exact_cycles.denominator == 1, "cycle_missing",
                     "timestamp without explicit cycle is not on the exact cycle grid")
            return int(exact_cycles)
        _require(abs(Fraction(e.timestamp_ns) - e.cycle * profile.tck_ns) <= TIME_TOLERANCE_NS,
                 "timestamp_cycle_mismatch", "timestamp_ns and cycle disagree")
        return e.cycle

    def close_bank(bank: BankKey, now: int) -> None:
        if bank in opened:
            _require(now - cycle(opened[bank]) >= t["tRAS"], "tRAS",
                     "PRE before minimum activation duration")
            del opened[bank]
        # Even precharging an idle bank conservatively reserves recovery.
        last_pre[bank] = now

    try:
        for event in checked_events(events):
            count += 1
            if profile.fixture_only:
                _require(event.origin == "synthetic_fixture", "fixture_scope",
                         "invented timing parameters are for synthetic fixtures only")
            try:
                profile.check_address(event)
            except ValueError as exc:
                raise _ViolationError("geometry", str(exc)) from exc
            now = cycle(event)
            cmd = event.command
            if cmd == "END":
                _require(not refreshing, "refresh_incomplete", "END with pending refresh")
                # An open activation may legitimately be censored; leave it open.
                continue
            rank = event.rank_key
            if cmd in BUS_COMMANDS:
                _require(last_bus.get(event.channel, -1) < now, "command_bus",
                         "multiple commands on the same channel at one cycle")
                last_bus[event.channel] = now
            if cmd != "REF_COMPLETE":
                _require(rank not in refreshing, "refresh_busy",
                         "command/completion while rank refresh is pending")
            if cmd == "ACT":
                bank = event.bank_key
                _require(bank not in opened, "bank_open", "ACT to an already open bank")
                if bank in last_pre:
                    _require(now - last_pre[bank] >= t["tRP"], "tRP",
                             "ACT before precharge recovery")
                if bank in last_act:
                    _require(now - last_act[bank] >= t["tRC"], "tRC",
                             "same-bank ACT interval too short")
                hist = rank_acts[rank]
                while hist and now - hist[0][0] >= t["tFAW"]:
                    hist.popleft()
                _require(len(hist) < 4, "tFAW", "fifth ACT within rolling window")
                prev = rank_last_act.get(rank)
                if prev is not None:
                    _require(now - prev[0] >= t["tRRD_S"], "tRRD_S",
                             "rank ACT spacing too short")
                group = (*rank, event.bank_group)
                if group in rank_group_last_act:
                    _require(now - rank_group_last_act[group] >= t["tRRD_L"], "tRRD_L",
                             "same bank-group ACT spacing too short")
                hist.append((now, event.bank_group))
                rank_last_act[rank] = (now, event.bank_group)
                rank_group_last_act[group] = now
                last_act[bank] = now
                opened[bank] = event
            elif cmd == "PRE":
                close_bank(event.bank_key, now)
            elif cmd == "PREA":
                # PREA covers every bank of the rank, including idle banks.
                for bg in range(profile.geometry["bank_groups_per_rank"]):
                    for b in range(profile.geometry["banks_per_bank_group"]):
                        close_bank((*rank, bg, b), now)
            elif cmd in ("RD", "WR", "RDA", "WRA"):
                active = opened.get(event.bank_key)
                _require(active is not None and active.row == event.row, "bank_not_open",
                         "data command does not address the open row")
                _require(now - cycle(active) >= t["tRCD"], "tRCD",
                         "data command too early after ACT")
                _require(cmd not in ("RDA", "WRA"), "auto_precharge_unresolved",
                         "effective close time unavailable")
                raise _ViolationError("data_timing_unresolved",
                                      "native data-command timing constraints not integrated")
            elif cmd == "REF":
                _require(not any(bank[:2] == rank for bank in opened), "refresh_bank_open",
                         "rank REF requires banks closed")
                _require(all(now - pre >= t["tRP"] for bank, pre in last_pre.items()
                             if bank[:2] == rank), "refresh_precharge_recovery",
                         "REF before precharge recovery")
                refreshing[rank] = (event, now + t["tRFC"])
            elif cmd == "REF_COMPLETE":
                pending = refreshing.get(rank)
                _require(pending is not None, "refresh_parent", "no pending REF in rank")
                ref, earliest = pending
                _require(event.parent_event_id == ref.event_id, "refresh_parent",
                         "completion does not identify the pending REF")
                _require(now >= earliest, "tRFC", "refresh completed too early")
                _require(event.origin == ref.origin, "refresh_origin",
                         "completion origin differs from REF")
                _require(event.action_id == ref.action_id, "refresh_action_id",
                         "completion action differs from REF")
                del refreshing[rank]
            elif cmd == "RESTORE_COMPLETE":
                active = opened.get(event.bank_key)
                _require(active is not None and active.row == event.row
                         and active.event_id == event.parent_event_id, "restore_parent",
                         "restoration must identify the matching open ACT")
                _require(active.event_id not in restored, "restore_duplicate",
                         "ACT restoration already completed")
                _require(event.origin == active.origin, "restore_origin",
                         "restoration origin differs from ACT")
                _require(event.action_id == active.action_id, "restore_action_id",
                         "restoration action differs from ACT")
                # For this abstract fixture use tRAS as the explicit completion
                # proxy. Real physical restoration timing needs separate evidence.
                if profile.fixture_only:
                    _require(now - cycle(active) >= t["tRAS"], "fixture_restore_time",
                             "fixture completion before its defined restoration time")
                restored.add(active.event_id)
            else:
                raise _ViolationError("unsupported_command", cmd)
        return report(True, count)
    except TraceFormatError as exc:
        return report(False, count, Violation(None if event is None else event.event_id,
                                              "event_schema", str(exc)))
    except _ViolationError as exc:
        return report(False, count, Violation(None if event is None else event.event_id,
                                              exc.constraint, exc.detail))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--fixture", action="store_true")
    group.add_argument("--resolved-profile", type=Path)
    parser.add_argument("--allow-partial-resolved", action="store_true")
    args = parser.parse_args()
    profile = fixture_profile() if args.fixture else load_resolved_profile(args.resolved_profile)
    result = validate(read_events(args.trace), profile,
                      allow_partial_resolved=args.allow_partial_resolved)
    print(json.dumps(result.to_dict(), indent=2))
    raise SystemExit(0 if result.valid else 1)


if __name__ == "__main__":
    main()
