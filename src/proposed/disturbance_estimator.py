"""G02: causal estimator contract and deliberately nonphysical test double.

The Group F cumulative endpoint lookup cannot be summed on ACT/PRE. A later
scientific implementation needs independently validated incremental state
transitions (including partial-open observations, history and restoration).
No real DRAM model or device thresholds are provided by this test double.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from src.traces.event_parser import RowKey


class ScientificRunBlocked(RuntimeError):
    """A scientific dependency is missing or not yet supported."""


@dataclass(frozen=True, slots=True)
class ActivationContext:
    aggressor: RowKey
    victim: RowKey
    distance: int
    observed_off_ns: Decimal | None  # None means not observed, NOT zero.
    prior_score: Decimal


@dataclass(frozen=True, slots=True)
class OpenIntervalContext:
    aggressor: RowKey
    victim: RowKey
    distance: int
    age_start_ns: Decimal
    age_end_ns: Decimal
    observed_off_ns: Decimal | None
    prior_score: Decimal


class IncrementalEstimator(Protocol):
    """Return deltas, never cumulative endpoints.

    The contract is provisional: a real model may need additional latent
    state rather than the single scalar currently used in the test double.
    """
    def activation_increment(self, context: ActivationContext) -> Decimal: ...
    def open_increment(self, context: OpenIntervalContext) -> Decimal: ...


def checked_increment(value: Decimal) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError("estimator returned an invalid incremental score")
    return value


class FixtureEstimator:
    """Invented dimensionless arithmetic, solely for unit tests.

    Time fields labelled ns follow Group C's abstract fixture clock. Neither
    the coefficients nor the score correspond to current, voltage, actual
    disturbance, any device, or any calibrated failure probability. Off-time
    is recorded but not interpreted as physical recovery.
    """
    model_kind = "nonphysical_fixture_increment_v1"
    scientific_ready = False

    @staticmethod
    def activation_increment(context: ActivationContext) -> Decimal:
        if context.distance != 1:
            raise ValueError("fixture estimator supports only toy adjacent rows")
        return Decimal("0.10")

    @staticmethod
    def open_increment(context: OpenIntervalContext) -> Decimal:
        if context.distance != 1 or context.age_start_ns < 0 or (
            context.age_end_ns < context.age_start_ns
        ):
            raise ValueError("invalid fixture interval")
        return Decimal("0.025") * (context.age_end_ns - context.age_start_ns)


def require_scientific_estimator(path: str | Path) -> None:
    """Fail closed: no compatible validated transition implementation yet."""
    path = Path(path)
    if not path.is_file():
        raise ScientificRunBlocked(f"Missing Group F artifact: {path}")
    try:
        artifact = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScientificRunBlocked(f"Invalid model artifact: {path}") from exc
    if not isinstance(artifact, dict):
        raise ScientificRunBlocked("Estimator artifact must be a JSON object")
    if artifact.get("model_kind") == "cumulative_supported_grid_v1":
        raise ScientificRunBlocked(
            "Group F cumulative endpoint estimates are not incremental transitions"
        )
    if artifact.get("online_state_transition_ready") is not True or (
        artifact.get("online_policy_ready") is not True
    ):
        raise ScientificRunBlocked("Model has no validated online transition/policy readiness")
    # Readiness booleans alone are not evidence or a model implementation.
    raise ScientificRunBlocked(
        "No reviewed online transition schema/implementation is supported yet"
    )
