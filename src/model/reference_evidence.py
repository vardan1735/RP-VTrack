"""Group F evidence audit: source identity, aggregate references and benign circuit readout.

This module does not fit an estimator or infer disturbance limits. It accepts
the three reviewed ZIPs and emits an auditable diagnostic receipt.
"""
from __future__ import annotations
import argparse
import ast
import bisect
import csv
import hashlib
import io
import json
import math
import re
from pathlib import Path
from zipfile import ZipFile

PIN = "fde011b885b41b90b30dfe928ac0f3443d325a9e"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(z, name):
    entries = [x for x in z.infolist() if x.filename == name]
    require(len(entries) == 1, f"missing or ambiguous ZIP entry: {name}")
    require(entries[0].file_size <= 32 * 1024 * 1024, f"oversized entry: {name}")
    return z.read(entries[0])


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def table(z, name):
    rows = list(csv.DictReader(io.StringIO(read(z, name).decode("utf-8-sig"))))
    require(bool(rows), f"empty table: {name}")
    return rows


def means(raw):
    assignments = [node.value for node in ast.parse(raw.decode()).body
                   if isinstance(node, ast.Assign) and any(
                       isinstance(target, ast.Name) and target.id == "VARIATION_CONFIG"
                       for target in node.targets)]
    require(len(assignments) == 1, "expected one literal VARIATION_CONFIG")
    data = ast.literal_eval(assignments[0])
    result = {key: float(value["mean"]) for key, value in data.items()}
    require(all(math.isfinite(x) for x in result.values()), "nonfinite calibrated mean")
    return result


def prn(raw):
    lines = raw.decode().splitlines()
    require(len(lines) > 3 and lines[-1].strip() == "End of Xyce(TM) Simulation",
            "missing PRN completion footer")
    header = lines[0].split()
    require(len(header) == len(set(header)) and header[:2] == ["Index", "TIME"],
            "unexpected PRN header")
    rows = []
    for line in lines[1:-1]:
        row = [float(x) for x in line.split()]
        require(len(row) == len(header) and all(math.isfinite(x) for x in row),
                "malformed waveform sample")
        require(not rows or row[1] > rows[-1][1], "time not strictly increasing")
        rows.append(row)
    require(rows[0][1] == 0 and math.isclose(rows[-1][1], 498e-9, abs_tol=1e-15),
            "unexpected diagnostic duration")
    return {name: i for i, name in enumerate(header)}, rows


def linear(points, t):
    times = [x[0] for x in points]
    i = bisect.bisect_right(times, t)
    if i == 0:
        return points[0][1]
    if i == len(points):
        return points[-1][1]
    x0, y0 = points[i-1]
    x1, y1 = points[i]
    return y0 + (y1-y0) * (t-x0)/(x1-x0)


def audit(source, reference, diagnostic):
    with ZipFile(source) as src, ZipFile(reference) as ref, ZipFile(diagnostic) as run:
        require(src.comment.decode() == ref.comment.decode() == PIN,
                "source/reference Git-archive comment differs from expected pin")
        config = read(src, "config.py")
        require(config == read(run, "config.py"), "diagnostic source parameter file differs")
        fit_name = "results/theta_representative.json"
        fit = read(src, fit_name)
        require(fit == read(ref, fit_name), "representative fit bytes differ")
        theta = json.loads(fit)
        gate = json.loads(read(ref, "results/gate64.json"))
        require(theta["source_seed"] in gate["passers"], "selected seed not accepted")
        require(len(gate["rows"]) == 64 and set(gate["passers"]) <= set(gate["rows"]),
                "unexpected calibration gate dataset")
        summaries = {}
        for name in ("data/rowpress_ontime.csv", "data/rowpress_single_activation.csv"):
            rows = table(ref, name)
            for row in rows:
                require(math.isclose(float(row["tAggOn_real_ms"]),
                                     float(row["tAggOn_sim_ns"]) * 1000 / 1e6,
                                     rel_tol=1e-9), "reference time columns disagree")
                require(0 <= float(row["flip_frac"]) <= 1, "invalid reported fraction")
            summaries[name] = {"rows": len(rows), "aggregate_only": True,
                               "reported_time_columns_consistent": True,
                               "sha256": digest(read(ref, name))}
        conv = json.loads(read(ref, "results/mc_convergence.json"))
        convergence = {}
        for label, item in conv.items():
            counts, relstd = item["n"], item["relstd"]
            require(len(counts) == len(relstd) > 1 and all(
                a < b for a, b in zip(counts, counts[1:])), "invalid convergence table")
            require(all(math.isfinite(x) and x >= 0 for x in relstd),
                    "invalid reported relative variation")
            convergence[label] = {"first_n": counts[0], "last_n": counts[-1],
                                  "first_reported_relstd": relstd[0],
                                  "last_reported_relstd": relstd[-1]}
        vmean = means(config)
        net = read(run, "array_5_4.cir").decode()
        require(re.search(r"(?m)^\.OPTIONS DEVICE TEMP=26\.85\s*$", net),
                "diagnostic does not use the reviewed Celsius setting")
        cells = [line for line in net.splitlines() if re.match(r"^XC\d+_\d+ ", line)]
        require(len(cells) == 20, "expected 20 cell instances")
        for line in cells:
            params = dict(re.findall(r"(\w+)=([+\-\d.eE]+)", line))
            require(all(key in params and math.isclose(float(params[key]), val,
                        rel_tol=1e-10, abs_tol=0) for key, val in vmean.items()),
                    "cell instance differs from calibrated means")
        main = read(run, "main.py").decode()
        require(re.search(r"(?m)^\s*hc\s*=\s*0\s*$", main) and
                re.search(r'(?m)^\s*victim_dp\s*=\s*"0101"\s*$', main) and
                re.search(r'(?m)^\s*aggressor_dp\s*=\s*"0101"\s*$', main),
                "not the reviewed ordinary mixed-state diagnostic")
        require("End of Xyce(TM) Simulation" in read(run, "run.log").decode(),
                "missing successful simulator completion marker")
        header, rows = prn(read(run, "array_5_4.cir.prn"))
        reads, lows, highs = [], [], []
        for r in range(5):
            points = [tuple(map(float, line.split())) for line in
                      read(run, f"defaultC/WL_in0_{r}.pwl").decode().splitlines()
                      if line.strip()]
            require(len(points) >= 2 and all(a[0] < b[0] for a,b in zip(points,points[1:])),
                    "invalid wordline control")
            eligible = [row for row in rows if linear(points, row[1]) > 2.4
                        and row[header["V(SAE)"]] > 1.1
                        and row[header["V(SAED)"]] < .1 and row[header["V(WE)"]] < .1]
            require(bool(eligible), f"no resolved read window for row {r}")
            last = eligible[-1]
            pattern = "".join("1" if last[header[f"V(BL_IN0_{c})"]] >
                              last[header[f"V(BL_INL_{c})"]] else "0" for c in range(4))
            require(pattern == "0101", f"incorrect diagnostic readout for row {r}")
            reads.append({"row": r, "pattern_matches": True})
            for c in range(4):
                val = rows[-1][header[f"V(SN_{r}_{c})"]]
                # Mid-rail is only a diagnostic sanity check combined with
                # actual differential readout, not a disturbance failure threshold.
                require((val > .6) == bool(c % 2), "unexpected final storage state")
                (highs if c % 2 else lows).append(val)
        return {
            "schema_version": 1, "status": "reference_evidence_and_baseline_passed",
            "upstream_commit_claim": PIN,
            "identity_boundary": "Git archive comments and cross-file byte comparisons; not signed source attestation",
            "input_zip_sha256": {label: digest(Path(path).read_bytes()) for label,path in
                                 (("source",source),("reference",reference),("diagnostic",diagnostic))},
            "fit_sha256": digest(fit), "config_sha256": digest(config),
            "calibration": {"selected_seed": theta["source_seed"], "accepted_seed_count": len(gate["passers"]),
                            "total_seeds": len(gate["rows"]), "independent_refit_performed": False},
            "reference_tables": summaries, "reported_convergence": convergence,
            "ordinary_circuit_diagnostic": {
                "configured_temperature_C": 26.85, "configured_temperature_K": 300.0,
                "parameter_means_per_cell": len(vmean), "cell_instances": len(cells),
                "readouts_matching": len(reads)*4, "sample_count": len(rows),
                "voltage_signal_count": len(header)-2, "duration_ns": rows[-1][1]*1e9,
                "final_low_mean_V": sum(lows)/len(lows), "final_high_mean_V": sum(highs)/len(highs),
                "scope": "deterministic benign read_write diagnostic, not model fit"
            },
            "raw_measurements_used": False, "online_state_transition_ready": False,
            "scientific_security_eligible": False, "scientific_performance_eligible": False,
        }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--reference", type=Path, required=True)
    p.add_argument("--diagnostic", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    result = audit(args.source, args.reference, args.diagnostic)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2)
        fh.write("\n")
    print(f"{result['status']}: {args.output}")


if __name__ == "__main__":
    main()
