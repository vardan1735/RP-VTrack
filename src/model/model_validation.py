"""RP-VTrack F03: independent held-out electrical-model validation.

Validation rows are not used to tune hyperparameters, select fitted values
or choose failure limits. Unavailable predictions and missing readout labels
are reported explicitly. Passing offline accuracy criteria is not a proof
of security or a license to use this cumulative model as an online policy.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterable

import numpy as np

from .analytical_model import Condition, LookupModel, Target, UnsupportedCondition, finite
from .parameter_fitting import Sample


@dataclass(frozen=True, slots=True)
class FailureLimit:
    """Externally reviewed limit of the same observable and stratum.

    This is a circuit-model criterion, not a real-device threshold. It is
    never selected from validation outcomes or inferred from HCfirst.
    """
    stratum: tuple
    limit: float
    evidence: str

    def __post_init__(self) -> None:
        if len(self.stratum) != 5 or finite(self.limit, "limit") <= 0:
            raise ValueError("positive limit for explicit stratum required")
        if not isinstance(self.evidence, str) or not self.evidence.strip():
            raise ValueError("documented independent readout criterion needed")
        p, d, state, temp, off = self.stratum
        if (not isinstance(p, str) or not p or type(d) is not int or d < 1
                or type(state) is not int or state not in (0, 1) or type(off) is not bool):
            raise ValueError("invalid failure-limit stratum")
        finite(temp, "temperature_C")


def load_failure_limits(path: str | Path, target: Target, commit: str) -> dict[tuple, FailureLimit]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if (data.get("schema_version") != 1 or data.get("reviewed") is not True
            or data.get("source_commit") != commit or data.get("target_metric") != target.metric
            or data.get("target_unit") != target.unit
            or data.get("selected_without_validation_labels") is not True):
        raise ValueError("failure-limit review must match source/metric/unit and precede validation")
    result = {}
    for item in data["limits"]:
        limit = FailureLimit(tuple(item["stratum"]), item["limit"], item["evidence"])
        if limit.stratum in result:
            raise ValueError("duplicate failure-limit stratum")
        result[limit.stratum] = limit
    if not result:
        raise ValueError("no reviewed failure limits")
    return result


@dataclass(frozen=True, slots=True)
class AcceptanceCriteria:
    """Reviewer-chosen offline accuracy requirements, in target units."""
    max_mae: float
    max_absolute_error: float
    min_declared_validation_coverage: float
    min_validation_families: int
    min_validation_draws: int
    require_readout_classification: bool
    max_false_negative_fraction: float | None
    min_classified_each_class: int
    review_note: str

    def __post_init__(self) -> None:
        if (finite(self.max_mae, "max_mae") < 0 or
                finite(self.max_absolute_error, "max_absolute_error") < 0):
            raise ValueError("nonnegative error tolerances required")
        if not 0 < finite(self.min_declared_validation_coverage, "coverage") <= 1:
            raise ValueError("coverage requirement must be between 0 and 1")
        for k in ("min_validation_families", "min_validation_draws", "min_classified_each_class"):
            if type(getattr(self, k)) is not int or getattr(self, k) < 1:
                raise ValueError(f"{k} must be at least one")
        if type(self.require_readout_classification) is not bool:
            raise ValueError("explicit classification requirement required")
        if self.require_readout_classification:
            if self.max_false_negative_fraction is None or not 0 <= finite(
                    self.max_false_negative_fraction, "false negative fraction") <= 1:
                raise ValueError("classification requires reviewed false-negative tolerance")
        elif self.max_false_negative_fraction is not None:
            raise ValueError("classification threshold given without classification requirement")
        if not isinstance(self.review_note, str) or not self.review_note.strip():
            raise ValueError("review note required")


def load_criteria(path: str | Path, target: Target) -> AcceptanceCriteria:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if (data.get("schema_version") != 1 or data.get("reviewed") is not True
            or data.get("target_metric") != target.metric or data.get("target_unit") != target.unit
            or data.get("selected_without_validation_labels") is not True):
        raise ValueError("criteria must be reviewed, unit-matched and predeclared")
    return AcceptanceCriteria(**data["criteria"])


def evaluate(model: LookupModel, validation: Iterable[Sample], *,
             excluded_validation_records: int = 0, limits: dict[tuple, FailureLimit] | None = None,
             criteria: AcceptanceCriteria | None = None, allow_mock: bool = False
             ) -> tuple[dict, list[dict]]:
    """Evaluate against Xyce held-out data (mock mode only for software tests)."""
    rows = list(validation)
    if not rows or any(s.partition != "validation" for s in rows):
        raise ValueError("nonempty held-out validation data required")
    expected = "mock" if allow_mock else "xyce"
    if any(s.backend != expected for s in rows):
        raise ValueError("validation must use Xyce, never emulator training labels")
    if (model.training_backend == "mock") != allow_mock:
        raise ValueError("cannot mix mock model and scientific data")
    if type(excluded_validation_records) is not int or excluded_validation_records < 0:
        raise ValueError("excluded validation count invalid")
    limits = limits or {}
    predictions = []
    errors = []
    family_errors = defaultdict(list)
    counts = dict(tp=0, tn=0, fp=0, fn=0)
    unsupported = defaultdict(int)
    classification_unavailable = 0
    supported_families, supported_draws = set(), set()
    for s in rows:
        record = {
            **asdict(s.condition), "case_id": s.case_id,
            "condition_family_id": s.condition_family_id,
            "parameter_draw_id": s.parameter_draw_id, "sample_id": s.sample_id,
            "cell_id": s.cell_id, "source_run_id": s.source_run_id,
            "truth_backend": s.backend, "observed_target": s.target_value,
            "predicted_target": None, "absolute_error": None, "support": None,
            "readout_status": s.readout_status, "observed_activations": s.observed_activations,
            "hcfirst": s.hcfirst, "hcfirst_right_censored": s.readout_status == "nonflip",
            "normalized_prediction": None, "classification": None, "unavailable_reason": None,
        }
        try:
            pred = model.predict(s.condition)
        except UnsupportedCondition as exc:
            unsupported[str(exc)] += 1
            record.update(support="unsupported", unavailable_reason=str(exc))
            classification_unavailable += 1
            predictions.append(record)
            continue
        err = pred.value - s.target_value
        if not math.isfinite(err):
            raise ValueError("nonfinite prediction error")
        errors.append(err)
        family_errors[s.condition_family_id].append(abs(err))
        supported_families.add(s.condition_family_id)
        supported_draws.add(s.parameter_draw_id)
        record.update(predicted_target=pred.value, absolute_error=abs(err), support=pred.mode,
                      minimum_corner_draw_count=pred.minimum_draw_count)
        limit = limits.get(s.condition.stratum)
        if limit is not None and s.readout_status in ("flip", "nonflip") and (
                s.observed_activations == s.condition.activation_count):
            pred_fraction = pred.value / limit.limit
            if not math.isfinite(pred_fraction):
                raise ValueError("nonfinite normalized prediction")
            predicted_dangerous = pred_fraction >= 1.0
            actual = s.readout_status == "flip"
            label = "tp" if actual and predicted_dangerous else "fn" if actual else (
                "fp" if predicted_dangerous else "tn")
            counts[label] += 1
            record.update(normalized_prediction=pred_fraction, classification=label)
        else:
            classification_unavailable += 1
        predictions.append(record)
    supported = len(errors)
    declared = len(rows) + excluded_validation_records
    positive = counts["tp"] + counts["fn"]
    negative = counts["tn"] + counts["fp"]
    max_error = max(map(abs, errors)) if errors else None
    stable_rmse = (0.0 if max_error == 0 else
                   max_error * math.sqrt(math.fsum((v / max_error)**2 for v in errors) / len(errors))
                   if errors else None)
    summary = {
        "validation_backend": expected, "target_metric": model.target.metric,
        "target_unit": model.target.unit, "eligible_validation_rows": len(rows),
        "excluded_validation_rows": excluded_validation_records, "declared_validation_rows": declared,
        "supported_rows": supported, "unsupported_eligible_rows": len(rows) - supported,
        "unsupported_reasons": dict(unsupported),
        "eligible_coverage": supported / len(rows),
        "declared_validation_coverage": supported / declared,
        "supported_condition_families": len(supported_families),
        "supported_parameter_draws": len(supported_draws),
        "MAE": float(np.mean(np.abs(errors))) if errors else None,
        "RMSE": stable_rmse,
        "max_absolute_error": max_error,
        "mean_signed_error": float(np.mean(errors)) if errors else None,
        "family_macro_MAE": float(np.mean([np.mean(v) for v in family_errors.values()]))
            if family_errors else None,
        "readout_classification": {
            **counts, "classified_positives": positive, "classified_negatives": negative,
            "unavailable_eligible_rows": classification_unavailable,
            "excluded_declared_rows": excluded_validation_records,
            "false_negative_fraction_among_classified_positives": counts["fn"] / positive if positive else None,
            "false_positive_fraction_among_classified_negatives": counts["fp"] / negative if negative else None,
            "threshold_definition": "reviewed_cumulative_metric_limit_not_policy_trigger",
            "not_a_security_guarantee": True,
        },
        "criteria": asdict(criteria) if criteria else None,
        "passed_predeclared_offline_criteria": False,
        "offline_accepted": False,
        "online_policy_ready": False,
        "physical_validation": False,
    }
    reasons = []
    if criteria is None:
        reasons.append("no predeclared reviewed offline acceptance criteria")
    else:
        if not supported:
            reasons.append("no supported held-out observations")
        else:
            if summary["MAE"] > criteria.max_mae:
                reasons.append("MAE exceeds criterion")
            if summary["max_absolute_error"] > criteria.max_absolute_error:
                reasons.append("maximum absolute error exceeds criterion")
        if summary["declared_validation_coverage"] < criteria.min_declared_validation_coverage:
            reasons.append("declared validation coverage below criterion")
        if len(supported_families) < criteria.min_validation_families:
            reasons.append("insufficient supported held-out condition families")
        if len(supported_draws) < criteria.min_validation_draws:
            reasons.append("insufficient supported held-out parameter draws")
        if criteria.require_readout_classification:
            if not limits:
                reasons.append("no reviewed failure limits")
            if classification_unavailable or excluded_validation_records:
                reasons.append("not every declared validation record classified")
            if min(positive, negative) < criteria.min_classified_each_class:
                reasons.append("insufficient observed readout classes")
            if not positive or counts["fn"] / positive > criteria.max_false_negative_fraction:
                reasons.append("false-negative criterion unmet or unavailable")
        summary["passed_predeclared_offline_criteria"] = not reasons
        summary["offline_accepted"] = not reasons and not allow_mock
    if allow_mock:
        reasons.append("synthetic unit-test data cannot validate a scientific estimator")
    summary["blocking_or_review_reasons"] = reasons
    return summary, predictions
