#!/usr/bin/env python3
"""Run bounded repository checks and record results. No physical security claim."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PHASES = (
    "tests", "traces", "baseline", "electrical-inventory", "model-demo",
    "rp-vtrack-demo", "performance-demo", "native-smoke", "report-demo", "full-demo",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_head() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
            stderr=subprocess.DEVNULL, timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def output_path(value: Path | None, phase: str) -> Path:
    allowed = (ROOT / "results/generated/automation").resolve()
    if not allowed.is_relative_to(ROOT):
        raise ValueError("automation directory must be inside the repository")
    default = allowed / (
        f"{phase}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-"
        f"{uuid.uuid4().hex[:8]}"
    )
    target = (ROOT / value).resolve() if value is not None else default
    if target == allowed or not target.is_relative_to(allowed):
        raise ValueError("output must be a new subdirectory of results/generated/automation")
    target.mkdir(parents=True, exist_ok=False)
    return target


def module(name: str, *args: str) -> list[str]:
    return [sys.executable, "-m", name, *args]


def plan(phase: str, out: Path) -> list[tuple[str, list[str], int]]:
    trace = str(out / "events.csv")
    trace_steps = [
        ("generate_fixture", module("src.traces.trace_generator", "--output", trace), 120),
        ("validate_fixture", module("src.traces.timing_validator", trace, "--fixture"), 120),
        ("extract_features", module("src.traces.temporal_features", trace, "--fixture",
                                    "--output", str(out / "features.csv")), 120),
    ]
    tests = [("unit_and_integration_tests",
              module("unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"), 600)]
    report = [("diagnostic_report", module("src.analysis.generate_report", "--demo",
                                         "--output", str(out / "report")), 600)]
    plans = {
        "tests": tests,
        "traces": trace_steps,
        "baseline": [("baseline_fixtures", module("experiments.reproduce_vtrack",
                        "--profile", "paper_timed_comparison",
                        "--output", str(out / "baseline")), 300)],
        "electrical-inventory": [("hybrid_source_inventory",
            module("experiments.characterize_disturbance", "--root", str(ROOT),
                   "inventory", "--output", str(out / "electrical_inventory")), 180)],
        "model-demo": [("model_fitting_fixture", module("experiments.develop_model", "--demo",
                                                      "--output", str(out / "model")), 300)],
        "rp-vtrack-demo": [("policy_fixture", module("experiments.run_rp_vtrack", "--demo",
                                                   "--output", str(out / "policy")), 300)],
        "performance-demo": [("statistics_parser_fixture",
            module("experiments.performance_evaluation", "--demo",
                   "--output", str(out / "performance")), 300)],
        "native-smoke": [("unprotected_ramulator_smoke",
            module("experiments.performance_evaluation", "--native", "--timeout", "180",
                   "--output", str(out / "native")), 1200)],
        "report-demo": report,
        "full-demo": tests + trace_steps + report,
    }
    return plans[phase]


def write_manifest(path: Path, data: dict[str, Any]) -> None:
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def run(phase: str, out: Path) -> int:
    env = os.environ.copy()
    env["MPLBACKEND"] = "Agg"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT), env.get("PYTHONPATH")]))
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), env.get("PATH", "")])
    manifest_path = out / "phase_manifest.json"
    manifest = {
        "schema_version": 1, "phase": phase, "started_at_utc": utc_now(),
        "project_commit": git_head(), "python": sys.version.split()[0],
        "platform": platform.platform(),
        "inputs_sha256": {str(p.relative_to(ROOT)): file_hash(p)
                          for p in [ROOT / "tools.lock.yaml", ROOT / "requirements.txt",
                                    *sorted((ROOT / "config").glob("*.yaml"))]
                          if p.is_file()},
        "scope": ("unprotected_native_smoke" if phase == "native-smoke"
                  else "source_inventory_only" if phase == "electrical-inventory"
                  else "software_regression_fixtures_only"),
        "scientific_security_eligible": False,
        "scientific_performance_eligible": False,
        "physical_measurements_performed": False,
        "status": "running", "steps": [],
    }
    write_manifest(manifest_path, manifest)
    code = 0
    try:
        for number, (name, cmd, timeout) in enumerate(plan(phase, out), 1):
            log = out / f"{number:02d}_{name}.log"
            record = {"name": name, "command": cmd, "log": log.name,
                      "started_at_utc": utc_now(), "timeout_seconds": timeout,
                      "status": "running"}
            manifest["steps"].append(record)
            write_manifest(manifest_path, manifest)
            print(f"[{number}] {name}: {log.relative_to(ROOT)}", flush=True)
            try:
                with log.open("x", encoding="utf-8") as handle:
                    process = subprocess.run(cmd, cwd=ROOT, env=env, stdout=handle,
                                             stderr=subprocess.STDOUT, timeout=timeout)
                code = process.returncode
            except subprocess.TimeoutExpired:
                code = 124
                record["error"] = "step timed out"
            except OSError as exc:
                code = 1
                record["error"] = str(exc)
            record["exit_code"] = code
            record["finished_at_utc"] = utc_now()
            if log.is_file():
                record["log_sha256"] = file_hash(log)
            record["status"] = ("passed" if code == 0 else
                                "blocked_or_failed" if code == 2 and phase in
                                ("electrical-inventory", "native-smoke") else "failed")
            write_manifest(manifest_path, manifest)
            if code:
                manifest["status"] = record["status"]
                print(f"Stopped: {name} exited {code}; inspect {log}", file=sys.stderr)
                break
        else:
            manifest["status"] = (
                "native_smoke_completed_unvalidated" if phase == "native-smoke"
                else "inventory_only" if phase == "electrical-inventory"
                else "fixture_passed"
            )
    except KeyboardInterrupt:
        code = 130
        manifest["status"] = "interrupted"
        if manifest["steps"] and manifest["steps"][-1]["status"] == "running":
            manifest["steps"][-1]["status"] = "interrupted"
    except Exception as exc:
        code = 1
        manifest["status"] = "failed"
        manifest["error"] = str(exc)
    finally:
        manifest["finished_at_utc"] = utc_now()
        manifest["exit_code"] = code
        write_manifest(manifest_path, manifest)
        print(f"{phase}: {manifest['status']} | {manifest_path.relative_to(ROOT)}")
    return code if 0 <= code <= 255 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=PHASES)
    parser.add_argument("--output", type=Path, help="New directory under results/generated/automation")
    args = parser.parse_args()
    try:
        out = output_path(args.output, args.phase)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return run(args.phase, out)


if __name__ == "__main__":
    raise SystemExit(main())
