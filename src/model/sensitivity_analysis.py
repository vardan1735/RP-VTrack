"""RP-VTrack F04: local, observed-support sensitivity diagnostics.

Only compare adjacent *observed* grid coordinates with all remaining
features held fixed. No arbitrary pattern search, extrapolation, or
extremum discovery. Differences are descriptive of the calibrated model,
not proof of causality or device vulnerability.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from typing import Iterable

import numpy as np

from .analytical_model import LookupModel, Node
from .parameter_fitting import Sample


def observed_axis_contrasts(model: LookupModel, *, max_pairs: int = 10000) -> list[dict]:
    """Consecutive observed points on one axis, exactly matched other features."""
    if type(max_pairs) is not int or max_pairs < 1:
        raise ValueError("max_pairs must be positive")
    groups = defaultdict(list)
    for node in model.nodes:
        c = node.condition
        for i, axis in enumerate(c.axis_names):
            other = tuple(x for j, x in enumerate(c.coordinates) if j != i)
            groups[(c.stratum, axis, other)].append((c.coordinates[i], node))
    # Temperature and distance remain categorical in inference. We can
    # report observed discrete contrasts, not interpolate across them.
    for node in model.nodes:
        c = node.condition
        for axis, other in (
            ("temperature_C", (c.pattern, c.distance, c.initial_state, c.tAggOff_ns is not None)),
            ("distance", (c.pattern, c.initial_state, c.temperature_C, c.tAggOff_ns is not None)),
        ):
            groups[(other, axis, c.coordinates)].append((float(getattr(c, axis)), node))
    result = []
    for (_, axis, _), values in groups.items():
        values.sort(key=lambda item: item[0])
        for (left, low), (right, high) in zip(values, values[1:]):
            if right <= left:
                raise ValueError("ambiguous duplicate coordinate")
            if len(result) >= max_pairs:
                raise ValueError("contrast budget exceeded; review experimental grid")
            delta = high.value - low.value
            result.append({
                "axis": axis, "left_condition": asdict(low.condition),
                "right_condition": asdict(high.condition), "left_value": low.value,
                "right_value": high.value, "signed_difference": delta,
                "difference_per_axis_unit": delta / (right - left),
                "target_unit": model.target.unit,
                "left_draw_count": low.draw_count, "right_draw_count": high.draw_count,
                "interpretation": "observed_matched_coordinate_contrast_not_causal",
            })
    return result


def leave_one_draw_stability(samples: Iterable[Sample], *, backend: str) -> list[dict]:
    """Calibration-only median sensitivity to omission of one parameter draw."""
    groups = defaultdict(lambda: defaultdict(list))
    seen = set()
    for sample in samples:
        if sample.partition != "calibration" or sample.backend != backend:
            raise ValueError("only calibration samples from one backend allowed")
        key = (sample.case_id, sample.parameter_draw_id, sample.sample_id, sample.cell_id)
        if key in seen:
            raise ValueError("duplicate calibration sample")
        seen.add(key)
        groups[sample.condition][sample.parameter_draw_id].append(sample.target_value)
    out = []
    for condition, draws in sorted(groups.items(), key=lambda x: (x[0].stratum, x[0].coordinates)):
        values = np.array([np.median(v) for v in draws.values()], dtype=float)
        median = float(np.median(values))
        shifts = [abs(float(np.median(np.delete(values, i))) - median)
                  for i in range(len(values))] if len(values) > 1 else []
        out.append({
            "condition": asdict(condition), "draw_count": len(values),
            "calibrated_median": median,
            "mean_absolute_leave_one_draw_shift": float(np.mean(shifts)) if shifts else None,
            "max_absolute_leave_one_draw_shift": max(shifts) if shifts else None,
            "status": "descriptive_stability" if shifts else "insufficient_draws",
        })
    return out
