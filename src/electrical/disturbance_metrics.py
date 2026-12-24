"""RP-VTrack E04: quantitative electrical-model metrics (not hardware truth).

Voltage deterioration is signed towards the opposite initial state. Matched
retention subtraction requires matched identities/conditions. Charge is
computed only with explicitly documented capacitance/current semantics.
No fixed voltage bit-flip threshold or extrapolation is invented.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Iterable

import numpy as np

from .waveform_parser import Waveform, WaveformError

TOL_NS = 1e-9


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be finite numeric")
    return float(value)


@dataclass(frozen=True, slots=True)
class CellContext:
    case_id: str
    condition_family_id: str
    parameter_draw_id: str
    partition: str
    sample_id: str
    cell_id: str
    initial_state: int
    temperature_C: float
    start_ns: float
    end_ns: float

    def __post_init__(self) -> None:
        for key in ("case_id", "condition_family_id", "parameter_draw_id", "sample_id", "cell_id"):
            value = getattr(self, key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{key} required")
        if self.partition not in ("calibration", "validation", "reference"):
            raise ValueError("invalid partition")
        if type(self.initial_state) is not int or self.initial_state not in (0, 1):
            raise ValueError("explicit initial state 0 or 1 required")
        _finite(self.temperature_C, "temperature_C")
        if not 0 <= _finite(self.start_ns, "start_ns") < _finite(self.end_ns, "end_ns"):
            raise ValueError("invalid observation window")

    @property
    def elapsed_ns(self) -> float:
        return self.end_ns - self.start_ns

    def require_matching_control(self, control: CellContext) -> None:
        fields = ("sample_id", "cell_id", "parameter_draw_id", "initial_state",
                  "temperature_C", "partition", "condition_family_id")
        if any(getattr(self, k) != getattr(control, k) for k in fields):
            raise ValueError("retention control identity/conditions are not matched")
        if not math.isclose(self.elapsed_ns, control.elapsed_ns, rel_tol=0, abs_tol=TOL_NS):
            raise ValueError("retention control elapsed time differs")


@dataclass(frozen=True, slots=True)
class Readout:
    """Verified upstream readout outcome for one explicitly observed cell."""
    status: str
    observed_activations: int | None
    hcfirst: int | None

    def __post_init__(self) -> None:
        if self.status not in ("flip", "nonflip", "failed", "missing"):
            raise ValueError("unknown readout status")
        for k in ("observed_activations", "hcfirst"):
            n = getattr(self, k)
            if n is not None and (type(n) is not int or n < 0):
                raise ValueError(f"{k} must be nonnegative integer or unknown")
        if self.status in ("flip", "nonflip") and self.observed_activations is None:
            raise ValueError("observed activation count required for valid readout")
        if self.status == "flip":
            if self.hcfirst is None or not 1 <= self.hcfirst <= self.observed_activations:
                raise ValueError("flip requires valid first-flip count within observed activations")
        elif self.hcfirst is not None:
            raise ValueError("only confirmed flips have HCfirst")

    @property
    def right_censored(self) -> bool:
        return self.status == "nonflip"


def _window(wave: Waveform, signal: str, quantity: str,
            start: float, end: float) -> tuple[np.ndarray, np.ndarray]:
    time = wave.time_ns
    data = wave.signal(signal, quantity)
    # No extrapolation; exact requested endpoints are included via interpolation.
    if start < time[0] or end > time[-1] or end <= start:
        raise WaveformError("observation window outside waveform domain")
    inside = (time > start) & (time < end)
    x = np.concatenate(([start], time[inside], [end]))
    y = np.concatenate(([np.interp(start, time, data)], data[inside],
                        [np.interp(end, time, data)]))
    return x, y


def quantify(context: CellContext, wave: Waveform, voltage_signal: str,
             *, control: Waveform | None = None, control_context: CellContext | None = None,
             control_voltage_signal: str | None = None,
             capacitance_F: float | None = None, capacitance_evidence: str | None = None,
             current_signal: str | None = None, charge_degradation_sign: int | None = None,
             current_evidence: str | None = None, readout: Readout | None = None,
             readout_evidence: str | None = None) -> dict:
    """Calculate signed voltage degradation and optional documented charge.

    Capacitance assumes a verified constant lumped node capacitor. Current
    integral is a separately defined component, not added to capacitor charge.
    Failure status remains unknown unless an explicit readout is supplied.
    """
    _, v = _window(wave, voltage_signal, "voltage", context.start_ns, context.end_ns)
    sign = 1 if context.initial_state == 1 else -1
    degradation = float(sign * (v[0] - v[-1]))
    result = {
        **asdict(context), "elapsed_ns": context.elapsed_ns,
        "waveform_sha256": wave.source_sha256,
        "initial_voltage_V": float(v[0]), "final_voltage_V": float(v[-1]),
        "signed_total_voltage_degradation_V": degradation,
        "matched_retention_control": False, "control_waveform_sha256": None,
        "signed_excess_voltage_degradation_V": None,
        "signed_total_capacitor_degradation_C": None,
        "signed_excess_capacitor_degradation_C": None,
        "signed_component_current_integral_C": None,
        "readout_status": "missing", "observed_activations": None, "hcfirst": None,
        "hcfirst_right_censored": False, "hcfirst_censor_count": None,
        "readout_evidence": None, "capacitance_evidence": None, "current_evidence": None,
        "voltage_metric_definition": "signed_towards_opposite_initial_logic_state",
        "scope": "circuit_model_output_not_hardware_measurement",
    }
    if (control is None) != (control_context is None):
        raise ValueError("control waveform and context must be supplied together")
    if control is not None:
        context.require_matching_control(control_context)
        _, cv = _window(control, control_voltage_signal or voltage_signal, "voltage",
                        control_context.start_ns, control_context.end_ns)
        control_deg = float(sign * (cv[0] - cv[-1]))
        result.update(matched_retention_control=True, control_waveform_sha256=control.source_sha256,
                      signed_excess_voltage_degradation_V=degradation - control_deg)
    if capacitance_F is not None:
        c = _finite(capacitance_F, "capacitance_F")
        if c <= 0 or not isinstance(capacitance_evidence, str) or not capacitance_evidence.strip():
            raise ValueError("verified positive constant capacitance and evidence required")
        result["signed_total_capacitor_degradation_C"] = c * degradation
        if result["matched_retention_control"]:
            result["signed_excess_capacitor_degradation_C"] = (
                c * result["signed_excess_voltage_degradation_V"])
        result["capacitance_evidence"] = capacitance_evidence
    if current_signal is not None:
        if (type(charge_degradation_sign) is not int or charge_degradation_sign not in (-1, 1)
                or not isinstance(current_evidence, str) or not current_evidence.strip()):
            raise ValueError("verified current component polarity and evidence required")
        t, current = _window(wave, current_signal, "current", context.start_ns, context.end_ns)
        result["signed_component_current_integral_C"] = float(
            charge_degradation_sign * np.trapezoid(current, x=t * 1e-9))
        result["current_evidence"] = current_evidence
    if readout is not None:
        if not isinstance(readout_evidence, str) or not readout_evidence.strip():
            raise ValueError("verified upstream readout evidence required")
        result.update(readout_status=readout.status, observed_activations=readout.observed_activations,
                      hcfirst=readout.hcfirst, hcfirst_right_censored=readout.right_censored,
                      hcfirst_censor_count=readout.observed_activations if readout.right_censored else None,
                      readout_evidence=readout_evidence)
    if any(isinstance(v, float) and not math.isfinite(v) for v in result.values()):
        raise ValueError("nonfinite computed metric")
    return result


def summarize_readouts(rows: Iterable[dict]) -> dict:
    """Per-case BER conditional on valid observed cells; report missing separately."""
    rows = list(rows)
    if not rows:
        raise ValueError("cannot summarize an empty case")
    if len({r["case_id"] for r in rows}) != 1:
        raise ValueError("BER summary is per case")
    keys = [(r["parameter_draw_id"], r["sample_id"], r["cell_id"]) for r in rows]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate cell observation")
    counts = {k: 0 for k in ("flip", "nonflip", "failed", "missing")}
    for row in rows:
        status = row["readout_status"]
        if status not in counts:
            raise ValueError("unrecognized readout status")
        # Revalidate externally supplied metrics, including censoring.
        Readout(status, row["observed_activations"], row["hcfirst"])
        counts[status] += 1
    valid = counts["flip"] + counts["nonflip"]
    return {
        "case_id": rows[0]["case_id"], "reported_cell_records": len(rows),
        "valid_observed_cells": valid, "flipped_cells": counts["flip"],
        "right_censored_nonflip_cells": counts["nonflip"], "failed_cells": counts["failed"],
        "missing_cells": counts["missing"], "ber_among_valid_observed_cells":
            counts["flip"] / valid if valid else None,
        "denominator_note": "conditional on valid observed cell records; not full array BER",
    }
