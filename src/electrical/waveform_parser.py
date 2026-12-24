"""RP-VTrack E03: explicit-schema waveform/variation-table parsing.

CSV and whitespace Xyce .prn tables are supported. Header names, source units,
node identity, current polarity and readout meanings must come from reviewed
upstream evidence, not from filename/column-name heuristics.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np

from .circuit_adapter import hash_file

TIME_TO_NS = {"s": 1e9, "ms": 1e6, "us": 1e3, "ns": 1.0, "ps": 1e-3}
SIGNAL_TO_SI = {
    "voltage": {"V": 1.0, "mV": 1e-3, "uV": 1e-6},
    "current": {"A": 1.0, "mA": 1e-3, "uA": 1e-6, "nA": 1e-9, "pA": 1e-12},
}


class WaveformError(ValueError):
    """Invalid or unresolved electrical output schema."""


@dataclass(frozen=True, slots=True)
class SignalSpec:
    column: str
    quantity: str
    unit: str
    evidence: str

    def __post_init__(self) -> None:
        if (not self.column or self.quantity not in SIGNAL_TO_SI
                or self.unit not in SIGNAL_TO_SI[self.quantity]
                or not isinstance(self.evidence, str) or not self.evidence.strip()):
            raise WaveformError("signal requires explicit name, supported unit and semantic evidence")


@dataclass(frozen=True, slots=True)
class WaveformSpec:
    format: str
    time_column: str
    time_unit: str
    time_evidence: str
    signals: dict[str, SignalSpec]

    @classmethod
    def from_dict(cls, data: dict) -> WaveformSpec:
        if not isinstance(data.get("signals"), dict) or not data["signals"]:
            raise WaveformError("explicit signal mappings are required")
        obj = cls(data["format"], data["time_column"], data["time_unit"], data["time_evidence"],
                  {str(k): SignalSpec(**v) for k, v in data["signals"].items()})
        if (obj.format not in ("csv", "xyce_prn") or obj.time_unit not in TIME_TO_NS
                or not obj.time_column or not isinstance(obj.time_evidence, str)
                or not obj.time_evidence.strip()):
            raise WaveformError("explicit format, time column and source unit required")
        names = [v.column for v in obj.signals.values()]
        if len(names) != len(set(names)) or obj.time_column in names:
            raise WaveformError("time and signal column mappings must be distinct")
        return obj


@dataclass(frozen=True, slots=True)
class Waveform:
    time_ns: np.ndarray
    signals_si: dict[str, np.ndarray]
    quantities: dict[str, str]
    source_sha256: str
    source_path: str

    def signal(self, name: str, quantity: str) -> np.ndarray:
        if name not in self.signals_si or self.quantities[name] != quantity:
            raise WaveformError(f"signal {name!r} missing or not {quantity}")
        return self.signals_si[name]


def _header(fields: list[str]) -> list[str]:
    result = [name.strip() for name in fields]
    if not result or any(not name for name in result) or len(result) != len(set(result)):
        raise WaveformError("empty/duplicate table column")
    return result


def _read_csv(path: Path) -> tuple[list[str], Iterable[list[str]]]:
    # Read into memory deliberately for bounded analysis; reject malformed
    # rows instead of filling, sorting or silently deleting them.
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle, strict=True)
        try:
            header = _header(next(reader))
        except StopIteration as exc:
            raise WaveformError("empty CSV") from exc
        rows = [row for row in reader]
    return header, rows


def _read_prn(path: Path) -> tuple[list[str], Iterable[list[str]]]:
    header = None
    rows = []
    footer = False
    with path.open(encoding="utf-8-sig") as handle:
        for number, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            if line.startswith("End of Xyce(TM) Simulation"):
                if footer or header is None:
                    raise WaveformError(f"unexpected Xyce footer at line {number}")
                footer = True
                continue
            if footer:
                raise WaveformError(f"unexpected content after Xyce footer at line {number}")
            if header is None:
                header = _header(line.split())
            else:
                rows.append(line.split())
    if header is None:
        raise WaveformError("empty PRN")
    return header, rows


def parse_waveform(path: str | Path, spec: WaveformSpec) -> Waveform:
    path = Path(path)
    if not path.is_file() or not path.stat().st_size:
        raise WaveformError("waveform missing or empty")
    header, rows = (_read_csv(path) if spec.format == "csv" else _read_prn(path))
    required = [spec.time_column, *(s.column for s in spec.signals.values())]
    if not set(required) <= set(header):
        raise WaveformError("reviewed waveform columns missing: " +
                            ", ".join(sorted(set(required) - set(header))))
    indices = [header.index(col) for col in required]
    numeric = []
    for number, row in enumerate(rows, 2):
        if len(row) != len(header):
            raise WaveformError(f"row {number}: inconsistent column count")
        try:
            item = [float(row[i]) for i in indices]
        except ValueError as exc:
            raise WaveformError(f"row {number}: nonnumeric required column") from exc
        if not all(math.isfinite(x) for x in item):
            raise WaveformError(f"row {number}: nonfinite data")
        numeric.append(item)
    if len(numeric) < 2:
        raise WaveformError("at least two valid samples required")
    values = np.array(numeric, dtype=np.float64)
    time = values[:, 0] * TIME_TO_NS[spec.time_unit]
    if not np.all(np.isfinite(time)) or time[0] < 0 or not np.all(np.diff(time) > 0):
        raise WaveformError("time must be finite, nonnegative and strictly increasing")
    signals = {}
    quantities = {}
    for index, (name, signal) in enumerate(spec.signals.items(), 1):
        array = values[:, index] * SIGNAL_TO_SI[signal.quantity][signal.unit]
        if not np.all(np.isfinite(array)):
            raise WaveformError("nonfinite value after unit conversion")
        array.setflags(write=False)
        signals[name] = array
        quantities[name] = signal.quantity
    time.setflags(write=False)
    return Waveform(time, signals, quantities, hash_file(path), str(path))


def read_variation_table(path: str | Path) -> list[dict[str, str]]:
    """Preserve original headers and untyped field values for explicit mapping."""
    header, rows = _read_csv(Path(path))
    result = []
    for line, row in enumerate(rows, 2):
        if len(row) != len(header):
            raise WaveformError(f"variation table row {line}: inconsistent width")
        result.append(dict(zip(header, row, strict=True)))
    if not result:
        raise WaveformError("empty variation table")
    return result
