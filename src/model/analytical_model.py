"""RP-VTrack F01: transparent empirical cumulative-disturbance model.

Model = median-of-parameter-draws lookup, with local multilinear interpolation
only when every bracketing corner was observed in the calibration partition.
No monotonicity, physical charge-loss law, or failure voltage is assumed.
The model predicts a cumulative observation-window metric, NOT a causal
per-activation state transition. Mixed histories require separate data.
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, asdict
from typing import Iterable


class UnsupportedCondition(ValueError):
    """Prediction outside reviewed calibration support."""


def finite(value: object, name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite numeric value")
    return float(value)


@dataclass(frozen=True, slots=True)
class Condition:
    pattern: str
    distance: int
    initial_state: int
    temperature_C: float
    activation_count: int
    tAggOn_ns: float
    tAggOff_ns: float | None
    elapsed_ns: float

    def __post_init__(self) -> None:
        if not isinstance(self.pattern, str) or not self.pattern.strip():
            raise ValueError("observed pattern required")
        if type(self.distance) is not int or self.distance < 1:
            raise ValueError("observed positive spatial distance required")
        if type(self.initial_state) is not int or self.initial_state not in (0, 1):
            raise ValueError("explicit initial state required")
        finite(self.temperature_C, "temperature_C")
        if type(self.activation_count) is not int or self.activation_count < 1:
            raise ValueError("uniform activated condition requires positive ACT count")
        if finite(self.tAggOn_ns, "tAggOn_ns") <= 0 or finite(self.elapsed_ns, "elapsed_ns") <= 0:
            raise ValueError("positive observed durations required")
        if self.activation_count == 1:
            if self.tAggOff_ns is not None:
                raise ValueError("one activation cannot reveal its next-ACT off-time")
        else:
            if self.tAggOff_ns is None or finite(self.tAggOff_ns, "tAggOff_ns") <= 0:
                raise ValueError("repeated uniform condition needs observed same-row off-time")

    @property
    def stratum(self) -> tuple:
        # Temperature and spatial distance are discrete reviewed strata.
        # Never interpolate across unknown topology, initial state or pattern.
        return (self.pattern, self.distance, self.initial_state,
                float(self.temperature_C), self.tAggOff_ns is not None)

    @property
    def axis_names(self) -> tuple[str, ...]:
        base = ("activation_count", "tAggOn_ns", "elapsed_ns")
        return base + (("tAggOff_ns",) if self.tAggOff_ns is not None else ())

    @property
    def coordinates(self) -> tuple[float, ...]:
        base = (float(self.activation_count), float(self.tAggOn_ns), float(self.elapsed_ns))
        return base + ((float(self.tAggOff_ns),) if self.tAggOff_ns is not None else ())


@dataclass(frozen=True, slots=True)
class Target:
    metric: str = "signed_excess_voltage_degradation_V"

    def __post_init__(self) -> None:
        if self.metric not in {
            "signed_excess_voltage_degradation_V", "signed_total_voltage_degradation_V",
            "signed_excess_capacitor_degradation_C", "signed_total_capacitor_degradation_C",
        }:
            raise ValueError("unsupported cumulative electrical metric")

    @property
    def unit(self) -> str:
        return "V" if self.metric.endswith("_V") else "C"

    @property
    def requires_control(self) -> bool:
        return "_excess_" in self.metric


@dataclass(frozen=True, slots=True)
class Node:
    condition: Condition
    value: float
    q10_draw_medians: float
    q90_draw_medians: float
    draw_count: int
    cell_count: int

    def __post_init__(self) -> None:
        for name in ("value", "q10_draw_medians", "q90_draw_medians"):
            finite(getattr(self, name), name)
        if not self.q10_draw_medians <= self.value <= self.q90_draw_medians:
            raise ValueError("invalid descriptive spread")
        if (type(self.draw_count) is not int or type(self.cell_count) is not int
                or not 1 <= self.draw_count <= self.cell_count):
            raise ValueError("invalid node observation counts")


@dataclass(frozen=True, slots=True)
class Prediction:
    value: float
    mode: str
    corner_count: int
    minimum_draw_count: int
    # These are descriptive quantiles of calibration draw medians, not
    # statistical confidence limits or guaranteed safety bounds.
    interpolated_q10: float
    interpolated_q90: float


class LookupModel:
    def __init__(self, target: Target, nodes: Iterable[Node], *,
                 training_backend: str, training_scope: str):
        if training_backend not in ("xyce", "rhrp_cpu", "rhrp_gpu", "mock"):
            raise ValueError("unknown training backend")
        if training_scope not in ("reviewed_circuit_model_output",
                                 "reviewed_rhrp_model_output", "synthetic_unit_test_only"):
            raise ValueError("unknown training scope")
        if ((training_backend == "mock") != (training_scope == "synthetic_unit_test_only")
                or (training_backend == "xyce" and training_scope != "reviewed_circuit_model_output")
                or (training_backend.startswith("rhrp") and training_scope != "reviewed_rhrp_model_output")):
            raise ValueError("inconsistent training backend/scope")
        self.target = target
        self.training_backend = training_backend
        self.training_scope = training_scope
        self.nodes = tuple(sorted(nodes, key=lambda n: (n.condition.stratum,
                                                        n.condition.coordinates)))
        self._grid: dict[tuple, dict[tuple, Node]] = {}
        for node in self.nodes:
            grid = self._grid.setdefault(node.condition.stratum, {})
            key = node.condition.coordinates
            if key in grid:
                raise ValueError("duplicate calibration grid node")
            grid[key] = node
        if not self.nodes:
            raise ValueError("empty calibration model")

    def predict(self, condition: Condition) -> Prediction:
        grid = self._grid.get(condition.stratum)
        if grid is None:
            raise UnsupportedCondition("unobserved pattern/distance/state/temperature/off-time stratum")
        point = condition.coordinates
        if point in grid:
            n = grid[point]
            return Prediction(n.value, "exact_grid", 1, n.draw_count,
                              n.q10_draw_medians, n.q90_draw_medians)
        bounds = []
        for i, value in enumerate(point):
            axis = sorted({key[i] for key in grid})
            if value < axis[0] or value > axis[-1]:
                raise UnsupportedCondition(f"outside observed {condition.axis_names[i]} support")
            if value in axis:
                bounds.append(((value, 1.0),))
            else:
                low = max(x for x in axis if x < value)
                high = min(x for x in axis if x > value)
                alpha = (value - low) / (high - low)
                bounds.append(((low, 1 - alpha), (high, alpha)))
        corners = []
        for combination in itertools.product(*bounds):
            key = tuple(x[0] for x in combination)
            if key not in grid:
                raise UnsupportedCondition("incomplete local interpolation cell; no inferred corner")
            weight = math.prod(x[1] for x in combination)
            corners.append((grid[key], weight))
        p = Prediction(
            math.fsum(n.value * w for n, w in corners), "local_multilinear",
            len(corners), min(n.draw_count for n, _ in corners),
            math.fsum(n.q10_draw_medians * w for n, w in corners),
            math.fsum(n.q90_draw_medians * w for n, w in corners),
        )
        if not all(math.isfinite(v) for v in (p.value, p.interpolated_q10, p.interpolated_q90)):
            raise ValueError("nonfinite interpolation result")
        return p

    def to_dict(self) -> dict:
        return {
            "schema_version": 1,
            "model_kind": "cumulative_supported_grid_v1",
            "target_metric": self.target.metric, "target_unit": self.target.unit,
            "training_backend": self.training_backend, "training_scope": self.training_scope,
            "nodes": [asdict(n) for n in self.nodes],
            "allow_extrapolation": False, "require_complete_local_corners": True,
            "descriptive_quantiles_are_guaranteed_bounds": False,
            "online_state_transition_ready": False,
        }

    @classmethod
    def from_dict(cls, data: dict) -> LookupModel:
        if (data.get("schema_version") != 1 or data.get("model_kind") != "cumulative_supported_grid_v1"
                or data.get("allow_extrapolation") is not False
                or data.get("require_complete_local_corners") is not True
                or data.get("online_state_transition_ready") is not False):
            raise ValueError("unsupported model artifact")
        target = Target(data["target_metric"])
        if data["target_unit"] != target.unit:
            raise ValueError("model unit mismatch")
        nodes = []
        for row in data["nodes"]:
            item = dict(row)
            item["condition"] = Condition(**item["condition"])
            nodes.append(Node(**item))
        return cls(target, nodes, training_backend=data["training_backend"],
                   training_scope=data["training_scope"])
