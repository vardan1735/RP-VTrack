"""RP-VTrack F02: fit the empirical lookup on calibration rows only.

Group E CSVs preserve cell identities and explicit partitions. The optional
reviewed rhrp result contract uses the same CSV schema and is a separate
training backend, never the independent validation reference. No guessed
emulator function signatures, original measurement fitting or model-data
mixing occurs here.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np

from .analytical_model import Condition, Target, Node, LookupModel, finite

XYCE_SCOPE = "reviewed_circuit_model_output"
EMULATOR_SCOPE = "reviewed_rhrp_model_output"
MOCK_SCOPE = "synthetic_unit_test_only"


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True, slots=True)
class Sample:
    condition: Condition
    target_value: float
    case_id: str
    condition_family_id: str
    parameter_draw_id: str
    sample_id: str
    cell_id: str
    source_run_id: str
    partition: str
    backend: str
    readout_status: str
    observed_activations: int | None
    hcfirst: int | None

    def __post_init__(self) -> None:
        finite(self.target_value, "target_value")
        for k in ("case_id", "condition_family_id", "parameter_draw_id", "sample_id",
                  "cell_id", "source_run_id"):
            if not isinstance(getattr(self, k), str) or not getattr(self, k).strip():
                raise ValueError(f"{k} required")
        if self.partition not in ("calibration", "validation"):
            raise ValueError("reference rows must not enter fitting or validation")
        if self.backend not in ("xyce", "rhrp_cpu", "rhrp_gpu", "mock"):
            raise ValueError("unsupported backend")
        if self.readout_status not in ("flip", "nonflip", "missing", "failed"):
            raise ValueError("unknown readout status")
        for n in (self.observed_activations, self.hcfirst):
            if n is not None and (type(n) is not int or n < 0):
                raise ValueError("invalid readout count")
        if self.readout_status in ("flip", "nonflip") and self.observed_activations is None:
            raise ValueError("valid readout requires observed count")
        if self.readout_status == "flip":
            if self.hcfirst is None or not 1 <= self.hcfirst <= self.observed_activations:
                raise ValueError("invalid HCfirst")
        elif self.hcfirst is not None:
            raise ValueError("nonflip/missing/failed must not contain HCfirst")


@dataclass(frozen=True, slots=True)
class Dataset:
    samples: tuple[Sample, ...]
    backend: str
    scope: str
    provenance: dict
    excluded_counts: dict
    total_records: int
    # Keep partition identities of excluded records too; do not hide leakage
    # simply by dropping an unsupported waveform or missing metric.
    partition_identities: tuple[tuple[str, str, str], ...]

    @property
    def calibration(self) -> list[Sample]:
        return [s for s in self.samples if s.partition == "calibration"]

    @property
    def validation(self) -> list[Sample]:
        return [s for s in self.samples if s.partition == "validation"]


def assert_disjoint(identities: Iterable[tuple[str, str, str]]) -> None:
    partitions: dict[tuple[str, str], str] = {}
    for category, identity, partition in identities:
        if not identity or partition not in ("calibration", "validation"):
            raise ValueError("invalid partition identity")
        key = (category, identity)
        if key in partitions and partitions[key] != partition:
            raise ValueError(f"{category} overlaps calibration/validation: {identity}")
        partitions[key] = partition


def _number(row: dict, key: str) -> float:
    try:
        value = float(row[key])
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"missing/invalid numeric {key}") from exc
    if not math.isfinite(value):
        raise ValueError(f"nonfinite {key}")
    return value


def _int(row: dict, key: str, *, optional: bool = False) -> int | None:
    value = row.get(key, "")
    if optional and value == "":
        return None
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError(f"invalid integer {key}")
    return int(value)


def _bool(row: dict, key: str) -> bool:
    value = row.get(key, "")
    if value not in ("True", "False", "true", "false"):
        raise ValueError(f"explicit boolean {key} required")
    return value.lower() == "true"


def _load_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, strict=True)
        header = reader.fieldnames or []
        if len(header) != len(set(header)):
            raise ValueError("duplicate CSV header")
        rows = list(reader)
        if any(None in r or any(v is None for v in r.values()) for r in rows):
            raise ValueError("inconsistent CSV columns")
    return rows


def load_dataset(directory: str | Path, target: Target, *, emulator: bool = False) -> Dataset:
    """Load Group E reviewed outputs, or a separately reviewed emulator export.

    An emulator export must be generated after actual API inspection, contain
    cell_metrics.csv with the Group E contract and emulator_manifest.json:
    schema_version=1, scope=reviewed_rhrp_model_output, backend=rhrp_cpu/gpu,
    source_commit, fit_sha256, metrics_sha256, api_evidence, reviewed=true,
    physical_measurement=false, records. Emulator validation rows are rejected.
    """
    directory = Path(directory)
    metrics = directory / "cell_metrics.csv"
    manifest_path = directory / ("emulator_manifest.json" if emulator else "analysis_manifest.json")
    if not metrics.is_file() or not manifest_path.is_file():
        raise FileNotFoundError("reviewed Group E cell metrics and manifest are required")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    scope = EMULATOR_SCOPE if emulator else XYCE_SCOPE
    backend = manifest.get("backend") if emulator else "xyce"
    if (manifest.get("schema_version") != 1 or manifest.get("scope") != scope
            or manifest.get("physical_measurement") is not False):
        raise ValueError("invalid model-data manifest scope")
    commit = manifest.get("source_commit", "")
    if (not isinstance(commit, str) or len(commit) != 40
            or any(x not in "0123456789abcdef" for x in commit)):
        raise ValueError("missing pinned source commit")
    metrics_hash = digest(metrics)
    if emulator:
        if (backend not in ("rhrp_cpu", "rhrp_gpu") or manifest.get("reviewed") is not True
                or not isinstance(manifest.get("api_evidence"), str) or not manifest["api_evidence"].strip()
                or manifest.get("metrics_sha256") != metrics_hash
                or not isinstance(manifest.get("fit_sha256"), str)
                or len(manifest["fit_sha256"]) != 64
                or any(x not in "0123456789abcdef" for x in manifest["fit_sha256"])):
            raise ValueError("reviewed, checksummed emulator export and actual API evidence required")
    else:
        image = manifest.get("image", "")
        if not isinstance(image, str) or "@sha256:" not in image or len(image.split("@sha256:")[-1]) != 64:
            raise ValueError("missing pinned Xyce image in Group E manifest")
        # Group E v1 did not record a CSV checksum. Compute it now as F's
        # input identity, not as proof of earlier saved bytes.
    rows = _load_csv(metrics)
    if len(rows) != manifest.get("records") or not rows:
        raise ValueError("CSV record count differs from analysis manifest")
    excluded: Counter = Counter()
    identities = []
    seen = set()
    usable = []
    for row in rows:
        part = row.get("partition")
        if part == "reference":
            excluded["reference_only"] += 1
            continue
        if part not in ("calibration", "validation") or (emulator and part == "validation"):
            raise ValueError("invalid partition; emulator data is calibration only")
        if row.get("scope") != ("circuit_model_output_not_hardware_measurement" if not emulator
                                else "rhrp_model_output_not_hardware_measurement"):
            raise ValueError("cell metric provenance scope mismatch")
        fields = ("case_id", "condition_family_id", "parameter_draw_id", "sample_id",
                  "cell_id", "source_run_id")
        if any(not row.get(k, "").strip() for k in fields):
            raise ValueError("missing cell/run/family identity")
        for category, key in (("family", "condition_family_id"), ("draw", "parameter_draw_id"),
                              ("run", "source_run_id"), ("case", "case_id")):
            identities.append((category, row[key], part))
        identity = tuple(row[k] for k in ("case_id", "parameter_draw_id", "sample_id", "cell_id"))
        if identity in seen:
            raise ValueError("duplicate cell observation")
        seen.add(identity)
        if not _bool(row, "feature_schema_verified"):
            excluded[f"{part}:unreviewed_features"] += 1
            continue
        if row.get("timing_feature_kind") != "uniform_observed":
            excluded[f"{part}:history_only"] += 1
            continue
        count = _int(row, "activation_count")
        if count == 0:
            excluded[f"{part}:retention_only"] += 1
            continue
        if not row.get("tAggOff_ns") and count > 1:
            excluded[f"{part}:unobserved_off_time"] += 1
            continue
        if row.get("waveform_status") != "parsed" or row.get("readout_status") == "failed":
            excluded[f"{part}:failed_or_missing_waveform"] += 1
            continue
        if not row.get(target.metric):
            excluded[f"{part}:metric_missing"] += 1
            continue
        if target.requires_control and not _bool(row, "matched_retention_control"):
            excluded[f"{part}:unmatched_retention_control"] += 1
            continue
        condition = Condition(
            row["pattern"], _int(row, "distance"), _int(row, "initial_state"),
            _number(row, "temperature_C"), count, _number(row, "tAggOn_ns"),
            _number(row, "tAggOff_ns") if row.get("tAggOff_ns") else None,
            _number(row, "elapsed_ns"),
        )
        usable.append(Sample(condition, _number(row, target.metric),
                             *(row[k] for k in fields), part, backend, row["readout_status"],
                             _int(row, "observed_activations", optional=True),
                             _int(row, "hcfirst", optional=True)))
    assert_disjoint(identities)
    if not usable:
        raise ValueError(f"no eligible uniform observations: {dict(excluded)}")
    return Dataset(tuple(usable), backend, scope, {
        "source_commit": commit, "image": manifest.get("image"), "fit_sha256": manifest.get("fit_sha256"),
        "metrics_sha256": metrics_hash, "manifest_sha256": digest(manifest_path),
        "directory": str(directory), "input_checksum_origin": "computed_at_Group_F",
    }, dict(excluded), len(rows), tuple(identities))


def fit_lookup(samples: Iterable[Sample], target: Target, *, backend: str,
               scope: str) -> LookupModel:
    """Equal weight to each independent parameter draw at a grid node.

    Cells are aggregated within a draw first; then the draw medians are
    aggregated. Descriptive quantiles are not guaranteed bounds.
    """
    samples = list(samples)
    if not samples or any(s.partition != "calibration" or s.backend != backend for s in samples):
        raise ValueError("fit accepts nonempty calibration data from one backend only")
    seen = set()
    groups: dict[Condition, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for s in samples:
        identity = (s.case_id, s.parameter_draw_id, s.sample_id, s.cell_id)
        if identity in seen:
            raise ValueError("duplicate training observation")
        seen.add(identity)
        groups[s.condition][s.parameter_draw_id].append(s.target_value)
    nodes = []
    for condition, draws in groups.items():
        medians = np.array([np.median(values) for values in draws.values()], dtype=float)
        nodes.append(Node(condition, float(np.median(medians)),
                          float(np.quantile(medians, 0.1)), float(np.quantile(medians, 0.9)),
                          len(draws), sum(len(values) for values in draws.values())))
    return LookupModel(target, nodes, training_backend=backend, training_scope=scope)
