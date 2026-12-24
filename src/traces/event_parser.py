"""RP-VTrack C03: strict canonical CSV event I/O.

The format is config/dram.yaml's project contract, NOT a native Ramulator
trace format. A simulator adapter must normalize commands and addresses first.
All times are decimal nanoseconds; cycle-based logs retain integer cycles.
One file contains one run/case in source order.
"""
from __future__ import annotations

import argparse
import csv
import json
from dataclasses import dataclass, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Iterator, Mapping

REQUIRED = (
    "run_id", "event_id", "timestamp_ns", "command", "channel", "rank",
    "bank_group", "bank", "row", "origin", "pattern", "case_id",
)
OPTIONAL = (
    "cycle", "column", "request_id", "action_id", "parent_event_id",
    "scope", "affected_rows", "phase",
)
COMMANDS = frozenset(("ACT", "PRE", "PREA", "RD", "WR", "RDA", "WRA",
                      "REF", "REF_COMPLETE", "RESTORE_COMPLETE", "END"))
ORIGINS = frozenset(("workload", "periodic_refresh", "mitigation",
                     "metadata", "synthetic_fixture"))
BUS_COMMANDS = COMMANDS - {"REF_COMPLETE", "RESTORE_COMPLETE", "END"}
RowKey = tuple[int, int, int, int, int]
BankKey = tuple[int, int, int, int]


class TraceFormatError(ValueError):
    """The input is not a valid canonical event stream."""


def _required_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TraceFormatError(f"{name}: expected nonempty text")
    return value.strip()


def _integer(value: object, name: str, *, optional: bool = False) -> int | None:
    if value is None or value == "":
        if optional:
            return None
        raise TraceFormatError(f"{name}: missing integer")
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise TraceFormatError(f"{name}: expected a nonnegative integer")
    if isinstance(value, str) and not (value.isascii() and value.isdecimal()):
        raise TraceFormatError(f"{name}: expected a nonnegative integer")
    result = int(value)
    if result < 0:
        raise TraceFormatError(f"{name}: negative integer")
    return result


def _time(value: object) -> Decimal:
    if isinstance(value, bool) or value is None or value == "":
        raise TraceFormatError("timestamp_ns is missing or not numeric")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise TraceFormatError("invalid timestamp_ns") from exc
    if not result.is_finite() or result < 0:
        raise TraceFormatError("timestamp_ns must be finite and nonnegative")
    return result


def _affected(value: object) -> tuple[RowKey, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise TraceFormatError("affected_rows must be JSON row-key arrays") from exc
    if not isinstance(value, (list, tuple)):
        raise TraceFormatError("affected_rows must be an array")
    result = []
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 5:
            raise TraceFormatError("each affected_rows entry needs five address components")
        result.append(tuple(_integer(x, "affected_rows") for x in item))
    if len(set(result)) != len(result):
        raise TraceFormatError("duplicate affected_rows address")
    return tuple(result)


@dataclass(frozen=True, slots=True)
class Event:
    run_id: str
    event_id: int
    timestamp_ns: Decimal
    command: str
    channel: int | None
    rank: int | None
    bank_group: int | None
    bank: int | None
    row: int | None
    origin: str
    pattern: str
    case_id: str
    cycle: int | None = None
    column: int | None = None
    request_id: str | None = None
    action_id: str | None = None
    parent_event_id: int | None = None
    scope: str | None = None
    affected_rows: tuple[RowKey, ...] = ()
    phase: str | None = None

    @property
    def bank_key(self) -> BankKey:
        key = (self.channel, self.rank, self.bank_group, self.bank)
        if any(x is None for x in key):
            raise TraceFormatError(f"event {self.event_id}: no complete bank key")
        return key

    @property
    def row_key(self) -> RowKey:
        if self.row is None:
            raise TraceFormatError(f"event {self.event_id}: no row")
        return (*self.bank_key, self.row)

    @property
    def rank_key(self) -> tuple[int, int]:
        if self.channel is None or self.rank is None:
            raise TraceFormatError(f"event {self.event_id}: no rank")
        return self.channel, self.rank

    def to_record(self) -> dict:
        result = {field.name: getattr(self, field.name) for field in fields(self)}
        result["timestamp_ns"] = str(self.timestamp_ns)
        result["affected_rows"] = json.dumps(self.affected_rows, separators=(",", ":"))
        return {k: "" if v is None else v for k, v in result.items()}

    @classmethod
    def from_record(cls, record: Mapping[str, object]) -> Event:
        missing = set(REQUIRED) - set(record)
        unknown = set(record) - set(REQUIRED) - set(OPTIONAL)
        if missing or unknown:
            raise TraceFormatError(f"missing fields {sorted(missing)}; unknown {sorted(unknown)}")
        command = _required_text(record["command"], "command")
        origin = _required_text(record["origin"], "origin")
        if command not in COMMANDS or origin not in ORIGINS:
            raise TraceFormatError(f"unsupported command/origin: {command}/{origin}")
        kw = {k: _required_text(record[k], k) for k in ("run_id", "pattern", "case_id")}
        kw.update({k: _integer(record.get(k), k, optional=True)
                   for k in ("channel", "rank", "bank_group", "bank", "row",
                             "cycle", "column", "parent_event_id")})
        kw.update({k: None if record.get(k) in (None, "") else _required_text(record[k], k)
                   for k in ("request_id", "action_id", "scope", "phase")})
        event = cls(**kw, event_id=_integer(record["event_id"], "event_id"),
                    timestamp_ns=_time(record["timestamp_ns"]), command=command,
                    origin=origin, affected_rows=_affected(record.get("affected_rows")))
        event.check_shape()
        return event

    def check_shape(self) -> None:
        """Validate canonical addressing; this does not validate DRAM timing."""
        if self.command not in COMMANDS or self.origin not in ORIGINS:
            raise TraceFormatError("unknown command/origin")
        if not isinstance(self.timestamp_ns, Decimal):
            raise TraceFormatError("Event.timestamp_ns must be Decimal; use from_record to parse")
        _time(self.timestamp_ns)
        if type(self.event_id) is not int:
            raise TraceFormatError("Event.event_id must be int")
        _integer(self.event_id, "event_id")
        for name in ("run_id", "pattern", "case_id"):
            _required_text(getattr(self, name), name)
        for name in ("channel", "rank", "bank_group", "bank", "row", "cycle", "column",
                     "parent_event_id"):
            value = getattr(self, name)
            if value is not None and type(value) is not int:
                raise TraceFormatError(f"Event.{name} must be int or None")
            _integer(value, name, optional=True)
        for name in ("request_id", "action_id", "scope"):
            value = getattr(self, name)
            if value is not None:
                _required_text(value, name)
        if self.phase not in (None, "warmup", "measurement"):
            raise TraceFormatError("unknown phase")
        if self.parent_event_id is not None and self.parent_event_id >= self.event_id:
            raise TraceFormatError("parent_event_id must precede event_id")
        cmd = self.command
        bank_fields = (self.channel, self.rank, self.bank_group, self.bank)
        if cmd in ("ACT", "RD", "WR", "RDA", "WRA", "RESTORE_COMPLETE"):
            self.row_key
            scope = "row"
        elif cmd == "PRE":
            self.bank_key
            if self.row is not None:
                raise TraceFormatError("PRE is bank scoped; row must be null")
            scope = "bank"
        elif cmd in ("PREA", "REF", "REF_COMPLETE"):
            self.rank_key
            if any(x is not None for x in (self.bank_group, self.bank, self.row)):
                raise TraceFormatError(f"{cmd} is rank scoped; bank/row must be null")
            scope = "rank"
        else:
            if any(x is not None for x in (*bank_fields, self.row)):
                raise TraceFormatError("END cannot carry a DRAM address")
            scope = "run"
        if self.scope not in (None, scope):
            raise TraceFormatError(f"{cmd}: inconsistent scope {self.scope}")
        if cmd not in ("RD", "WR", "RDA", "WRA") and self.column is not None:
            raise TraceFormatError(f"{cmd}: unexpected column")
        if cmd in ("RD", "WR", "RDA", "WRA") and self.column is None:
            raise TraceFormatError(f"{cmd}: column required")
        if cmd in ("REF_COMPLETE", "RESTORE_COMPLETE") and self.parent_event_id is None:
            raise TraceFormatError(f"{cmd}: explicit parent_event_id required")
        if not isinstance(self.affected_rows, tuple):
            raise TraceFormatError("Event.affected_rows must be a tuple of row-key tuples")
        if any(not isinstance(key, tuple) or any(type(x) is not int for x in key)
               for key in self.affected_rows):
            raise TraceFormatError("Event.affected_rows must contain integer row-key tuples")
        if self.affected_rows:
            if cmd != "REF_COMPLETE":
                raise TraceFormatError("affected_rows belongs only to REF_COMPLETE")
            for key in _affected(self.affected_rows):
                if key[:2] != self.rank_key:
                    raise TraceFormatError("affected_rows outside completed refresh rank")


def checked_events(events: Iterable[Event]) -> Iterator[Event]:
    """Preserve input order, reject mixed cases, duplicates and missing END.

    Iterate to exhaustion before accepting the trace as complete.
    """
    previous = None
    ended = False
    seen: set[int] = set()
    for event in events:
        event.check_shape()
        if ended:
            raise TraceFormatError("event after END")
        if previous is not None:
            if (event.run_id, event.case_id) != (previous.run_id, previous.case_id):
                raise TraceFormatError("one canonical file must contain one run and case")
            if event.event_id <= previous.event_id or event.timestamp_ns < previous.timestamp_ns:
                raise TraceFormatError("event IDs or timestamps out of source order")
            if (event.cycle is None) != (previous.cycle is None):
                raise TraceFormatError("mixed cycle and non-cycle timestamps")
            if event.cycle is not None and event.cycle < previous.cycle:
                raise TraceFormatError("cycles out of source order")
        if event.parent_event_id is not None and event.parent_event_id not in seen:
            raise TraceFormatError("parent_event_id not present in this trace")
        seen.add(event.event_id)
        previous = event
        ended = event.command == "END"
        yield event
    if not ended:
        raise TraceFormatError("trace must end with an explicit END event")


def read_events(path: str | Path) -> list[Event]:
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames or []
        if len(header) != len(set(header)) or not set(REQUIRED) <= set(header):
            raise TraceFormatError("duplicate or missing canonical header")
        if set(header) - set(REQUIRED) - set(OPTIONAL):
            raise TraceFormatError("unexpected CSV header")
        def records():
            for row in reader:
                try:
                    if None in row or any(v is None for v in row.values()):
                        raise TraceFormatError("unequal CSV field count")
                    yield Event.from_record(row)
                except TraceFormatError as exc:
                    raise TraceFormatError(f"{path}:{reader.line_num}: {exc}") from exc
        return list(checked_events(records()))


def write_events(path: str | Path, events: Iterable[Event]) -> Path:
    records = list(checked_events(events))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation: never silently overwrite another experiment.
    with path.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=REQUIRED + OPTIONAL)
        writer.writeheader()
        writer.writerows(event.to_record() for event in records)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    args = parser.parse_args()
    events = read_events(args.trace)
    print(json.dumps({"schema_valid": True, "events": len(events),
                      "run_id": events[0].run_id, "case_id": events[0].case_id,
                      "timing_validated": False}))


if __name__ == "__main__":
    main()
