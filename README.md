# RP-VTrack

RowPress-aware victim tracking for DRAM disturbance mitigation — IIT Jammu B.Tech project.

## Research scope

The project will reproduce original VTrack, build a circuit-model-calibrated temporal disturbance estimator, implement a combined RowHammer/RowPress-aware tracker, and compare security and architectural overhead. This repository starts from scratch. No physical DRAM measurement or improvement is claimed at this stage.

The proposed toolchain separates architectural timing (Ramulator 2.1) from electrical disturbance modeling (DRAM_ReadDist_Sim with Xyce/ADMS). Models and mitigation policies will be tested on controlled simulated cases, with separate calibration and validation data.

## Group A: bootstrapping the repository

Upload these seven files into the new repository using these paths:

```
README.md
requirements.txt
pyproject.toml
.gitignore
tools.lock.yaml
scripts/setup_tools.sh
scripts/verify_tools.py
```

The other project groups and the GitHub Actions workflows are not included in Group A. The commands below are intended for a GitHub Codespaces Linux terminal — no installation on your own computer is necessary.

### First run (recommended: Python and Ramulator first)

Open the repository in a Codespace with Python 3.11 or 3.12, preferably Ubuntu 24.04. Use the repository root as your terminal directory.

```bash
bash scripts/setup_tools.sh --scope ramulator --install-system-deps --resolve
```

This creates a local Python environment, installs the pinned direct dependencies, obtains the upstream source, records the resolved commit in the lock file, builds Ramulator, and runs a verification report.

The first run deliberately requires `--resolve` whenever an upstream commit is not yet pinned. It records the actual commit obtained from that repository. The Docker image is similarly resolved to an immutable digest. Review and commit the updated `tools.lock.yaml` for reproducible subsequent runs. Do **not** overwrite it with the original blank-pin template. Later executions use the locked commit, not the moving branch.

```bash
git status --short
git diff -- tools.lock.yaml
git add tools.lock.yaml
git commit -m "Pin resolved simulator source revisions"
```

If you only want to verify the Python setup:

```bash
bash scripts/setup_tools.sh --scope python
```

### Hybrid circuit toolchain (authors' documented Docker workflow)

The supplied DRAM_ReadDist_Sim README specifies the image `docker.io/eddemirel13/xyce:amd64-v1`, a linux/amd64 container workflow and an exact Verilog-A plugin build. We use that image instead of attempting a new source build of Xyce, Trilinos or ADMS.

First make sure your Codespace has access to a running Docker daemon. Run `docker info`. If unavailable, enable Docker support in the dev container or use a Docker-enabled GitHub Actions runner. The Docker daemon must be able to see the repository path used for the bind mount.

To fetch and inventory the hybrid source without invoking the container:

```bash
bash scripts/setup_tools.sh --scope electrical --resolve --fetch-only
```

To fetch the source, pull the authors' image, pin its immutable digest, compile `dram_bundle.so` using the three documented Verilog-A modules and execute setup smoke tests:

```bash
bash scripts/setup_tools.sh --scope electrical --resolve
```

The first run uses the author-provided image tag; subsequent runs use the recorded digest and linux/amd64 platform. Review and commit the updated lock file. This workflow uses two container CPUs by default rather than the README's 12; increase `docker.cpus` in the lock file only if your runner has sufficient resources. The source is mounted at `/workspace` as required by the upstream netlists.

The recipe inside the container is equivalent to:

```bash
buildxyceplugin -o /workspace/dram_bundle \
    /workspace/va_modules/Isub.va \
    /workspace/va_modules/edge_pulse_rev.va \
    /workspace/va_modules/senseamp.va /workspace
```

The verification stage tests Xyce with a simple known-result circuit and separately loads the compiled DRAM plugin. This establishes bootstrap readiness, not the reproduction of a DRAM disturbance experiment.

An independent Xyce-container-only check is also available:

```bash
bash scripts/setup_tools.sh --scope xyce --resolve
```

### Optional full upstream model execution

The author-provided entry point is `python3 config.py`. Its configured Monte Carlo run can be expensive and is not automatically executed during bootstrap. To explicitly run the current configuration in an isolated, copied simulation workspace:

```bash
.venv/bin/python scripts/verify_tools.py run-model --timeout 1800
```

The command copies the pinned original source and built plugin; it does not edit the committed calibrated parameters. A successful run must create a fresh `MC_*` output folder with a nonempty variation table and waveform files. It uses the original configured experiment, not a fabricated small test. Review `config.py` before a full run. Scientific comparison with the published results is deferred to Group E.

The hybrid repository ships the fitted physical-scale parameters in `config.py` and fit results in `results/theta_representative.json`, the `rhrp/` emulator, and precomputed analysis data and figures. The raw DRAMBender measurement CSV `data/sasa1b_cells.csv` is not redistributed. We can reuse the supplied fit and published model outputs, but cannot claim to have independently reproduced the original experimental calibration without the raw data. Existing DRAM analysis results are source data, not measurements from our hardware.

### Verification and troubleshooting

```bash
.venv/bin/python scripts/verify_tools.py verify --scope ramulator
.venv/bin/python scripts/verify_tools.py verify --scope electrical
.venv/bin/python scripts/verify_tools.py verify --scope all
```

Run any scope independently. Setup exits nonzero when a required build or verification fails. A nonzero exit is intentional; do not treat partial setup as success.

Inspect:

- `results/setup/setup.log` — setup stdout and stderr.
- `results/setup/latest_verification.json` — most recent checks and PASS/FAIL/BLOCKED outcomes.
- `results/setup/verification-*.json` and per-command logs — dated evidence.
- `results/setup/hybrid_inventory.json` — source inventory (only when fetched).
- `results/setup/hybrid_plugin.json` — plugin hash, source commit and image digest.
- `results/setup/model-run-*/` — optional upstream model runs (not scientific validation).
- `results/setup/python_freeze.txt` and `system_packages.tsv` — resolved environment evidence.

The host Python environment uses direct version pins; the authors' image supplies its own circuit-runtime dependencies; transitive dependencies and OS packages are recorded in the generated manifests rather than claimed to be fully frozen. External clones, compiled binaries, raw data and setup logs are ignored by Git.

Run `bash scripts/setup_tools.sh --help` for all supported scopes. The scripts never force-reset dirty external source trees, do not change the Git remote, and do not push automatically. The system package install option explicitly uses apt and may require sudo.

## Planned source structure

```
config/                # DRAM, experiment, baseline and proposed-policy parameters
src/traces/            # Common event schema and timing validation
src/baseline/          # Original VTrack
src/electrical/        # Hybrid model adapter and electrical output extraction
src/model/             # Model fitting and independent validation
src/proposed/          # RP-VTrack estimator, state and mitigation
src/ramulator/         # Architectural simulation and result parsing
src/ramulator_integration/  # C++ integration (subject to upstream API)
src/analysis/          # Metrics and reproducible results
experiments/           # Phase entry points
tests/                 # Unit, regression and integration tests
.github/workflows/     # Added in Group K
```

Those directories will be populated by subsequent groups. Python imports will use namespace packages such as `src.traces`; no package modules are claimed to exist yet.

## References

- Original VTrack: https://doi.org/10.1109/HOST68814.2026.11604817
- RowPress: https://arxiv.org/abs/2306.17061
- Hybrid circuit-model paper: https://ssrn.com/abstract=6520520 and https://doi.org/10.1016/j.vlsi.2026.102830
- Hybrid source named by authors: https://github.com/Eddemirel/DRAM_ReadDist_Sim
- Ramulator 2.1: https://github.com/CMU-SAFARI/ramulator2
- Xyce build instructions: https://github.com/Xyce/Xyce/blob/master/INSTALL.md
- Xyce/ADMS model compiler: https://xyce.sandia.gov/documentation-tutorials/xyce-adms-users-guide/

Retain and respect upstream licenses. Third-party source code is fetched separately rather than included in this repository.
