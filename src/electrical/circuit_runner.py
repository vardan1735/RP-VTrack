"""RP-VTrack E02: isolated, pinned Xyce / Verilog-A simulation execution.

Uses the authors' Docker image and Group A's already-built plugin. Only
tracked source (plus the verified plugin) is copied, not credentials,
untracked data or previously generated MC_* folders. Source is not modified.
Execution evidence is NOT a scientific reproduction or a bit-flip result.
"""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .circuit_adapter import HybridAdapter, ElectricalBlocked, hash_file, safe_child, patch_mc_config, load_reviewed_conditions


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, data: Any) -> None:
    """Atomic result metadata, including fail/blocked outcome."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n",
                       encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _docker_capture(*args: str) -> str:
    if not shutil.which("docker"):
        raise ElectricalBlocked("Docker is missing; enable Docker in Codespaces")
    try:
        result = subprocess.run(["docker", *args], check=True, capture_output=True,
                                text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ElectricalBlocked(f"Docker {args[0]} failed; check Group A setup") from exc
    return result.stdout


def verify_image(adapter: HybridAdapter) -> str:
    image = adapter.image
    _docker_capture("info", "--format", "{{.ServerVersion}}")
    data = json.loads(_docker_capture("image", "inspect", image))
    if len(data) != 1 or data[0].get("Os") != "linux" or data[0].get("Architecture") != "amd64":
        raise ElectricalBlocked("locked image not available as linux/amd64")
    expected = image.removeprefix("docker.io/")
    refs = {x.removeprefix("docker.io/").removeprefix("index.docker.io/")
            for x in data[0].get("RepoDigests", [])}
    if expected not in refs:
        raise ElectricalBlocked("local image has no matching repository digest")
    return str(data[0].get("Id"))


def copy_model(adapter: HybridAdapter, destination: Path,
               tracked: list[str], plugin_sha256: str) -> None:
    destination.mkdir(parents=True, exist_ok=False)
    forbidden = adapter.lock["hybrid_model"]["raw_measurement_csv"]
    for name in tracked:
        rel = Path(name)
        if rel.parts[0].startswith("MC_") or "__pycache__" in rel.parts or name == forbidden:
            continue
        if name == adapter.lock["hybrid_model"]["plugin"]:
            continue
        item = safe_child(adapter.source, name)
        if not item.is_file():
            raise ElectricalBlocked(f"tracked non-file asset {name}; review submodule/layout")
        output = safe_child(destination, name)
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, output)
    target = destination / adapter.plugin.name
    shutil.copy2(adapter.plugin, target)
    if hash_file(target) != plugin_sha256:
        raise ElectricalBlocked("copied plugin does not match build manifest")
    # Recheck source after copying so we do not run an obviously dirty snapshot.
    adapter.verify_source()


def _run_docker(adapter: HybridAdapter, workspace: Path, log: Path, timeout: int) -> list[str]:
    cpus = adapter.lock["docker"]["cpus"]
    if (type(cpus) not in (int, float) or not math.isfinite(cpus) or cpus <= 0):
        raise ValueError("invalid locked CPU budget")
    if "," in str(workspace) or "\n" in str(workspace):
        raise ValueError("workspace path incompatible with Docker --mount")
    name = "rpvtrack-electrical-" + uuid.uuid4().hex[:20]
    command = [
        "docker", "run", "--rm", "--name", name, "--pull", "never",
        "--platform", "linux/amd64", "--cpus", str(cpus), "--network", "none",
        "--mount", f"type=bind,src={workspace.resolve()},dst=/workspace",
        "--workdir", "/workspace", "-e", "XYCE_PLUGIN_PATH=/workspace",
        adapter.image, "/bin/bash", "-ic",
        'export XYCE_PLUGIN_PATH=/workspace; exec "$@"',
        "rpvtrack", "python3",
        adapter.lock["hybrid_model"]["model_entry"],
    ]
    with log.open("x", encoding="utf-8") as handle:
        try:
            proc = subprocess.run(command, stdout=handle, stderr=subprocess.STDOUT,
                                  timeout=timeout, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"hybrid simulation exited {proc.returncode}; inspect {log}")
        except BaseException:
            # Only clean up our uniquely named container, never other workloads.
            try:
                subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=30, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
            raise
    return command


def discover_outputs(workspace: Path, electrical: dict) -> list[dict]:
    """Inventory fresh documented MC output folders; no column guessing."""
    cfg = electrical["execution"]
    if cfg["expected_output_folder_glob"] != "MC_*":
        raise ValueError("unsupported output folder pattern")
    if set(cfg["variation_table_candidates"]) != {"variation_table.csv", "varation_table.csv"}:
        raise ValueError("unsupported variation table candidates")
    folders = sorted(workspace.glob("MC_*"))
    outputs = []
    for folder in folders:
        resolved = safe_child(workspace, folder.name)
        if not resolved.is_dir():
            raise RuntimeError(f"unexpected MC_* non-directory: {folder.name}")
        tables = [safe_child(resolved, n) for n in cfg["variation_table_candidates"]
                  if (resolved / n).exists()]
        if len(tables) != 1 or not tables[0].is_file() or tables[0].stat().st_size == 0:
            raise RuntimeError(f"{folder.name}: missing/ambiguous variation table")
        wave_dir = safe_child(resolved, cfg["waveform_directory"])
        if not wave_dir.is_dir():
            raise RuntimeError(f"{folder.name}: missing waveform directory")
        waves = []
        for entry in sorted(wave_dir.rglob("*")):
            verified = safe_child(workspace, str(entry.relative_to(workspace)))
            if verified.is_file() and verified.stat().st_size > 0:
                waves.append({"path": str(verified.relative_to(workspace)),
                              "sha256": hash_file(verified), "bytes": verified.stat().st_size})
        if not waves:
            raise RuntimeError(f"{folder.name}: no nonempty waveforms")
        table = tables[0]
        outputs.append({
            "folder": folder.name,
            "variation_table": {"path": str(table.relative_to(workspace)),
                                "sha256": hash_file(table), "bytes": table.stat().st_size},
            "waveforms": waves,
        })
    if not outputs:
        raise RuntimeError("model produced no documented fresh MC_* output")
    return outputs


def run_case(adapter: HybridAdapter, output_dir: Path, *, execute: bool = False,
             stage: str = "reproduce_upstream", reviewed_manifest: Path | None = None,
             case_id: str | None = None, seed: int | None = None) -> dict:
    """Execute unmodified authors' config or one pre-reviewed bounded case.

    For reviewed smoke/pilot, sample budget and seed are mapped only using the
    reviewed pinned-schema manifest. Actual successful sample count still
    needs a verified output schema. No automatic full-scale run is attempted.
    """
    if not execute:
        raise ElectricalBlocked("explicit --execute required for circuit simulation")
    if stage not in ("reproduce_upstream", "smoke", "pilot", "full"):
        raise ValueError("unsupported circuit stage")
    output_dir = output_dir.resolve()
    output_root = safe_child(adapter.root, adapter.electrical["execution"]["output_root"])
    if not output_dir.is_relative_to(output_root) or output_dir == output_root:
        raise ValueError("run output must be a child of configured results/raw/electrical")
    output_dir.mkdir(parents=True, exist_ok=False)
    workspace = output_dir / "model"
    receipt = {
        "schema_version": 1, "stage": stage, "started_at": _utc(),
        "status": "running", "source_commit": None, "image": None,
        "case_id": case_id, "seed": seed, "simulation_only": True,
        "calibration_origin": "authors_shipped_1x", "raw_measurement_data_redistributed": False,
        "scientific_reproduction_verified": False, "output_schema_verified": False,
        "config_sha256": hash_file(adapter.config_path), "lock_sha256": hash_file(adapter.lock_path),
    }
    manifest_path = output_dir / "run_manifest.json"
    write_json(manifest_path, receipt)
    try:
        tracked = adapter.verify_source()
        plugin = adapter.verify_plugin()
        receipt.update(source_commit=adapter.commit, image=adapter.image,
                       plugin_sha256=plugin, local_image_id=verify_image(adapter))
        src_cfg = adapter.source / "config.py"
        source = src_cfg.read_text(encoding="utf-8")
        receipt["upstream_config_sha256"] = hash_file(src_cfg)
        fit_name = adapter.lock["hybrid_model"]["calibrated_fit"]
        receipt["fit_sha256"] = hash_file(safe_child(adapter.source, fit_name))
        if stage == "reproduce_upstream":
            if reviewed_manifest is not None or case_id is not None or seed is not None:
                raise ValueError("unmodified reproduction does not accept case/seed overrides")
            updated = source
            receipt["sample_budget"] = None
            receipt["partition"] = "reference"
        else:
            if reviewed_manifest is None or case_id is None or type(seed) is not int:
                raise ElectricalBlocked("reviewed case, source-bound manifest and explicit seed required")
            review = load_reviewed_conditions(reviewed_manifest, adapter)
            case = next((c for c in review["cases"] if c["case_id"] == case_id), None)
            if case is None:
                raise ElectricalBlocked("case is not in reviewed supported conditions")
            ec = adapter.electrical["execution"]
            if stage == "smoke":
                budget = ec["stages"]["smoke"]["monte_carlo_sample_budget"]
                if seed not in ec["seeds"]["smoke"]:
                    raise ValueError("choose a configured smoke seed")
            else:
                budget = ec["stages"]["characterization"][
                    "pilot_sample_budget_per_condition" if stage == "pilot"
                    else "full_sample_budget_per_condition"]
                if case["partition"] not in ("calibration", "validation"):
                    raise ValueError("characterization case must have a preassigned partition")
                if seed not in ec["seeds"][case["partition"]]:
                    raise ValueError("seed must belong to the case partition")
            if type(budget) is not int or not 1 <= budget <= 128:
                raise ValueError("invalid bounded sample budget")
            roles = review["roles"]
            overrides = {**case["overrides"], roles["sample_count"]: budget, roles["seed"]: seed}
            updated = patch_mc_config(source, overrides)
            receipt.update(sample_budget=budget, reviewed_manifest_sha256=hash_file(reviewed_manifest),
                           condition_family_id=case["condition_family_id"],
                           condition_description=case["condition_description"],
                           partition="reference" if stage == "smoke" else case["partition"],
                           applied_mc_fields=sorted(overrides),
                           budget_note="requested configured count; successful count requires output schema")
        copy_model(adapter, workspace, tracked, plugin)
        config = workspace / "config.py"
        # Reproduction runs the byte-for-byte copied authors' configuration.
        if stage != "reproduce_upstream":
            config.write_text(updated, encoding="utf-8")
        if list(workspace.glob("MC_*")):
            raise RuntimeError("fresh workspace contains old MC outputs")
        receipt["executed_config_sha256"] = hash_file(config)
        cop_fit = safe_child(workspace, fit_name)
        if hash_file(cop_fit) != receipt["fit_sha256"]:
            raise RuntimeError("representative calibration changed during copy")
        timeout = adapter.lock["hybrid_model"]["model_timeout_seconds"]
        if type(timeout) is not int or timeout <= 0:
            raise ValueError("model timeout must be positive integer seconds")
        receipt["timeout_seconds"] = timeout
        write_json(manifest_path, receipt)
        _run_docker(adapter, workspace, output_dir / "xyce_config.log", timeout)
        if (hash_file(config) != receipt["executed_config_sha256"]
                or hash_file(cop_fit) != receipt["fit_sha256"]
                or hash_file(workspace / adapter.plugin.name) != plugin):
            raise RuntimeError("model config, fit or plugin changed during execution")
        if hash_file(src_cfg) != receipt["upstream_config_sha256"]:
            raise RuntimeError("upstream source changed during execution")
        receipt["outputs"] = discover_outputs(workspace, adapter.electrical)
        receipt["status"] = "executed_outputs_present"
        receipt["note"] = "Output presence/checksums only; quantitative interpretation requires reviewed schemas."
    except BaseException as exc:
        receipt["status"] = "blocked" if isinstance(exc, ElectricalBlocked) else "failed"
        receipt["error_type"] = type(exc).__name__
        receipt["error"] = str(exc)
        raise
    finally:
        receipt["finished_at"] = _utc()
        write_json(manifest_path, receipt)
    return receipt
