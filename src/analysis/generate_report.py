"""I06: generate an integrated, evidence-labelled BTP diagnostic report.

From the repository root:
  PYTHONPATH=. python -m src.analysis.generate_report --demo

Or supply completed local output directories explicitly:
  PYTHONPATH=. python -m src.analysis.generate_report --group-g /path/to/group-g-results \
      --group-d /path/to/group-d-results --group-f /path/to/group-f-results \
      --group-h /path/to/group-h-results --output results/generated/analysis/observed

No scientific validation or native mitigation run is launched by this script.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

from experiments.security_evaluation import evaluate_directory, save_evaluation
from experiments.robustness_evaluation import evaluate_robustness
from .comparison import compare, save_comparison
from .metrics import digest, write_json
from .plot_results import create_plots


def run_demo(root: Path, output: Path) -> tuple[Path, Path, Path, Path]:
    """Execute existing software-only fixtures using the earlier group CLIs."""
    inputs = output / "fixture_inputs"
    inputs.mkdir()
    g, d, f, h = (inputs / name for name in ("group_g", "group_d", "group_f", "group_h"))
    commands = [
        ("experiments.run_rp_vtrack", "--demo", "--output", str(g)),
        ("experiments.reproduce_vtrack", "--profile", "paper_timed_comparison",
         "--trace", str(g / "case_00/events.csv"), "--output", str(d)),
        ("experiments.develop_model", "--demo", "--output", str(f)),
        ("experiments.performance_evaluation", "--demo", "--output", str(h)),
    ]
    env = {**os.environ, "PYTHONPATH": str(root)}
    for i, command in enumerate(commands):
        log_path = inputs / f"stage_{i:02d}.log"
        with log_path.open("x", encoding="utf-8") as log:
            subprocess.run([sys.executable, "-m", *command], cwd=root, env=env,
                           stdout=log, stderr=subprocess.STDOUT, timeout=180, check=True)
    return g, d, f, h


def report_markdown(security: dict, robustness: dict, comparison: dict, paths: list[Path]) -> str:
    fixture = robustness["fixture_coverage"]
    model = robustness["model_diagnostics"]
    performance = comparison["performance_status"]
    lines = [
        "# RP-VTrack — Evaluation and evidence status",
        "",
        "> Software fixture diagnostics and supplied offline model summaries only.",
        "> This report does not demonstrate physical protection or performance improvement.",
        "",
        "## 1. Objective",
        "",
        "Develop a simulation-only RowPress-aware extension of VTrack and compare it against "
        "an activation-only baseline using matched conditions and independently validated models.",
        "",
        "## 2. Evidence currently available",
        "",
        "| Evidence | Result | Meaning |",
        "|---|---|---|",
        f"| Group G fixture command observations | {security['case_count']} cases | Software bookkeeping |",
        f"| Group D timed fixture matches | {comparison['matched_timed_fixture_pairs']} | Same trace identity only |",
        f"| Group F model | {model['status']} | Offline cumulative model, not online policy |",
        f"| Group H simulator | {performance['status']} | Run status only |",
        "| Scientific mitigation effectiveness | Not evaluated | Independent evidence missing |",
        "| Performance overhead | Not evaluated | Scheduler and completion validation missing |",
        "",
        "## 3. Fixture coverage",
        "",
        f"- Cases with close requests: {fixture['cases_with_close_requests']}",
        f"- Cases with pending refreshes: {fixture['cases_with_pending_refreshes']}",
        f"- Cases with censored open observations: {fixture['cases_with_censored_open_state']}",
        "- These are test coverage indicators, not physical operating-condition coverage.",
        "",
        "## 4. Offline model coverage",
        "",
    ]
    if model["status"] == "not_supplied":
        lines.append("No Group F validation output supplied.")
    else:
        lines.extend([
            f"- Evidence scope: **{model['scope']}**.",
            f"- Supported held-out records: {model['supported_rows']} / {model['declared_rows']}.",
            f"- Unsupported eligible records: {model['unsupported_eligible_rows']}; excluded: {model['excluded_rows']}.",
            "- Reported classification applies to cumulative endpoint model labels only.",
            "- Even accepted offline diagnostics do not establish an online policy.",
        ])
    lines.extend(["", "## 5. Figures", ""])
    for path in paths:
        lines.extend([f"![{path.stem.replace('_', ' ')}](figures/{path.name})", ""])
    lines.extend([
        "## 6. Unresolved validation",
        "",
        "- Obtain independent partial-open, history and restoration transition evidence.",
        "- Resolve the physical model normalization and conservative timing budget.",
        "- Register actual native mitigation scheduling hooks and verify legal command issue/completion.",
        "- Match workloads, clock parameters, queue drain, measurement interval and circuit outcomes.",
        "- Report security and performance trade-offs only after those gates pass.",
        "",
        "## 7. Conclusion",
        "",
        "The evaluation pipeline can process the existing software fixture evidence. "
        "No measured bit-flip reduction, security guarantee, latency penalty, bandwidth change "
        "or paper-level performance reproduction is claimed.",
        "",
    ])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--group-g", type=Path)
    parser.add_argument("--group-d", type=Path)
    parser.add_argument("--group-f", type=Path)
    parser.add_argument("--group-h", type=Path)
    parser.add_argument("--output", type=Path, default=Path("results/generated/analysis/demo"))
    args = parser.parse_args()
    supplied = (args.group_g, args.group_d, args.group_f, args.group_h)
    if args.demo and any(p is not None for p in supplied):
        parser.error("--demo cannot mix fixture inputs with externally supplied results")
    if not args.demo and args.group_g is None:
        parser.error("supply --group-g results or choose --demo")
    root = args.root.resolve()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    g, d, f, h = run_demo(root, output) if args.demo else supplied
    security = evaluate_directory(g)
    robustness = evaluate_robustness(security, f)
    comparison = compare(security, d, h)
    save_evaluation(security, output / "security")
    write_json(output / "robustness_evaluation.json", robustness)
    save_comparison(comparison, output / "comparison")
    figures = create_plots(security, robustness, comparison, output / "figures")
    report = output / "evaluation_report.md"
    with report.open("x", encoding="utf-8") as handle:
        handle.write(report_markdown(security, robustness, comparison, figures))
    artifacts = [output / "security/security_evaluation.json",
                 output / "security/fixture_observer_metrics.csv",
                 output / "robustness_evaluation.json", output / "comparison/comparison.json",
                 output / "comparison/matched_fixture_pairs.csv", report, *figures]
    write_json(output / "manifest.json", {
        "schema_version": 1, "mode": "software_demo" if args.demo else "supplied_diagnostics",
        "scientific_security_eligible": False, "scientific_performance_eligible": False,
        "physical_security_conclusion": None,
        "report": report.name, "artifact_sha256": {
            str(path.relative_to(output)): digest(path) for path in artifacts
        },
    })
    print(f"Diagnostic report: {report}")


if __name__ == "__main__":
    main()
