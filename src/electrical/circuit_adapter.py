"""RP-VTrack E01: pinned DRAM_ReadDist_Sim source/interface adapter.

The authors' README is the interface contract. Inspection is static and
never executes config.py or imports rhrp. Unreviewed parameter names and
units are deliberately not guessed. Reviewed case overrides are limited to
existing literal scalars in MONTE_CARLO_CONFIG; VARIATION_CONFIG is immutable.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

SHA = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
IMAGE_TAG = "docker.io/eddemirel13/xyce:amd64-v1"
SOURCE_URL = "https://github.com/Eddemirel/DRAM_ReadDist_Sim.git"
MODULES = ("va_modules/Isub.va", "va_modules/edge_pulse_rev.va", "va_modules/senseamp.va")
MC = "MONTE_CARLO_CONFIG"
VAR = "VARIATION_CONFIG"


class ElectricalBlocked(RuntimeError):
    """Required upstream evidence or runtime is missing."""


def hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_child(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError("expected a relative path")
    target = root / name
    resolved = target.resolve()
    if not resolved.is_relative_to(root.resolve()) or resolved == root.resolve():
        raise ValueError(f"path outside workspace: {name}")
    # An output manifest must not redirect access through symlinks.
    for part in (target, *target.parents):
        if part == root:
            break
        if part.is_symlink():
            raise ValueError(f"symlink path rejected: {name}")
    return resolved


def _git(repo: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                                timeout=60, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ElectricalBlocked(f"git {args[0]} failed; run Group A setup") from exc
    return result.stdout


def _read_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError(f"unsupported configuration: {path}")
    return data


@dataclass(frozen=True, slots=True)
class HybridAdapter:
    root: Path
    electrical: dict
    lock: dict
    source: Path
    config_path: Path
    lock_path: Path

    @classmethod
    def load(cls, root: str | Path, config_path: str | Path | None = None) -> HybridAdapter:
        root = Path(root).resolve()
        config_path = Path(config_path).resolve() if config_path else root / "config/electrical.yaml"
        config = _read_yaml(config_path)
        if config.get("config_type") != "electrical" or config.get("source_key") != "hybrid":
            raise ValueError("unexpected electrical config")
        lock_path = safe_child(root, config["tool_lock"])
        lock = _read_yaml(lock_path)
        src = lock["sources"]["hybrid"]
        source = safe_child(root, src["path"])
        if not source.is_relative_to(root / "external") or source == root / "external":
            raise ValueError("hybrid source must be inside external/")
        runtime = config["runtime"]
        model = lock["hybrid_model"]
        if (src["url"] != SOURCE_URL or lock["docker"]["tag"] != IMAGE_TAG
                or lock["docker"]["platform"] != "linux/amd64"
                or tuple(model["modules"]) != MODULES or model["plugin"] != "dram_bundle.so"
                or model["model_entry"] != "config.py"
                or model["calibrated_fit"] != "results/theta_representative.json"
                or model["raw_measurement_csv"] != "data/sasa1b_cells.csv"):
            raise ValueError("lock differs from documented hybrid workflow; review adapter")
        if (runtime["container_workspace"] != "/workspace" or
                runtime["parameter_config_objects"] != [MC, VAR] or
                runtime["environment"]["XYCE_PLUGIN_PATH"] != "/workspace"):
            raise ValueError("unexpected runtime contract")
        calibration = config["calibration"]
        if (calibration["scale"] != 1.0 or not calibration["use_shipped_variation_config"]
                or not calibration["use_shipped_representative_fit"]
                or not calibration["preserve_physical_current_magnitude"]
                or not calibration["preserve_emulator_to_xyce_k_switch_adjustment"]):
            raise ValueError("this adapter preserves the authors' 1x calibration only")
        if not runtime["isolate_each_run"] or not runtime["preserve_upstream_source"]:
            raise ValueError("isolated source preservation is required")
        return cls(root, config, lock, source, config_path, lock_path)

    @property
    def commit(self) -> str:
        pin = self.lock["sources"]["hybrid"].get("commit")
        if not isinstance(pin, str) or not SHA.fullmatch(pin):
            raise ElectricalBlocked("hybrid commit unresolved; run Group A electrical setup --resolve")
        return pin

    @property
    def image(self) -> str:
        cfg = self.lock["docker"]
        pin = cfg.get("digest")
        if not isinstance(pin, str) or not DIGEST.fullmatch(pin):
            raise ElectricalBlocked("Docker digest unresolved; run Group A electrical setup --resolve")
        return cfg["tag"].rsplit(":", 1)[0] + "@" + pin

    @property
    def plugin(self) -> Path:
        return safe_child(self.source, self.lock["hybrid_model"]["plugin"])

    def verify_source(self) -> list[str]:
        if not (self.source / ".git").exists():
            raise ElectricalBlocked("missing hybrid checkout; run Group A electrical setup")
        if _git(self.source, "rev-parse", "HEAD").decode().strip() != self.commit:
            raise ElectricalBlocked("hybrid checkout does not match the locked commit")
        if _git(self.source, "remote", "get-url", "origin").decode().strip() != SOURCE_URL:
            raise ElectricalBlocked("hybrid origin differs from lock")
        if _git(self.source, "status", "--porcelain", "--untracked-files=no").strip():
            raise ElectricalBlocked("tracked hybrid source is modified; preserve and review changes")
        tracked = _git(self.source, "ls-files", "-z").decode().split("\0")
        tracked = sorted(p for p in tracked if p)
        required = {"config.py", "main.py", "dram_array.py", "montecarlo.py", "dram.lib",
                    *MODULES, self.lock["hybrid_model"]["calibrated_fit"]}
        missing = [p for p in sorted(required) if p not in tracked
                   or not safe_child(self.source, p).is_file()]
        for d in ("rhrp", "analysis"):
            if not any(p.startswith(d + "/") for p in tracked):
                missing.append(d + "/")
        if missing:
            raise ElectricalBlocked("README-described tracked files missing: " + ", ".join(missing))
        return tracked

    def verify_plugin(self) -> str:
        path = self.root / "results/setup/hybrid_plugin.json"
        if not self.plugin.is_file() or not self.plugin.stat().st_size or not path.is_file():
            raise ElectricalBlocked("plugin/build provenance missing; run full Group A electrical setup")
        receipt = json.loads(path.read_text(encoding="utf-8"))
        digest = hash_file(self.plugin)
        expected = {"source_commit": self.commit, "image": self.image, "plugin_sha256": digest}
        if any(receipt.get(k) != v for k, v in expected.items()):
            raise ElectricalBlocked("plugin provenance mismatch; rebuild against locked source/image")
        return digest

    def inventory(self) -> dict:
        tracked = self.verify_source()
        config_source = (self.source / "config.py").read_text(encoding="utf-8")
        discovered = {}
        for object_name in (MC, VAR):
            try:
                mapping = _dict_assignment(config_source, object_name)
                discovered[object_name] = _describe_dict(mapping)
            except ElectricalBlocked as exc:
                discovered[object_name] = {"status": "review_required", "reason": str(exc)}
        scripts = {}
        for name in ("main.py", "montecarlo.py", "config.py"):
            tree = ast.parse((self.source / name).read_text(encoding="utf-8"), filename=name)
            # Candidate flags only: AST occurrence does not certify CLI behavior.
            flags = []
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "add_argument"):
                    literal = [a.value for a in node.args if isinstance(a, ast.Constant)
                               and isinstance(a.value, str)]
                    flags.append({"line": node.lineno, "arguments": literal})
            scripts[name] = {"sha256": hash_file(self.source / name), "candidate_flags": flags}
        emulator = []
        for name in tracked:
            if name.startswith("rhrp/") and name.endswith(".py"):
                file = safe_child(self.source, name)
                tree = ast.parse(file.read_text(encoding="utf-8"), filename=name)
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        if node.name in ("ref_edgepulse", "JointGpuLoss") or (
                                "ref_edgepulse" in name and isinstance(node, ast.FunctionDef)):
                            emulator.append({"file": name, "line": node.lineno, "name": node.name,
                                             "signature": ast.unparse(node.args)
                                             if not isinstance(node, ast.ClassDef) else None})
        fit = safe_child(self.source, self.lock["hybrid_model"]["calibrated_fit"])
        fit_json = json.loads(fit.read_text(encoding="utf-8"))
        return {
            "schema_version": 1, "source_commit": self.commit,
            "config_sha256": hash_file(self.source / "config.py"),
            "fit_sha256": hash_file(fit),
            "calibration": "authors_shipped_1x",
            "raw_measurement_csv_present": safe_child(
                self.source, self.lock["hybrid_model"]["raw_measurement_csv"]).is_file(),
            "tracked_files": tracked, "config_objects": discovered,
            "script_candidates": scripts, "emulator_candidates": emulator,
            "fit_top_level_keys": sorted(fit_json) if isinstance(fit_json, dict) else None,
            "precomputed_data_files": [p for p in tracked if p.startswith(("data/", "results/"))
                                       and p.endswith((".csv", ".json"))],
            "review_status": "inventory_only_not_verified_parameter_schema",
            "note": "Static inspection only; no upstream code executed; candidate names do not prove units or semantics.",
        }


def _dict_assignment(source: str, name: str) -> ast.Dict:
    tree = ast.parse(source)
    found = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets):
            if len(node.targets) != 1:
                raise ElectricalBlocked(f"{name}: chained assignment needs manual review")
            found.append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            found.append(node.value)
    if len(found) != 1 or not isinstance(found[0], ast.Dict):
        raise ElectricalBlocked(f"{name}: expected a unique top-level dictionary literal")
    return found[0]


def _literal(node: ast.AST) -> Any:
    try:
        value = ast.literal_eval(node)
    except (ValueError, SyntaxError):
        raise ElectricalBlocked("nonliteral value needs explicit source review")
    if type(value) not in (int, float, str, bool) or (
            isinstance(value, float) and not math.isfinite(value)):
        raise ElectricalBlocked("only finite literal scalar overrides are supported")
    return value


def _dict_fields(node: ast.Dict) -> dict[str, ast.AST]:
    items = {}
    for key, value in zip(node.keys, node.values, strict=True):
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or key.value in items:
            raise ElectricalBlocked("dynamic or duplicate dictionary key; manual review required")
        items[key.value] = value
    return items


def _describe_dict(node: ast.Dict) -> dict:
    try:
        fields = _dict_fields(node)
    except ElectricalBlocked as exc:
        return {"status": "review_required", "reason": str(exc)}
    result = {}
    for name, value in fields.items():
        try:
            literal = _literal(value)
            result[name] = {"line": value.lineno, "literal_type": type(literal).__name__,
                            "literal_value": literal}
        except ElectricalBlocked:
            result[name] = {"line": value.lineno, "literal_type": None,
                            "expression_type": type(value).__name__}
    return {"status": "static_candidates_only", "fields": result}


def patch_mc_config(source: str, overrides: dict[str, Any]) -> str:
    """Patch only existing scalar values in a copied MONTE_CARLO_CONFIG.

    Byte offsets are used because Python AST column positions are UTF-8 bytes.
    Reject expression/nested values. The VARIATION_CONFIG AST must not change.
    """
    if not overrides:
        raise ValueError("empty override set")
    original_variation = ast.dump(_dict_assignment(source, VAR), include_attributes=False)
    fields = _dict_fields(_dict_assignment(source, MC))
    unknown = set(overrides) - set(fields)
    if unknown:
        raise ElectricalBlocked("unrecognized MONTE_CARLO_CONFIG fields: " + ", ".join(sorted(unknown)))
    raw = source.encode("utf-8")
    lines = raw.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    replacements = []
    for key, value in overrides.items():
        node = fields[key]
        old = _literal(node)
        if type(value) is not type(old) or (isinstance(value, float) and not math.isfinite(value)):
            raise ElectricalBlocked(f"invalid type for {key}; expected {type(old).__name__}")
        start = offsets[node.lineno - 1] + node.col_offset
        end = offsets[node.end_lineno - 1] + node.end_col_offset
        replacements.append((start, end, repr(value).encode()))
    for start, end, replacement in sorted(replacements, reverse=True):
        raw = raw[:start] + replacement + raw[end:]
    updated = raw.decode("utf-8")
    if ast.dump(_dict_assignment(updated, VAR), include_attributes=False) != original_variation:
        raise RuntimeError("calibrated VARIATION_CONFIG changed")
    new_fields = _dict_fields(_dict_assignment(updated, MC))
    if any(_literal(new_fields[k]) != v for k, v in overrides.items()):
        raise RuntimeError("config override verification failed")
    return updated


def load_reviewed_conditions(path: Path, adapter: HybridAdapter) -> dict:
    """Read a commit-bound reviewer manifest; never infer units or field roles.

    The reviewer approves a bounded inventory of *existing supported*
    conditions, with evidence file and line, and sample/seed fields.
    Manifest approval is user/researcher evidence, not independent validation.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if (data.get("schema_version") != 1 or data.get("reviewed") is not True
            or data.get("source_commit") != adapter.commit
            or data.get("config_sha256") != hash_file(adapter.source / "config.py")):
        raise ElectricalBlocked("reviewed supported-conditions manifest missing, stale or unapproved")
    if not isinstance(data.get("review_note"), str) or not data["review_note"].strip():
        raise ElectricalBlocked("manifest needs a reviewer explanation")
    source = (adapter.source / "config.py").read_text(encoding="utf-8")
    fields = _dict_fields(_dict_assignment(source, MC))
    roles = data["roles"]
    if not isinstance(roles, dict) or set(roles) != {"sample_count", "seed"}:
        raise ElectricalBlocked("review must identify the actual sample-count and seed fields")
    approved = data["approved_fields"]
    if not isinstance(approved, dict) or not approved:
        raise ElectricalBlocked("no reviewed override fields")
    for key, proof in approved.items():
        if key not in fields or not isinstance(proof, dict):
            raise ElectricalBlocked(f"unrecognized reviewed key {key}")
        _literal(fields[key])
        evidence = safe_child(adapter.source, proof["evidence_file"])
        lines = evidence.read_text(encoding="utf-8").splitlines()
        if (type(proof.get("evidence_line")) is not int
                or not 1 <= proof["evidence_line"] <= len(lines)
                or not isinstance(proof.get("meaning_and_unit"), str)
                or not proof["meaning_and_unit"].strip()
                or proof.get("evidence_sha256") != hash_file(evidence)
                or proof["evidence_file"] not in adapter.verify_source()):
            raise ElectricalBlocked(f"invalid/stale source evidence for {key}")
    if len(set(roles.values())) != 2 or any(k not in approved for k in roles.values()):
        raise ElectricalBlocked("sample count and seed must be distinct reviewed fields")
    if any(type(_literal(fields[k])) is not int for k in roles.values()):
        raise ElectricalBlocked("sample count and seed must be integer literal fields")
    # Only reviewed, predeclared operating conditions; no unconstrained search.
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases or len(cases) > 32:
        raise ElectricalBlocked("reviewed manifest must contain 1–32 named simulation cases")
    seen = set()
    family_partition = {}
    for case in cases:
        cid = case.get("case_id")
        if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", cid) or cid in seen:
            raise ElectricalBlocked("invalid/duplicate reviewed case ID")
        seen.add(cid)
        if not isinstance(case.get("overrides"), dict) or (
                set(case["overrides"]) - set(approved) or
                set(case["overrides"]) & set(roles.values())):
            raise ElectricalBlocked(f"{cid}: overrides are not reviewed condition fields")
        if not isinstance(case.get("condition_family_id"), str) or not case["condition_family_id"].strip():
            raise ElectricalBlocked("condition_family_id required")
        partition = case.get("partition")
        if partition not in ("calibration", "validation", "reference"):
            raise ElectricalBlocked("reviewed case partition required before generation")
        family = case["condition_family_id"]
        if family in family_partition and family_partition[family] != partition:
            raise ElectricalBlocked("condition family crosses partitions")
        family_partition[family] = partition
        if not isinstance(case.get("condition_description"), str) or not case["condition_description"].strip():
            raise ElectricalBlocked("condition description required")
        patch_mc_config(source, {**case["overrides"], roles["sample_count"]: 2,
                                 roles["seed"]: 1729})
    return data
