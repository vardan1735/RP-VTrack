"""I05: visualise bookkeeping/test coverage, not physical efficacy.

All figures are explicitly labelled as diagnostics. No graph substitutes
mock values for security, latency, IPC or bandwidth evidence.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from .metrics import FIXTURE_SCOPE, count, read_json


def create_plots(security: dict, robustness: dict, comparison: dict,
                 output: Path) -> list[Path]:
    if (security.get("scope") != FIXTURE_SCOPE or security.get("scientific_security_eligible") is not False
            or robustness.get("scientific_robustness_eligible") is not False
            or comparison.get("scientific_security_pair_count") != 0
            or comparison.get("scientific_performance_pair_count") != 0):
        raise ValueError("unsupported evidence scope for fixture plotting")
    output.mkdir(parents=True, exist_ok=False)
    paths = []
    style = {"axes.spines.top": False, "axes.spines.right": False,
             "font.size": 10, "axes.titleweight": "bold", "figure.facecolor": "white"}
    cases = security["cases"]
    with plt.rc_context(style):
        # Aggregate bookkeeping only; no comparisons of stress conditions.
        fig, axes = plt.subplots(1, 2, figsize=(10, 4.5))
        req = sum(count(r["refresh_requests"], "requests") for r in cases)
        done = sum(count(r["refresh_completions_observed"], "completions") for r in cases)
        pending = sum(count(r["pending_refreshes"], "pending") for r in cases)
        axes[0].bar(["Requested", "Observed\ncompletion", "Pending\nat END"],
                    [req, done, pending], color=["#4476ab", "#26856a", "#be852a"])
        axes[0].set_title("Refresh request bookkeeping")
        guard = sum(count(r["guard_requests"], "guards") for r in cases)
        overdue = sum(count(r["observed_guard_overruns"], "overruns") for r in cases)
        axes[1].bar(["Guard requests", "Observed\noverruns"], [guard, overdue],
                    color=["#4476ab", "#be852a"])
        axes[1].set_title("Open-time guard bookkeeping")
        for ax in axes:
            ax.set_ylabel("Recorded count")
            ax.set_ylim(0, max(1, ax.get_ylim()[1] * 1.12))
            for bars in ax.containers:
                ax.bar_label(bars, padding=3)
        fig.suptitle("Software fixture diagnostics — not physical security evidence", fontsize=13, fontweight="bold")
        fig.tight_layout(rect=[0, 0, 1, .93])
        path = output / "observer_bookkeeping.png"
        fig.savefig(path, dpi=180, bbox_inches="tight")
        plt.close(fig)
        paths.append(path)
        m = robustness["model_diagnostics"]
        if m["status"] != "not_supplied":
            labels = ["Supported", "Unsupported\neligible", "Excluded"]
            values = [m["supported_rows"], m["unsupported_eligible_rows"], m["excluded_rows"]]
            fig, ax = plt.subplots(figsize=(7, 4))
            bars = ax.bar(labels, values, color=["#26856a", "#be852a", "#9299a1"])
            ax.bar_label(bars, padding=3)
            ax.set_ylabel("Held-out records")
            ax.set_ylim(0, max(1, ax.get_ylim()[1] * 1.15))
            label = "Invented model fixture" if m["status"] == "mock_offline_diagnostics" else "Supplied offline circuit model"
            ax.set_title(f"{label}: validation coverage", loc="left")
            fig.text(.13, .02, "Cumulative endpoint model only — not mitigation validation.", fontsize=9)
            fig.tight_layout(rect=[0, .05, 1, 1])
            path = output / "offline_model_coverage.png"
            fig.savefig(path, dpi=180, bbox_inches="tight")
            plt.close(fig)
            paths.append(path)
        status = comparison["performance_status"]
        if status.get("status") == "status_inventory_only":
            policies = ["unprotected", "vtrack_paper_timed", "conservative_threshold_and_cap", "rp_vtrack_calibrated"]
            labels = ["Unprotected", "VTrack", "Threshold + cap", "RP-VTrack"]
            keys = ["mock_parser_only", "prepared_not_executed", "native_smoke_unvalidated", "native_failed", "blocked"]
            descriptions = ["Mock parser", "Prepared only", "Native smoke (unvalidated)", "Native failed", "Blocked"]
            colors = ["#7295c9", "#a3abb5", "#488f80", "#aa6658", "#ceaa61"]
            fig, ax = plt.subplots(figsize=(9, 4.2))
            left = [0] * len(policies)
            for key, desc, color in zip(keys, descriptions, colors, strict=True):
                vals = [status["by_policy"][p].get(key, 0) for p in policies]
                if any(vals):
                    ax.barh(labels, vals, left=left, label=desc, color=color)
                    left = [a+b for a,b in zip(left, vals, strict=True)]
            ax.invert_yaxis()
            ax.set_xlabel("Workload status records (not performance measurements)")
            ax.set_title("Simulator evaluation readiness", loc="left")
            ax.legend(loc="upper center", bbox_to_anchor=(.5, -.2), ncol=2, frameon=False)
            fig.tight_layout()
            path = output / "performance_readiness.png"
            fig.savefig(path, dpi=180, bbox_inches="tight")
            plt.close(fig)
            paths.append(path)
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--security", type=Path, required=True)
    parser.add_argument("--robustness", type=Path, required=True)
    parser.add_argument("--comparison", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    paths = create_plots(read_json(args.security), read_json(args.robustness),
                         read_json(args.comparison), args.output)
    print(f"Created {len(paths)} explicitly labelled diagnostic plots")


if __name__ == "__main__":
    main()
